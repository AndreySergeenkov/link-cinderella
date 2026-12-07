import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from bs4 import BeautifulSoup

from link_cinderella.agent_review import AssistantReview
from link_cinderella.continuation import resume
from link_cinderella.net import Fetcher, Response
from link_cinderella.review_pass import directory_evidence
from link_cinderella.run import Options, _finish, completed_run, review_saved, run, verified_report
from link_cinderella.semantic import SemanticReviewer
from link_cinderella.workflow import after_review_submission, saved_status

ARTICLE = "https://publisher.example/story"
TARGET = "https://seeds.example/"
DIRECTORY = "https://seeds.example/network"
TEXT = b"<main><h1>Hunger Network directory</h1><p>Browse verified food relief organizations.</p></main>"
CHANNEL_SOURCE = "https://seeds.example/blog/samuel-bennet-joins-the-seeds-project"
CHANNEL = "https://t.me/seeds_project"
CHANNEL_SEARCH = "https://t.me/s/seeds_project?q=Samuel"
CHANNEL_HTML = (f'<div data-post="seeds_project/2"><p>Samuel Bennet is mentioned again.</p></div>'
                f'<div data-post="seeds_project/1"><div class="tgme_widget_message_text">'
                f'<a href="{CHANNEL_SOURCE}">Samuel Bennet has joined the Seeds project as director.</a>'
                '</div></div>').encode()


class Capture:
    def fetch(self, url):
        if url == ARTICLE:
            body = (f'<article><p>Read the <a href="{TARGET}">Hunger Network</a> for a directory '
                    f'of food relief organizations.</p></article>').encode()
        else:
            body = (b"<title>Seeds project</title><main><h1>Welcome to Seeds</h1></main>"
                    b'<nav><a href="https://unrelated.example/network">Hunger Network</a>'
                    b'<a href="/account/network">Hunger Network</a><a href="/network">Find food help</a></nav>')
        return Response(url, url, 200, "text/html", body)


class ChannelCapture:
    def fetch(self, url):
        if url == ARTICLE:
            body = (f'<article><p>Samuel Bennet has joined the relief organization, the Seeds project '
                    f'<a href="{CHANNEL_SOURCE}">said</a> in its latest update.</p></article>').encode()
            return Response(url, url, 200, "text/html", body)
        body = b"<title>Seeds project channel</title><main><p>Public updates from our food relief project</p></main>"
        return Response(url, CHANNEL, 200, "text/html", body, history=[{"url": url, "to": CHANNEL, "status": 301}])


class ReviewSecondPassTest(TestCase):
    def test_guided_report_waits_for_the_issued_second_pass(self):
        with TemporaryDirectory() as temp:
            root = Path(temp) / "audit"
            run(root, Options(urls=[ARTICLE], capture_for_review=True, managed_workflow=True, guided_review=True,
                              require_review_receipts=True, max_recovery_requests=12, assistant_search=False),
                fetcher=ChannelCapture())
            review = AssistantReview(root)
            first = review.batch()
            draft = {"id": first["items"][0]["id"], "state": "replaced", "article_evidence_id": "a2",
                     "destination_evidence_id": "d1", "explanation": "The URL now opens the publisher's channel."}
            with patch.object(Fetcher, "fetch_related",
                              return_value=Response(CHANNEL_SEARCH, CHANNEL_SEARCH, 200, "text/html", CHANNEL_HTML)):
                pending = after_review_submission(root, review.submit([draft], batch_id=first["batch_id"]), review=review)
            self.assertEqual((pending["report_state"], pending["next_action"]), ("interim", "review-submit"))
            second = pending["next_batch"]
            item, = second["items"]
            self.assertEqual(item["pass"], 2)
            proof, = [key for key, scope in item["destination_evidence_scopes"].items() if scope == "channel_post"]
            verified = draft | {"pass": 2, "state": "citation_lost", "destination_evidence_id": proof,
                                "explanation": "The channel contains a separate announcement linking to the old post."}
            final = after_review_submission(root, review.submit([verified], batch_id=second["batch_id"]), review=review)
            self.assertEqual(final["report_state"], "final")
            self.assertEqual(final["summary"]["semantic_usage"]["second_pass_items"], 1)

    def test_verified_queue_survives_a_new_cli_process_and_old_captures_rebuild(self):
        from link_cinderella.artifacts import file_record, write_json
        from link_cinderella.mcp_server import _review_session
        with TemporaryDirectory() as temp:
            root = Path(temp) / "audit"
            run(root, Options(urls=[ARTICLE], capture_for_review=True), fetcher=ChannelCapture())
            with patch("link_cinderella.agent_review._queue", side_effect=AssertionError("Queue rebuilt")):
                expected = AssistantReview(root).batch()
                with _review_session(root) as session:
                    self.assertEqual(session.batch(), expected)

            manifest = completed_run(root)
            path = root / "capture.json"
            data = json.loads(path.read_bytes())
            data.pop("assistant_queue")
            write_json(path, data)
            with self.assertRaisesRegex(ValueError, "does not match"):
                with _review_session(root):
                    pass
            manifest["protected_files"][path.name] = file_record(path)
            write_json(root / "run.json", manifest)
            with _review_session(root) as fresh:
                self.assertEqual(fresh.batch(), expected)
            with patch("link_cinderella.agent_review._queue", side_effect=AssertionError("Legacy queue rebuilt twice")):
                with _review_session(root) as warm:
                    self.assertEqual(warm.batch(), expected)

    def test_second_pass_checks_channel_before_accepting_replacement(self):
        with TemporaryDirectory() as temp:
            root = Path(temp) / "audit"
            run(root, Options(urls=[ARTICLE], capture_for_review=True), fetcher=ChannelCapture())
            review = AssistantReview(root)
            packet, = review.batch()["items"]
            draft = {"id": packet["id"], "state": "replaced", "article_evidence_id": "a2",
                     "destination_evidence_id": "d1", "explanation": "Теперь открывается другой ресурс, канал."}
            with patch.object(Fetcher, "fetch_related",
                              return_value=Response(CHANNEL_SEARCH, CHANNEL_SEARCH, 200, "text/html", CHANNEL_HTML)) as fetch:
                self.assertEqual(review.submit([draft])["saved"][0]["state"], "second_pass")
                packet, = review.batch()["items"]
                proof, = [key for key, scope in packet["destination_evidence_scopes"].items()
                          if scope == "channel_post"]
                self.assertIn(f"{CHANNEL}/1", packet["destination_evidence"][proof])
                self.assertNotIn(f"{CHANNEL}/2", str(packet["destination_evidence"]))
                result = draft | {"pass": 2, "destination_evidence_id": proof,
                                  "explanation": "Общий канал проекта содержит отдельный анонс со ссылкой на старый пост."}
                self.assertTrue(review.submit([result | {"state": "preserved"}])["saved"][0]["retry"])
                self.assertTrue(review.submit([draft | {"pass": 2}])["saved"][0]["retry"])
                self.assertEqual(review.submit([result | {"state": "citation_lost"}])["remaining"], 0)
                fetch.assert_called_once()
                self.assertEqual(fetch.call_args.args[0], CHANNEL_SEARCH)
            self.assertEqual(review.finish()["semantic_states"], {"citation_lost": 1})

    def test_api_audit_sends_verified_channel_evidence_to_model(self):
        requests = []

        def api(url, payload=None, **kwargs):
            if payload is None:
                return {"data": [{"id": "fixture", "pricing": {"prompt": "0", "completion": "0"}}]}
            requests.extend(json.loads(payload["messages"][1]["content"]))
            packet, = requests
            proof, = [key for key, scope in packet["destination_evidence_scopes"].items()
                      if scope == "channel_post"]
            answer = {"id": packet["id"], "state": "citation_lost", "article_evidence_id": "a2",
                      "destination_evidence_id": proof, "explanation": "Открывается общий канал проекта."}
            return {"usage": {"cost": 0}, "choices": [{"message": {"content": json.dumps({"results": [answer]})}}]}

        with TemporaryDirectory() as temp, patch.dict("os.environ", {"OPENROUTER_API_KEY": "fixture"}), \
                patch("link_cinderella.semantic._http_json", side_effect=api), \
                patch.object(Fetcher, "fetch_related",
                             return_value=Response(CHANNEL_SEARCH, CHANNEL_SEARCH, 200, "text/html", CHANNEL_HTML)) as fetch:
            root = Path(temp) / "audit"
            summary = run(root, Options(urls=[ARTICLE], max_recovery_requests=1),
                          fetcher=ChannelCapture(), reviewer=SemanticReviewer("fixture"))
            self.assertEqual(summary["semantic_states"], {"citation_lost": 1})
            fetch.assert_called_once()
            record = verified_report(root, completed_run(root))["occurrences"][0]["second_pass"]["page"]
            self.assertTrue((root / record["evidence_file"]).is_file())
            checked = review_saved(root, Path(temp) / "checked", validation_only=True)
            self.assertEqual(checked["semantic_states"], {"citation_lost": 1})

    def test_assistant_search_uses_exact_indexed_url_before_publishing(self):
        class Blocked(Capture):
            def fetch(self, url):
                if url == TARGET:
                    return Response(url, url, 403, problem="access_challenge", access_provider="Cloudflare")
                return super().fetch(url)

        for from_saved in (False, True):
            with self.subTest(from_saved=from_saved), TemporaryDirectory() as temp:
                source, root = Path(temp) / "source", Path(temp) / "ready"
                if from_saved:
                    run(source, Options(urls=[ARTICLE], find_destination_search=False, assistant_search=False), fetcher=Blocked())
                    review_saved(source, root, assistant_search=True, capture_for_review=True)
                else:
                    run(root, Options(urls=[ARTICLE]), fetcher=Blocked())
                status = saved_status(root)
                self.assertEqual((status["state"], status["search_remaining"]), ("awaiting_search", 1))
                review = AssistantReview(root)
                self.assertEqual(review.batch()["search_items"], [{"target": TARGET}])
                with self.assertRaisesRegex(ValueError, "waiting for web search"):
                    review.finish()
                match = {"target": TARGET, "state": "matched", "title": "Hunger Network directory",
                         "snippet": "Find food relief organizations in the directory."}
                with self.assertRaisesRegex(ValueError, "The result URL"):
                    review.submit_search([match | {"url": DIRECTORY}])
                self.assertEqual(AssistantReview(root).submit_search([match | {"url": TARGET}])["search_remaining"], 0)
                self.assertEqual(saved_status(root)["state"], "ready_to_publish")
                review.finish()
                report = json.loads((review.final / "report.json").read_bytes())
                self.assertEqual(report["summary"]["destination_search"], {"matched": 1})
                self.assertEqual(report["occurrences"][0]["classification"]["material"], "not_established")
                self.assertIn("Assistant web search", (review.final / "link-cinderella-results-full.csv").read_text(encoding="utf-8-sig"))

    def test_assistant_search_preserves_other_urls_as_unverified_candidates(self):
        class Blocked(Capture):
            def fetch(self, url):
                if url == TARGET:
                    return Response(url, url, 403, problem="access_challenge", access_provider="Cloudflare")
                return super().fetch(url)

        with TemporaryDirectory() as temp:
            root = Path(temp) / "audit"
            run(root, Options(urls=[ARTICLE], assistant_search=True), fetcher=Blocked())
            review = AssistantReview(root)
            result = {"target": TARGET, "state": "no_exact_match", "candidates": [
                {"url": DIRECTORY, "title": "Hunger Network Directory"},
            ]}
            review.submit_search([result])
            review.finish()
            report = json.loads((review.final / "report.json").read_bytes())
            self.assertEqual(report["summary"]["search_candidate_destinations"], 1)
            self.assertEqual(report["occurrences"][0]["classification"]["material"], "not_established")
            search = report["destinations"][0]["destination_search"]
            self.assertEqual(search["candidates"][0]["url"], DIRECTORY)
            self.assertNotIn("result", search)

    def test_directory_proof_requires_visible_primary_content_and_separates_ads(self):
        links = "".join(f'<li><a href="/bonus/{i}">Casino bonus {i}</a></li>' for i in range(9))
        article = ("The original report explains how local volunteers match families with food relief "
                   "organizations, how recipients can get in touch, and where the program operates.")
        for body, expected in (
            (f"<main><ul>{links}</ul></main>", True),
            (f"<main><ul hidden>{links}</ul></main>", False),
            (f"<main><p>{article}</p><ul>{links}</ul></main>", False),
        ):
            with self.subTest(expected=expected, body=body[:36]):
                self.assertEqual(bool(directory_evidence(BeautifulSoup(body, "html.parser"))), expected)

    def test_legacy_uncertainty_uses_saved_evidence_before_network_and_stays_closed_after_review(self):
        class LegacyReviewer:
            totals = {}

            def review(self, references, destinations):
                return {0: {"state": "not_established", "reason": "Сведения о прежнем каталоге не подтверждены",
                            "model": "chat-assistant", "article_quote": "Hunger Network",
                            "destination_quote": "Seeds project"}}

        with TemporaryDirectory() as temp:
            source = Path(temp) / "old"
            with patch("link_cinderella.run.needs_material_recheck", return_value=False):
                run(source, Options(urls=[ARTICLE]), fetcher=Capture(), reviewer=LegacyReviewer())
            self.assertEqual(completed_run(source)["summary"]["semantic_queue"], 0)
            retry = Path(temp) / "retry"
            with patch.object(Fetcher, "fetch_related", side_effect=AssertionError("Expected local evidence first")):
                self.assertEqual(review_saved(source, retry, capture_for_review=True)["semantic_queue"], 1)
                packet, = AssistantReview(retry).batch()["items"]
                self.assertEqual(packet["pass"], 2)
                self.assertEqual(packet["first_pass_reason"], "Сведения о прежнем каталоге не подтверждены")
                self.assertNotIn("linked_page", packet)
                review = AssistantReview(retry)
                self.assertEqual(review.submit([{"id": 0, "pass": 2, "state": "citation_lost",
                                                "article_evidence_id": "a2", "destination_evidence_id": "d1",
                                                "explanation": "Цитируемый каталог не открывается по точной ссылке."}])["remaining"], 0)
                self.assertEqual(review.finish()["semantic_states"], {"citation_lost": 1})
                self.assertEqual(review_saved(review.final, Path(temp) / "done",
                                              capture_for_review=True)["semantic_queue"], 0)

    def test_saved_first_defers_linked_page_until_local_verdict_is_uncertain(self):
        class LegacyReviewer:
            totals = {}

            def review(self, references, destinations):
                return {0: {"state": "not_established", "reason": "Нужен каталог.",
                            "model": "chat-assistant", "article_quote": "Hunger Network",
                            "destination_quote": "Seeds project"}}

        with TemporaryDirectory() as temp:
            root = Path(temp) / "audit"
            run(root, Options(urls=[ARTICLE], capture_for_review=True), fetcher=Capture(), reviewer=LegacyReviewer())
            with patch.object(Fetcher, "fetch_related", return_value=Response(DIRECTORY, DIRECTORY, 200, "text/html", TEXT)) as fetch:
                review = AssistantReview(root)
                self.assertEqual(review.batch()["items"][0]["pass"], 2)
                fetch.assert_not_called()
                draft = {"id": 0, "pass": 2, "state": "not_established", "explanation": "Нужен каталог."}
                self.assertEqual(review.submit([draft])["saved"][0]["state"], "second_pass")
                packet, = AssistantReview(root).batch()["items"]
                self.assertEqual(packet["linked_page"]["url"], DIRECTORY)
                self.assertEqual(review.submit([draft])["remaining"], 0)
                fetch.assert_called_once()
                self.assertEqual(review.finish()["semantic_queue"], 0)

    def test_partial_collection_does_not_consume_the_pending_queue(self):
        with TemporaryDirectory() as temp:
            root = Path(temp) / "audit"
            def finish_without_budget(*args, **kwargs):
                return _finish(*args, **(kwargs | {"recovery_summary": None}))

            with patch("link_cinderella.run._finish", side_effect=finish_without_budget):
                run(root, Options(urls=[ARTICLE], capture_for_review=True), fetcher=Capture())
            status = saved_status(root)
            self.assertEqual((status["state"], status["next_action"]), ("awaiting_review", "review-next"))
            self.assertEqual(completed_run(root)["state"], "saved")
            self.assertFalse((root / "REPORT.md").exists())
            self.assertNotIn("report_path", status)
            review = AssistantReview(root)
            with self.assertRaises(ValueError):
                review.finish()
            summary = review.finish(partial=True)
            self.assertEqual(summary["semantic_queue"], 1)
            self.assertTrue((review.published / "COLLECTION.md").is_file())
            self.assertFalse((review.published / "REPORT.md").exists())
            self.assertNotEqual(review.published, review.final)
            self.assertEqual(AssistantReview(root).batch()["remaining"], 1)
            review.submit([{"id": 0, "state": "preserved", "explanation": "Источник подтверждён для теста",
                            "article_evidence_id": "a2", "destination_evidence_id": "d1"}])
            self.assertEqual(saved_status(root)["next_action"], "review-finish")
            self.assertNotIn("report_path", saved_status(root))
            review.finish()
            status = saved_status(root)
            self.assertEqual(status["state"], "complete")
            self.assertEqual(Path(status["report_path"]), review.final / "link-cinderella-results-full.csv")
            self.assertEqual(Path(status["short_report_path"]), review.final / "link-cinderella-results-short.csv")
            self.assertEqual(Path(status["summary_path"]), review.final / "REPORT.md")
            self.assertEqual(status["report_title"], "Link Cinderella audit results (full) for publisher.example")
            self.assertEqual(status["short_report_title"], "Link Cinderella audit results (short) for publisher.example")
            self.assertEqual(status["summary_title"], "Link Cinderella audit summary for publisher.example")
            self.assertTrue(Path(status["report_path"]).is_file())
            markdown = Path(status["summary_path"]).read_text(encoding="utf-8")
            self.assertIn(f"`{review.final / 'link-cinderella-results-full.csv'}`", markdown)
            self.assertIn(f"`{review.final / 'link-cinderella-results-short.csv'}`", markdown)
            self.assertIn(f"`{review.final / 'report.json'}`", markdown)

    def test_api_budget_stop_keeps_evidence_for_the_assistant(self):
        class BudgetLimitedReviewer:
            totals = {}

            def review(self, references, destinations):
                return {0: {"state": "not_established", "reason": "Лимит расходов на модель", "review_pending": True}}

        with TemporaryDirectory() as temp:
            root = Path(temp) / "audit"
            run(root, Options(urls=[ARTICLE], capture_for_review=True), fetcher=Capture(),
                reviewer=BudgetLimitedReviewer())
            status = saved_status(root)
            self.assertEqual((status["state"], status["review_remaining"]), ("awaiting_review", 1))
            self.assertNotIn("report_path", status)
            self.assertTrue(Path(status["collection_path"]).is_file())
            review = AssistantReview(root)
            self.assertEqual(review.batch()["remaining"], 1)
            review.submit([{"id": 0, "state": "preserved", "explanation": "Проверено в сохранённом ответе",
                            "article_evidence_id": "a2", "destination_evidence_id": "d1"}])
            review.finish()
            self.assertEqual(saved_status(root)["state"], "complete")

    def test_adds_one_linked_page_and_revalidates_its_evidence(self):
        with TemporaryDirectory() as temp:
            root = Path(temp) / "audit"
            run(root, Options(urls=[ARTICLE], capture_for_review=True), fetcher=Capture())
            review = AssistantReview(root)
            self.assertEqual(review.batch()["items"][0]["pass"], 1)
            draft = {"id": 0, "state": "not_established", "explanation": "Нужен каталог."}

            def related(client, url, limit):
                self.assertEqual(url, DIRECTORY)
                client.requests += 1
                client.received_bytes += len(TEXT)
                return Response(url, url, 200, "text/html", TEXT)

            with patch.object(Fetcher, "fetch_related", autospec=True, side_effect=related) as fetched:
                first = review.submit([draft])
                self.assertEqual(first["saved"][0]["state"], "second_pass")
                self.assertEqual(first["remaining"], 1)
                review = AssistantReview(root)
                self.assertEqual(review.submit([draft])["remaining"], 1)
                item, = review.batch()["items"]
                self.assertEqual(item["pass"], 2)
                self.assertEqual(item["linked_page"]["url"], DIRECTORY)
                proof = next(k for k, v in item["destination_evidence"].items() if "Browse verified" in v)
                result = {"id": 0, "pass": 2, "state": "replaced", "article_evidence_id": "a1",
                          "destination_evidence_id": proof, "explanation": "В каталоге есть источник."}
                self.assertTrue(review.submit([result])["saved"][0]["retry"])
                result["state"] = "preserved"
                self.assertTrue(review.submit([result])["saved"][0]["retry"])
                result.update(state="citation_lost", explanation="The landing page only contains the Seeds homepage.",
                              destination_evidence_id=next(k for k, v in item["destination_evidence"].items()
                                                           if "Welcome to Seeds" in v and k != proof))
                self.assertEqual(review.submit([result])["remaining"], 0)
                final = review.finish()
                self.assertEqual(fetched.call_count, 1)
            report = verified_report(review.final, completed_run(review.final))
            occurrence = report["occurrences"][0]
            self.assertEqual(occurrence["classification"]["material"], "citation_lost")
            self.assertEqual(occurrence["editorial_review"]["action"]["kind"], "replace_or_remove")
            self.assertTrue((review.final / occurrence["second_pass"]["page"]["evidence_file"]).is_file())
            self.assertEqual(final["semantic_states"], {"citation_lost": 1})
            self.assertEqual(final["semantic_usage"]["second_pass_items"], 1)
            checked = review_saved(review.final, Path(temp) / "checked", validation_only=True)
            self.assertEqual(checked["semantic_states"], {"citation_lost": 1})

    def test_followups_can_use_the_shared_request_and_data_allowance(self):
        def fetch_followup(client, url, limit):
            client.requests += 1
            client.received_bytes += 250_000
            return Response(url, url, 200, "text/html", TEXT)

        with TemporaryDirectory() as temp:
            root = Path(temp) / "audit"
            run(root, Options(urls=[ARTICLE], capture_for_review=True, max_recovery_requests=42), fetcher=Capture())
            review = AssistantReview(root)
            review.followups.mkdir(parents=True)
            with patch.object(Fetcher, "fetch_related", autospec=True, side_effect=fetch_followup) as fetched:
                for number in range(42):
                    result = review._related(f"{DIRECTORY}/{number}", "Directory", TARGET, f"{TARGET}{number}")
                    self.assertEqual(result["body"], TEXT)
                refused = review._related(f"{DIRECTORY}/42", "Directory", TARGET, f"{TARGET}42")
                self.assertTrue(refused["budget_exhausted"])
                cached = review._related(f"{DIRECTORY}/0", "Directory", TARGET, f"{TARGET}0")
                self.assertEqual(cached["body"], TEXT)
                self.assertEqual(fetched.call_count, 42)
            self.assertEqual(review.second_pass_usage(), {"requests": 42, "bytes": 10_500_000})

    def test_zero_network_budget_keeps_reason_and_finishes_without_an_operator(self):
        with TemporaryDirectory() as temp:
            root = Path(temp) / "audit"
            run(root, Options(urls=[ARTICLE], capture_for_review=True, max_recovery_requests=0), fetcher=Capture())
            review = AssistantReview(root)
            with patch.object(Fetcher, "fetch_related", side_effect=AssertionError("Unexpected download")):
                result = review.submit([{"id":0, "state":"not_established", "explanation":"Каталог не найден."}])
                self.assertEqual(result["remaining"], 0)
                review.finish()
            report = json.loads((review.final / "report.json").read_bytes())
            self.assertIn("follow-up network budget", report["occurrences"][0]["semantic"]["reason"])
            with patch.object(Fetcher, "fetch", side_effect=AssertionError("Unexpected primary download")):
                resume(root, max_recovery_requests=2)
                with patch.object(Fetcher, "fetch_related", return_value=Response(DIRECTORY, DIRECTORY, 200, "text/html", TEXT)) as again:
                    packet, = AssistantReview(root).batch()["items"]
                    self.assertEqual(packet["pass"], 2)
                    again.assert_called_once()
