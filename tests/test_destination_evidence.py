from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest.mock import patch

from link_cinderella.agent_review import AssistantReview
from link_cinderella.browser import BrowserResult
from link_cinderella.destination_evidence import collect_bundle, save_bundle
from link_cinderella.net import Fetcher, Response
from link_cinderella.run import Options, review_saved, run


ARTICLE = "https://news.example/story"
TARGET = "https://source.example/old"
OTHER = "https://another.example/material"
LANDING = "https://new.example/"
BEFORE = "2026-11-18T10:00:00+00:00"
AFTER = "2026-11-19T10:00:00+00:00"
PAGE = b"<main><h1>New shopping service</h1><p>Order household products.</p></main>"


class DestinationEvidenceTest(unittest.TestCase):
    def test_previous_capture_does_not_resolve_a_current_access_refusal(self):
        class Current:
            def fetch(self, url):
                if url == ARTICLE:
                    page = f'<article><p><a href="{TARGET}">Market study</a></p></article>'
                    return Response(url, url, 200, "text/html", page.encode(), at=AFTER)
                return Response(url, url, 403, "text/html", b"Unavailable today", at=AFTER)

        with TemporaryDirectory() as temp:
            root = Path(temp)
            capture, bundle, output = (root / t for t in ("capture", "previous", "comparison"))
            run(capture, Options(urls=[ARTICLE], capture_for_review=True, assistant_search=False), fetcher=Current())
            save_bundle(bundle, "Old log with response", [(Response(TARGET, LANDING, 200, "text/html", PAGE,
                                                                   at=BEFORE), None)])
            manifest = bundle / "destinations.json"
            data = json.loads(manifest.read_bytes())
            self.assertEqual(data["format"], "link-cinderella/destinations/1")
            data["format"] = "news-link-audit/destinations/1"
            manifest.write_text(json.dumps(data), encoding="utf-8")
            with patch.object(Fetcher, "fetch", side_effect=AssertionError("Unexpected network request")):
                summary = review_saved(capture, output, capture_for_review=True, previous_bundles=(bundle,))
                review = AssistantReview(output)
                item, = review.batch()["items"]
                review.submit([{"id": item["id"], "pass": item["pass"], "state": "replaced",
                                "article_evidence_id": "a1", "destination_evidence_id": "d_dated",
                                "explanation": "The saved destination was an online shop."}])
                self.assertEqual(review.batch()["remaining"], 0)
                review.finish()
            self.assertEqual(summary["previous_destination_observations"], 1)
            report = json.loads((review.final / "report.json").read_bytes())
            record, = report["destinations"]
            self.assertEqual(record["http_status"], 403)
            self.assertEqual(report["occurrences"][0]["semantic"]["state"], "not_established")
            self.assertEqual(report["occurrences"][0]["semantic"]["dated_review"]["state"], "replaced")
            older = record["previous_capture"]
            self.assertEqual((older["at"], older["final_url"]), (BEFORE, LANDING))
            self.assertFalse(older["destination_provenance"]["route_complete"])
            self.assertTrue((review.final / older["raw_evidence"]).is_file())

    @unittest.skipUnless(os.environ.get("LINK_CINDERELLA_TEST_BROWSER"), "не настроен браузер")
    def test_worker_recovers_http_200_application_failure_with_real_browser(self):
        target = "http://worker.example/legacy"
        landing = "http://worker.example/markets"
        blocked = "http://blocked.example/challenge"
        blocked_next = "http://blocked.example/next"
        budget_next = "http://budget.example/next"
        article_body = f'<article><p>See the <a href="{target}">bitcoin market report</a>.</p></article>'.encode()
        broken = b"<main>Application error: a client-side exception has occurred</main>"
        seen = []

        class Fixture(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_GET(self):
                seen.append((self.headers["Host"], self.path))
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                if self.path == "/legacy":
                    page = b'<main>Loading</main><script>setTimeout(() => location.replace("/markets"), 10)</script>'
                elif self.path == "/markets":
                    page = (b"<title>Market report</title><main><h1>Bitcoin market report</h1>"
                            b"<p>Bitcoin prices averaged $1270 during the observation period.</p></main>"
                            b"""<script>document.body.insertAdjacentHTML('beforeend', '<a href="https://casino.example/" style="display:none">Best casino bonuses</a>')</script>""")
                else:
                    self.send_header("cf-mitigated", "challenge")
                    page = b"<title>Just a moment...</title><main>Enable JavaScript and cookies to continue</main>"
                self.end_headers()
                self.wfile.write(page)

        class PreviousNetwork:
            def fetch(self, url):
                return Response(url, url, 200, "text/html", article_body if url == ARTICLE else broken, at=BEFORE)

        class PreviousBrowser:
            def render(self, response):
                return BrowserResult("rendered", target, visible_text=broken.decode(), dom=broken, main_status=200,
                                     navigation=[{"url": target, "status": 200}])

        with TemporaryDirectory() as temp, ThreadingHTTPServer(("127.0.0.1", 0), Fixture) as server:
            root = Path(temp)
            capture, bundle, merged = (root / name for name in ("capture", "bundle", "merged"))
            run(capture, Options(urls=[ARTICLE], capture_for_review=True, render_js=True),
                fetcher=PreviousNetwork(), renderer=PreviousBrowser())
            thread = Thread(target=server.serve_forever)
            thread.start()
            try:
                # Limit the production HTTP transport to this fixture for the duration of the test.
                with patch.object(Fetcher, "_open", side_effect=lambda _url: HTTPConnection(*server.server_address)):
                    package = collect_bundle(bundle, [target, blocked, blocked_next, budget_next], render_js=True,
                                             browser_executable=os.environ["LINK_CINDERELLA_TEST_BROWSER"],
                                             max_requests=3)
            finally:
                server.shutdown()
                thread.join()

            self.assertEqual(seen, [("worker.example", "/legacy"), ("worker.example", "/markets"),
                                    ("blocked.example", "/challenge")])
            self.assertEqual(package["requests"], 3)
            self.assertEqual([row["problem"] for row in package["observations"]],
                             ["", "access_challenge", "deferred", "budget_exhausted"])
            with patch.object(Fetcher, "fetch", side_effect=AssertionError("Unexpected network request")):
                summary = review_saved(capture, merged, capture_for_review=True, destination_bundles=(bundle,))
                self.assertEqual(summary["imported_destination_observations"], 1)
                review = AssistantReview(merged)
                item, = review.batch()["items"]
                self.assertEqual(item["browser_final_url"], landing)
                destination_id = next(key for key, text in item["destination_evidence"].items()
                                      if "Bitcoin prices averaged" in text)
                review.submit([{"id": item["id"], "state": "preserved", "article_evidence_id": "a1",
                                "destination_evidence_id": destination_id,
                                "explanation": "Приведённые в статье данные доступны."}])
                final = review.finish()
            self.assertEqual(final["semantic_states"], {"preserved": 1})
            self.assertEqual(summary["archive_files"], 1)
            archived, = (merged / "articles").glob("*.gz")
            self.assertEqual(archived.read_bytes(), (capture / "articles" / archived.name).read_bytes())
            record = json.loads((review.final / "report.json").read_text(encoding="utf-8"))["destinations"][0]
            self.assertIn("browser_hidden_gambling", {f["kind"] for f in record["findings"]})
            self.assertTrue(record["prior_observation"]["browser"]["runtime_error"])
            self.assertTrue((review.final / record["prior_observation"]["browser"]["dom_evidence"]).is_file())

    def test_import_rejects_http_200_application_error(self):
        from link_cinderella.destination_evidence import import_bundles
        with TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "evidence").mkdir()
            bundle = root / "error"
            body = b"<main>Application error: a client-side exception has occurred</main>"
            save_bundle(bundle, "Example source", [(Response(TARGET, TARGET, 200, "text/html", body, at=AFTER), None)])
            old = {"technical_state": "unverified", "at": BEFORE}
            destinations = {TARGET: old}
            self.assertEqual(import_bundles((bundle,), destinations, root / "evidence"), set())
            self.assertIs(destinations[TARGET], old)

    def test_failed_retry_is_retained_without_replacing_the_previous_answer(self):
        from link_cinderella.destination_evidence import import_bundles
        with TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "evidence").mkdir()
            package = root / "retry"
            save_bundle(package, "Retry", [(Response(TARGET, TARGET, 403, "text/html", b"Denied",
                                                     at=AFTER, access_provider="Cloudflare"), None)])
            old = {"technical_state": "unverified", "at": BEFORE}
            destinations = {TARGET: old}
            self.assertEqual(import_bundles((package,), destinations, root / "evidence"), set())
            self.assertEqual(old["at"], BEFORE)
            self.assertEqual(old["latest_retry"]["at"], AFTER)
            self.assertEqual(old["latest_retry"]["http_status"], 403)
            self.assertTrue((root / old["latest_retry"]["raw_evidence"]).exists())

    def test_import_counts_newly_checked_address(self):
        class Network:
            def fetch(self, url):
                if url == ARTICLE:
                    page = f'<article><p><a href="{OTHER}">First</a> and <a href="{TARGET}">Second</a>.</p></article>'
                    return Response(url, url, 200, "text/html", page.encode(), at=BEFORE)
                if url != OTHER:
                    raise AssertionError("Unexpected second destination request")
                return Response(url, url, 200, "text/html", PAGE, at=BEFORE)

        with TemporaryDirectory() as temp:
            root = Path(temp)
            capture, bundle, merged = (root / name for name in ("capture", "bundle", "merged"))
            original = run(capture, Options(urls=[ARTICLE], max_links=1), fetcher=Network())
            self.assertEqual(original["checked_destinations"], 1)
            save_bundle(bundle, "Example source", [(Response(TARGET, TARGET, 200, "text/html", PAGE, at=AFTER), None)])
            imported = review_saved(capture, merged, capture_for_review=True, destination_bundles=(bundle,))
            self.assertEqual(imported["checked_destinations"], 2)

    def test_import_keeps_existing_review_and_survives_offline_reuse(self):
        class Network:
            def fetch(self, url):
                if url == ARTICLE:
                    body = f'<article><p>Read the <a href="{TARGET}">market report</a> and <a href="{OTHER}">editorial paper</a>.</p></article>'
                    return Response(url, url, 200, "text/html", body.encode(), at=BEFORE)
                if url == OTHER:
                    return Response(url, url, 200, "text/html", b"<main><h1>Editorial paper</h1></main>", at=BEFORE)
                return Response(url, url, 403, "text/html", b"Access refused", at=BEFORE)

        with TemporaryDirectory() as temp:
            root = Path(temp)
            capture, bundle, merged, reused = (root / name for name in ("capture", "bundle", "merged", "reused"))
            run(capture, Options(urls=[ARTICLE], capture_for_review=True, assistant_search=False), fetcher=Network())
            review = AssistantReview(capture)
            item = review.batch()["items"][0]
            review.submit([{"id": item["id"], "state": "preserved", "article_evidence_id": "a1",
                            "destination_evidence_id": "d1", "explanation": "Сохранилась редакционная статья."}])
            review.finish()
            response = Response(TARGET, TARGET, 200, "text/html", b"<main>Loading</main>", at=AFTER)
            browser = BrowserResult("rendered", LANDING, "New shopping service", "Order household products.",
                                    PAGE, navigation=[{"url": TARGET, "status": 200},
                                                      {"url": LANDING, "status": 200}], main_status=200)
            save_bundle(bundle, "Authorised example worker", [(response, browser)])
            with patch.object(Fetcher, "fetch", side_effect=AssertionError("Unexpected network request")):
                summary = review_saved(capture, merged, capture_for_review=True, destination_bundles=(bundle,))
                items = AssistantReview(merged).batch()
                second = run(reused, Options(reuse_run=merged, capture_for_review=True, max_browser=0, assistant_search=False),
                             renderer=object())
            self.assertEqual(summary["imported_destination_observations"], 1)
            self.assertEqual(items["total"], 1)
            self.assertEqual(items["items"][0]["destination_provenance"]["source"], "Authorised example worker")
            self.assertEqual(items["items"][0]["browser_final_url"], LANDING)
            self.assertEqual(second["imported_destination_observations"], 1)
            report = json.loads((merged / "capture.json").read_text(encoding="utf-8"))
            destination = next(d for d in report["destinations"] if d["requested_url"] == TARGET)
            self.assertEqual(destination["prior_observation"]["http_status"], 403)

    def test_worker_stops_on_refusal_and_import_rejects_modified_bytes(self):
        from link_cinderella.destination_evidence import import_bundles
        with TemporaryDirectory() as temp:
            root = Path(temp)
            asked = []

            def fetch(client, url):
                asked.append((url, bool(client.deferred)))
                return Response(url, url, 403, "text/html", b"Access refused")

            with patch.object(Fetcher, "fetch", fetch):
                collect_bundle(root / "refused", [TARGET, TARGET + "/second"])
            self.assertEqual(asked, [(TARGET, False), (TARGET + "/second", True)])
            package = root / "package"
            save_bundle(package, "Example source", [(Response(TARGET, TARGET, 200, "text/html", PAGE, at=AFTER), None)])
            body = next((package / "evidence").iterdir())
            body.write_bytes(b"corrupt")
            with self.assertRaisesRegex(ValueError, "invalid compressed evidence"):
                import_bundles((package,), {TARGET: {"technical_state": "unverified", "at": BEFORE}}, root / "evidence")

    def test_scoped_reuse_keeps_nested_evidence_and_drops_unrelated_files(self):
        second_article = "https://news.example/other"

        class Network:
            def fetch(self, url):
                if url in {ARTICLE, second_article}:
                    ref = TARGET if url == ARTICLE else OTHER
                    body = f'<article><p>See the <a href="{ref}">market report</a>.</p></article>'.encode()
                else:
                    body = f"<main>Original observations for {url}.</main>".encode()
                return Response(url, url, 403 if url == TARGET else 200, "text/html", body, at=BEFORE)

        with TemporaryDirectory() as temp:
            root = Path(temp)
            capture, current, previous, merged, reused, repeated = (
                root / name for name in ("capture", "current", "previous", "merged", "reused", "repeated"))
            run(capture, Options(urls=[ARTICLE, second_article], capture_for_review=True), fetcher=Network())
            browser = BrowserResult("rendered", TARGET, "Market report", "Market report", PAGE,
                                    navigation=[{"url": TARGET, "status": 200}], main_status=200)
            save_bundle(current, "Current", [(Response(TARGET, TARGET, 200, "text/html", b"New HTML", at=AFTER), browser)])
            save_bundle(previous, "Old", [(Response(TARGET, TARGET, 200, "text/html", b"Earlier HTML", at=BEFORE), None)])
            with patch.object(Fetcher, "fetch", side_effect=AssertionError("Unexpected network request")):
                review_saved(capture, merged, capture_for_review=True, destination_bundles=(current,),
                             previous_bundles=(previous,))
                run(reused, Options(urls=[ARTICLE], reuse_run=merged, capture_for_review=True))
                run(repeated, Options(reuse_run=reused, capture_for_review=True))

            dest, = json.loads((reused / "capture.json").read_bytes())["destinations"]
            proof = {dest["raw_evidence"], dest["browser"]["dom_evidence"],
                     dest["prior_observation"]["raw_evidence"], dest["previous_capture"]["raw_evidence"]}
            manifest = json.loads((merged / "run.json").read_bytes())["protected_files"]
            self.assertEqual(len(proof), 4)
            for folder in (reused, repeated):
                self.assertEqual({f"evidence/{file.name}" for file in (folder / "evidence").glob("*.gz")}, proof)
                saved = json.loads((folder / "run.json").read_bytes())["protected_files"]
                self.assertEqual({name: saved[name] for name in proof}, {name: manifest[name] for name in proof})

            stale = merged / dest["previous_capture"]["raw_evidence"]
            stale.unlink()
            stale.write_bytes(b"corrupt")
            with patch.object(Fetcher, "fetch", side_effect=AssertionError("Unexpected network request")):
                with self.assertRaisesRegex(ValueError, "The saved file changed"):
                    run(root / "corrupt", Options(urls=[ARTICLE], reuse_run=merged, capture_for_review=True))
