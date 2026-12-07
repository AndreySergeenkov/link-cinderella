import gzip
import json
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from link_cinderella.discovery import Article
from link_cinderella.net import Fetcher, Response
from link_cinderella.recovery import ArticleRecovery, stop_notice
from link_cinderella.cli import describe_run
from link_cinderella.run import Options, cleanup, run
from link_cinderella.semantic import _build_review_item, validate_verdict


SOURCE = "https://news.example/story"
TARGET = "https://project.example/"
STAMP = "20240102030405"
REPLAY = f"https://web.archive.org/web/{STAMP}id_/{SOURCE}"
ARTICLE = ('<title>A cited project</title><article><p>' + 'The project provides services. ' * 12
           + f'<a href="{TARGET}">Project website</a></p></article>').encode()


class RecoveryTest(unittest.TestCase):
    def test_exhausted_budget_explains_stop_and_preserves_retry_list_in_cli_and_report(self):
        class Network:
            def fetch(self, url, limit=2_000_000):
                if url.startswith("https://archive.org/"):
                    return Response(url, url, 200, "application/json", b'{"archived_snapshots":{}}')
                return Response(url, url, 403)

        with tempfile.TemporaryDirectory() as folder:
            out = Path(folder) / "audit"
            urls = [SOURCE, SOURCE + "-second"]
            summary = run(out, Options(urls=urls, max_recovery_requests=1),
                          fetcher=Network(), recovery_fetcher=Network())
            notice = summary["stop_notice"]
            self.assertEqual((notice["reason"], notice["unread_articles"]), ("request_limit", 2))
            self.assertIn("request limit (1)", notice["message"])
            self.assertIn("Raise the", notice["actions"][0])
            for text in (describe_run(out), (out / "COLLECTION.md").read_text(encoding="utf-8")):
                self.assertIn(notice["message"], text)
                self.assertIn(notice["actions"][0], text)
            pending = out / notice["remaining_urls_file"]
            self.assertEqual(pending.read_text(encoding="utf-8").splitlines(), urls)
            cleanup(out, confirmed=True)
            self.assertTrue(pending.is_file())

    def test_service_pause_and_byte_limit_offer_applicable_next_steps(self):
        pause = stop_notice({"stop_reason": "service_pause", "paused": "HTTP 429",
                             "pause_until": time.time() + 900}, 2)
        self.assertIn("Retry after", pause["actions"][0])
        self.assertNotIn("Raise", " ".join(pause["actions"]))
        byte_limit = stop_notice({"stop_reason": "byte_limit", "byte_limit": 20_000_000}, 3)
        self.assertIn("20 MB", byte_limit["message"])
        self.assertIn("Raise the data limit", byte_limit["actions"][0])
        self.assertIsNone(stop_notice({"stop_reason": "request_limit"}, 0))

    def test_snapshot_is_dated_and_live_presence_stays_unknown_after_cleanup(self):
        class Network:
            def fetch(self, url, limit=2_000_000):
                if url == SOURCE:
                    return Response(url, url, 403)
                if url == TARGET:
                    return Response(url, url, 200, "text/html", b"<title>Project website</title>")
                if url.startswith("https://archive.org/wayback/available?"):
                    self_url = parse_qs(urlsplit(url).query)["url"][0]
                    assert self_url == SOURCE
                    body = json.dumps({"archived_snapshots": {"closest": {
                        "available": True, "status": "200", "url": REPLAY}}}).encode()
                    return Response(url, url, 200, "application/json", body)
                if url == REPLAY:
                    return Response(url, url, 200, "text/html", gzip.compress(ARTICLE))
                raise AssertionError(url)

        with tempfile.TemporaryDirectory() as folder:
            out = Path(folder) / "audit"
            network = Network()
            summary = run(out, Options(urls=[SOURCE]), fetcher=network, recovery_fetcher=network)
            report = json.loads((out / "capture.json").read_text(encoding="utf-8"))
            article, occurrence = report["articles"][0], report["occurrences"][0]
            self.assertEqual((article["state"], article["http_status"]), ("snapshot_only", 403))
            self.assertEqual(article["source_date"], "2024-01-02T03:04:05+00:00")
            self.assertEqual(occurrence["article_current_link_presence"], "not_established")
            self.assertEqual(summary["recovery"]["fetch_calls"], 2)
            cleanup(out, confirmed=True)
            self.assertTrue((out / "evidence" / "article-recovery.json").is_file())
            self.assertIn("2024-01-02", (out / "COLLECTION.md").read_text(encoding="utf-8"))

    def test_explicit_budget_limits_ten_thousand_lookups_and_caches_negative_results(self):
        network = Mock()
        network.fetch.side_effect = lambda url, limit: Response(url, url, 200, "application/json", b'{"archived_snapshots":{}}')
        with tempfile.TemporaryDirectory() as folder:
            cache = Path(folder) / "locators.sqlite3"
            recovery = ArticleRecovery(network, cache, max_requests=20, source_runs=[])
            for i in range(10_000):
                self.assertIsNone(recovery.recover(Article(f"https://news.example/{i}")))
            self.assertEqual(network.fetch.call_count, 20)
            repeated = ArticleRecovery(network, cache, max_requests=20, source_runs=[])
            repeated.recover(Article("https://news.example/0"))
            self.assertEqual(network.fetch.call_count, 20)
            self.assertEqual(repeated.stats["cache_hits"], 1)

    def test_automatic_budget_scales_with_queue_and_three_missing_snapshots_do_not_hide_a_fourth(self):
        def reply(url, limit):
            if url == REPLAY:
                return Response(url, url, 200, "text/html", ARTICLE)
            query = parse_qs(urlsplit(url).query)
            closest = {"available": True, "status": "200", "url": REPLAY} if query.get("url") == [SOURCE] else {}
            return Response(url, url, 200, "application/json", json.dumps({"archived_snapshots": {"closest": closest}}).encode())

        network = Mock()
        network.fetch.side_effect = reply
        with tempfile.TemporaryDirectory() as folder:
            recovery = ArticleRecovery(network, Path(folder) / "cache.db", max_requests=None, source_runs=[])
            recovery.configure(10_000)
            self.assertEqual(recovery.max_requests, 80_000)
            self.assertEqual(recovery.byte_limit, 120_000_000_000)
            for number in range(3):
                self.assertIsNone(recovery.recover(Article(f"https://news.example/{number}")))
            self.assertIsNotNone(recovery.recover(Article(SOURCE)))
            self.assertEqual(network.fetch.call_count, 5)

    def test_legacy_cached_absence_is_refreshed_automatically_when_a_snapshot_exists(self):
        network = Mock()
        locator = json.dumps({"archived_snapshots": {"closest": {"available": True, "status": "200", "url": REPLAY}}}).encode()
        network.fetch.side_effect = lambda url, limit: Response(url, url, 200, "text/html", ARTICLE) if url == REPLAY else Response(url, url, 200, "application/json", locator)
        with tempfile.TemporaryDirectory() as folder:
            cache = Path(folder) / "cache.db"
            with closing(sqlite3.connect(cache)) as db:
                db.execute('CREATE TABLE locators (url TEXT PRIMARY KEY, value TEXT, expires REAL)')
                db.execute('INSERT INTO locators VALUES (?, ?, ?)', (SOURCE, '{}', time.time() + 6 * 3600))
                db.commit()
            recovery = ArticleRecovery(network, cache, max_requests=20, source_runs=[])
            self.assertIsNotNone(recovery.recover(Article(SOURCE)))
            self.assertEqual(network.fetch.call_count, 2)

    def test_scan_itself_retries_a_transient_destination_without_another_run(self):
        def response(status, body):
            result = Mock(status=status)
            result.getheader.side_effect = lambda name, default=None: default
            result.read.return_value = body
            return result

        source = response(200, ARTICLE)
        destination = response(200, b'<title>Online Casino</title><p>Casino games</p>')
        with tempfile.TemporaryDirectory() as folder, patch.object(Fetcher, "_open") as opened, patch("link_cinderella.net.time.sleep"):
            opened.return_value.getresponse.side_effect = [source, TimeoutError("temporary"), destination]
            summary = run(Path(folder) / "audit", Options(urls=[SOURCE], max_recovery_requests=0), fetcher=Fetcher(interval=0))
            report = json.loads((Path(folder) / "audit/capture.json").read_text(encoding="utf-8"))
            self.assertEqual(opened.call_count, 3)
            self.assertEqual(summary["automatic_retries"], 1)
            self.assertEqual(report["destinations"][0]["technical_state"], "loaded")
            self.assertEqual([a["status"] for a in report["destinations"][0]["attempts"]], [None, 200])

    def test_520s_on_distinct_urls_pause_the_host_and_one_probe_reopens_it(self):
        with patch.object(Fetcher, "_open") as opened, patch("link_cinderella.net.time.sleep"):
            bad, good = Mock(status=520), Mock(status=200)
            bad.getheader.side_effect = lambda name, default=None: {"Server": "cloudflare", "CF-Ray": "fixture-ray"}.get(name, default)
            bad.read.return_value = b'error code: 520'
            good.getheader.side_effect = lambda name, default=None: default
            good.read.return_value = b'Fine'
            opened.return_value.getresponse.side_effect = [bad, bad, bad, good, bad, good]
            client = Fetcher(interval=0)
            failed = client.fetch(TARGET)
            self.assertFalse(failed.pause_reason)
            self.assertEqual(failed.response_headers["CF-Ray"], "fixture-ray")
            self.assertEqual(len(failed.attempts), 2)
            limited = client.fetch(TARGET + "second")
            self.assertEqual(limited.pause_reason, "transient_error")
            self.assertEqual(client.fetch(TARGET + "other").problem, "deferred")
            self.assertEqual(client.fetch("https://different.example/").status, 200)
            with patch("link_cinderella.net.time.time", return_value=limited.pause_until + 1):
                probe = client.fetch(TARGET + "other")
                self.assertEqual(probe.pause_reason, "transient_error")
                self.assertEqual(client.fetch(TARGET + "last").problem, "deferred")
            with patch("link_cinderella.net.time.time", return_value=probe.pause_until + 1):
                self.assertEqual(client.fetch(TARGET + "last").status, 200)
            self.assertEqual(opened.call_count, 6)

    def test_browser_user_agent_recovers_a_520_and_is_reused_for_the_same_host(self):
        with patch.object(Fetcher, "_open") as opened, patch("link_cinderella.net.time.sleep"):
            failed, moved, good = Mock(status=520), Mock(status=301), Mock(status=200)
            failed.getheader.side_effect = lambda name, default=None: default
            failed.read.return_value = b'error code: 520'
            moved.getheader.side_effect = lambda name, default=None: 'https://another.example/' if name == 'Location' else default
            good.getheader.side_effect = lambda name, default=None: default
            good.read.return_value = b'<title>New site</title>'
            opened.return_value.getresponse.side_effect = [failed, moved, good, good]
            client = Fetcher(interval=0)
            result = client.fetch(TARGET)
            self.assertEqual((result.status, result.final_url), (200, 'https://another.example/'))
            self.assertEqual([attempt['request_profile'] for attempt in result.attempts], ['standard', 'browser'])
            next_result = client.fetch(TARGET + 'second')
            self.assertEqual(len(next_result.attempts), 1)
            agents = [call.kwargs['headers']['User-Agent'] for call in opened.return_value.request.call_args_list]
            self.assertTrue(all(agent.startswith('Mozilla/') for agent in agents[1:]))

    def test_archive_service_errors_pause_the_whole_fallback_queue(self):
        network = Mock()
        network.fetch.side_effect = lambda url, limit: Response(url, url, 503, error="Archive unavailable")
        with tempfile.TemporaryDirectory() as folder:
            recovery = ArticleRecovery(network, Path(folder) / "cache.db", max_requests=20, source_runs=[])
            for i in range(10_000):
                recovery.recover(Article(f"https://site{i}.example/story"))
            self.assertEqual(network.fetch.call_count, 2)
            self.assertTrue(recovery.paused)
            next_run = ArticleRecovery(network, Path(folder) / "cache.db", max_requests=20, source_runs=[])
            next_run.recover(Article("https://different.example/story"))
            self.assertEqual(network.fetch.call_count, 2)
            self.assertTrue(next_run.paused)

    def test_wrong_story_locator_is_rejected_before_fetching_the_snapshot(self):
        network = Mock()
        wrong = REPLAY.replace("/story", "/other")
        payload = json.dumps({"archived_snapshots": {"closest": {
            "available": True, "status": "200", "url": wrong}}}).encode()
        network.fetch.side_effect = lambda url, limit: Response(url, url, 200, "application/json", payload)
        with tempfile.TemporaryDirectory() as folder:
            recovery = ArticleRecovery(network, Path(folder) / "cache.db", max_requests=20, source_runs=[])
            self.assertIsNone(recovery.recover(Article(SOURCE)))
            self.assertEqual(network.fetch.call_count, 1)

    def test_short_related_card_does_not_hide_the_full_article_in_a_snapshot(self):
        body = b'<article>Unrelated teaser</article><article class="articleBody"><div class="article-content">' + ARTICLE + b'</div></article>'
        with tempfile.TemporaryDirectory() as folder:
            recovery = ArticleRecovery(Mock(), Path(folder) / "cache.db", max_requests=20, source_runs=[])
            result = recovery._accept(body, SOURCE, "2024-01-02", "Wayback", REPLAY)
            self.assertEqual(len(result["occurrences"]), 1)
            self.assertIn(".articleBody", result["selector"])

    def test_saved_run_recovers_exact_article_without_external_requests(self):
        network = Mock()
        network.fetch.return_value = Response(SOURCE, SOURCE, 200, "text/html", ARTICLE.replace(
            f'<a href="{TARGET}">Project website</a>'.encode(), b'Project website'))
        alternate = Mock()
        with tempfile.TemporaryDirectory() as folder:
            first, second = Path(folder) / "first", Path(folder) / "second"
            run(first, Options(urls=[SOURCE]), fetcher=network, recovery_fetcher=alternate)
            network.fetch.return_value = Response(SOURCE, SOURCE, 403)
            result = run(second, Options(urls=[SOURCE], source_runs=[first]), fetcher=network, recovery_fetcher=alternate)
            self.assertEqual(result["article_states"], {"snapshot_only": 1})
        alternate.fetch.assert_not_called()

    def test_redirect_hops_consume_the_actual_network_budget(self):
        with patch.object(Fetcher, "_open") as opened:
            response = Mock(status=302)
            response.getheader.side_effect = lambda name, default=None: "https://archive.example/next" if name == "Location" else default
            first = Mock(status=302)
            first.getheader.side_effect = lambda name, default=None: "https://archive.example/second" if name == "Location" else default
            opened.return_value.getresponse.side_effect = [first, response]
            client = Fetcher(request_limit=2)
            result = client.fetch("https://archive.example/first")
            self.assertEqual((client.requests, opened.call_count, result.problem), (2, 2, "budget_exhausted"))

    def test_live_article_with_removed_link_never_triggers_archival_recovery(self):
        network = Mock()
        network.fetch.return_value = Response(SOURCE, SOURCE, 200, "text/html", b"<article>Updated article without the old link.</article>")
        alternate = Mock()
        with tempfile.TemporaryDirectory() as folder:
            result = run(Path(folder) / "audit", Options(urls=[SOURCE]), fetcher=network, recovery_fetcher=alternate)
        alternate.fetch.assert_not_called()
        self.assertEqual((result["article_states"], result["occurrences"]), ({"live": 1}, 0))

    def test_independent_blog_evidence_survives_ads_but_ad_only_verdict_requests_retry(self):
        reference = {"article_title": "Campaign", "anchor": "website", "url": TARGET,
                     "context": "The website collects claimants and donations for a lawsuit."}
        destination = {"final_url": TARGET, "title": "The former campaign", "excerpt": "Law Blog Casino",
                       "findings": [{"kind": "hidden_gambling_links", "summary": "Hidden casino links"}],
                       "blocks": [{"kind": "identity", "text": "Law Blog"},
                                  {"kind": "heading", "text": "How small businesses choose a lawyer"}],
                       "browser": {"state": "rendered", "final_url": TARGET}}
        item = _build_review_item(0, reference, destination)
        raw = {"state": "replaced", "explanation": "Открывается юридический блог вместо сайта кампании",
               "article_evidence_id": "a2"}
        role = next(k for k, value in item["destination_evidence"].items() if value == "Law Blog")
        raw["destination_evidence_id"] = role
        verdict = validate_verdict(item, raw, "fixture")
        self.assertEqual(verdict["state"], "replaced")
        saved = {k: v for k, v in verdict.items() if not k.endswith("_evidence_id")}
        saved["explanation"] = saved["reason"]
        self.assertEqual(validate_verdict(item, saved, "fixture")["state"], "replaced")
        mixed = next(k for k, value in item["destination_evidence"].items() if value == "Law Blog Casino")
        raw["destination_evidence_id"] = mixed
        self.assertTrue(validate_verdict(item, raw, "fixture")["evidence_error"])
