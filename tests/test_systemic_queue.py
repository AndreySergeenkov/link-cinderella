import csv
from datetime import datetime, timedelta, timezone
from io import BytesIO
import json
from link_cinderella.agent_review import AssistantReview
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from warcio.statusandheaders import StatusAndHeaders
from warcio.warcwriter import WARCWriter

from link_cinderella.common_crawl import CommonCrawl
from link_cinderella.editorial_report import editorial_review
from link_cinderella.evidence_search import rank_blocks
from link_cinderella.html import analyze_destination, parse_article
from link_cinderella.history import collect_recent_snapshots
from link_cinderella.net import Response
from link_cinderella.recovery import ArticleRecovery
from link_cinderella.run import Options, _refresh_observation, run
from link_cinderella.semantic import _build_review_item, review_candidates, validate_verdict


SITE = "https://news.example/press"
TARGET = "https://source.example/"


class SystemicQueueTest(unittest.TestCase):
    def test_flattened_cms_article_keeps_sources_and_excludes_card_and_ad(self):
        paragraphs = [
            'Journalists in London worked alongside forensic investigators for many months to find the original documents. '
            'The public records document when a cross-border cash transfer first appeared in the court files.',
            'The Swedish team studied the timing references. '
            'Their <a href="https://report.example/cases">report of the Swedish findings</a> includes a detailed chronology '
            'from the last quarter and clarifies why a series of transfers stood out during the initial investigation.',
            'Officials provided the committee with another set of records on the following Monday. '
            'Investigators said the documents would support a follow-up inquiry during the spring legislative session.',
            'After the public hearings, affected banks issued a statement that acknowledged the updated timeline and '
            'described changes to their internal checks. Financial regulators said the evidence review was continuing.',
        ]
        html = "<body>" + "".join(f"<p>{p}</p>" for p in paragraphs)
        html += '<p data-ad-slot="x"><a href="https://ads.example/">Buy sponsored electronics</a></p>'
        html += '<div role="main"><article><p><a href="https://card.example/">Read a different story</a></p></article></div>'
        _, _, links = parse_article(html, SITE, exported=True)
        self.assertEqual([link.fetch_url for link in links], ["https://report.example/cases"])

    def test_flattened_export_without_a_competing_region_keeps_editorial_lists(self):
        paragraphs = "<p>" + "A complete article paragraph discusses public records and court hearings. " * 12 + "</p>"
        items = '<li><a href="https://documents.example/report">Read the supporting documents</a></li>'
        html = "<body>" + paragraphs * 4 + "<ul>" + items + "</ul></body>"
        _, _, links = parse_article(html, SITE, exported=True)
        self.assertEqual([link.fetch_url for link in links], ["https://documents.example/report"])

    def test_abuse_warning_does_not_move_ahead_of_source_loss(self):
        neutral, risk = "https://article.example/", "https://landing.example/"
        lost = "https://publisher.example/articles/research"
        pages = {
            neutral: b"<html><title>Source</title><main><p>Regular news item and announcements.</p>"
                     b'<section data-ad-slot="a"><h2>Online casino</h2><p>Play casino slots today.</p></section></main></html>',
            risk: b"<html><title>The gaming network</title><main><h2>Our online casino</h2>"
                  b"<p>Play the casino slots or claim your sportsbook bonus. Try our weekly jackpot.</p></main></html>",
        }
        destinations = {url: analyze_destination(Response(url, url, 200, "text/html", body)) for url, body in pages.items()}
        homepage = "https://publisher.example/"
        destinations[lost] = analyze_destination(Response(
            lost, homepage, 200, "text/html", b"<title>Publisher homepage</title><p>Today's top stories.</p>",
            history=[{"url": lost, "status": 301, "to": homepage}]))
        for page in destinations.values():
            _refresh_observation(page)
        refs = [{"fetch_url": url, "anchor": "trading platform", "context": "The exchange opened."} for url in pages]
        refs.append({"fetch_url": lost, "anchor": "original findings", "context": "Read the original findings."})
        queued, _ = review_candidates(refs, destinations)
        self.assertEqual(list(queued), [2, 0, 1])
        self.assertIn("gambling_page_signals", {f["kind"] for f in destinations[risk]["findings"]})
        self.assertNotIn("gambling_page_signals", {f["kind"] for f in destinations[neutral]["findings"]})

    def test_report_keeps_redirect_proof_when_endpoint_is_blocked(self):
        final = "https://portal.example/malaysia/crypto-casinos/"
        route = [{"url": TARGET, "status": 301, "to": final}]
        observed = analyze_destination(Response(TARGET, final, 403, history=route, problem="access_challenge"))
        _refresh_observation(observed)
        answer = editorial_review({"fetch_url": TARGET, "semantic": {"state": "not_established"}}, observed)
        self.assertEqual(answer["action"]["kind"], "review_destination")
        self.assertIn(("route", "confirmed"), {(f["kind"], f["confidence"]) for f in answer["findings"]})
        self.assertIn(("material", "not_established"), {(f["kind"], f["confidence"]) for f in answer["findings"]})

    def test_casino_redirect_with_incompatible_original_role_is_listed_as_substitution(self):
        final = "https://portal.example/malaysia/crypto-casinos/"
        route = [{"url": TARGET, "status": 301, "to": final}]
        casino_story = "https://news.example/casino-story"
        education_story = (f'<article><p>Meet the <a href="{TARGET}">Bitcoin Embassy</a>, an education community.</p>'
                           f'<p>The <a href="{TARGET}">Embassy</a> opened this week.</p></article>')
        casino_text = f'<article><p>Our guide covers this <a href="{TARGET}">crypto casino</a>.</p></article>'

        class Capture:
            def fetch(self, url):
                if url == TARGET:
                    return Response(url, final, 403, history=route, problem="access_challenge")
                html = education_story if url == SITE else casino_text
                return Response(url, url, 200, "text/html", html.encode())

        with tempfile.TemporaryDirectory() as temp:
            out = Path(temp) / "report"
            summary = run(out, Options(urls=[SITE, casino_story], max_recovery_requests=0), fetcher=Capture())
            self.assertEqual(summary["substitution_addresses"], 1)
            self.assertEqual(summary["route_substitution_addresses"], 1)
            rows = json.loads((out / "capture.json").read_bytes())["occurrences"]
            reported = [row for row in rows if row["editorial_review"].get("substitution")]
            self.assertEqual([row["article_url"] for row in reported], [SITE, SITE])
            self.assertTrue(all(row["editorial_review"]["action"]["kind"] == "replace_or_remove" for row in reported))
            self.assertTrue(all(row["semantic"]["state"] == "not_established" for row in reported))
            review = AssistantReview(out)
            items = review.batch()["items"]
            if items:
                review.submit([{"id": item["id"], "state": "not_established", "explanation": "Роль этой ссылки требует подтверждения."}
                               for item in items])
            review.finish()
            markdown = (review.published / "REPORT.md").read_text(encoding="utf-8")
            self.assertIn("The audit found **2 replacements**.", markdown)
            with (review.published / "link-cinderella-results-full.csv").open(encoding="utf-8-sig", newline="") as handle:
                self.assertEqual([row["substitution_kind"] for row in csv.DictReader(handle)], ["route", "route", ""])

    def test_casino_identity_in_exact_destination_metadata_proves_route_substitution(self):
        final = "https://portal.example/landing"
        body = (b'<title>Example Crypto Casino</title><meta property="og:type" content="website">'
                b'<meta property="og:description" content="Slots and sportsbook at Example"><script src="/app.js"></script>')
        observed = analyze_destination(Response(TARGET, final, 200, "text/html", body,
                                                 history=[{"url": TARGET, "status": 301, "to": final}]))
        observed["raw_evidence"] = "evidence/captured.response.gz"
        _refresh_observation(observed)
        ref = {"fetch_url": TARGET, "context": "We use this mixing application to protect our privacy.",
               "semantic": {"state": "not_established"}}
        review = editorial_review(ref, observed)
        self.assertEqual(review["substitution"]["evidence"]["destination_identity"]["title"], "Example Crypto Casino")
        self.assertEqual(observed["availability"]["state"], "identity_only")
        shuffling = ref | {"context": "The platform has now processed 8,625 BCH shuffled outputs."}
        self.assertEqual(editorial_review(shuffling, observed)["substitution"]["kind"], "route")
        self.assertNotIn(0, review_candidates([shuffling], {TARGET: observed})[0])
        ambiguous = ref | {"anchor": "Project", "article_title": "Updates", "url": TARGET,
                           "context": "The project reported growth."}
        self.assertIn(0, review_candidates([ambiguous], {TARGET: observed})[0])
        result = validate_verdict(_build_review_item(0, ambiguous, observed),
                                  {"state": "preserved", "article_evidence_id": "a1", "destination_evidence_id": "d1",
                                   "explanation": "Проверка ограничений доказательств"}, "fixture")
        self.assertTrue(result["evidence_error"])
        for unusable in ({"http_status": 403}, {"transport_verified": False},
                         {"page_metadata": {"og:type": "article", "og:description": "Slots and sportsbook"}}):
            self.assertNotIn("substitution", editorial_review(ref, observed | unusable))
            self.assertNotIn(0, review_candidates([ambiguous], {TARGET: observed | unusable})[0])
        moved = observed | {"browser": {"main_status": 200, "final_url": "https://another.example/"}}
        self.assertNotIn(0, review_candidates([ambiguous], {TARGET: moved})[0])

    def test_assistant_search_queues_final_redirect_and_keeps_candidates_separate(self):
        final = "https://portal.example/landing"
        other = "https://other.example/landing"
        article = (f'<article><p>Use this <a href="{TARGET}">mixing application</a> to protect privacy. '
                   f'See the <a href="{other}">original report</a> for details.</p></article>').encode()

        class Capture:
            def fetch(self, url):
                if url == SITE:
                    return Response(url, url, 200, "text/html", article)
                destination = final if url == TARGET else url
                history = [{"url": url, "status": 301, "to": destination}] if destination != url else []
                return Response(url, destination, 403, history=history, problem="access_challenge")

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "audit"
            run(root, Options(urls=[SITE], assistant_search=True), fetcher=Capture())
            review = AssistantReview(root)
            self.assertEqual(review.batch()["search_items"], [{"target": final}, {"target": other}])
            match = {"state": "matched", "target": final, "url": final, "title": "Example Online Casino",
                     "snippet": "Play casino slots and find sportsbook bonuses."}
            candidates = {"state": "no_exact_match", "target": other, "candidates": [
                {"url": "https://publisher.example/reports/yearly", "title": "The original report"},
            ]}
            self.assertEqual(review.submit_search([match, candidates])["search_remaining"], 0)
            summary = review.finish()
            self.assertEqual(summary["destination_search"], {"matched": 1, "no_exact_match": 1})
            self.assertEqual(summary["search_candidate_destinations"], 1)
            self.assertEqual(summary["substitution_addresses"], 0)
            with (review.published / "link-cinderella-results-full.csv").open(encoding="utf-8-sig", newline="") as handle:
                rows = {row["url"]: row for row in csv.DictReader(handle)}
            self.assertEqual(rows[TARGET]["warning_types"], "search_substitution_indicated")
            self.assertEqual(rows[TARGET]["material_outcome"], "not_established")
            self.assertIn("Example Online Casino", rows[TARGET]["what_we_found"])
            self.assertEqual(rows[other]["search_candidate_urls"], "https://publisher.example/reports/yearly")
            self.assertEqual((rows[other]["access_outcome"], rows[other]["material_outcome"]),
                             ("access_restricted", "not_established"))

    def test_saved_provider_search_queue_no_longer_marks_recovery_pending(self):
        from link_cinderella.recovery import recovery_status

        self.assertEqual(recovery_status({"pending_recovery": {"search": 4}}),
                         {"state": "complete", "pending": 0})
        self.assertEqual(recovery_status({"pending_recovery": {"search": 4, "redirects": 1}})["work"],
                         {"redirects": 1})

    def test_exchange_root_redirect_to_own_claims_subdomain_is_listed_from_route(self):
        final = "https://claims.source.example/"
        body = b"<title>Exchange</title><p>You need to enable JavaScript to run this app.</p>"
        observed = analyze_destination(Response(TARGET, final, 200, "text/html", body,
                                                 history=[{"url": TARGET, "status": 301, "to": final}]))
        _refresh_observation(observed)
        ref = {"fetch_url": TARGET, "context": "The digital asset exchange held customer assets.",
               "semantic": {"state": "not_established"}}
        self.assertEqual(editorial_review(ref, observed)["substitution"]["kind"], "route")
        self.assertEqual(observed["availability"]["state"], "identity_only")
        claim_citation = ref | {"context": "The cryptocurrency exchange provides a customer claims portal."}
        self.assertNotIn("substitution", editorial_review(claim_citation, observed))

    def test_full_text_search_keeps_numbers_in_evidence(self):
        blocks = [{"kind": "text", "text": line} for line in (
            "Trading and related headlines", "Solana people read about markets", "Price market overview and comments",
            "Solana trading volume climbed 130.42% to $3.33 billion.",
        )]
        result = rank_blocks(blocks, "130.42% to $3.33 billion", "Solana trading", 1)
        self.assertEqual(result, blocks[-1:])

    def test_common_crawl_reads_only_indexed_byte_range_and_keeps_date(self):
        archived = "2026-11-20T12:00:00Z"
        stream = BytesIO()
        writer = WARCWriter(stream, gzip=True)
        http = StatusAndHeaders("200 OK", [("Content-Type", "text/html")], protocol="HTTP/1.1")
        record = writer.create_warc_record(TARGET, "response", payload=BytesIO(b"<p>Archived document</p>"),
                                           warc_headers_dict={"WARC-Date": archived}, http_headers=http)
        with record.raw_stream:
            writer.write_record(record)
        body = stream.getvalue()
        filename = "crawl-data/CC-MAIN-2026-43/segments/100.1/warc/example.warc.gz"
        row = {"url": TARGET, "timestamp": "20261120120000", "status": "200", "offset": 100, "length": len(body),
               "filename": filename}

        class ArchiveFetcher:
            def __init__(self):
                self.spans = []

            def fetch_common_crawl(self, url, limit, span):
                if url.endswith("collinfo.json"):
                    return Response(url, url, 200, body=b'[{"id":"CC-MAIN-2026-43"}]')
                if "-index?" in url:
                    return Response(url, url, 200, body=json.dumps(row).encode())
                self.spans.append((url, limit, span))
                return Response(url, url, 206, body=body,
                                response_headers={"Content-Range": f"bytes 100-{99 + len(body)}/999999"})

        with tempfile.TemporaryDirectory() as path:
            fetcher = ArchiveFetcher()
            recovery = ArticleRecovery(fetcher, Path(path) / "index.sqlite", max_requests=3, source_runs=[])
            result = CommonCrawl(recovery).find(TARGET, datetime(2026, 11, 10, tzinfo=timezone.utc))
            self.assertEqual(result["state"], "available", result)
            self.assertEqual(result["body"], b"<p>Archived document</p>")
            self.assertEqual(result["at"].isoformat(), "2026-11-20T12:00:00+00:00")
            self.assertEqual(fetcher.spans, [(f"https://data.commoncrawl.org/{filename}",
                                             len(body), (100, 99 + len(body)))])
            self.assertEqual(recovery.stats["fetch_calls"], 3)

    def test_recent_archive_is_kept_separately_from_failed_live_observation(self):
        observed = analyze_destination(Response(TARGET, TARGET, 403, problem="access_challenge"))
        _refresh_observation(observed)

        class Wayback:
            def fetch_archive(self, url, limit):
                return Response(url, url, 200, body=b'{"archived_snapshots":{}}')

        captured = datetime.now(timezone.utc) - timedelta(days=1)
        saved = {"state": "available", "at": captured, "body": b"<title>Old site</title><p>Archived article</p>",
                 "media_type": "text/html", "url": "https://data.commoncrawl.org/record.warc.gz",
                 "range": [1, 70], "collection": "CC-MAIN-2026-43"}
        with tempfile.TemporaryDirectory() as temp, patch.object(CommonCrawl, "find", return_value=saved):
            path = Path(temp)
            evidence = path / "evidence"
            evidence.mkdir()
            recovery = ArticleRecovery(Wayback(), path / "index.sqlite", max_requests=4, source_runs=[])
            collect_recent_snapshots({TARGET: observed}, recovery, evidence)
            record = observed["recent_snapshot"]["record"]
            self.assertEqual(record["provider"], "Common Crawl")
            self.assertEqual(record["at"], captured.isoformat())
            self.assertEqual(observed["availability"]["state"], "access_restricted")
            self.assertTrue((path / record["evidence_file"]).is_file())


if __name__ == "__main__":
    unittest.main()
