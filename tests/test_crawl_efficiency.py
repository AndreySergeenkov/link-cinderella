from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Event, get_ident
import unittest
from unittest.mock import Mock, patch

from link_cinderella.artifacts import completed_run, verified_report
from link_cinderella.checkpoint import Checkpoint, CheckpointFetcher
from link_cinderella.browser import BrowserResult
from link_cinderella.net import Fetcher, Response
from link_cinderella.run import Options, run


ARTICLE = "https://news.example/story"
STABLE = "https://source.example/report"
GAMBLING = "https://source.example/old"
STATIC = b"<title>Report</title><main><p>" + b"Reliable report text. " * 50 + b"</p></main>"


class CrawlEfficiencyTest(unittest.TestCase):
    def test_first_report_can_be_published_while_a_quick_retry_is_running(self):
        from link_cinderella.workflow import advance_audit

        slow = "https://another.example/available"
        retry_started, release_retry, retry_finished = Event(), Event(), Event()
        body = (f'<article><p><a href="{STABLE}">One source</a> and '
                f'<a href="{slow}">Second source</a>.</p></article>').encode()

        def network(client, url, *args, **kwargs):
            if url == ARTICLE:
                return Response(url, url, 200, "text/html", body)
            if url == slow:
                self.assertTrue(retry_started.wait(2))
                return Response(url, url, 404)
            if client.max_attempts == 1:
                retry_started.set()
                release_retry.wait(5)
                retry_finished.set()
                return Response(url, url, 410)
            return Response(url, url, problem="network_error", error="connection closed")

        with (TemporaryDirectory() as tmp,
              patch("link_cinderella.quick_retry._wait_for_host"),
              patch.object(Fetcher, "_fetch_once", autospec=True, side_effect=network)):
            try:
                root = Path(tmp) / "audit"
                run(root, Options(urls=[ARTICLE], staged_workflow=True, managed_workflow=True, guided_review=True,
                                  capture_for_review=True, max_recovery_requests=0, assistant_search=False))
                status = advance_audit(root)
                self.assertFalse(retry_finished.is_set())
                self.assertEqual(status["state"], "pass_complete")
                self.assertEqual(status["waiting"]["sources"], 1)
                report = verified_report(root, completed_run(root))
                old = next(row for row in report["destinations"] if row["requested_url"] == STABLE)
                self.assertEqual(old["fetch_problem"], "network_error")
                self.assertEqual(len(old["attempts"]), 1)
            finally:
                release_retry.set()

    def test_quick_retry_preserves_history_and_obeys_the_three_second_window(self):
        from time import monotonic
        from link_cinderella import article_time
        from link_cinderella.quick_retry import QuickRetries

        final = "https://another.example/report"
        hop = {"url": STABLE, "status": 301, "to": final}
        initial = Response(STABLE, final, history=[hop], problem="network_error")
        quick = QuickRetries(Fetcher(), 1)

        def network(client, url, *args, **kwargs):
            self.assertEqual(url, final)
            left = article_time.remaining()
            self.assertIsNotNone(left)
            self.assertLessEqual(left, 3)
            return Response(url, url, 410)

        with (patch("link_cinderella.quick_retry._wait_for_host"),
              patch.object(Fetcher, "_fetch_once", autospec=True, side_effect=network)):
            self.assertFalse(quick.submit(Response(STABLE, STABLE, problem="timeout"), monotonic()))
            self.assertFalse(quick.submit(Response(STABLE, STABLE, 429, problem="rate_limited"), monotonic()))
            self.assertTrue(quick.submit(initial, monotonic()))
            quick.pending[STABLE][1].result(timeout=2)
            result = quick.take(STABLE)
        self.assertEqual((result.status, result.requested_url, result.history), (410, STABLE, [hop]))

    def test_expired_collection_window_does_not_dispatch_an_article_batch(self):
        urls = [f"{ARTICLE}-{i}" for i in range(6)]
        with (TemporaryDirectory() as tmp,
              patch("link_cinderella.run.PASS_COLLECTION_SECONDS", 0),
              patch.object(Fetcher, "_fetch_once", autospec=True) as fetch):
            root = Path(tmp) / "audit"
            summary = run(root, Options(urls=urls, staged_workflow=True, max_recovery_requests=0))
            fetch.assert_not_called()
            self.assertEqual(summary["pending_work"]["articles"], len(urls))

    def test_continuation_renders_saved_html_in_three_workers_without_fetching_it_again(self):
        from link_cinderella.continuation import resume
        from link_cinderella.workflow import advance_audit

        targets = [f"https://source-{i}.example/report" for i in range(3)]
        body = "<article><p>" + " ".join(f'<a href="{url}">Report</a>' for url in targets) + "</p></article>"
        calls = Counter()
        concurrent = Barrier(3)

        def network(client, url, *args, **kwargs):
            calls[url] += 1
            return Response(url, url, 200, "text/html", body.encode() if url == ARTICLE else STATIC)

        class Renderer:
            def __init__(self, **kwargs):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

            def render(self, seed):
                concurrent.wait(timeout=4)
                return BrowserResult("rendered", seed.final_url, dom=seed.body, main_status=200)

        with (TemporaryDirectory() as tmp,
              patch("link_cinderella.run.FIRST_PASS_BROWSER_CHECKS", 0),
              patch("link_cinderella.run.BrowserRenderer", Renderer),
              patch.object(Fetcher, "_fetch_once", autospec=True, side_effect=network)):
            root = Path(tmp) / "audit"
            run(root, Options(urls=[ARTICLE], managed_workflow=True, guided_review=True, capture_for_review=True,
                              staged_workflow=True, render_js=True, max_browser=3, assistant_search=False,
                              max_recovery_requests=0))
            self.assertEqual(advance_audit(root)["pending_work"]["browser"], 3)
            resume(root)
            report = verified_report(root, completed_run(root))
            self.assertEqual(report["summary"]["pending_work"]["browser"], 0)
            self.assertTrue(all(row["browser"]["main_status"] == 200 for row in report["destinations"]))
            self.assertEqual(calls, Counter({url: 1 for url in [ARTICLE, *targets]}))

    def test_first_article_is_read_while_the_publisher_serves_the_second(self):
        from link_cinderella.article_read import read_article
        parsed = Event()

        def network(client, url, *args, **kwargs):
            if url == ARTICLE + "-2":
                self.assertTrue(parsed.wait(3), "Article parsing waited for the whole batch")
            return Response(url, url, 200, "text/html", b"<article><p>An ordinary news story.</p></article>")

        def read(item, **kwargs):
            result = read_article(item, **kwargs)
            parsed.set()
            return result

        with TemporaryDirectory() as tmp, patch.object(Fetcher, "_fetch_once", autospec=True, side_effect=network), \
                patch("link_cinderella.run.read_article", side_effect=read):
            output = Path(tmp) / "scan"
            run(output, Options(urls=[ARTICLE, ARTICLE + "-2"], max_recovery_requests=0))
            self.assertEqual([a["url"] for a in verified_report(output, completed_run(output))["articles"]],
                             [ARTICLE, ARTICLE + "-2"])

    def test_completed_destination_is_parsed_while_an_earlier_host_is_waiting(self):
        from link_cinderella.html import analyze_destination
        parsed = Event()
        slow = "https://slow.example/article"

        def network(client, url, *args, **kwargs):
            body = STATIC
            if url == ARTICLE:
                body = f'<article><p><a href="{slow}">First</a>, <a href="{STABLE}">Second</a></p></article>'.encode()
            if url == slow:
                self.assertTrue(parsed.wait(3), "A ready response was blocked by another host")
            return Response(url, url, 200, "text/html", body)

        def parse(response):
            value = analyze_destination(response)
            if response.requested_url == STABLE:
                parsed.set()
            return value

        with TemporaryDirectory() as tmp, patch.object(Fetcher, "_fetch_once", autospec=True, side_effect=network), \
                patch("link_cinderella.run.analyze_destination", side_effect=parse):
            output = Path(tmp) / "scan"
            run(output, Options(urls=[ARTICLE], max_recovery_requests=0))
            rows = verified_report(output, completed_run(output))["occurrences"]
            self.assertEqual([r["fetch_url"] for r in rows], [slow, STABLE])

    def test_publisher_reuse_rechecks_dns_and_discards_rate_limited_connections(self):
        client = Fetcher(interval=0)
        pages = [Mock(status=code, will_close=False, length=0) for code in (200, 200, 429)]
        for page in pages:
            page.getheader.side_effect = lambda key, default=None: "60" if key == "Retry-After" else default
            page.read.return_value = b"article"
        connections = [Mock(), Mock()]
        connections[0].getresponse.side_effect = pages[:2]
        connections[1].getresponse.return_value = pages[2]
        tls_sockets = [Mock(), Mock()]
        tls_sockets[0].getpeername.return_value = ("8.8.8.8", 443)
        addresses = [["8.8.8.8"], ["8.8.8.8"], ["1.1.1.1"]]
        with patch("link_cinderella.net._public_addresses", side_effect=addresses) as dns, \
                patch("link_cinderella.net.socket.create_connection"), \
                patch.object(client.tls, "wrap_socket", side_effect=tls_sockets), \
                patch("link_cinderella.net.http.client.HTTPConnection", side_effect=connections), \
                patch("link_cinderella.net.select.select", return_value=([], [], [])), client.publisher_batch("news.example"):
            results = [client.fetch(ARTICLE + str(i)) for i in range(4)]
        self.assertEqual(dns.call_count, 3)
        self.assertEqual([r.problem for r in results], ["", "", "rate_limited", "deferred"])
        self.assertEqual(connections[0].request.call_count, 2)
        self.assertEqual(connections[1].request.call_count, 1)
        for connection in connections:
            connection.close.assert_called_once()

    def test_checkpoint_restores_rate_limit_before_another_url_requests_the_host(self):
        limited, good = Mock(status=429), Mock(status=200)
        limited.read.return_value, good.read.return_value = b"wait", b"ready"
        limited.getheader.side_effect = lambda key, default=None: "3600" if key == "Retry-After" else default
        good.getheader.side_effect = lambda key, default=None: default
        with TemporaryDirectory() as temp, patch.object(Fetcher, "_open") as opened:
            opened.return_value.getresponse.side_effect = [limited, good]
            cache = Checkpoint(temp, "same-job")
            with patch("time.time", return_value=1000):
                first = CheckpointFetcher(cache, "http", interval=0)
                original = first.fetch(STABLE)
                self.assertEqual(original.pause_until, 4600)
            with patch("time.time", return_value=2000):
                restarted = CheckpointFetcher(Checkpoint(temp, "same-job"), "http", interval=0)
                deferred = restarted.fetch(GAMBLING)
                self.assertEqual((deferred.problem, deferred.pause_until), ("deferred", 4600))
                self.assertEqual(opened.call_count, 1)
            with patch("time.time", return_value=4601):
                self.assertEqual(restarted.fetch(GAMBLING).status, 200)
                self.assertEqual(opened.call_count, 2)

    def test_adaptive_mode_leaves_a_record_of_both_paths(self):
        class Site:
            def fetch(self, url):
                if url == ARTICLE:
                    body = (f'<article><p><a href="{STABLE}">Study</a> '
                            f'<a href="{GAMBLING}">Author</a></p></article>').encode()
                elif url == STABLE:
                    body = STATIC
                else:
                    body = b"<title>Best Online Casino</title>" + STATIC
                return Response(url, url, 200, "text/html", body)

        class Renderer:
            calls = []

            def render(self, seed):
                self.calls.append(seed.requested_url)
                return BrowserResult("rendered", seed.final_url, visible_text="Best Online Casino",
                                     dom=seed.body, main_status=200)

        with TemporaryDirectory() as temp:
            out = Path(temp) / "audit"
            renderer = Renderer()
            summary = run(out, Options(urls=[ARTICLE], adaptive_js=True), fetcher=Site(), renderer=renderer)
            self.assertEqual(renderer.calls, [GAMBLING])
            self.assertEqual(summary["browser_policy"], {"http_only": 1, "browser": 1})

    def test_checkpoint_recovers_after_interruption_and_deduplicates_bodies(self):
        urls = [ARTICLE, ARTICLE + "-2"]
        calls = Counter()
        interrupted = True

        def network(client, url, limit, **_kwargs):
            calls[url] += 1
            if url == urls[1] and interrupted:
                raise RuntimeError("Interrupted")
            if url in urls:
                target = STABLE if url == ARTICLE else GAMBLING
                body = f'<article><p>See <a href="{target}">report</a>.</p></article>'.encode()
            else:
                body = STATIC
            return Response(url, url, 200, "text/html", body)

        class Renderer:
            calls = []

            def render(self, seed):
                self.calls.append(seed.requested_url)
                return BrowserResult("rendered", seed.final_url, visible_text="Report text after rendering",
                                     dom=seed.body, main_status=200)

        with TemporaryDirectory() as temp:
            root = Path(temp)
            renderer = Renderer()
            with patch.object(Fetcher, "_fetch_once", autospec=True, side_effect=network):
                with self.assertRaisesRegex(RuntimeError, "Interrupted"):
                    run(root / "first", Options(urls=urls, checkpoint_dir=root / "checkpoint", http_workers=1),
                        renderer=renderer)
                interrupted = False
                summary = run(root / "continued", Options(urls=urls, checkpoint_dir=root / "checkpoint", http_workers=1),
                              renderer=renderer)
            self.assertEqual(calls, Counter({ARTICLE: 1, urls[1]: 2, STABLE: 1, GAMBLING: 1}))
            self.assertEqual(renderer.calls, [STABLE, GAMBLING])
            self.assertEqual(summary["checkpoint"]["hits"], {"http": 2, "dom": 1})
            self.assertEqual(summary["checkpoint"]["distinct_bodies"], 3)
            self.assertEqual(summary["checkpoint"]["duplicate_bodies_avoided"], 3)

    def test_parallel_scan_shares_a_rate_limit_across_redirects_and_checks_each_url_once(self):
        first = "https://first.example/report"
        second = "https://second.example/report"
        third = "https://first.example/next"
        limited = "https://limited.example/report"
        links = [first, second, third, first]
        opened = Mock()
        both_started = Barrier(2)

        def network(client, url):
            opened(url)
            status, headers, body = 200, {"Content-Type": "text/html"}, STATIC
            if url == ARTICLE:
                anchors = " ".join(f'<a href="{target}">Source {index}</a>' for index, target in enumerate(links))
                body = f"<article><p>Read {anchors}.</p></article>".encode()
            elif url in (first, second):
                both_started.wait(timeout=3)
                status, headers, body = 302, {"Location": limited}, b""
            elif url == limited:
                status, headers, body = 429, {"Retry-After": "30"}, b"Rate limited"
            connection = Mock()
            response = connection.getresponse.return_value
            response.status = status
            response.getheader.side_effect = headers.get
            response.read.side_effect = lambda size: body[:size]
            return connection

        with TemporaryDirectory() as temp, patch.object(Fetcher, "_open", autospec=True, side_effect=network):
            out = Path(temp) / "audit"
            stats = run(out, Options(urls=[ARTICLE], max_recovery_requests=0, http_workers=2))
            report = verified_report(out, completed_run(out))
        self.assertEqual([row["url"] for row in report["occurrences"]], links)
        destinations = {item["requested_url"]: item for item in report["destinations"]}
        self.assertCountEqual([destinations[url]["fetch_problem"] for url in (first, second)],
                              ["rate_limited", "deferred"])
        for url in (first, second):
            decision = destinations[url]
            self.assertEqual(decision["retry_after"], "30 s")
            self.assertEqual(decision["attempts"][0]["requests"], 2 if decision["http_status"] == 429 else 1)
        self.assertEqual(Counter(call.args[0] for call in opened.call_args_list),
                         Counter({ARTICLE: 1, first: 1, second: 1, third: 1, limited: 1}))
        self.assertEqual(stats["checked_destinations"], 2)

    def test_parallel_scan_does_not_render_an_earlier_page_after_a_host_is_paused(self):
        limited = "https://source.example/limit"

        def network(client, url):
            status, headers, body = 200, {"Content-Type": "text/html"}, STATIC
            if url == ARTICLE:
                body = (f'<article><p><a href="{STABLE}">Original study</a> and '
                        f'<a href="{limited}">Another study</a></p></article>').encode()
            elif url == limited:
                status, headers, body = 429, {"Retry-After": "30"}, b"Rate limited"
            connection = Mock()
            response = connection.getresponse.return_value
            response.status = status
            response.getheader.side_effect = headers.get
            response.read.side_effect = lambda size: body[:size]
            return connection

        renderer = Mock()
        with TemporaryDirectory() as temp, patch.object(Fetcher, "_open", autospec=True, side_effect=network):
            stats = run(Path(temp) / "audit", Options(urls=[ARTICLE], max_recovery_requests=0), renderer=renderer)
        self.assertEqual(stats["checked_destinations"], 2)
        renderer.render.assert_not_called()

    def test_browser_workers_keep_running_during_the_next_http_batch(self):
        other_article = ARTICLE + "-2"
        second = "https://other.example/report"
        third = "https://third.example/report"
        started = {STABLE: Event(), second: Event()}
        next_http = Event()
        workers = set()
        closed = set()

        class Renderer:
            def __init__(self, **kwargs):
                pass

            def __enter__(self):
                self.owner = get_ident()
                return self

            def __exit__(self, *args):
                if get_ident() != self.owner:
                    raise AssertionError("The browser closed on a different thread")
                if self.owner in workers:
                    closed.add(self.owner)

            def render(self, seed):
                if get_ident() != self.owner:
                    raise AssertionError("The browser ran on a different thread")
                workers.add(self.owner)
                started[seed.requested_url].set()
                if not next_http.wait(timeout=4):
                    raise AssertionError("The next HTTP batch waited for the browser")
                return BrowserResult("rendered", seed.final_url, dom=seed.body, main_status=200)

        def network(client, url, limit, **kwargs):
            body = STATIC
            if url == ARTICLE:
                body = (f'<article><p><a href="{STABLE}">Research report</a> and '
                        f'<a href="{second}">Second report</a></p></article>').encode()
            elif url == other_article:
                body = f'<article><p><a href="{third}">Third report</a></p></article>'.encode()
            elif url == third:
                if not all(event.wait(timeout=3) for event in started.values()):
                    raise AssertionError("Independent browsers did not start together")
                next_http.set()
            return Response(url, url, 200, "text/html", body)

        with (TemporaryDirectory() as temp,
              patch("link_cinderella.run.HTTP_BATCH_SIZE", 2),
              patch("link_cinderella.run.BrowserRenderer", Renderer),
              patch.object(Fetcher, "_fetch_once", autospec=True, side_effect=network)):
            out = Path(temp) / "audit"
            stats = run(out, Options(urls=[ARTICLE, other_article], render_js=True,
                                     max_browser=2, max_recovery_requests=0), fetcher=Fetcher())
            report = verified_report(out, completed_run(out))

        self.assertEqual(len(workers), 2)
        self.assertEqual(closed, workers)
        self.assertEqual(stats["browser_budget_used"], 2)
        self.assertEqual([r["url"] for r in report["occurrences"]], [STABLE, second, third])
        first, second, third = report["destinations"]
        self.assertTrue(first["browser"]["dom_evidence"])
        self.assertTrue(second["browser"]["dom_evidence"])
        self.assertEqual(third["browser_policy"]["state"], "budget_pending")

    def test_browser_job_waiting_for_its_host_observes_a_new_http_429(self):
        other_article = ARTICLE + "-2"
        later = "https://source.example/later"
        limited = "https://source.example/limit"
        renders = Mock()
        started, paused = Event(), Event()

        class Renderer:
            def __init__(self, **kwargs):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

            def render(self, seed):
                renders(seed.requested_url)
                if seed.requested_url == STABLE:
                    started.set()
                    if not paused.wait(timeout=4):
                        raise AssertionError("The next HTTP batch did not run")
                return BrowserResult("rendered", seed.final_url, dom=seed.body, main_status=200)

        def open_response(client, url):
            status, headers, body = 200, {"Content-Type": "text/html"}, STATIC
            if url == ARTICLE:
                body = (f'<article><p><a href="{STABLE}">First report</a> and '
                        f'<a href="{later}">Second report</a></p></article>').encode()
            elif url == other_article:
                body = f'<article><p><a href="{limited}">Third report</a></p></article>'.encode()
            elif url == limited:
                if not started.wait(timeout=3):
                    raise AssertionError("The earlier browser check did not start")
                status, headers, body = 429, {"Retry-After": "30"}, b"Rate limited"
            connection = Mock()
            response = connection.getresponse.return_value
            response.status = status
            response.getheader.side_effect = headers.get
            response.read.side_effect = lambda size: body[:size]
            return connection

        original = Fetcher._record_access_result

        def record(client, host, response, result):
            original(client, host, response, result)
            if response.status == 429:
                paused.set()

        with (TemporaryDirectory() as temp,
              patch("link_cinderella.run.HTTP_BATCH_SIZE", 2),
              patch("link_cinderella.run.BrowserRenderer", Renderer),
              patch.object(Fetcher, "_open", autospec=True, side_effect=open_response),
              patch.object(Fetcher, "_record_access_result", autospec=True, side_effect=record)):
            out = Path(temp) / "audit"
            run(out, Options(urls=[ARTICLE, other_article], render_js=True, max_recovery_requests=0))
            report = verified_report(out, completed_run(out))

        renders.assert_called_once_with(STABLE)
        decisions = {item["requested_url"]: item for item in report["destinations"]}
        self.assertEqual(decisions[limited]["fetch_problem"], "rate_limited")
        self.assertEqual(decisions[limited]["retry_after"], "30 s")
        self.assertIn("host was paused", decisions[later]["browser"]["problem"])

    def test_native_browser_rate_limit_is_visible_to_the_http_client(self):
        browser_client, http_client = Fetcher(), Fetcher()
        browser_client.share_host_state(http_client)
        browser_client.record_browser_rate_limit(STABLE, 429, "30")
        with patch.object(Fetcher, "_open") as opened:
            deferred = http_client.fetch(GAMBLING)
        opened.assert_not_called()
        self.assertEqual(deferred.problem, "deferred")
        self.assertEqual(deferred.retry_after, "30 s")

    def test_parallel_checkpoint_retains_completed_requests_if_a_later_request_fails(self):
        second = ARTICLE + "-2"
        calls = Mock()
        interrupted = True

        def network(client, url, limit, **kwargs):
            calls(url)
            if url == second and interrupted:
                raise RuntimeError("Interrupted")
            body = b"<article><h1>Story</h1><p>See the source.</p></article>"
            return Response(url, url, 200, "text/html", body)

        with TemporaryDirectory() as temp, patch.object(Fetcher, "_fetch_once", autospec=True, side_effect=network):
            root = Path(temp)
            options = Options(urls=[ARTICLE, second], checkpoint_dir=root / "checkpoint")
            with self.assertRaisesRegex(RuntimeError, "Interrupted"):
                run(root / "interrupted", options)
            interrupted = False
            stats = run(root / "resumed", options)
        self.assertEqual([call.args[0] for call in calls.call_args_list], [ARTICLE, second, second])
        self.assertEqual(stats["checkpoint"]["hits"], {"http": 1})
        self.assertEqual(stats["articles_discovered"], 2)
