import http.client
import json
import socket
import time
import unittest
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from unittest.mock import patch

from link_cinderella import article_time
from link_cinderella.article_read import fetch_article, read_article
from link_cinderella.continuation import resume
from link_cinderella.discovery import Article
from link_cinderella.net import Fetcher, Response
from link_cinderella.recovery import ArticleRecovery
from link_cinderella.run import Options, run
from link_cinderella.workflow import finish_review, saved_status


ARTICLE = "https://publisher.example/slow"
HEALTHY = "https://publisher.example/readable"
SOURCE = "https://citation.example/paper"


def article(url, body):
    return Response(url, url, 200, "text/html", f"<article><p>{body}</p></article>".encode())


class Pages:
    def __init__(self, pages):
        self.pages = pages
        self.calls = Counter()

    def fetch(self, url, limit=2_000_000):
        self.calls[url] += 1
        value = self.pages[url]
        if isinstance(value, Exception):
            raise value
        return value


class TimedWayback:
    def __init__(self, replay_seconds):
        self.now = 0.0
        self.replay_seconds = replay_seconds
        self.calls = []
        self.replay_url = "https://web.archive.org/web/20241024101010id_/" + ARTICLE

    def fetch(self, url, limit):
        self.calls.append(url)
        if url == self.replay_url:
            self.now += self.replay_seconds
            article_time.remaining()
            return article(url, "The original study is described here. " * 12 + f'<a href="{SOURCE}">study</a>')
        self.now += 1
        article_time.remaining()
        locator = {"available": True, "status": "200", "url": self.replay_url}
        return Response(url, url, 200, "application/json", json.dumps({"archived_snapshots": {"closest": locator}}).encode())


class ArticleWaitTest(unittest.TestCase):
    def test_an_admitted_snapshot_can_finish_after_the_batch_threshold(self):
        archive = TimedWayback(5)
        pages = Pages({url: Response(url, url, 403) for url in (ARTICLE, HEALTHY)})
        with TemporaryDirectory() as temp, patch("time.monotonic", side_effect=lambda: archive.now):
            recovery = ArticleRecovery(archive, Path(temp) / "cache.db", max_requests=20, source_runs=[],
                                       previous={"article_archive_seconds": 59.5})
            def read(url):
                return read_article(Article(url), publisher="publisher.example", wp_api="", fetcher=pages, recovery=recovery)

            first = read(ARTICLE)
            self.assertEqual((first.state, first.provenance["current_link_presence"]), ("snapshot_only", "not_established"))
            self.assertEqual([o.fetch_url for o in first.occurrences], [SOURCE])
            self.assertEqual(read(HEALTHY).state, "unread")
            self.assertTrue(recovery.article_wait_limited)
            self.assertEqual(len(archive.calls), 2)

    def test_automatic_window_can_read_a_slow_archive_copy(self):
        archive = TimedWayback(18)
        pages = Pages({ARTICLE: Response(ARTICLE, ARTICLE, 403)})
        with TemporaryDirectory() as temp, patch("time.monotonic", side_effect=lambda: archive.now):
            recovery = ArticleRecovery(archive, Path(temp) / "cache.db", max_requests=20, source_runs=[])
            result = read_article(Article(ARTICLE), publisher="publisher.example", wp_api="",
                                  fetcher=pages, recovery=recovery)
            self.assertEqual(result.state, "snapshot_only")
            self.assertEqual(recovery.auto_archive_seconds, 19)
            self.assertEqual(len(archive.calls), 2)

    def test_manual_retry_reuses_locator_and_can_wait_longer_for_the_snapshot(self):
        for live_returns in (False, True):
            archive = TimedWayback(25)
            pages = Pages({ARTICLE: Response(ARTICLE, ARTICLE, 403), SOURCE: Response(SOURCE, SOURCE, 404)})
            with self.subTest(live_returns=live_returns), TemporaryDirectory() as temp, patch("time.monotonic", side_effect=lambda: archive.now):
                out = Path(temp) / "run"
                initial = run(out, Options(urls=[ARTICLE]), fetcher=pages, recovery_fetcher=archive)
                self.assertEqual(initial["waiting"]["articles"], 1)
                self.assertEqual((out / "waiting/articles.txt").read_text().splitlines(), [ARTICLE])
                with self.assertRaises(ValueError):
                    resume(out, automatic=True, article_wait_seconds=30)
                if live_returns:
                    pages.pages[ARTICLE] = article(ARTICLE, "A readable live article without outgoing links.")
                resume(out, retry_waiting=True, article_wait_seconds=30, fetcher=pages, recovery_fetcher=archive)
                report = json.loads((out / "capture.json").read_bytes())
                record, = report["articles"]
                self.assertEqual(record["state"], "live" if live_returns else "snapshot_only")
                self.assertEqual(record["outbound_occurrences"], 0 if live_returns else 1)
                self.assertEqual(report["summary"]["waiting"]["articles"], 0)
                self.assertEqual(report["summary"]["recovery"]["recovered"].get("Wayback", 0), int(not live_returns))
                self.assertEqual(archive.calls[1:], [archive.replay_url, archive.replay_url])
    def test_slow_dns_does_not_hold_the_article_or_start_a_late_connection(self):
        release = Event()
        def resolver(host, port):
            release.wait(2)
            return ["192.0.2.1"]

        fetcher = Fetcher(max_attempts=1)
        with patch("link_cinderella.net._public_addresses", side_effect=resolver), \
                patch("link_cinderella.net.socket.create_connection") as connect, patch.object(article_time, "ARTICLE_SECONDS", 0.1):
            try:
                response, elapsed = fetch_article(fetcher, ARTICLE)
                self.assertEqual(response.problem, "time_limit")
                self.assertLess(elapsed, 1)
                connect.assert_not_called()
            finally:
                release.set()

    def test_operator_retry_respects_host_pause_and_removes_confirmed_gone_article(self):
        pages = Pages({ARTICLE: Response(ARTICLE, ARTICLE, 429, problem="rate_limited", pause_reason="rate_limited",
                                         paused_host="publisher.example", pause_until=2000),
                       HEALTHY: article(HEALTHY, f'<a href="{SOURCE}">study</a>.'),
                       SOURCE: Response(SOURCE, SOURCE, problem="deferred", pause_reason="access_challenge",
                                        access_provider="Cloudflare", paused_host="citation.example", pause_until=2000)})
        with TemporaryDirectory() as temp, patch("time.time", return_value=1000):
            out = Path(temp) / "run"
            run(out, Options(urls=[ARTICLE, HEALTHY], max_recovery_requests=0), fetcher=pages)
            self.assertEqual(saved_status(out)["summary"]["waiting"], {"articles": 1, "sources": 1})
            before = pages.calls.copy()
            resume(out, retry_waiting=True, fetcher=pages)
            self.assertEqual(pages.calls, before)
            with patch("time.time", return_value=2500):
                resume(out, automatic=True, fetcher=pages)
                self.assertEqual(pages.calls, before)
                pages.pages.update({ARTICLE: Response(ARTICLE, ARTICLE, 404), SOURCE: Response(SOURCE, SOURCE, 410)})
                resume(out, retry_waiting=True, fetcher=pages)
                self.assertEqual(pages.calls - before, Counter([ARTICLE, SOURCE]))
                self.assertEqual(saved_status(out)["summary"]["waiting"], {"articles": 0, "sources": 0})

    def test_deadline_interrupts_incomplete_headers_and_dripping_body(self):
        for prefix in (b"HTTP/1.1 200 OK\r\nX-Test: ", b"HTTP/1.1 200 OK\r\nContent-Length: 500\r\n\r\n"):
            with self.subTest(prefix=prefix):
                client, peer = socket.socketpair()
                connection = http.client.HTTPConnection("publisher.example")
                connection.sock = client

                def drip():
                    with peer:
                        try:
                            peer.recv(8192)
                            peer.sendall(prefix)
                            for _ in range(150):
                                peer.sendall(b"x")
                                time.sleep(0.01)
                        except OSError:
                            pass

                server = Thread(target=drip, daemon=True)
                server.start()
                try:
                    fetcher = Fetcher(max_attempts=1)
                    with patch.object(fetcher, "_open", return_value=connection), patch.object(article_time, "ARTICLE_SECONDS", 0.18):
                        response, elapsed = fetch_article(fetcher, ARTICLE)
                    self.assertEqual((response.status, response.problem, response.body), (None, "time_limit", b""))
                    self.assertLess(elapsed, 1)
                finally:
                    client.close()
                    server.join(2)

    def test_slow_first_byte_can_arrive_within_the_article_window(self):
        client, peer = socket.socketpair()
        connection = http.client.HTTPConnection("publisher.example")
        connection.sock = client
        client.settimeout(0.05)

        def delayed_headers():
            with peer:
                try:
                    peer.recv(8192)
                    time.sleep(0.15)
                    peer.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 4\r\n\r\ntext")
                except OSError:
                    pass

        server = Thread(target=delayed_headers, daemon=True)
        server.start()
        try:
            fetcher = Fetcher(timeout=0.05, max_attempts=1)
            with patch.object(fetcher, "_open", return_value=connection) as opened:
                response, _ = fetch_article(fetcher, ARTICLE, wait_seconds=1)
            self.assertEqual((response.status, response.body), (200, b"text"))
            opened.assert_called_once()
        finally:
            client.close()
            server.join(2)

    def test_archive_has_one_budget_across_articles_and_automatic_continuation(self):
        urls = [f"{ARTICLE}-{n}" for n in range(5)]
        pages = Pages({url: Response(url, url, 403) for url in urls})
        archive_calls = []

        class SlowArchive:
            def fetch(self, url, limit):
                archive_calls.append(url)
                article_time.sleep(2)
                raise AssertionError("The archive exceeded its wait limit")

        with TemporaryDirectory() as temp, patch.object(article_time, "ARTICLE_SECONDS", 0.12), \
                patch.object(article_time, "AUTOMATIC_ARCHIVE_SECONDS", 0.12):
            out = Path(temp) / "run"
            options = Options(urls=urls, max_articles=1, max_recovery_requests=30)
            run(out, options, fetcher=pages, recovery_fetcher=SlowArchive())
            resume(out, automatic=True, max_articles=len(urls), fetcher=pages, recovery_fetcher=SlowArchive())
            summary = saved_status(out)["summary"]
            self.assertEqual(summary["waiting"], {"articles": len(urls), "sources": 0})
            self.assertEqual((out / "waiting/articles.txt").read_text().splitlines(), urls)
            # The live request may consume a sliver of the first article's deadline,
            # in which case a second lookup may start before the admission threshold.
            self.assertIn(len(archive_calls), (1, 2))
            self.assertLess(summary["recovery"]["article_archive_seconds"], 0.6)
            self.assertEqual(pages.calls, Counter(urls))

    def test_manual_retry_reopens_only_waiting_articles_and_sources(self):
        recovered_source = SOURCE + "-second"
        pages = Pages({ARTICLE: article_time.DeadlineExpired("timed out"),
                       HEALTHY: article(HEALTHY, f'Paper <a href="{SOURCE}">methods</a>.'),
                       SOURCE: Response(SOURCE, SOURCE, 403, problem="access_challenge", access_provider="Cloudflare")})
        with TemporaryDirectory() as temp:
            out = Path(temp) / "run"
            run(out, Options(urls=[ARTICLE, HEALTHY], max_recovery_requests=0, assistant_search=False), fetcher=pages)
            state, published = finish_review(out, partial=False)
            self.assertTrue(published)
            self.assertEqual(state["summary"]["waiting"], {"articles": 1, "sources": 1})
            self.assertEqual((out / "waiting/sources.txt").read_text().splitlines(), [SOURCE])
            before = pages.calls.copy()
            resume(out, automatic=True, fetcher=pages)
            self.assertEqual(pages.calls, before)
            pages.pages.update({ARTICLE: article(ARTICLE, f'See <a href="{recovered_source}">second source</a>.'),
                                SOURCE: Response(SOURCE, SOURCE, 410),
                                recovered_source: Response(recovered_source, recovered_source, 404)})
            resume(out, retry_waiting=True, fetcher=pages)
            self.assertEqual(pages.calls - before, Counter([ARTICLE, SOURCE, recovered_source]))
            state, published = finish_review(out, partial=False)
            self.assertTrue(published)
            self.assertEqual(state["summary"]["waiting"], {"articles": 0, "sources": 0})
            self.assertEqual(state["summary"]["occurrences"], 2)
            self.assertEqual((out / "waiting/articles.txt").read_bytes(), b"")
            self.assertEqual((out / "waiting/sources.txt").read_bytes(), b"")
            resume(out, retry_waiting=True, fetcher=pages)
            self.assertEqual(pages.calls - before, Counter([ARTICLE, SOURCE, recovered_source]))

    def test_a_failed_recheck_keeps_a_partial_article_and_its_links(self):
        pages = Pages({ARTICLE: article(ARTICLE, f'<a href="{SOURCE}">paper</a>. Subscribe to continue reading.'),
                       SOURCE: Response(SOURCE, SOURCE, 404)})
        class SlowArchive:
            def fetch(self, url, limit):
                raise article_time.DeadlineExpired("time limit reached")

        with TemporaryDirectory() as temp:
            out = Path(temp) / "run"
            run(out, Options(urls=[ARTICLE]), fetcher=pages, recovery_fetcher=SlowArchive())
            pages.pages[ARTICLE] = article_time.DeadlineExpired("timed out")
            resume(out, retry_waiting=True, fetcher=pages, recovery_fetcher=SlowArchive())
            report = json.loads((out / "capture.json").read_bytes())
            self.assertEqual(report["articles"][0]["state"], "partial")
            self.assertEqual([r["fetch_url"] for r in report["occurrences"]], [SOURCE])
            pages.pages[ARTICLE] = article(ARTICLE, f'Full article with <a href="{SOURCE}">paper</a>.')
            resume(out, retry_waiting=True, fetcher=pages, recovery_fetcher=SlowArchive())
            report = json.loads((out / "capture.json").read_bytes())
            self.assertEqual(report["articles"][0]["state"], "live")
            self.assertEqual([r["fetch_url"] for r in report["occurrences"]], [SOURCE])
            self.assertEqual(pages.calls[SOURCE], 1)
