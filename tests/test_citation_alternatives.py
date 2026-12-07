import csv
import gzip
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from link_cinderella.agent_review import AssistantReview
from link_cinderella.destination_recovery import identified_source
from link_cinderella.recovery import operator_waiting
from link_cinderella.net import Fetcher, Response
from link_cinderella.pmc import ARTICLES, CONVERTER, EUTILS, _record_kind
from link_cinderella.run import Options, run


ARTICLE = "https://news.example/citation"
LEGACY = "https://www.pnas.org/content/112/49/15078.full"
WRONG_PAGE = "https://www.pnas.org/content/112/49/15084.full"
DOI = "10.1073/pnas.1518393112"
ABSTRACT = f"https://www.pnas.org/doi/abs/{DOI}"
CANONICAL = f"https://pnas.org/doi/full/{DOI}"
SHORT = "https://www.pnas.org/content/112/49/15078.short?rss=1"
PMC = ARTICLES + "PMC4679063/"


def pmc_xml(doi=DOI, section="body", pmcid="PMC4679063", *, embargo="no", pdf="yes"):
    paragraphs = ("<p>" + "Article paragraph with scientific observations. " * 4 + "</p>") * 2
    flags = {"pmc-status-live": "yes", "pmc-status-released": "yes", "pmc-status-embargo": embargo,
             "pmc-prop-legally-suppressed": "no", "pmc-prop-has-pdf": pdf}
    metadata = "".join(f"<custom-meta><meta-name>{key}</meta-name><meta-value>{value}</meta-value></custom-meta>"
                       for key, value in flags.items())
    return (f'<pmc-articleset><article><front><article-meta><article-id pub-id-type="doi">{doi}</article-id>'
            f'<article-id pub-id-type="pmcid">{pmcid}</article-id><custom-meta-group>{metadata}</custom-meta-group>'
            f'<abstract>{paragraphs}</abstract></article-meta></front><{section}>{paragraphs}</{section}>'
            '</article></pmc-articleset>').encode()


class Origin:
    def fetch(self, url):
        if url == ARTICLE:
            links = " ".join(f'<a href="{target}">a referenced study</a>' for target in (LEGACY, WRONG_PAGE, ABSTRACT, SHORT))
            return Response(url, url, 200, "text/html", f"<article><p>Read {links}.</p></article>".encode())
        if url == SHORT:
            return Response(url, url, problem="deferred", access_provider="Cloudflare", pause_reason="access_challenge")
        assert url in {LEGACY, WRONG_PAGE, ABSTRACT}, url
        return Response(url, url, 403, problem="access_challenge", access_provider="Cloudflare")


class Registry(Fetcher):
    section = "body"
    index_ids = ("4679063",)
    mapped_doi = DOI
    search_scope = "Body - All Words"

    def fetch(self, url, limit=2_000_000):
        self.requests += 1
        if url.startswith(CONVERTER + "?"):
            row = {"requested-id": DOI, "pmcid": "PMC4679063", "doi": self.mapped_doi}
            return Response(url, url, 200, "application/json", json.dumps({"status": "ok", "records": [row]}).encode())
        if url.startswith(EUTILS + "efetch.fcgi?"):
            return Response(url, url, 200, "text/xml", pmc_xml(section=self.section))
        if url.startswith(EUTILS + "esearch.fcgi?"):
            result = {"idlist": list(self.index_ids), "querytranslation": f"4679063[UID] AND study[{self.search_scope}]"}
            return Response(url, url, 200, "application/json", json.dumps({"esearchresult": result}).encode())
        assert url.startswith("https://api.crossref.org/works"), url
        work = {"DOI": DOI, "volume": "112", "issue": "49", "page": "15078-15083", "ISSN": ["0027-8424"],
                "type": "journal-article", "title": ["A published study"], "resource": {"primary": {"URL": CANONICAL}}}
        message = work if url.endswith(DOI) else {"items": [work | {"page": "15014-15015"}, work]}
        return Response(url, url, 200, "application/json", json.dumps({"message": message}).encode())


class CitationAlternativesTest(unittest.TestCase):
    def test_reports_matching_work_without_upgrading_original_access(self):
        with TemporaryDirectory() as temp:
            root = Path(temp) / "audit"
            registry = Registry()
            summary = run(root, Options(urls=[ARTICLE], capture_for_review=True),
                          fetcher=Origin(), recovery_fetcher=registry)
            self.assertEqual(summary["citation_alternatives"], 3)
            self.assertEqual(summary["verified_copy_destinations"], 3)
            self.assertEqual(registry.requests, 5)
            waiting = (root / "waiting/sources.txt").read_text().splitlines()
            self.assertEqual(waiting, [WRONG_PAGE])
            self.assertEqual(summary["pending_work"]["links"], 0)
            self.assertFalse(summary["deferred_hosts"])
            self.assertNotIn(PMC, waiting)
            review = AssistantReview(root)
            targets = review.batch()["search_items"]
            self.assertEqual(targets, [{"target": WRONG_PAGE}])
            review.submit_search([item | {"state": "unavailable", "reason": "No web search tool in this chat"}
                                  for item in targets])
            review.finish()
            with (review.published / "link-cinderella-results-full.csv").open(encoding="utf-8-sig", newline="") as handle:
                rows = {row["url"]: row for row in csv.DictReader(handle)}
            for url in (LEGACY, ABSTRACT, SHORT):
                with self.subTest(url=url):
                    row = rows[url]
                    self.assertEqual(row["observed_destination_url"], "" if url == SHORT else url)
                    self.assertEqual(row["alternative_material_url"], CANONICAL)
                    self.assertEqual((row["access_outcome"], row["material_outcome"]), ("access_restricted", "not_established"))
                    self.assertEqual(row["conclusion"], "Source identified (original link unverified)")
                    self.assertIn(DOI, row["what_we_found"])
                    self.assertEqual(row["verified_copy_url"], PMC)
                    self.assertIn(PMC, row["what_we_found"])
            self.assertEqual(rows[WRONG_PAGE]["alternative_material_url"], "")
            self.assertFalse(rows[WRONG_PAGE]["verified_copy_url"])
            self.assertFalse(rows[SHORT]["http_status"])
            report = json.loads((review.published / "report.json").read_bytes())
            self.assertEqual(report["summary"]["destination_search"], {"unavailable": len(targets)})
            record = next(d["verified_copy"] for d in report["destinations"] if d.get("verified_copy"))
            self.assertEqual(record["proof_kind"], "article_xml")
            self.assertEqual(gzip.decompress((review.published / record["evidence"]).read_bytes()), pmc_xml())
            summary_text = (review.published / "REPORT.md").read_text(encoding="utf8")
            self.assertIn(f"<{SHORT}> | Final page not fetched (Cloudflare)", summary_text)
            self.assertIn(f"<{LEGACY}> | HTTP 403 (Cloudflare)", summary_text)
            self.assertIn(PMC, summary_text)
            with (review.published / "link-cinderella-results-short.csv").open(encoding="utf-8-sig", newline="") as handle:
                self.assertEqual(sum(r["verified_copy_url"] == PMC for r in csv.DictReader(handle)), 3)

    def test_canonical_registry_match_closes_wait_but_unrelated_redirect_stays_open(self):
        class CanonicalOrigin(Origin):
            def fetch(self, url):
                if url == ARTICLE:
                    return Response(url, url, 200, "text/html",
                                    f'<article><p>Read <a href="{CANONICAL}">the study</a>.</p></article>'.encode())
                return Response(url, url, 403, problem="access_challenge")

        with TemporaryDirectory() as temp:
            root = Path(temp) / "audit"
            run(root, Options(urls=[ARTICLE], capture_for_review=True, max_recovery_requests=1),
                fetcher=CanonicalOrigin(), recovery_fetcher=Registry())
            review = AssistantReview(root)
            self.assertFalse(review.search_targets)
            review.finish()
            report = json.loads((review.published / "report.json").read_bytes())
            source, = report["destinations"]
            self.assertEqual(source["registry_citation"]["doi"], DOI)
            self.assertFalse(source.get("verified_copy"))
            self.assertTrue(identified_source(source))
            self.assertEqual(report["summary"]["waiting"]["sources"], 0)
            ref, = report["occurrences"]
            self.assertEqual(ref["editorial_review"]["action"]["kind"], "source_identified")
            self.assertTrue(ref["classification"]["source_identified"])
            source["final_url"] = "https://unrelated.example/"
            self.assertFalse(identified_source(source))
            self.assertEqual(operator_waiting([], [source], [ref])[1], [CANONICAL])

    def test_stub_abstract_references_or_different_work_never_verify_the_copy(self):
        url = EUTILS + "efetch.fcgi"
        for body in (b"<title>Just a moment</title>", pmc_xml(section="back", pdf="no"), pmc_xml(embargo="yes"),
                     pmc_xml(pmcid="PMC1"), pmc_xml(doi="10.1234/other")):
            with self.subTest(body=body[:80]):
                self.assertFalse(_record_kind(Response(url, url, 200, "text/xml", body), url, DOI, "PMC4679063"))
        for response in (Response(url, url, 403, "text/xml", pmc_xml()),
                         Response(url, "https://other.example/", 200, "text/xml", pmc_xml()),
                         Response(url, url, 200, "text/xml", pmc_xml(), truncated=True),
                         Response(url, url, 200, "text/xml", pmc_xml(), transport_verified=False)):
            self.assertFalse(_record_kind(response, url, DOI, "PMC4679063"))

    def test_released_pdf_requires_independent_body_index_evidence(self):
        for ids, scope, expected in [(("4679063",), "Body - All Words", 3), (("42",), "Body - All Words", 0),
                                     (("4679063",), "All Fields", 0)]:
            with self.subTest(ids=ids, scope=scope), TemporaryDirectory() as temp:
                root = Path(temp) / "audit"
                registry = Registry()
                registry.section, registry.index_ids = "back", ids
                registry.search_scope = scope
                summary = run(root, Options(urls=[ARTICLE], capture_for_review=True),
                              fetcher=Origin(), recovery_fetcher=registry)
                self.assertEqual((registry.requests, summary["verified_copy_destinations"]), (6, expected))
                report = json.loads((root / "capture.json").read_bytes())
                for d in report["destinations"]:
                    if copy := d.get("verified_copy"):
                        self.assertEqual(copy["proof_kind"], "released_and_indexed")
                        self.assertTrue((root / copy["body_index"]["evidence"]).is_file())

    def test_identifier_mapping_alone_cannot_substitute_a_different_doi(self):
        with TemporaryDirectory() as temp:
            registry = Registry()
            registry.mapped_doi = "10.1234/other"
            summary = run(Path(temp) / "audit", Options(urls=[ARTICLE], capture_for_review=True),
                          fetcher=Origin(), recovery_fetcher=registry)
            self.assertEqual((registry.requests, summary["verified_copy_destinations"]), (4, 0))

    def test_request_limit_keeps_registry_suggestion_without_verifying_a_body(self):
        with TemporaryDirectory() as temp:
            root = Path(temp) / "audit"
            registry = Registry()
            summary = run(root, Options(urls=[ARTICLE], capture_for_review=True, max_recovery_requests=4),
                          fetcher=Origin(), recovery_fetcher=registry)
            self.assertEqual((registry.requests, summary["verified_copy_destinations"]), (4, 0))
            self.assertEqual(summary["citation_alternatives"], 3)
            self.assertEqual((root / "waiting/sources.txt").read_text().splitlines(), [WRONG_PAGE])
            self.assertEqual(AssistantReview(root).batch()["search_items"], [{"target": WRONG_PAGE}])
