import csv
import json
import unittest
from unittest.mock import patch
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory

from link_cinderella.artifacts import RUN_FORMAT, capture_data_name, cleanup_archive, completed_run, file_record, write_json
from link_cinderella.agent_review import AssistantReview, ReviewBatchError
from link_cinderella.workflow import (advance_audit, after_review_submission, finish_review, offer_review_batch,
                                     review_submission_recovery, saved_status)
from link_cinderella.browser import BrowserResult
from link_cinderella.continuation import AuditBusy, audit_lock, resume
from link_cinderella.net import Fetcher, Response
from link_cinderella.run import Options, review_saved, run


SITE = "https://news.example/"
ARTICLE = SITE + "article"
SECOND = SITE + "second"
SOURCE = "https://project.example/report"
OTHER = "https://elsewhere.example/report"


def article(*links):
    citations = " ".join(f'<a href="{url}">Research findings</a>' for url in links)
    return f"<article><h1>Original publication</h1><p>See {citations}.</p></article>"


def report(out):
    return json.loads((out / capture_data_name(completed_run(out))).read_text(encoding="utf-8"))


class LocalPages:
    def __init__(self, responses=None):
        self.responses = responses or {}
        self.calls = Counter()

    def fetch(self, url, limit=2_000_000):
        self.calls[url] += 1
        response = self.responses[url]
        return response if isinstance(response, Response) else Response(url, url, 200, "text/html", response.encode())


class EditorWorkflowTest(unittest.TestCase):
    def test_inventory_preview_starts_pass_one_and_preserves_cutoff_articles(self):
        pages = LocalPages({ARTICLE: article(SOURCE), SOURCE: Response(SOURCE, SOURCE, 410)})
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "audit"
            run(root, Options(urls=[ARTICLE], preview=True, managed_workflow=True, guided_review=True,
                              capture_for_review=True, staged_workflow=True, assistant_search=False,
                              max_recovery_requests=0), fetcher=pages)
            self.assertEqual(advance_audit(root)["state"], "preview_ready")
            with patch("link_cinderella.run.PASS_COLLECTION_SECONDS", 0):
                resume(root, fetcher=pages)
            first = advance_audit(root)
            self.assertEqual(first["pass_number"], 1)
            self.assertEqual(first["pending_work"]["articles"], 1)
            self.assertEqual(sum(pages.calls.values()), 0)
            resume(root, fetcher=pages)
            second = advance_audit(root)
            self.assertEqual(second["pass_number"], 2)
            self.assertEqual(pages.calls, Counter({ARTICLE: 1, SOURCE: 1}))

    def test_interrupted_first_publication_keeps_the_first_pass_number(self):
        pages = LocalPages({ARTICLE: article(SOURCE, OTHER), SOURCE: Response(SOURCE, SOURCE, 410),
                            OTHER: Response(OTHER, OTHER, 410)})
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "audit"
            run(root, Options(urls=[ARTICLE], managed_workflow=True, guided_review=True, capture_for_review=True,
                              staged_workflow=True, assistant_search=False, max_recovery_requests=0,
                              max_links=1), fetcher=pages)
            # Collection was saved, but the CLI or MCP caller stopped before publication.
            resume(root, fetcher=pages)
            status = advance_audit(root)
            self.assertEqual((status["pass_number"], status["audit_revision"]), (1, 0))
            self.assertEqual(status["pending_work"]["links"], 1)
            self.assertNotIn(OTHER, pages.calls)

    def test_targeted_retry_publishes_without_asking_for_unrelated_content_review(self):
        ready = Response(OTHER, OTHER, error="timed out", problem="timeout", at="2020-01-01T00:00:00+00:00")
        pages = LocalPages({ARTICLE: article(SOURCE, OTHER), OTHER: ready,
                            SOURCE: "<title>Research findings</title><p>Research findings discussed here.</p>"})
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "audit"
            run(root, Options(urls=[ARTICLE], managed_workflow=True, guided_review=True, capture_for_review=True,
                              staged_workflow=True, assistant_search=False, max_recovery_requests=0), fetcher=pages)
            self.assertEqual(advance_audit(root)["review_remaining"], 1)
            pages.responses[OTHER] = Response(OTHER, OTHER, 410)

            resume(root, deferred_only=True, fetcher=pages)
            # Reopening the audit must respect the recorded scope of this pass.
            self.assertEqual(saved_status(root)["next_action"], "review-finish")
            status = advance_audit(root)
            self.assertEqual((status["state"], status["pass_number"]), ("pass_complete", 2))
            self.assertEqual(status["review_remaining"], 1)
            self.assertNotIn("next_action", status)
            self.assertEqual(pages.calls, Counter({ARTICLE: 1, SOURCE: 1, OTHER: 2}))

    def test_citation_checks_over_the_pass_limit_remain_queued(self):
        sources = [f"https://journal.example/doi/10.4321/work-{i}" for i in range(3)]
        lookups = [f"https://api.crossref.org/works/10.4321/work-{i}" for i in range(3)]
        pages = LocalPages({ARTICLE: article(*sources), **{url: Response(url, url, 410) for url in sources}})
        registry = LocalPages({url: Response(url, url, 404) for url in lookups})
        with (TemporaryDirectory() as tmp,
              patch("link_cinderella.citation_alternatives.MAX_LOOKUPS", 2),
              patch("link_cinderella.citation_alternatives.verify_pmc_copies")):
            root = Path(tmp) / "audit"
            run(root, Options(urls=[ARTICLE], managed_workflow=True, guided_review=True, capture_for_review=True,
                              staged_workflow=True, assistant_search=False, max_recovery_requests=16),
                fetcher=pages, recovery_fetcher=registry)
            self.assertEqual(advance_audit(root)["recovery_status"]["work"]["citations"], 3)
            self.assertFalse(registry.calls)

            resume(root, fetcher=pages, recovery_fetcher=registry)
            status = advance_audit(root)
            self.assertTrue(status["continuation_available"])
            self.assertEqual(status["recovery_status"]["work"]["citations"], 1)
            self.assertEqual(sum(registry.calls.values()), 2)

            resume(root, fetcher=pages, recovery_fetcher=registry)
            self.assertFalse(advance_audit(root)["continuation_available"])
            self.assertEqual(registry.calls, Counter(dict.fromkeys(lookups, 1)))

    def test_staged_reports_are_cumulative_and_resume_fetches_only_pending_urls(self):
        pages = LocalPages({ARTICLE: article(SOURCE, OTHER), SOURCE: Response(SOURCE, SOURCE, 410),
                            OTHER: Response(OTHER, OTHER, 410)})
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "audit"
            run(root, Options(urls=[ARTICLE], managed_workflow=True, guided_review=True, capture_for_review=True,
                              staged_workflow=True, require_review_receipts=True, assistant_search=False,
                              max_recovery_requests=0, max_links=1), fetcher=pages)
            first = advance_audit(root)
            self.assertEqual((first["state"], first["pass_number"]), ("pass_complete", 1))
            self.assertTrue(first["continuation_available"])
            self.assertNotIn("next_action", first)
            self.assertTrue(first["continuation_requires_operator_request"])
            self.assertNotIn("continuation_command", first)
            self.assertEqual(len(first["report_files"]), 4)
            headline = "**Lost sources on 1 published link.**"
            self.assertEqual(first["summary"]["lost_source_urls"], 1)
            self.assertTrue(first["summary"]["report_highlights"][0].startswith(headline))
            self.assertLess(first["report_markdown"].index(first["continuation_note"]),
                            first["report_markdown"].index("Main (short CSV)"))
            self.assertLess(first["report_markdown"].index(headline), first["report_markdown"].index("Main (short CSV)"))
            self.assertIn(headline, Path(first["summary_path"]).read_text(encoding="utf-8"))
            self.assertIn('data-count="1"', Path(first["report_card_path"]).read_text(encoding="utf-8"))
            self.assertIn("HTTP check queued", Path(first["csv_path"]).read_text(encoding="utf-8-sig"))
            first_main = Path(first["primary_report_path"])
            first_contents = first_main.read_bytes()
            self.assertNotIn(OTHER, pages.calls)

            resume(root, automatic=True, max_links=2, fetcher=pages)
            self.assertEqual(advance_audit(root), first)
            self.assertNotIn(OTHER, pages.calls)

            resume(root, fetcher=pages)
            second = advance_audit(root)
            self.assertEqual((second["state"], second["pass_number"]), ("pass_complete", 2))
            self.assertFalse(second["continuation_available"])
            self.assertEqual(len(second["report_files"]), 5)
            paths = {file["role"]: Path(file["path"]) for file in second["report_files"]}
            with paths["new_fixes"].open(encoding="utf-8-sig", newline="") as stream:
                self.assertEqual([row["url"] for row in csv.DictReader(stream)], [OTHER])
            with paths["fixes"].open(encoding="utf-8-sig", newline="") as stream:
                self.assertEqual([row["url"] for row in csv.DictReader(stream)], [SOURCE, OTHER])
            self.assertEqual(first_main.read_bytes(), first_contents)
            self.assertEqual(pages.calls, Counter({ARTICLE: 1, SOURCE: 1, OTHER: 1}))
            self.assertIn(paths["new_fixes"].name, Path(second["report_card_path"]).read_text(encoding="utf-8"))
            resume(root, fetcher=pages)
            self.assertEqual(advance_audit(root)["pass_number"], 2)

    def test_staged_semantic_only_continuation_publishes_on_submission(self):
        pages = LocalPages({ARTICLE: article(SOURCE), SOURCE: "<title>Research findings</title><p>Research findings discussed here.</p>"})
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "audit"
            run(root, Options(urls=[ARTICLE], managed_workflow=True, guided_review=True, capture_for_review=True,
                              staged_workflow=True, require_review_receipts=True, assistant_search=False,
                              max_recovery_requests=0), fetcher=pages)
            first = advance_audit(root)
            self.assertEqual(first["review_remaining"], 1)
            self.assertIn("content comparison queued", Path(first["csv_path"]).read_text(encoding="utf-8-sig"))

            resume(root, fetcher=pages)
            step = offer_review_batch(root, advance_audit(root))
            self.assertEqual(step["next_action"], "review-submit")
            self.assertEqual(len(step["previous_pass"]["report_files"]), 4)
            self.assertNotIn("collection_csv_path", step)
            export, published = finish_review(root, partial=True)
            self.assertTrue(published)
            self.assertNotIn("previous_pass", export)
            self.assertNotIn("report_files", export)
            self.assertIn("Interim export for pass 2.", export["interim_markdown"])
            self.assertEqual(len({Path(item["path"]).parent for item in export["interim_files"]}), 1)
            packet = step["next_batch"]
            review = AssistantReview(root)
            verdict = {"id": 0, "state": "preserved", "article_evidence_id": "a2",
                       "destination_evidence_id": "d1", "explanation": "The cited findings are on this page."}
            status = after_review_submission(root, review.submit([verdict], batch_id=packet["batch_id"]), review=review)
            self.assertEqual((status["state"], status["report_state"]), ("pass_complete", "final"))
            self.assertEqual(status["summary"]["semantic_states"], {"preserved": 1})
            self.assertEqual(pages.calls, Counter({ARTICLE: 1, SOURCE: 1}))

    def test_guided_search_packet_hands_off_to_content_review(self):
        body = "<title>Research findings</title><p>Research findings discussed here.</p>"
        pages = LocalPages({ARTICLE: article(SOURCE, OTHER), SOURCE: body, OTHER: Response(OTHER, OTHER, 403)})
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "audit"
            run(root, Options(urls=[ARTICLE], managed_workflow=True, guided_review=True, capture_for_review=True,
                              max_recovery_requests=0), fetcher=pages)
            review = AssistantReview(root)
            search = review.batch()
            self.assertIn({"target": OTHER}, search["search_items"])
            attempt = [{"target": OTHER, "state": "unavailable", "reason": "Search unavailable"}]
            with self.assertRaisesRegex(ValueError, "batch_id"):
                review.submit_search(attempt)
            reply = after_review_submission(root, review.submit_search(attempt, batch_id=search["batch_id"]),
                                            review=review)
            packet = reply["next_batch"]
            self.assertIn("batch_id", packet)
            self.assertTrue(packet["items"])
            self.assertNotEqual(packet["batch_id"], search["batch_id"])

    def test_staged_review_uses_saved_pages_before_search_and_then_alternates(self):
        body = "<title>Research findings</title><p>Research findings discussed here.</p>"
        also_ready = "https://research.example/figures"
        also_blocked = "https://other.example/figures"
        pages = LocalPages({ARTICLE: article(SOURCE, OTHER, also_ready, also_blocked),
                            SOURCE: body, also_ready: body,
                            OTHER: Response(OTHER, OTHER, 403), also_blocked: Response(also_blocked, also_blocked, 403)})
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "audit"
            run(root, Options(urls=[ARTICLE], managed_workflow=True, guided_review=True, capture_for_review=True,
                              staged_workflow=True, require_review_receipts=True, max_recovery_requests=0), fetcher=pages)
            advance_audit(root)
            resume(root, fetcher=pages)
            review = AssistantReview(root)
            first = offer_review_batch(root, advance_audit(root), review=review, limit=1)["next_batch"]
            item, = first["items"]
            self.assertEqual(item["href"], SOURCE)
            self.assertEqual(first["search_remaining"], 2)

            verdict = {"id": item["id"], "state": "preserved", "article_evidence_id": "a2",
                       "destination_evidence_id": "d1", "explanation": "The cited findings are available."}
            status = after_review_submission(root, review.submit([verdict], batch_id=first["batch_id"]), review=review)
            search = status["next_batch"]
            self.assertEqual(search["search_items"], [{"target": OTHER}])

            result = {"target": OTHER, "state": "unavailable", "reason": "Search unavailable"}
            status = after_review_submission(root, review.submit_search([result], batch_id=search["batch_id"]), review=review)
            next_item, = status["next_batch"]["items"]
            self.assertEqual(next_item["href"], also_ready)
            self.assertEqual(status["search_remaining"], 1)
            self.assertIsNotNone(AssistantReview(root).accepted_verdict(item["id"]))

    def test_guided_batches_keep_one_audit_and_publish_after_the_last_verdict(self):
        body = "<title>Research findings</title><p>Research findings discussed here.</p>"
        pages = LocalPages({ARTICLE: article(SOURCE), SECOND: article(OTHER), SOURCE: body, OTHER: body})
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "audit"
            run(root, Options(urls=[ARTICLE, SECOND], article_scope=2, max_articles=1,
                              managed_workflow=True, guided_review=True, capture_for_review=True,
                              require_review_receipts=True, max_recovery_requests=0,
                              assistant_search=False), fetcher=pages)
            with patch("link_cinderella.continuation.resume",
                       side_effect=lambda out, **kw: resume(out, fetcher=pages, **kw)):
                status = advance_audit(root)
            self.assertEqual((status["audit_revision"], status["review_remaining"]), (1, 2))
            self.assertEqual(status["audit_settings"]["article_scope"], 2)
            self.assertFalse(status["audit_settings"]["render_js"])
            self.assertEqual(pages.calls[ARTICLE], 1)
            self.assertEqual(pages.calls[SECOND], 1)

            def verdict(item):
                return {"id": item, "state": "preserved", "article_evidence_id": "a2",
                        "destination_evidence_id": "d1", "explanation": "The cited findings are on this page."}

            review = AssistantReview(root)
            step = offer_review_batch(root, status, review=review, limit=1)
            self.assertEqual(step["next_action"], "review-submit")
            first = step["next_batch"]
            item, = first["items"]
            other, = set(review.items) - {item["id"]}
            with self.assertRaisesRegex(ValueError, "batch_id"):
                review.submit([verdict(item["id"])])
            with self.assertRaisesRegex(ValueError, "issued review packet"):
                review.submit([verdict(other)], batch_id=first["batch_id"])
            with patch("link_cinderella.agent_review.record") as journal:
                # The packet can be used by a new process after the issuing process exits.
                review = AssistantReview(root)
                reply = after_review_submission(root, review.submit([verdict(item["id"])], batch_id=first["batch_id"]),
                                                review=review)
                self.assertIn("verdict_saved", [call.args[1] for call in journal.call_args_list])
            second = reply["next_batch"]
            self.assertEqual(reply["next_action"], "review-submit")
            self.assertEqual(second["audit_revision"], first["audit_revision"])
            self.assertEqual([x["id"] for x in second["items"]], [other])
            self.assertNotEqual(second["batch_id"], first["batch_id"])
            saved = review.submit([verdict(item["id"])], batch_id=first["batch_id"])
            self.assertEqual(saved["saved"], [{"id": item["id"], "state": "already_saved"}])
            complete = after_review_submission(root, review.submit([verdict(other)], batch_id=second["batch_id"]),
                                               review=review)
            self.assertEqual(complete["report_state"], "final")
            self.assertNotIn("next_batch", complete)
            self.assertEqual([f["role"] for f in complete["report_files"]], ["fixes", "full", "summary", "articles"])
            self.assertEqual(complete["primary_report_title"], "Main (short CSV)")
            self.assertEqual(complete["primary_report_path"], complete["report_files"][0]["path"])
            self.assertIn("Supplementary (extended CSV)", complete["report_markdown"])
            self.assertIn("andrey@sergeenkov.com", complete["report_markdown"])
            self.assertIn("https://sergeenkov.com/support/", complete["report_markdown"])
            card = Path(complete["report_card_path"])
            self.assertIn(card.as_posix(), complete["report_markdown"])
            html = card.read_text(encoding="utf-8")
            for file in complete["report_files"]:
                path = Path(file["path"])
                self.assertEqual(card.parent, path.parent)
                self.assertTrue(path.is_file())
                self.assertIn(f'href="{path.name}"', html)
            self.assertIn("Support the project", html)
            self.assertIn("Поддержите проект", html)
            self.assertIn('href="mailto:andrey@sergeenkov.com"', html)

    def test_external_verdicts_and_missing_packet_receipts_cannot_publish_the_guided_audit(self):
        body = "<title>Research findings</title><p>Research findings discussed here.</p>"
        pages = LocalPages({ARTICLE: article(SOURCE), SOURCE: body})

        class ImportedVerdicts:
            totals = {"reviewer": "external"}

            def review(self, _references, _destinations):
                return {0: {"state": "preserved", "model": "external", "reason": "The material is present."}}

        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "audit"
            run(root, Options(urls=[ARTICLE], managed_workflow=True, guided_review=True, capture_for_review=True,
                              require_review_receipts=True, max_recovery_requests=0,
                              assistant_search=False), fetcher=pages)
            imported = Path(tmp) / "imported"
            summary = review_saved(root, imported, reviewer=ImportedVerdicts())
            self.assertEqual((summary["semantic_queue"], summary["managed_report_state"]), (0, "interim"))
            self.assertFalse(summary["review_workflow_verified"])
            self.assertIn("externally supplied verdicts", (imported / "REPORT.md").read_text(encoding="utf-8"))
            self.assertEqual(saved_status(imported)["report_state"], "interim")
            with self.assertRaisesRegex(ValueError, "Resume the original"):
                resume(imported)

            review = AssistantReview(root)
            current = review.batch()
            verdict = {"id": 0, "state": "preserved", "article_evidence_id": "a2",
                       "destination_evidence_id": "d1", "explanation": "The cited findings are on this page."}
            with self.assertRaises(ReviewBatchError) as stale:
                review.submit([verdict], batch_id="0" * 32)
            recovered = review_submission_recovery(root, stale.exception)
            self.assertEqual(recovered["next_action"], "review-submit")
            self.assertEqual(recovered["next_batch"]["batch_id"], current["batch_id"])
            with audit_lock(root), self.assertRaises(AuditBusy) as locked:
                review.submit([verdict], batch_id=current["batch_id"])
            self.assertEqual(review_submission_recovery(root, locked.exception)["next_action"], "status")

            review.accepted.mkdir(parents=True, exist_ok=True)
            write_json(review.accepted / "0.json", verdict)
            blocked = advance_audit(root)
            self.assertEqual((blocked["report_state"], blocked["next_action"]), ("interim", "review-next"))
            self.assertEqual(len(list(review.pending.glob("unverified-0-*.json"))), 1)
            receipt = offer_review_batch(root, blocked)["next_batch"]["batch_id"]
            final = after_review_submission(root, review.submit([verdict], batch_id=receipt), review=review)
            self.assertEqual(final["report_state"], "final")
            self.assertTrue(final["summary"]["review_workflow_verified"])
            self.assertEqual(len(final["report_files"]), 4)

    def test_guided_final_retries_ready_links_and_leaves_hosts_under_pause(self):
        later = "https://later.example/report"
        pages = LocalPages({
            ARTICLE: article(SOURCE, OTHER, later),
            SOURCE: "<title>Research findings</title><p>Research findings discussed here.</p>",
            OTHER: Response(OTHER, OTHER, problem="deferred", paused_host="elsewhere.example",
                            pause_reason="transient_error", pause_until=2000),
            later: Response(later, later, problem="deferred", paused_host="later.example",
                            pause_reason="transient_error", pause_until=2010),
        })
        with TemporaryDirectory() as tmp, patch("time.time", return_value=1000):
            root = Path(tmp) / "audit"
            run(root, Options(urls=[ARTICLE], managed_workflow=True, guided_review=True, capture_for_review=True,
                              max_recovery_requests=0, assistant_search=False), fetcher=pages)
            review = AssistantReview(root)
            first = review.batch()
            one, = first["items"]
            verdict = {"id": one["id"], "state": "preserved", "article_evidence_id": "a2",
                       "destination_evidence_id": "d1", "explanation": "The cited findings are on this page."}
            with patch("time.time", return_value=2000), patch(
                    "link_cinderella.continuation.resume", side_effect=lambda out, **kw: resume(out, fetcher=pages, **kw)):
                self.assertEqual(saved_status(root)["next_action"], "review-next")
                pages.responses[OTHER] = Response(OTHER, OTHER, 404)
                complete = after_review_submission(root, review.submit([verdict], batch_id=first["batch_id"]), review=review)
                self.assertEqual((complete["report_state"], complete["audit_revision"]), ("final", 1))
                self.assertEqual(complete["follow_up_destinations"], 1)
                self.assertEqual(pages.calls[later], 1)
                self.assertEqual(pages.calls[OTHER], 2)
                with self.assertRaisesRegex(ValueError, "no longer current"):
                    AssistantReview(root)._check_batch(first["batch_id"], verdicts=[verdict])

    def test_managed_audit_publishes_after_review_then_updates_its_report(self):
        pages = LocalPages({
            ARTICLE: article(SOURCE, OTHER),
            SOURCE: "<title>Research findings</title><p>Research findings discussed here.</p>",
            OTHER: Response(OTHER, OTHER, problem="deferred", paused_host="elsewhere.example",
                            pause_reason="transient_error", pause_until=2000),
        })
        with TemporaryDirectory() as tmp, patch("time.time", return_value=1000):
            root = Path(tmp) / "audit"
            run(root, Options(urls=[ARTICLE], managed_workflow=True, capture_for_review=True,
                              max_recovery_requests=0, assistant_search=False), fetcher=pages)
            state = advance_audit(root)
            self.assertEqual((state["next_action"], state["review_remaining"]), ("review-next", 1))
            self.assertNotIn("interim_markdown", state)
            review = AssistantReview(root)
            item, = review.batch()["items"]
            answer = review.submit([{"id": item["id"], "state": "preserved", "article_evidence_id": "a2",
                                     "destination_evidence_id": "d1", "explanation": "The cited findings are on this page."}])
            state = after_review_submission(root, answer)
            self.assertEqual((state["state"], state["report_state"], state["follow_up_destinations"]),
                             ("complete", "final", 1))
            self.assertEqual(sum(state["pending_work"].values()), 0)
            self.assertEqual([f["role"] for f in state["report_files"]], ["summary", "fixes", "full", "articles"])
            self.assertIn("Audit completed.", state["report_markdown"])
            self.assertIn("https://sergeenkov.com/support/", state["report_markdown"])
            original = state["report_files"]
            self.assertNotIn("Interim", Path(original[0]["path"]).read_text(encoding="utf-8"))
            with patch("time.time", return_value=2100):
                self.assertEqual(saved_status(root)["report_files"], original)
                self.assertEqual(saved_status(root)["state"], "complete")
                pages.responses[OTHER] = Response(OTHER, OTHER, 410)
                resume(root, automatic=True, deferred_only=True, fetcher=pages)
                updated = advance_audit(root, collect=False)
                self.assertEqual((updated["report_state"], updated["audit_revision"]), ("final", 1))
                self.assertNotIn("follow_up_destinations", updated)
                self.assertTrue(all(f["path"] not in {x["path"] for x in original} for f in updated["report_files"]))
                self.assertEqual(pages.calls[ARTICLE], 1)
                self.assertIn("no longer reach the cited material", " ".join(updated["summary"]["report_highlights"]))

    def test_managed_audit_runs_the_ready_retry_and_publishes(self):
        pages = LocalPages({ARTICLE: article(SOURCE),
                            SOURCE: Response(SOURCE, SOURCE, problem="time_limit", error="Deadline reached")})
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "audit"
            run(root, Options(urls=[ARTICLE], managed_workflow=True, capture_for_review=True,
                              max_recovery_requests=0, assistant_search=False), fetcher=pages)
            original = saved_status(root)
            self.assertEqual(original["next_action"], "resume")
            pages.responses[SOURCE] = Response(SOURCE, SOURCE, 404)
            with patch("link_cinderella.continuation.resume",
                       side_effect=lambda out, **kw: resume(out, fetcher=pages, **kw)) as retry:
                complete = advance_audit(root)
            self.assertEqual(retry.call_count, 1)
            self.assertEqual(pages.calls[SOURCE], 2)
            self.assertEqual((complete["report_state"], complete["audit_revision"]), ("final", 1))
            self.assertEqual(len(complete["report_files"]), 4)

    def test_prior_report_name_and_manifest_can_be_read_and_replayed(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "audit"
            run(root, Options(urls=[ARTICLE], capture_for_review=True, max_recovery_requests=0),
                fetcher=LocalPages({ARTICLE: article()}))
            review = AssistantReview(root)
            review.finish()
            published = review.published
            manifest = completed_run(published)
            self.assertEqual(manifest["format"], RUN_FORMAT)
            manifest["format"] = "news-link-audit/1"
            manifest["protected_files"].pop("articles.txt")
            manifest["protected_files"].pop("link-cinderella-fixes.csv")
            manifest["protected_files"].pop("REPORT.html")
            (published / "REPORT.html").unlink()
            for kind in ("short", "full"):
                current = f"link-cinderella-results-{kind}.csv"
                previous = f"link-audit-results-{kind}.csv"
                (published / current).rename(published / previous)
                manifest["protected_files"][previous] = manifest["protected_files"].pop(current)
            write_json(published / "run.json", manifest)

            status = saved_status(root)
            self.assertEqual(status["state"], "complete")
            self.assertNotIn("report_card_path", status)
            self.assertEqual(Path(status["short_report_path"]).name, "link-audit-results-short.csv")
            self.assertEqual([file["role"] for file in status["report_files"]], ["summary", "short", "full"])
            self.assertEqual(Path(status["report_path"]).name, "link-audit-results-full.csv")
            self.assertEqual(cleanup_archive(published, confirmed=True)["deleted_files"], 0)

            replay = Path(tmp) / "replay"
            review_saved(published, replay, validation_only=True)
            self.assertEqual(completed_run(replay)["format"], RUN_FORMAT)
            self.assertTrue((replay / "link-cinderella-results-short.csv").is_file())
            self.assertTrue((replay / "link-cinderella-results-full.csv").is_file())
            self.assertTrue((replay / "REPORT.html").is_file())

    def test_saved_pdf_enters_the_review_queue_before_publication(self):
        with TemporaryDirectory() as tmp:
            out = Path(tmp) / "audit"
            response = Response(SOURCE, SOURCE, 200, "application/pdf", b"%PDF-local-fixture")
            pages = LocalPages({ARTICLE: article(SOURCE), SOURCE: response})
            with patch("link_cinderella.pdf_text.extract_pdf", return_value={"reason": "Unavailable"}):
                run(out, Options(urls=[ARTICLE], capture_for_review=True, max_recovery_requests=0), fetcher=pages)

            manifest = completed_run(out)
            capture_file = out / capture_data_name(manifest)
            capture = report(out)
            capture["destinations"][0].pop("blocks")  # Earlier runs did not mark PDFs as parsed.
            write_json(capture_file, capture)
            manifest["protected_files"][capture_file.name] = file_record(capture_file)
            write_json(out / "run.json", manifest)
            document = {"title": "Research findings", "excerpt": "Research findings discussed in the article."}
            with patch("link_cinderella.pdf_text.extract_pdf", return_value=document) as extract:
                review = AssistantReview(out)
                item, = review.batch()["items"]
                self.assertEqual(item["id"], 0)
                review.submit([{"id": 0, "state": "preserved", "article_evidence_id": "a2",
                                "destination_evidence_id": "d1", "explanation": "The PDF identifies the cited research findings."}])
                result = review.finish()
                self.assertEqual(result["semantic_queue"], 0)
                self.assertEqual(extract.call_count, 1)

    def test_dns_pause_still_produces_an_editorial_report(self):
        with TemporaryDirectory() as tmp:
            out = Path(tmp) / "audit"
            pages = LocalPages({
                ARTICLE: article(SOURCE),
                SOURCE: Response(SOURCE, SOURCE, problem="deferred", paused_host="project.example",
                                 pause_reason="dns_error", error="Запрос отложен"),
            })
            run(out, Options(urls=[ARTICLE], max_recovery_requests=0), fetcher=pages)
            self.assertIn("DNS returned no host address", (out / "COLLECTION.md").read_text(encoding="utf-8"))
            self.assertTrue((out / "run.json").is_file())

    def test_expired_host_pause_before_publication_uses_the_same_queue_as_resume(self):
        pages = LocalPages({ARTICLE: article(SOURCE, OTHER), OTHER: Response(OTHER, OTHER, 404),
                            SOURCE: Response(SOURCE, SOURCE, problem="deferred", paused_host="project.example",
                                             pause_reason="transient_error", pause_until=2000)})
        with TemporaryDirectory() as tmp, patch("time.time", return_value=1000):
            out = Path(tmp) / "audit"
            summary = run(out, Options(urls=[ARTICLE], max_recovery_requests=0, assistant_search=False), fetcher=pages)
            self.assertEqual(summary["checked_destinations"], 1)
            self.assertEqual(saved_status(out)["state"], "ready_to_publish")
            calls = pages.calls.copy()
            with patch("time.time", return_value=2000):
                state, published = finish_review(out, partial=False)
                self.assertFalse(published)
                self.assertEqual((state["next_action"], state["deferred"]["ready"]), ("resume", 1))
                pages.responses[SOURCE] = Response(SOURCE, SOURCE, 410)
                resume(out, fetcher=pages, automatic=True)
                self.assertEqual(pages.calls - calls, {SOURCE: 1})
                state, published = finish_review(out, partial=False)
                self.assertTrue(published)
                self.assertEqual((state["state"], state["summary"]["checked_destinations"]), ("complete", 2))

    def test_request_count_survives_the_network_deadline(self):
        class DeadlineFetcher(Fetcher):
            def _fetch_once(self, url, limit, *, browser_headers):
                self._thread_counts.requests = int(url == SOURCE)
                return Response(url, url, problem="time_limit", error="Network wait limit reached")

        for url, sent in ((SOURCE, 1), (OTHER, 0)):
            with self.subTest(url=url):
                response = DeadlineFetcher().fetch(url)
                attempt, = response.attempts
                self.assertEqual((attempt["requests"], attempt["problem"], attempt["status"]),
                                 (sent, "time_limit", None))

    def test_destination_deadline_is_retried_once_before_publication(self):
        expired = Response(SOURCE, SOURCE, problem="time_limit", error="Network wait limit reached")
        pages = LocalPages({ARTICLE: article(SOURCE), SOURCE: expired})
        with TemporaryDirectory() as tmp:
            out = Path(tmp) / "audit"
            run(out, Options(urls=[ARTICLE], max_recovery_requests=0, assistant_search=False), fetcher=pages)
            # Earlier releases saved this status without a pending deadline.
            old = completed_run(out)
            old["summary"].pop("deferred_timeout_destinations")
            old["summary"]["deferred_hosts"] = {}
            old["summary"]["pending_work"]["links"] = 0
            write_json(out / "run.json", old)
            state, published = finish_review(out, partial=False)
            self.assertFalse(published)
            self.assertEqual((state["next_action"], state["deferred"]["timeouts"], state["deferred"]["ready"]),
                             ("resume", 1, 1))
            self.assertIn("timed out", state["interim_markdown"])

            resume(out, fetcher=pages, automatic=True)
            self.assertEqual(pages.calls[SOURCE], 2)
            state = saved_status(out)
            self.assertEqual((state["next_action"], state["deferred"]["timeouts"]), ("review-finish", 0))
            self.assertEqual(state["waiting"]["sources"], 1)
            expired_decision, = report(out)["destinations"]
            self.assertEqual(expired_decision["timeout_retry"]["initial_attempts"], [])
            self.assertEqual(expired_decision["timeout_retry"]["initial_problem"], "time_limit")
            resume(out, fetcher=pages, automatic=True)
            self.assertEqual(pages.calls[SOURCE], 2)
            state, published = finish_review(out, partial=False)
            self.assertTrue(published)
            self.assertEqual(state["report_state"], "final")
            self.assertEqual(state["waiting"]["sources"], 1)

            pages.responses[SOURCE] = Response(SOURCE, SOURCE, 410)
            resume(out, fetcher=pages, retry_waiting=True)
            state, published = finish_review(out, partial=False)
            self.assertTrue(published)
            self.assertNotIn("waiting", state)
            self.assertEqual(pages.calls[SOURCE], 3)
            with Path(state["report_files"][1]["path"]).open(encoding="utf-8-sig") as handle:
                self.assertEqual(next(csv.DictReader(handle))["conclusion"], "Address unavailable")

    def test_early_finish_preserves_589_of_596_queued_occurrences(self):
        urls = [f"{SOURCE}/{index}" for index in range(596)]
        pages = LocalPages({url: "<title>Research findings</title><p>Research findings discussed here.</p>"
                            for url in urls} | {ARTICLE: article(*urls)})
        with TemporaryDirectory() as tmp:
            out = Path(tmp) / "audit"
            run(out, Options(urls=[ARTICLE], article_scope=1, max_links=len(urls),
                             max_recovery_requests=0, assistant_search=False), fetcher=pages)
            review = AssistantReview(out)
            batch = review.batch(limit=7)
            self.assertEqual(batch["remaining"], 596)
            with self.assertRaisesRegex(ValueError, "Explain what could not be established"):
                review.submit([{"id": batch["items"][0]["id"], "state": "not_established"}])
            review.submit([{"id": item["id"], "state": "preserved", "article_evidence_id": "a2",
                            "destination_evidence_id": "d1", "explanation": "The page contains the cited findings."}
                           for item in batch["items"]])
            state, published = finish_review(out, partial=False)
            self.assertFalse(published)
            self.assertEqual((state["next_action"], state["review_remaining"], state["audit_revision"]),
                             ("review-next", 589, 0))
            self.assertEqual(state["audit_settings"]["article_scope"], 1)
            self.assertEqual(state["report_state"], "interim")
            self.assertNotIn("report_files", state)
            self.assertIn("589", state["finish_blocked"])
            self.assertIn("589", state["interim_markdown"])
            self.assertIn("https://sergeenkov.com/support/", state["interim_markdown"])

    def test_deferred_only_continuation_keeps_ready_report_and_unrelated_links(self):
        later = "https://waiting.example/deferred"
        pages = LocalPages({
            ARTICLE: article(SOURCE, OTHER, later),
            SOURCE: Response(SOURCE, SOURCE, problem="deferred", paused_host="project.example",
                             pause_reason="transient_error", pause_until=2000),
            OTHER: Response(OTHER, OTHER, 404),
            later: Response(later, later, problem="deferred", paused_host="waiting.example",
                            pause_reason="rate_limited", retry_after="600 s", pause_until=3000),
        })
        with TemporaryDirectory() as tmp, patch("time.time", return_value=1000):
            out = Path(tmp) / "audit"
            run(out, Options(urls=[ARTICLE], max_recovery_requests=0, max_links=3, assistant_search=False), fetcher=pages)
            AssistantReview(out).finish()
            state = saved_status(out)
            self.assertTrue(state["report_available"])
            self.assertEqual(state["deferred"]["total"], 2)
            self.assertEqual(state["deferred"]["ready"], 0)
            self.assertIn("retry them in this same audit", state["deferred_retry_note"])
            self.assertIn("after the site pauses end", state["deferred_retry_note"])
            self.assertIn(state["deferred_retry_note"], state["report_markdown"])
            self.assertEqual(state["pending_work"]["links"], 2)
            self.assertEqual(state["state"], "incomplete")
            original_files = [Path(file["path"]) for file in state["report_files"]]
            self.assertEqual([file.name for file in original_files],
                             ["REPORT.md", "link-cinderella-fixes.csv", "link-cinderella-results-full.csv", "articles.txt"])
            self.assertIn(state["deferred_retry_note"], original_files[0].read_text(encoding="utf-8"))
            published_manifest = out / "reviewed/run.json"
            old_manifest = json.loads(published_manifest.read_bytes())
            old_manifest["summary"].pop("deferred_hosts")
            old_manifest["summary"]["pending_work"]["links"] = 0
            write_json(published_manifest, old_manifest)
            self.assertEqual(saved_status(out)["pending_work"]["links"], 2)
            before = (out / "run.json").read_bytes()
            calls = pages.calls.copy()
            resume(out, fetcher=pages, automatic=True, deferred_only=True)
            self.assertEqual((out / "run.json").read_bytes(), before)
            self.assertEqual(pages.calls, calls)
            pages.responses[SOURCE] = Response(SOURCE, SOURCE, 404)
            with patch("time.time", return_value=2500):
                state = saved_status(out)
                self.assertEqual(state["deferred"]["ready"], 1)
                self.assertIn("1 can be retried now", state["deferred_retry_note"])
                self.assertIn(state["deferred_retry_note"], state["report_markdown"])
                resume(out, fetcher=pages, automatic=True, deferred_only=True)
                self.assertEqual(pages.calls - calls, {SOURCE: 1})
                AssistantReview(out).finish()
                state = saved_status(out)
                self.assertEqual(state["pending_work"]["links"], 1)
                self.assertTrue(state["report_available"])
                updated_files = [Path(file["path"]) for file in state["report_files"]]
                self.assertEqual([file.name for file in updated_files], [file.name for file in original_files])
                self.assertTrue(all(file.is_file() and file.parent == updated_files[0].parent for file in updated_files))
                self.assertNotEqual(updated_files[0].parent, original_files[0].parent)
                with updated_files[1].open(encoding="utf-8-sig", newline="") as handle:
                    self.assertEqual({row["url"] for row in csv.DictReader(handle)}, {SOURCE, OTHER})
                self.assertEqual(updated_files[3].read_text(encoding="utf-8").splitlines(), [ARTICLE])
                self.assertIn("https://sergeenkov.com/support/", state["report_markdown"])
                self.assertIn("`andrey@sergeenkov.com`", state["report_markdown"])
            with patch("time.time", return_value=4000):
                pages.responses[later] = Response(later, later, 410)
                resume(out, fetcher=pages, deferred_only=True)
                AssistantReview(out).finish()
                state = saved_status(out)
                self.assertEqual(state["state"], "complete")
                self.assertNotIn("deferred_retry_note", state)
                self.assertEqual(pages.calls - calls, {SOURCE: 1, later: 1})

    def test_csv_and_wxr_use_supplied_article_before_fetching_a_paywall(self):
        with TemporaryDirectory() as tmp:
            folder = Path(tmp)
            csv_file = folder / "export.csv"
            with csv_file.open("w", encoding="utf-8", newline="") as handle:
                csv.writer(handle).writerows([("url", "html"), (ARTICLE, article(SOURCE))])
            xml_file = folder / "export.xml"
            xml_file.write_text(f"""<rss xmlns:wp="http://wordpress.org/export/1.2/"
                xmlns:content="http://purl.org/rss/1.0/modules/content/"><channel>
                <item><link>{ARTICLE}</link><wp:status>publish</wp:status><wp:post_type>post</wp:post_type>
                <content:encoded><![CDATA[{article(SOURCE)}]]></content:encoded></item></channel></rss>""",
                encoding="utf-8")
            for export in (csv_file, xml_file):
                with self.subTest(export=export.name):
                    pages = LocalPages({SOURCE: "<article>Research findings</article>"})
                    out = folder / export.suffix[1:]
                    summary = run(out, Options(inputs=[export], max_recovery_requests=0), fetcher=pages)
                    self.assertEqual(summary["article_states"], {"export_only": 1})
                    self.assertEqual(summary["occurrences"], 1)
                    self.assertEqual(pages.calls, {SOURCE: 1})
                    self.assertEqual(report(out)["occurrences"][0]["article_current_link_presence"], "not_established")

    def test_preview_and_saved_challenge_are_distinct_from_a_read_article(self):
        with TemporaryDirectory() as tmp:
            folder = Path(tmp)
            gate = folder / "gate.html"
            gate.write_text(f'<head><title>Just a moment...</title><link rel="canonical" href="{ARTICLE}"></head>'
                            '<body>Enable JavaScript and cookies</body>', encoding="utf-8")
            pages = LocalPages({ARTICLE: Response(ARTICLE, ARTICLE, 403)})
            out = folder / "gate-result"
            summary = run(out, Options(inputs=[gate], max_recovery_requests=0), fetcher=pages)
            self.assertEqual(summary["article_states"], {"unread": 1})
            self.assertIn("access challenge", report(out)["articles"][0]["note"])
            pages = LocalPages({ARTICLE: article(SOURCE).replace("</article>", "<p>Subscribe to continue reading.</p></article>"),
                                SOURCE: "<article>Research findings</article>"})
            out = folder / "preview-result"
            summary = run(out, Options(urls=[ARTICLE], max_recovery_requests=0), fetcher=pages)
            self.assertEqual(summary["article_states"], {"partial": 1})
            self.assertEqual(summary["occurrences"], 1)
            self.assertIn("Preview only", (out / "COLLECTION.md").read_text(encoding="utf-8"))

    def test_section_and_period_apply_before_limit_and_preview_resumes_the_same_list(self):
        section = SITE + "markets/"
        next_page = section + "?page=2"
        old = SITE + "outside-period"
        undated = SITE + "undated"
        pages = LocalPages({
            section: f'<head><link rel="next" href="{next_page}"></head><article>'
                     f'<h2><a href="{old}">Old</a></h2><time datetime="2025-12-31"></time></article>'
                     f'<article><h2><a href="{undated}">Unknown</a></h2></article>',
            next_page: f'<article><h2><a href="{ARTICLE}">Inside</a></h2><time datetime="2026-01-01"></time></article>'
                       f'<article><h2><a href="{SECOND}">Inside</a></h2><time datetime="2026-01-31"></time></article>',
            ARTICLE: article(SOURCE),
            SECOND: article(OTHER),
            SOURCE: "<article>Research findings</article>",
            OTHER: "<article>Other findings</article>",
        })
        with TemporaryDirectory() as tmp:
            out = Path(tmp) / "audit"
            summary = run(out, Options(site=SITE, urls=[SITE + "unrelated"], sections=[section],
                                       date_from="2026-01-01", date_to="2026-01-31", preview=True,
                                       max_articles=1, max_recovery_requests=0), fetcher=pages)
            self.assertEqual(summary["inventory_coverage"]["eligible"], 2)
            self.assertEqual(summary["inventory_coverage"]["date_unknown"], 1)
            self.assertEqual(summary["articles_discovered"], 0)
            self.assertEqual(saved_status(out)["next_action"], "resume")
            self.assertNotIn("report_path", saved_status(out))
            self.assertIn(SECOND, (out / "COLLECTION.md").read_text(encoding="utf-8"))
            with self.assertRaisesRegex(ValueError, "resume"):
                AssistantReview(out).finish()
            self.assertEqual(pages.calls, {section: 1, next_page: 1})
            resume(out, fetcher=pages)
            self.assertEqual([item["url"] for item in report(out)["articles"]], [ARTICLE])
            summary = resume(out, fetcher=pages)
            self.assertEqual([item["url"] for item in report(out)["articles"]], [ARTICLE, SECOND])
            self.assertEqual(summary["pending_work"], {"articles": 0, "links": 0, "browser": 0})
            self.assertEqual(pages.calls, {section: 1, next_page: 1, ARTICLE: 1, SECOND: 1, SOURCE: 1, OTHER: 1})

    def test_date_uses_publication_not_sitemap_last_modified(self):
        sitemap = SITE + "sitemap.xml"
        xml = f'''<urlset xmlns:news="http://www.google.com/schemas/sitemap-news/0.9">
        <url><loc>{ARTICLE}</loc><lastmod>2026-01-01</lastmod></url>
        <url><loc>{SECOND}</loc><news:news><news:publication_date>2026-01-01</news:publication_date></news:news></url>
        </urlset>'''
        with TemporaryDirectory() as tmp:
            out = Path(tmp) / "audit"
            summary = run(out, Options(maps=[sitemap], date_from="2026-01-01", preview=True),
                          fetcher=LocalPages({sitemap: xml}))
            self.assertEqual(summary["inventory_coverage"]["planned_sample"], [SECOND])
            self.assertEqual(summary["inventory_coverage"]["date_unknown_examples"], [ARTICLE])

    def test_published_results_keep_resume_action_until_article_scope_is_complete(self):
        with TemporaryDirectory() as tmp:
            folder = Path(tmp)
            export = folder / "export.csv"
            with export.open("w", encoding="utf-8", newline="") as handle:
                csv.writer(handle).writerows([("url", "html"), (ARTICLE, article()), (SECOND, article()),
                                               (SITE + "third", article())])

            for scope, expected in ((None, 3), (2, 2)):
                with self.subTest(scope=scope):
                    out = folder / f"audit-{expected}"
                    run(out, Options(inputs=[export], max_articles=1, article_scope=scope,
                                     max_recovery_requests=0), fetcher=LocalPages())
                    status = saved_status(out)
                    self.assertEqual((status["state"], status["next_action"]), ("resume_required", "resume"))
                    self.assertFalse(status["report_available"])
                    self.assertEqual(status["pending_work"]["articles"], expected - 1)

                    review = AssistantReview(out)
                    review.finish(partial=True)
                    status = saved_status(out)
                    self.assertEqual((status["state"], status["next_action"]), ("resume_required", "resume"))
                    self.assertTrue(status["report_available"])
                    markdown = Path(status["summary_path"]).read_text(encoding="utf-8")
                    self.assertIn("Work still pending", markdown)

                    resume(out, max_articles=expected, fetcher=LocalPages())
                    self.assertEqual(len(report(out)["articles"]), expected)
                    self.assertEqual(saved_status(out)["next_action"], "review-finish")
                    AssistantReview(out).finish()
                    status = saved_status(out)
                    self.assertEqual(status["state"], "complete")
                    self.assertTrue(status["report_available"])
                    self.assertNotIn("next_action", status)

    def test_empty_preview_has_no_resume_action(self):
        with TemporaryDirectory() as tmp:
            folder = Path(tmp)
            export = folder / "empty.csv"
            export.write_text("url\n", encoding="utf-8")
            out = folder / "audit"
            run(out, Options(inputs=[export], preview=True), fetcher=LocalPages())
            status = saved_status(out)
            self.assertEqual(status["state"], "incomplete")
            self.assertFalse(status["report_available"])
            self.assertNotIn("next_action", status)

    def test_preview_keeps_editor_copy_and_resumes_link_and_browser_limits(self):
        class Browser:
            def __init__(self):
                self.calls = Counter()

            def render(self, response):
                self.calls[response.requested_url] += 1
                return BrowserResult("rendered", response.final_url, "Rendered page", "Research findings",
                                     response.body, main_status=200)

        with TemporaryDirectory() as tmp:
            folder = Path(tmp)
            export = folder / "export.csv"
            with export.open("w", encoding="utf-8", newline="") as handle:
                csv.writer(handle).writerows([("url", "html"), (ARTICLE, article(SOURCE, OTHER))])
            out = folder / "audit"
            pages = LocalPages({SOURCE: "<article>Research findings</article>",
                                OTHER: "<article>Other findings</article>"})
            renderer = Browser()
            run(out, Options(inputs=[export], preview=True, render_js=True, max_browser=0, max_links=1,
                             max_recovery_requests=0), fetcher=pages)
            self.assertFalse(pages.calls)
            export.unlink()
            result = resume(out, fetcher=pages, renderer=renderer)
            self.assertEqual(result["pending_work"], {"articles": 0, "links": 1, "browser": 1})
            self.assertEqual(saved_status(out)["next_action"], "resume")
            states = {item["requested_url"]: item["javascript_state"] for item in report(out)["destinations"]}
            self.assertEqual(states, {SOURCE: "budget_pending", OTHER: "not_checked"})
            result = resume(out, max_links=2, max_browser=2, fetcher=pages, renderer=renderer)
            self.assertEqual(result["javascript_coverage"], {"rendered": 2})
            self.assertEqual(saved_status(out)["next_action"], "review-next")
            self.assertEqual(pages.calls, {SOURCE: 1, OTHER: 1})
            self.assertEqual(renderer.calls, {SOURCE: 1, OTHER: 1})
            self.assertEqual(resume(out, fetcher=LocalPages())["checked_destinations"], 2)

    def test_fragment_is_verified_against_saved_destination(self):
        destination = "https://new.example/report"
        pages = LocalPages({
            ARTICLE: article(SOURCE + "#tables", SOURCE + "#absent"),
            SOURCE: Response(SOURCE, destination, 200, "text/html", b'<article><h2 id="tables">Research findings</h2></article>',
                             history=[{"url": SOURCE, "to": destination, "status": 301}]),
        })
        class Review:
            totals = {}

            def review(self, references, destinations):
                return {i: {"state": "preserved", "article_quote": "Research findings",
                            "destination_quote": "Research findings"} for i in range(len(references))}

        with TemporaryDirectory() as tmp:
            out = Path(tmp) / "audit"
            run(out, Options(urls=[ARTICLE], max_recovery_requests=0), fetcher=pages, reviewer=Review())
            first, second = [ref["editorial_review"] for ref in report(out)["occurrences"]]
            self.assertEqual(first["action"]["url"], destination + "#tables")
            self.assertNotIn("url", second["action"])
            self.assertIn(("fragment", "not_established"),
                          {(item["kind"], item["confidence"]) for item in second["findings"]})
            csv_report = (out / "link-cinderella-results-full.csv").read_text(encoding="utf-8-sig")
            self.assertIn(SOURCE + "#absent", csv_report)
            self.assertEqual(report(out)["destinations"][0]["javascript_state"], "disabled")
