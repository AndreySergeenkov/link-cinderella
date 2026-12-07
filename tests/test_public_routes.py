from datetime import datetime, timedelta, timezone
import json
from link_cinderella.agent_review import AssistantReview
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from link_cinderella.destination_evidence import save_bundle
from link_cinderella.net import Fetcher, Response
from link_cinderella.run import Options, review_saved, run


ARTICLE = "https://news.example/article"
TARGET = "https://source.example/"
LANDING = "https://portal.example/crypto-casinos/"
SCAN_ID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"


class Capture:
    def fetch(self, url):
        if url == ARTICLE:
            body = (f'<article><p>The Bitcoin <a href="{TARGET}">Embassy</a> is an education community.</p>'
                    f'<p>The <a href="{TARGET}">embassy</a> held a forum.</p></article>').encode()
            return Response(url, url, 200, "text/html", body)
        assert url == TARGET
        return Response(url, url, 403, problem="access_challenge")


class PublicRoutesTest(unittest.TestCase):
    def test_only_main_document_http_chain_confirms_dated_substitution(self):
        at = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
        task = {"time": at, "url": TARGET, "uuid": SCAN_ID, "visibility": "public"}
        page = {"url": LANDING, "title": "Online casino"}
        search = {"results": [{"task": task, "page": page}]}
        first = {"type": "Document", "frameId": "main", "requestId": "doc",
                 "request": {"url": TARGET, "method": "GET"}}
        second = first | {"request": {"url": LANDING, "method": "GET"},
                          "redirectResponse": {"url": TARGET, "status": 301, "headers": {"location": LANDING}}}
        with TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "source"
            run(source, Options(urls=[ARTICLE]), fetcher=Capture())
            for mode, expected, status, event in (
                ("anonymous", "indicated", 0, second),
                ("wrong-frame", "indicated", 0, second | {"frameId": "subframe"}),
                ("recorded", "recorded", 1, second),
            ):
                with self.subTest(mode=mode):
                    result = {"task": task, "page": page, "data": {"requests": [{"request": first}, {"request": event}]}}

                    def lookup(fetcher, url, limit, *, api_key=""):
                        payload = result if "/api/v1/result/" in url else search
                        fetcher.requests += 1
                        return Response(url, url, 200, "application/json", json.dumps(payload).encode())

                    out = root / mode
                    # Keep caches separate to check each provider response independently.
                    out.parent.joinpath(".recovery-cache.sqlite3").unlink(missing_ok=True)
                    with (patch.object(Fetcher, "fetch_urlscan", autospec=True, side_effect=lookup) as provider,
                          patch.object(Fetcher, "fetch", side_effect=AssertionError("Origin fetch in saved review")),
                          patch.dict(os.environ, URLSCAN_API_KEY="" if mode == "anonymous" else "test-key")):
                        summary = review_saved(source, out, capture_for_review=True, find_public_redirects=True)
                    self.assertEqual(provider.call_count, 1 if mode == "anonymous" else 2)
                    self.assertEqual(summary["public_destination_routes"], {expected: 1})
                    self.assertEqual(summary["dated_route_substitution_addresses"], status)
                    self.assertEqual(summary["substitution_addresses"], 0)
                    report = json.loads((out / "capture.json").read_bytes())
                    self.assertEqual(report["destinations"][0]["http_status"], 403)
                    reviews = [row["editorial_review"] for row in report["occurrences"]]
                    for review in reviews:
                        self.assertEqual(bool(review.get("dated_substitution")), bool(status))
                        self.assertTrue(any(f["kind"] == "history" for f in review["findings"]))
                        self.assertEqual(review["action"]["kind"], "recheck")

    def test_previous_http_chain_keeps_the_date_and_current_failure(self):
        at = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
        html = b"<html><title>Example Casino</title><main>Play the slot games online.</main></html>"
        previous = Response(TARGET, LANDING, 200, "text/html", html,
                            history=[{"url": TARGET, "to": LANDING, "status": 301}], at=at)
        with TemporaryDirectory() as temp:
            root = Path(temp)
            source, bundle, out = (root / name for name in ("source", "bundle", "review"))
            run(source, Options(urls=[ARTICLE], assistant_search=False), fetcher=Capture())
            save_bundle(bundle, "Previous HTTP capture", [(previous, None)])
            with patch.object(Fetcher, "fetch", side_effect=AssertionError("Origin fetch in saved review")):
                summary = review_saved(source, out, capture_for_review=True, previous_bundles=(bundle,))
            self.assertEqual(summary["dated_route_substitution_addresses"], 1)
            self.assertEqual(summary["substitution_addresses"], 0)
            review = AssistantReview(out)
            review.finish()
            text = (review.published / "link-cinderella-results-full.csv").read_text(encoding="utf-8-sig")
            self.assertIn(at[:10], text)
            self.assertIn("HTTP 403", text)
