from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from link_cinderella.browser import BrowserRenderer, BrowserResult, bounded_page
from link_cinderella.net import Response
from link_cinderella.html import analyze_destination
from link_cinderella.run import Options, _merge_browser, _refresh_observation, cleanup, review_saved, run
from link_cinderella.semantic import (SemanticReviewer, _build_review_item, mark_runtime_error, review_packet,
                                 validate_saved_verdict, validate_verdict)


SOURCE = "https://news.example/report"
DEST = "https://source.example/report"
AFTER = "https://destination.example/"


class EvidenceTest(unittest.TestCase):
    def test_browser_closing_during_deadline_setup_does_not_stop_scan(self):
        class TargetClosedError(RuntimeError):
            pass

        seed = Response(DEST, DEST, 200, 'text/html', b'<body>Report</body>')
        render = bounded_page(lambda renderer, response: BrowserResult('rendered', response.final_url))
        for recovered in (True, False):
            with self.subTest(recovered=recovered):
                renderer = BrowserRenderer()
                first = renderer.browser = Mock()
                replacement = Mock()
                deadline = Mock(expired=False)

                def acquire(browser, seconds):
                    if browser is first or not recovered:
                        browser.is_connected.return_value = False
                        raise TargetClosedError('Browser.new_browser_cdp_session: browser has been closed')
                    return deadline

                def launch():
                    renderer.browser = replacement

                with patch('link_cinderella.browser.BrowserDeadline', side_effect=acquire) as guard, \
                        patch.object(renderer, '_launch_browser', side_effect=launch) as restart:
                    outcome = render(renderer, seed)
                self.assertEqual(guard.call_count, 2)
                restart.assert_called_once()
                self.assertEqual(outcome.state, 'rendered' if recovered else 'failed')
                if recovered:
                    deadline.cancel.assert_called_once()
                else:
                    self.assertIn('the audit continued', outcome.problem.lower())

    def test_browser_error_page_cannot_prove_content_but_keeps_independent_http_evidence(self):
        fabricated = b'<a href="https://casino.example/">Win a casino bonus</a>'
        error = BrowserResult("rendered", "chrome-error://chromewebdata/", "Error",
                              "ERR_PROXY_CONNECTION_FAILED", fabricated, main_status=200,
                              navigation=[{"url": AFTER, "status": 403}])
        with tempfile.TemporaryDirectory() as tmp:
            for raw, expected in ((b"<html></html>", "empty_or_unreadable"),
                                  (b"<main>Research study text</main>", "readable")):
                seed = Response(DEST, DEST, 200, "text/html", raw)
                decision = analyze_destination(seed)
                _merge_browser(decision, seed, error, Path(tmp))
                _refresh_observation(decision)
                self.assertEqual(decision["availability"]["state"], expected)
                self.assertEqual(decision["browser"]["state"], "failed")
                self.assertIsNone(decision["browser"]["main_status"])
                self.assertEqual(decision["browser"]["navigation"], error.navigation)
                self.assertNotIn("browser_navigation", {f["kind"] for f in decision["findings"]})
                legacy = analyze_destination(seed)
                legacy["browser"] = {"state": "rendered", "final_url": error.final_url,
                                     "visible_text": error.visible_text, "main_status": 200}
                _refresh_observation(legacy)
                self.assertEqual(legacy["availability"]["state"], expected)

    def test_browser_filters_explicit_ads_and_keeps_unlabelled_hidden_links(self):
        own_ad = '<a href="https://ad.example/" title="Links to an External Advertiser site">Casino bonus</a>'
        slot_ad = '<a href="https://second-ad.example/">Casino promotion</a>'
        hidden = '<a href="https://undeclared.example/">Casino offer</a>'
        body = (f"<main>Research article</main><div hidden>{own_ad}</div>"
                f'<div data-ad-unit="sidebar" hidden>{slot_ad}</div><div hidden>{hidden}</div>').encode()
        seed = Response(DEST, DEST, 200, "text/html", body)
        decision = analyze_destination(seed)
        result = BrowserResult("rendered", DEST, "Research", "Research article", body, main_status=200,
                               hidden_anchors=[{"href": f"https://{host}.example/", "anchor": label, "html": markup}
                                               for host, label, markup in (("ad", "Casino bonus", own_ad),
                                               ("second-ad", "Casino promotion", slot_ad),
                                               ("undeclared", "Casino offer", hidden))])
        with tempfile.TemporaryDirectory() as tmp:
            _merge_browser(decision, seed, result, Path(tmp))
            _refresh_observation(decision)
        self.assertEqual({f["kind"] for f in decision["findings"]},
                         {"hidden_gambling_links", "browser_hidden_gambling"})
        self.assertTrue(all([x["href"] for x in f["evidence"]] == ["https://undeclared.example/"]
                            for f in decision["findings"]))

    @unittest.skipUnless(os.environ.get('LINK_CINDERELLA_TEST_BROWSER') and importlib.util.find_spec('playwright'),
                         'не настроен тестовый Chromium')
    def test_infinite_javascript_stops_and_next_page_still_runs(self):
        stuck = Response(DEST, DEST, 200, 'text/html', b'<script>while(true){}</script>')
        healthy = Response(DEST, DEST, 200, 'text/html', b'<title>Healthy</title><body>Next page works</body>')
        with BrowserRenderer(executable=os.environ['LINK_CINDERELLA_TEST_BROWSER'], page_timeout=1.2) as renderer:
            started = time.monotonic()
            result = renderer.render(stuck)
            self.assertLess(time.monotonic() - started, 8)
            self.assertEqual(result.state, 'failed')
            self.assertIn('time limit', result.problem)
            renderer.page_timeout = 5
            following = renderer.render(healthy)
            self.assertEqual(following.state, 'rendered')
            self.assertIn('Next page works', following.visible_text)

    def test_api_retries_invalid_evidence_without_sending_full_page_text(self):
        ref = {"fetch_url": DEST, "url": DEST, "article_title": "Market", "anchor": "Old exchange",
               "context": "Old exchange was a trading platform."}
        d = {"title": "Online Casino", "excerpt": "Online Casino", "final_url": DEST,
             "technical_state": "loaded", "source_state": "not_established"}
        requests = []

        def api(url, payload=None, **kwargs):
            if payload is None:
                return {"data": [{"id": "fixture", "pricing": {"prompt": "0", "completion": "0"}}]}
            requests.append(payload)
            row = {"id": 0, "state": "replaced", "explanation": "На месте биржи казино",
                   "article_evidence_id": "a1", "destination_evidence_id": "wrong" if len(requests) == 1 else "d1"}
            return {"usage": {"cost": 0}, "choices": [{"message": {"content": json.dumps({"results": [row]})}}]}

        with patch.dict(os.environ, {"OPENROUTER_API_KEY": "fixture"}), patch("link_cinderella.semantic._http_json", side_effect=api):
            outcome = SemanticReviewer("fixture").review([ref], {DEST: d})
        self.assertEqual(len(requests), 2)
        sent = json.loads(requests[0]["messages"][1]["content"])[0]
        self.assertIn("destination_evidence", sent)
        self.assertNotIn("static_excerpt", sent)
        self.assertEqual(outcome[0]["destination_quote"], "Online Casino")

    def test_evidence_ids_use_source_text_and_reject_startup_error_as_replacement(self):
        ref = {"article_title": "Launchpads", "anchor": "TrustSwap", "context": "Try the TrustSwap launchpad.", "url": DEST}
        decision = {"title": "TrustSwap Launchpad", "excerpt": "Early access and launchpad features", "final_url": AFTER,
                    "browser": {"runtime_error": True, "state": "partial", "final_url": AFTER, "main_status": 200}}
        item = _build_review_item(0, ref, decision)
        packet = review_packet(item)
        self.assertNotIn("browser_text", packet)
        raw = {"state": "replaced", "expected": "Misidentified source", "explanation": "Changed host",
               "article_evidence_id": "a1", "destination_evidence_id": "d1"}
        self.assertEqual(validate_verdict(item, raw, "fixture")["state"], "not_established")
        decision["title"] = "A new publication on an unrelated topic"
        decision["browser"] = {}
        verdict = validate_verdict(_build_review_item(0, ref, decision), raw, "fixture")
        self.assertEqual((verdict["state"], verdict["expected"]), ("replaced", "TrustSwap"))
        self.assertEqual(verdict["destination_quote"], decision["title"])
        raw["destination_evidence_id"] = "a1"
        self.assertTrue(validate_verdict(_build_review_item(0, ref, decision), raw, "fixture")["evidence_error"])

    def test_retry_identifies_the_evidence_id_that_is_too_short(self):
        ref = {"article_title": "COVID-19 coverage", "anchor": "FT", "context": "Source: FT", "url": DEST}
        decision = {"title": "Coronavirus country tracker", "final_url": DEST}
        item = _build_review_item(0, ref, decision)
        raw = {"state": "preserved", "explanation": "The destination shows the cited tracker.",
               "article_evidence_id": "a1", "destination_evidence_id": "d1"}
        rejected = validate_verdict(item, raw, "fixture")
        self.assertTrue(rejected["evidence_error"])
        self.assertIn("The article excerpt for a1 is too short", rejected["reason"])
        self.assertFalse(validate_verdict(item, raw | {"article_evidence_id": "a2"}, "fixture").get("evidence_error"))

    def test_packet_points_to_the_cited_section_beyond_the_opening_excerpt(self):
        section = "Range orders let liquidity providers place an order across a price range."
        ref = {"article_title": "How exchanges work", "anchor": "range orders",
               "context": "The exchange introduced range orders for liquidity providers.", "url": DEST}
        decision = {"title": "Exchange guide", "excerpt": "Overview of the exchange.", "final_url": AFTER,
                    "context_blocks": [{"kind": "text", "text": text} for text in (
                        "An introduction to the website.", "Pricing and membership information.",
                        "News and general updates.", "Read customer testimonials.", section)]}

        packet = review_packet(_build_review_item(0, ref, decision))
        evidence = packet["destination_evidence"]
        self.assertIn(section, [evidence[key] for key in packet["destination_context_ids"]])
        self.assertEqual(evidence["d1"], "Exchange guide")

    def test_replacement_requires_agreement_with_the_saved_content(self):
        reference = {"article_title": "How exchanges work", "anchor": "Range Orders",
                     "context": "The exchange introduced Range Orders.", "url": DEST}
        item = _build_review_item(0, reference, {"title": "Exchange guide", "final_url": AFTER,
                                  "context_blocks": [{"kind": "heading", "text": "Range Orders"}]})
        raw = {"state": "replaced", "article_evidence_id": "a1", "destination_evidence_id": "d1"}
        for explanation in ("The article moved. The content is preserved.",
                            "The current article does not contain the section Range Orders.",
                            "Статья перенесена. Контент сохранён.",
                            "Текущая статья не содержит раздела Range Orders."):
            with self.subTest(explanation=explanation):
                outcome = validate_verdict(item, raw | {"explanation": explanation}, "fixture")
                self.assertTrue(outcome["evidence_error"])
                self.assertEqual(outcome["state"], "not_established")

    def test_revalidation_accepts_legacy_labels_on_saved_evidence(self):
        reference = {"article_title": "Search tools", "anchor": "document search",
                     "context": "The service lets readers search public documents.", "url": DEST}
        item = _build_review_item(0, reference, {"title": "Accounting software", "final_url": AFTER,
                                  "page_metadata": {"description": "Track invoices and expenses."}})
        old = {"state": "replaced", "model": "chat-assistant", "reason": "The link now opens accounting software.",
               "article_quote": reference["anchor"],
               "destination_quote": "Метаданные description: Track invoices and expenses."}
        verdict = validate_saved_verdict(item, old)
        self.assertEqual(verdict["state"], "replaced")
        self.assertEqual(verdict["destination_quote"], "Metadata description: Track invoices and expenses.")

    def test_corroborated_title_proves_new_purpose_despite_ads(self):
        reference = {"article_title": "Crypto exchanges", "anchor": "Cointal",
                     "context": "Cointal is a peer-to-peer cryptocurrency exchange.", "url": DEST}
        observation = {"title": "Cointal, c.a Unidades Modulares", "final_url": DEST,
                       "findings": [{"kind": "gambling_link_cluster", "summary": "Найдены вставки"}],
                       "blocks": [{"kind": "heading", "text": "Unidades Modulares para Panadería"}]}
        raw = {"state": "replaced", "article_evidence_id": "a2", "destination_evidence_id": "d1",
               "explanation": "Вместо криптобиржи открывается сайт о модульных производственных установках."}
        item = _build_review_item(0, reference, observation)
        self.assertEqual(validate_verdict(item, raw, "fixture")["state"], "replaced")
        observation["blocks"] = []
        item = _build_review_item(0, reference, observation)
        self.assertTrue(validate_verdict(item, raw, "fixture")["evidence_error"])

    def test_terminal_review_validates_citations_and_keeps_one_article_archive(self):
        class Network:
            def fetch(self, url):
                html = (f'<article>Read the <a href="{DEST}">full study</a>.</article>' if url == SOURCE
                        else '<title>Online Casino</title><p>Welcome to our casino.</p>')
                return Response(url, url, 200, "text/html", html.encode())

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            capture = root / "capture"
            run(capture, Options(urls=[SOURCE], capture_for_review=True), fetcher=Network())

            def cli(*args, **kwargs):
                return subprocess.run([sys.executable, "-X", "utf8", "-m", "link_cinderella", *args, str(capture)],
                                      capture_output=True, encoding="utf-8", **kwargs)

            batch = json.loads(cli("review-next", check=True).stdout)
            self.assertEqual(batch["remaining"], 1)
            self.assertIn("COLLECTION.md", cli("status", check=True).stdout)
            self.assertNotIn("REPORT.md", cli("status", check=True).stdout)
            blocked = cli("review-finish")
            self.assertNotEqual(blocked.returncode, 0)
            current = json.loads(blocked.stdout)
            self.assertEqual((current["next_action"], current["review_remaining"]), ("review-next", 1))
            self.assertIn("finish_blocked", current)
            status = json.loads(subprocess.check_output(
                [sys.executable, "-X", "utf8", "-m", "link_cinderella", "status", str(capture), "--json"],
                encoding="utf-8"))
            self.assertEqual(status["next_action"], current["next_action"])
            raw = {"id": batch["items"][0]["id"], "state": "replaced", "expected": "Исследование",
                   "article_quote": "full study", "explanation": "Появилось казино"}
            raw["destination_quote"] = "missing evidence"
            submitted = cli("review-submit", input=json.dumps([raw]), check=True)
            rejected = json.loads(submitted.stdout)
            self.assertTrue(rejected["saved"][0]["retry"])
            self.assertEqual(rejected["remaining"], 1)
            raw["destination_quote"] = "Online Casino"
            cli("review-submit", input=json.dumps([raw]), check=True)
            result = json.loads(cli("review-finish", check=True).stdout)
            self.assertEqual(result["state"], "complete")
            self.assertEqual(result["report_state"], "final")
            report_paths = [Path(result[field]) for field in ("summary_path", "short_report_path", "report_path")]
            self.assertEqual([path.name for path in report_paths],
                             ["REPORT.md", "link-cinderella-results-short.csv", "link-cinderella-results-full.csv"])
            self.assertTrue(all(path.is_file() for path in report_paths))
            self.assertEqual([file["role"] for file in result["report_files"]], ["summary", "fixes", "full", "articles"])
            self.assertTrue(all(Path(file["path"]).is_file() for file in result["report_files"]))
            self.assertIn("link every file in report_files", result["report_delivery"])
            self.assertEqual(result["project_support"], {"email": "andrey@sergeenkov.com",
                                                          "optional_donation_url": "https://sergeenkov.com/support/"})
            self.assertEqual(result["report_markdown"].count("https://sergeenkov.com/support/"), 1)
            self.assertIn("`andrey@sergeenkov.com`", result["report_markdown"])
            self.assertNotIn("https://sergeenkov.com/support/", result["report_delivery"])
            report_text = report_paths[0].read_text(encoding="utf-8")
            status_text = cli("status", check=True).stdout
            highlights = result["summary"]["report_highlights"]
            self.assertEqual(highlights, [
                "The audit found **1 replacement**.",
                "Read 1 article. Found 1 outgoing editorial link in 1 article. Each link occurrence has one CSV row.",
            ])
            for highlight in highlights:
                self.assertIn(highlight, report_text)
                self.assertIn(highlight, status_text)
            self.assertEqual(result["summary"]["semantic_states"], {"replaced": 1})
            self.assertEqual(result["archive_files"], 1)
            self.assertEqual(list((capture / "reviewed" / "articles").iterdir()), [])
            self.assertEqual(json.loads(cli("review-finish", check=True).stdout), result)
            cleanup(capture, confirmed=True)
            self.assertTrue(Path(result["report_path"]).is_file())
            self.assertTrue(list((capture / "reviewed" / "evidence").glob("*.response.gz")))

    def test_verdict_cannot_cite_original_content_after_browser_navigation(self):
        ref = {"article_title": "Study update", "anchor": "2021 study", "context": "The 2021 study found a decline.", "url": DEST}
        d = {"title": "2021 study", "excerpt": "Study evidence", "final_url": DEST,
             "browser": {"state": "rendered", "final_url": AFTER, "title": "Online Casino", "main_status": 200}}
        item = _build_review_item(0, ref, d)
        raw = {"state": "replaced", "expected": "2021 study", "article_quote": "The 2021 study",
               "destination_quote": "Study evidence", "explanation": "Описание замены"}
        self.assertEqual(validate_verdict(item, raw, "fixture")["state"], "not_established")
        raw["destination_quote"] = "Online Casino"
        self.assertEqual(validate_verdict(item, raw, "fixture")["state"], "replaced")
        raw["article_quote"] = "fabricated article quote"
        self.assertEqual(validate_verdict(item, raw, "fixture")["state"], "not_established")

    def test_attributed_ads_do_not_prove_replacement(self):
        ref = {"article_title": "Explorer", "anchor": "blockchain explorer", "context": "The project offers a blockchain explorer.", "url": DEST}
        d = {"title": "Explorer", "excerpt": "Non Gamstop Casino", "final_url": DEST,
             "findings": [{"kind": "gambling_link_cluster", "summary": "Найдены вставки"}],
             "browser": {"state": "partial", "final_url": DEST, "title": "Explorer", "main_status": 200}}
        raw = {"state": "replaced", "article_quote": "blockchain explorer", "destination_quote": "Non Gamstop Casino",
               "explanation": "Нашёл рекламу"}
        self.assertEqual(validate_verdict(_build_review_item(0, ref, d), raw, "fixture")["state"], "not_established")
        raw.update(state="preserved", destination_quote="Explorer", explanation="Заголовок тот же")
        self.assertEqual(validate_verdict(_build_review_item(0, ref, d), raw, "fixture")["state"], "not_established")

    def test_browser_error_does_not_erase_static_material(self):
        browser = {"state": "rendered", "visible_text": "The site failed to start. Reload.", "final_url": DEST}
        mark_runtime_error(browser)
        self.assertEqual(browser["state"], "partial")
        ref = {"article_title": "Wallet", "anchor": "wallet", "context": "Use this wallet.", "url": DEST}
        d = {"title": "Bitcoin Museum", "excerpt": "Primary sources about Bitcoin", "final_url": DEST, "browser": browser}
        item = _build_review_item(0, ref, d)
        self.assertEqual(item["browser_text"], "")
        self.assertIn("Primary sources", item["static_excerpt"])
        raw = {"state": "replaced", "article_quote": "wallet", "destination_quote": "Bitcoin Museum", "explanation": "Новая цель"}
        result = validate_verdict(item, raw, "fixture")
        self.assertEqual(result["state"], "replaced")
        self.assertIn("initial HTTP response", result["reason"])

    def test_browser_and_semantic_evidence_survive_archive_cleanup(self):
        class Network:
            def fetch(self, url):
                html = (f'<article><p>Read the <a href="{DEST}">full study</a>.</p></article>' if url == SOURCE
                        else '<html><body>Old source</body></html>')
                return Response(url, url, 200, 'text/html', html.encode())

        class Browser:
            def render(self, observation):
                return BrowserResult("rendered", AFTER, "Online casino", "Online casino", b"<title>Online casino</title>",
                                     navigation=[{"url": AFTER}], main_status=200)

        class Model:
            totals = {"model": "fixture"}

            def review(self, references, destinations):
                assert destinations[DEST]["browser"]["final_url"] == AFTER
                return {0: {"state": "replaced", "reason": "Тестовая подмена", "destination_quote": "Online casino",
                            "article_quote": "full study", "model": "fixture"}}

        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "run"
            s = run(out, Options(urls=[SOURCE]), fetcher=Network(), renderer=Browser(), reviewer=Model())
            self.assertEqual(s["semantic_states"], {"replaced": 1})
            report = json.loads((out / "report.json").read_text(encoding="utf-8"))
            d = report["destinations"][0]
            self.assertEqual(d["findings"][0]["kind"], "browser_navigation")
            dom = out / d["browser"]["dom_evidence"]
            before = dom.read_bytes()
            cleanup(out, confirmed=True)
            self.assertFalse((out / "articles").exists())
            self.assertEqual(dom.read_bytes(), before)
            repeated = out.parent / "repeated"
            summary = review_saved(out, repeated, reviewer=Model())
            self.assertEqual(summary["semantic_states"], {"replaced": 1})
            self.assertEqual(summary["archive_files"], 0)
            self.assertEqual((repeated / d["browser"]["dom_evidence"]).read_bytes(), before)
            local = out.parent / "validated"
            locally_validated = review_saved(repeated, local, validation_only=True)
            self.assertEqual(locally_validated["semantic_states"], {"replaced": 1})
            self.assertTrue(locally_validated["semantic_usage"]["revalidated_without_model_call"])

    @unittest.skipUnless(os.environ.get("LINK_CINDERELLA_TEST_BROWSER") and importlib.util.find_spec("playwright"),
                         "не настроен тестовый Chromium")
    def test_runs_javascript_and_records_new_document(self):
        class FixtureNetwork:
            def fetch(self, url, limit):
                assert url == AFTER
                return Response(url, url, 200, "text/html", b"<title>After</title><body>Navigation completed</body>")

        seed = Response(DEST, DEST, 200, "text/html", f"<script>location.href='{AFTER}'</script>".encode())
        executable = os.environ["LINK_CINDERELLA_TEST_BROWSER"]
        with BrowserRenderer(executable=executable, fetcher=FixtureNetwork(), settle_ms=400) as renderer:
            result = renderer.render(seed)
        self.assertEqual(result.final_url, AFTER)
        self.assertIn("Navigation completed", result.visible_text)
        self.assertTrue(any(x["url"] == AFTER for x in result.navigation))

    @unittest.skipUnless(os.environ.get("LINK_CINDERELLA_TEST_BROWSER") and importlib.util.find_spec("playwright"),
                         "не настроен тестовый Chromium")
    def test_large_script_retry_and_blocked_api_remain_partial(self):
        asset = "https://source.example/large.js"
        api = "https://api.example/data"
        spans = []

        class Network:
            def fetch(self, url, limit):
                assert url == asset
                spans.append(limit)
                script = f'document.body.innerText="Interface loaded"; fetch("{api}").catch(()=>{{}})'
                return Response(url, url, 200, "application/javascript", script.encode(), truncated=limit < 3_000_000)

        seed = Response(DEST, DEST, 200, "text/html", f'<body><script src="{asset}"></script></body>'.encode())
        executable = os.environ["LINK_CINDERELLA_TEST_BROWSER"]
        with BrowserRenderer(executable=executable, fetcher=Network(), settle_ms=300) as renderer:
            result = renderer.render(seed)
        self.assertEqual(spans, [600_000, 3_000_000])
        self.assertIn("Interface loaded", result.visible_text)
        self.assertEqual(result.state, "partial")
        self.assertIn("api.example", {resource["host"] for resource in result.limited_resources})
