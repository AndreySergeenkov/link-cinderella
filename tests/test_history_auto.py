import csv
import json
import time
from datetime import datetime
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from link_cinderella.agent_review import AssistantReview
from link_cinderella.continuation import resume
from link_cinderella.mcp_server import _mcp_status
from link_cinderella.net import Fetcher, Response
from link_cinderella.run import Options, completed_run, review_saved, run, verified_report


TARGET = "https://blocked.example/report"
SECOND = "https://other.example/report"
HEALTHY = "https://healthy.example/report"
FIRST = "https://news.example/first"
NEXT = "https://news.example/second"


class PublicPages:
    def fetch(self, url):
        if url in {FIRST, NEXT}:
            links = (TARGET, SECOND, HEALTHY) if url == FIRST else (TARGET,)
            content = " ".join(f'<a href="{link}">market analysis</a>' for link in links)
            body = (f'<meta property="article:published_time" content="2020-01-01">'
                    f'<article><p>See {content} for the market update.</p></article>').encode()
            return Response(url, url, 200, "text/html", body)
        if url == HEALTHY:
            return Response(url, url, 200, "text/html", b"<main>Market analysis is available.</main>")
        return Response(url, url, 403, "text/html", b"Cloudflare: Sorry, you have been blocked",
                        problem="access_challenge", access_provider="Cloudflare")


class Archive(Fetcher):
    def __init__(self):
        super().__init__(interval=0, max_attempts=1)
        self.calls = []

    def fetch_archive(self, url, limit):
        self.calls.append(url)
        self.requests += 1
        if url.startswith("https://archive.org/"):
            target = parse_qs(urlsplit(url).query)["url"][0]
            snapshot = {"available": True, "status": "200", "url": "https://web.archive.org/web/20200102000000/" + target}
            body = json.dumps({"archived_snapshots": {"closest": snapshot}}).encode()
            return Response(url, url, 200, "application/json", body)
        return Response(url, url, 200, "text/html", b"<main><h1>Archived market report</h1></main>")


class HistoryTest(unittest.TestCase):
    def test_standard_audit_reports_optional_archives_and_can_follow_up_from_saved_evidence(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "audit"
            archive = Archive()
            summary = run(root, Options(urls=[FIRST, NEXT], capture_for_review=True, find_destination_search=False),
                          fetcher=PublicPages(), recovery_fetcher=archive)
            self.assertEqual(archive.calls, [])
            self.assertEqual(summary["destination_history"], {})
            self.assertEqual(summary["recent_destination_snapshots"], {})
            self.assertEqual(summary["archived_destination_routes"], {})

            review = AssistantReview(root)
            review.submit_search([item | {"state": "no_exact_match"} for item in review.batch()["search_items"]])
            while batch := review.batch()["items"]:
                review.submit([{"id": item["id"], "pass": item["pass"], "state": "not_established",
                                "explanation": "The evidence is insufficient to establish the material status."}
                               for item in batch])
            summary = review.finish()
            status = _mcp_status(root)
            self.assertEqual(status["state"], "complete")
            self.assertNotIn("next_action", status)
            self.assertEqual(summary["optional_archive_destinations"], 2)
            self.assertIn("Optional archive follow-up", Path(status["summary_path"]).read_text(encoding="utf-8"))
            with Path(status["report_path"]).open(encoding="utf-8-sig", newline="") as handle:
                marked = {row["url"] for row in csv.DictReader(handle) if row["archive_follow_up"] == "optional"}
            self.assertEqual(marked, {TARGET, SECOND})

            follow_up = root.parent / "follow-up"
            with patch("link_cinderella.run.Fetcher", return_value=archive):
                result = review_saved(root, follow_up, capture_for_review=True, find_destination_history=True)
            self.assertEqual(result["destination_history"], {"available": 2})
            self.assertEqual(len(archive.calls), 4)
            self.assertTrue(completed_run(follow_up)["options"]["find_destination_history"])
            self.assertEqual(completed_run(root)["summary"]["destination_history"], {})

    def test_wayback_pdf_survives_as_dated_evidence(self):
        from pypdf import PdfWriter
        from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject
        from link_cinderella.history import publication_date, find_snapshot
        from link_cinderella.recovery import ArticleRecovery

        writer = PdfWriter()
        writer.add_metadata({"/Title": "Market report"})
        page = writer.add_blank_page(300, 200)
        font = DictionaryObject({NameObject("/Type"): NameObject("/Font"),
                                 NameObject("/Subtype"): NameObject("/Type1"),
                                 NameObject("/BaseFont"): NameObject("/Helvetica")})
        page[NameObject("/Resources")] = DictionaryObject({
            NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})})
        contents = DecodedStreamObject()
        contents.set_data(b"BT /F1 12 Tf 20 30 Td (Archived market study) Tj ET")
        page.replace_contents(contents)
        stream = BytesIO()
        writer.write(stream)
        pdf = stream.getvalue()

        class PdfArchive(Archive):
            def fetch_archive(self, url, limit):
                if url.startswith("https://web.archive.org/"):
                    return Response(url, url, 200, "application/octet-stream", pdf)
                return super().fetch_archive(url, limit)

        with TemporaryDirectory() as temp:
            root = Path(temp)
            recovery = ArticleRecovery(PdfArchive(), root / "cache.sqlite3", max_requests=2, source_runs=[])
            url = "https://example.org/report.pdf"
            result = find_snapshot(recovery, root, url, publication_date({"published_at": "2020-01-01"}))
            self.assertEqual(result["state"], "available")
            record = result["record"]
            self.assertEqual(record["media_type"], "application/pdf")
            self.assertEqual(record["at"], "2020-01-02T00:00:00")
            self.assertIn("Archived market study", record["excerpt"])
            self.assertTrue((root / Path(record["evidence_file"]).name).is_file())

    def test_deduplicates_blocks_and_resumes_only_the_archive_queue(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "audit"
            archive = Archive()
            original = run(root, Options(urls=[FIRST, NEXT], max_recovery_requests=2, capture_for_review=True,
                                         find_destination_history=True, assistant_search=False),
                           fetcher=PublicPages(), recovery_fetcher=archive)
            self.assertEqual(original["destination_history"], {"available": 1, "pending": 1})
            self.assertEqual(len(archive.calls), 2)
            report = verified_report(root, completed_run(root))
            expected = [ref for ref in report["occurrences"] if ref["fetch_url"] == TARGET]
            self.assertEqual(len(expected), 2)
            self.assertEqual(expected[0]["historical_baseline"], expected[1]["historical_baseline"])
            self.assertEqual({ref["semantic"]["state"] for ref in expected}, {"not_established"})
            saved = expected[0]["historical_baseline"]["evidence_file"]
            self.assertTrue((root / saved).is_file())
            review = AssistantReview(root)
            batch = review.batch()
            self.assertEqual(batch["total"], 1)
            review.submit([{"id": batch["items"][0]["id"], "state": "not_established",
                            "explanation": "The current destination is blocked and the evidence is insufficient."}])
            review.finish()
            status = _mcp_status(root)
            self.assertEqual((status["state"], status["recovery_status"]["state"]), ("incomplete", "budget"))
            self.assertNotIn("next_action", status)
            self.assertNotIn("project_support_url", status)
            self.assertNotIn("https://sergeenkov.com/support/", status["report_delivery"])
            self.assertIn("Increase the limit", Path(status["summary_path"]).read_text(encoding="utf-8"))

            class NoLive:
                def fetch(self, url):
                    raise AssertionError(f"Unexpected live request for {url}")

            remaining = Archive()
            resume(root, automatic=True, fetcher=NoLive(), recovery_fetcher=remaining)
            self.assertEqual(remaining.calls, [])
            self.assertEqual(completed_run(root)["revision"], 0)
            result = resume(root, max_recovery_requests=4, fetcher=NoLive(), recovery_fetcher=remaining)
            self.assertEqual(result["destination_history"], {"available": 2})
            self.assertEqual(len(remaining.calls), 2)
            self.assertIn("other.example", remaining.calls[1])
            self.assertTrue((root / saved).is_file())

    def test_automatic_resume_continues_only_within_remaining_budget(self):
        class TemporaryError(Archive):
            def fetch_archive(self, url, limit):
                self.calls.append(url)
                self.requests += 1
                return Response(url, url, 503, error="Temporary archive error")

        for recovers in (True, False):
            with self.subTest(recovers=recovers), TemporaryDirectory() as tmp:
                root = Path(tmp) / "audit"
                run(root, Options(urls=[NEXT], max_recovery_requests=10, capture_for_review=True,
                                  find_destination_history=True),
                    fetcher=PublicPages(), recovery_fetcher=TemporaryError())
                self.assertEqual(_mcp_status(root)["next_action"], "resume")
                retry = Archive() if recovers else TemporaryError()
                summary = resume(root, automatic=True, fetcher=PublicPages(), recovery_fetcher=retry)
                self.assertEqual(summary["recovery"]["request_limit"], 10)
                status = _mcp_status(root)
                self.assertEqual(status["recovery_status"]["state"], "complete" if recovers else "stalled")
                self.assertNotEqual(status.get("next_action"), "resume")
                calls = len(retry.calls)
                resume(root, automatic=True, fetcher=PublicPages(), recovery_fetcher=retry)
                self.assertEqual(len(retry.calls), calls)

    def test_archive_retry_after_blocks_automatic_resume_until_expiry(self):
        class ThrottledArchive(Archive):
            def fetch_archive(self, url, limit):
                self.calls.append(url)
                self.requests += 1
                return Response(url, url, 429, retry_after="1800 s")

        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "audit"
            archive = ThrottledArchive()
            started = time.time()
            run(root, Options(urls=[NEXT], max_recovery_requests=10, capture_for_review=True,
                              find_destination_history=True),
                fetcher=PublicPages(), recovery_fetcher=archive)
            self.assertEqual(len(archive.calls), 1)
            status = _mcp_status(root)
            self.assertEqual(status["recovery_status"]["state"], "paused")
            wake_at = datetime.fromisoformat(status["recovery_status"]["retry_after"]).timestamp()
            self.assertGreaterEqual(wake_at - started, 1799)
            next_archive = Archive()
            resume(root, automatic=True, fetcher=PublicPages(), recovery_fetcher=next_archive)
            self.assertEqual(next_archive.calls, [])
            with patch("link_cinderella.recovery.time.time", return_value=wake_at + 5):
                self.assertEqual(_mcp_status(root)["next_action"], "resume")
                resume(root, automatic=True, fetcher=PublicPages(), recovery_fetcher=next_archive)
            self.assertEqual(len(next_archive.calls), 2)
            self.assertEqual(_mcp_status(root)["recovery_status"]["state"], "complete")

    def test_resuming_link_collection_keeps_the_hosts_retry_after(self):
        second_link = "https://blocked.example/next"
        good_link = "https://healthy.example/next"

        class LivePages(Fetcher):
            def fetch(self, url, limit=2_000_000):
                if url == NEXT:
                    body = ('<article><p>See ' + " ".join(f'<a href="{link}">Market report</a>'
                            for link in (TARGET, second_link, good_link)) + ' for details.</p></article>').encode()
                    return Response(url, url, 200, "text/html", body)
                return super().fetch(url, limit)

        limited = Mock(status=429)
        limited.getheader.side_effect = lambda name, default=None: "1200" if name == "Retry-After" else default
        limited.read.return_value = b"Rate limited"
        healthy = Mock(status=200)
        healthy.getheader.side_effect = lambda name, default=None: "text/html" if name == "Content-Type" else default
        healthy.read.return_value = b"<main>Market report</main>"
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "audit"
            first = LivePages(interval=0)
            connection = Mock()
            connection.getresponse.return_value = limited
            with patch.object(first, "_open", return_value=connection) as open_first:
                run(root, Options(urls=[NEXT], max_links=1, max_recovery_requests=0), fetcher=first)
            open_first.assert_called_once_with(TARGET)
            self.assertEqual(_mcp_status(root)["next_action"], "resume")
            next_fetch = LivePages(interval=0)
            connection = Mock()
            connection.getresponse.return_value = healthy
            with patch.object(next_fetch, "_open", return_value=connection) as open_next:
                summary = resume(root, automatic=True, max_links=3, fetcher=next_fetch)
            open_next.assert_called_once_with(good_link)
            self.assertEqual(summary["recovery"]["request_limit"], 0)
            observation = verified_report(root, completed_run(root))["destinations"][1]
            self.assertEqual((observation["requested_url"], observation["fetch_problem"]), (second_link, "deferred"))

    def test_archive_redirect_cannot_request_an_external_site(self):
        from unittest.mock import MagicMock, patch

        connection = MagicMock()
        response = connection.getresponse.return_value
        response.status = 302
        response.getheader.side_effect = lambda name, default="": TARGET if name == "Location" else default
        client = Fetcher()
        with patch.object(client, "_open", return_value=connection) as connect:
            result = client.fetch_archive("https://archive.org/wayback/available", limit=200_000)
        self.assertEqual(result.problem, "archive_redirect_outside")
        connect.assert_called_once()

    def test_continuation_scales_only_automatically_selected_budgets(self):
        urls = [f"https://publisher.example/article-{i}" for i in range(15)]

        class CompletePages:
            def fetch(self, url):
                return Response(url, url, 200, "text/html", b"<article><p>A complete article.</p></article>")

        for fixed in (False, True):
            with self.subTest(fixed=fixed), TemporaryDirectory() as temp:
                root = Path(temp) / "audit"
                pages = CompletePages()
                options = Options(urls=urls, max_articles=1, assistant_search=False,
                                  max_recovery_requests=40 if fixed else None,
                                  max_recovery_bytes=30_000_000 if fixed else None)
                first = run(root, options, fetcher=pages)["recovery"]
                self.assertEqual((first["request_limit"], first["byte_limit"]),
                                 (40, 30_000_000) if fixed else (80, 40_000_000))
                final = resume(root, automatic=True, max_articles=len(urls), fetcher=pages)["recovery"]
                self.assertEqual((final["request_limit"], final["byte_limit"]),
                                 (40, 30_000_000) if fixed else (120, 180_000_000))

    def test_manual_resume_grows_the_request_limit_for_a_large_saved_queue(self):
        targets = [f"https://sources.example/report-{i}" for i in range(64)]

        class ManyLinks(PublicPages):
            def fetch(self, url):
                if url == FIRST:
                    citations = " ".join(f'<a href="{target}">Market report</a>' for target in targets)
                    body = ('<meta property="article:published_time" content="2020-01-01">'
                            f'<article><p>See {citations} for the market update.</p></article>').encode()
                    return Response(url, url, 200, "text/html", body)
                return super().fetch(url)

        class SavedPagesOnly:
            def fetch(self, url):
                raise AssertionError(f"Unexpected live request for {url}")

        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "audit"
            archive = Archive()
            initial = run(root, Options(urls=[FIRST], max_links=len(targets), max_recovery_requests=40,
                                         find_destination_history=True, capture_for_review=True, assistant_search=False),
                          fetcher=ManyLinks(), recovery_fetcher=archive)
            self.assertEqual(initial["destination_history"], {"available": 20, "pending": 44})
            self.assertEqual(len(archive.calls), 40)

            archive = Archive()
            resume(root, automatic=True, fetcher=SavedPagesOnly(), recovery_fetcher=archive)
            self.assertFalse(archive.calls)
            resumed = resume(root, fetcher=SavedPagesOnly(), recovery_fetcher=archive)
            self.assertEqual(resumed["recovery"]["request_limit"], 128)
            self.assertEqual(resumed["destination_history"], {"available": 64})
            self.assertEqual(len(archive.calls), 88)

    def test_resume_raises_full_budget_after_earlier_archive_error(self):
        class FailingOnce(Archive):
            def fetch_archive(self, url, limit):
                if self.requests == 0:
                    self.requests += 1
                    return Response(url, url, problem="network_error", error="Temporary error")
                return super().fetch_archive(url, limit)

        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "audit"
            initial = run(root, Options(urls=[FIRST], max_recovery_requests=3, capture_for_review=True,
                                        find_destination_history=True),
                          fetcher=PublicPages(), recovery_fetcher=FailingOnce())
            self.assertEqual(initial["destination_history"], {"pending": 1, "available": 1})
            self.assertEqual(initial["recovery"]["requests"], 3)
            self.assertEqual(initial["recovery"]["stop_reason"], "")
            archive = Archive()
            result = resume(root, fetcher=PublicPages(), recovery_fetcher=archive)
            self.assertEqual(result["destination_history"], {"available": 2})
            self.assertEqual(result["recovery"]["request_limit"], 6)
            self.assertEqual(len(archive.calls), 2)
