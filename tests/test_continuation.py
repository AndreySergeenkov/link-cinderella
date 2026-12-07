import json
import tempfile
import unittest
from collections import Counter
from pathlib import Path
from unittest.mock import Mock, patch

from link_cinderella.agent_review import AssistantReview
from link_cinderella.artifacts import COLLECTION_FILES, LEGACY_REPORT_FILES
from link_cinderella.browser import BrowserResult
from link_cinderella.continuation import audit_lock, resume
from link_cinderella.net import Fetcher, Response
from link_cinderella.run import Options, _record, cleanup, completed_run, run


FIRST = "https://news.example/first"
SECOND = "https://news.example/second"
SHARED = "https://project.example/"
NEW = "https://other.example/"
SNAPSHOT = f"https://web.archive.org/web/20240102030405id_/{SECOND}"
BODY = ("<title>Second article</title><article><p>" + "A detailed description of the research. " * 100
        + f'<a href="{SHARED}">Shared source</a><a href="{NEW}">New source</a></p></article>').encode()
LOCATOR = json.dumps({"archived_snapshots": {"closest": {
    "available": True, "status": "200", "url": SNAPSHOT}}}).encode()


class Network:
    def __init__(self):
        self.calls = Counter()

    def fetch(self, url, limit=2_000_000):
        self.calls[url] += 1
        if url == SECOND:
            return Response(url, url, 403)
        body = (f'<article>See <a href="{SHARED}">Original tool</a>.</article>' if url == FIRST
                else '<title>Original tool</title><p>Original tool and its data.</p>')
        return Response(url, url, 200, "text/html", body.encode())


class Browser:
    def __init__(self):
        self.calls = Counter()

    def render(self, response):
        self.calls[response.requested_url] += 1
        return BrowserResult("rendered", response.final_url, "Original tool", "Original tool and its data.",
                             response.body, main_status=200)


def http_response(body):
    response = Mock(status=200)
    response.getheader.side_effect = lambda name, default=None: "text/html" if name == "Content-Type" else default
    response.read.side_effect = lambda size: body[:size]
    return response


class ContinuationTest(unittest.TestCase):
    def test_resume_export_in_deep_audit_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp).resolve()
            root = parent / ("x" * max(1, 146 - len(str(parent)) - 1))
            export = parent / "articles.json"
            export.write_text(json.dumps([{"url": FIRST, "html": "<article><p>Full saved article text.</p></article>"}]))
            run(root, Options(inputs=[export], preview=True, max_recovery_requests=0))
            result = resume(root, automatic=True)
            self.assertEqual(result["article_states"], {"export_only": 1})
            self.assertEqual(completed_run(root)["revision"], 1)

    def capture(self, root):
        network, browser = Network(), Browser()
        recovery = Fetcher(interval=0)
        with patch.object(recovery, "_open") as opened:
            opened.return_value.getresponse.side_effect = [http_response(LOCATOR), http_response(BODY)]
            summary = run(root, Options(urls=[FIRST, SECOND], max_recovery_bytes=600,
                                        render_js=True, capture_for_review=True),
                          fetcher=network, renderer=browser, recovery_fetcher=recovery)
            self.assertEqual(opened.call_count, 2)
        self.assertEqual(summary["stop_notice"]["reason"], "byte_limit")
        self.assertEqual(summary["article_states"], {"live": 1, "unread": 1})
        review = AssistantReview(root)
        item = review.batch()["items"][0]
        review.submit([{"id": item["id"], "state": "preserved", "explanation": "Источник сохранился",
                        "article_evidence_id": "a1", "destination_evidence_id": "d1"}])
        review.finish()
        return network, browser, summary

    def continue_capture(self, root, network, browser):
        recovery = Fetcher(interval=0)
        with patch.object(recovery, "_open") as opened:
            opened.return_value.getresponse.return_value = http_response(BODY)
            summary = resume(root, max_recovery_bytes=20_000, fetcher=network, renderer=browser,
                             recovery_fetcher=recovery)
            self.assertEqual(opened.call_count, 1)
            self.assertEqual(opened.call_args.args[0], SNAPSHOT)
        return summary

    def test_continuation_reuses_articles_links_rendered_pages_and_model_verdicts(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / "audit"
            network, browser, first = self.capture(root)
            old_review = (root / "reviewed/report.json").read_bytes()
            summary = self.continue_capture(root, network, browser)
            self.assertEqual(network.calls, Counter({FIRST: 1, SECOND: 1, SHARED: 1, NEW: 1}))
            self.assertEqual(browser.calls, Counter({SHARED: 1, NEW: 1}))
            self.assertEqual(summary["article_states"], {"live": 1, "snapshot_only": 1})
            self.assertIsNone(summary["stop_notice"])
            self.assertEqual(summary["recovery"]["bytes"], first["recovery"]["bytes"] + len(BODY))
            self.assertEqual(summary["recovery"]["requests"], 3)
            self.assertEqual(summary["recovery"]["byte_limit"], 20_000)
            self.assertEqual(summary["occurrences"], 3)
            self.assertEqual((root / "unread-articles.txt").read_text(encoding="utf-8"), "")
            self.assertEqual((root / "reviewed/report.json").read_bytes(), old_review)
            self.assertEqual(completed_run(root)["revision"], 1)
            review = AssistantReview(root)
            self.assertEqual([item["id"] for item in review.batch()["items"]], [1, 2])
            review.submit([{"id": index, "state": "not_established", "explanation": "Проверены новые вхождения"}
                           for index in (1, 2)])
            review.finish()
            self.assertTrue((root / "reviewed-1/REPORT.md").is_file())
            final = json.loads((root / "reviewed-1/report.json").read_text(encoding="utf-8"))
            self.assertEqual(final["occurrences"][0]["semantic"]["state"], "preserved")
            resume(root, fetcher=network, renderer=browser)
            self.assertEqual(network.calls[NEW], 1)
            cleanup(root, confirmed=True)
            self.assertTrue((root / "reviewed-1/REPORT.md").is_file())
            self.assertEqual(resume(root)["archive_bytes"], 0)

    def test_failed_publish_is_completed_without_repeating_network_work(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / "audit"
            network, browser, _ = self.capture(root)
            with patch("link_cinderella.continuation._publish", side_effect=OSError("Interrupted save")):
                with self.assertRaises(OSError):
                    self.continue_capture(root, network, browser)
            self.assertEqual(json.loads((root / "run.json").read_text())["state"], "updating")
            calls = network.calls.copy()
            resume(root, fetcher=network, renderer=browser)
            self.assertEqual(network.calls, calls)
            self.assertEqual(completed_run(root)["revision"], 1)

    def test_concurrent_continuation_and_cleanup_do_not_repeat_or_delete_work(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / "audit"
            network, browser, _ = self.capture(root)
            with audit_lock(root):
                with self.assertRaises(ValueError):
                    resume(root, fetcher=network, renderer=browser)
                with self.assertRaises(ValueError):
                    cleanup(root, confirmed=True)
            self.assertEqual(network.calls[NEW], 0)

    def test_lower_limit_is_rejected_before_any_new_request(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / "audit"
            network, browser, _ = self.capture(root)
            with self.assertRaises(ValueError):
                resume(root, max_recovery_bytes=100, fetcher=network, renderer=browser)
            self.assertEqual(network.calls[NEW], 0)

    def test_old_runs_without_continuation_fields_keep_their_completed_work(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / "audit"
            network, browser, _ = self.capture(root)
            for location in (root, root / "reviewed"):
                report_file, manifest_file = location / "report.json", location / "run.json"
                manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
                if location == root:
                    for source, target in zip(COLLECTION_FILES, LEGACY_REPORT_FILES, strict=True):
                        (location / source).rename(location / target)
                        manifest["protected_files"][target] = manifest["protected_files"].pop(source)
                    manifest["state"] = "complete"
                report = json.loads(report_file.read_text(encoding="utf-8"))
                for article in report["articles"]:
                    article.pop("pending_reason", None)
                    article.pop("recovery_locator", None)
                report["summary"].pop("stop_notice", None)
                report["summary"]["recovery"].pop("stop_reason", None)
                report_file.write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")
                manifest.pop("options", None)
                manifest.pop("revision", None)
                manifest["protected_files"]["report.json"] = _record(report_file)
                manifest_file.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
            self.continue_capture(root, network, browser)
            self.assertEqual(network.calls[FIRST], 1)
            self.assertEqual(network.calls[SHARED], 1)
            report = json.loads((root / "capture.json").read_text(encoding="utf-8"))
            self.assertTrue(all("pending_reason" in article for article in report["articles"]))
            self.assertFalse((root / "REPORT.md").exists())
            self.assertTrue((root / "previous-output-0/REPORT.md").is_file())
