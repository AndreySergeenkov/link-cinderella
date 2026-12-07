import csv
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from link_cinderella.classification import classify_link, conclusion_label
from link_cinderella.destination_recovery import observed_destination_url
from link_cinderella.html import analyze_destination
from link_cinderella.net import Response
from link_cinderella.run import Options, run
from link_cinderella.semantic import _build_review_item, validate_saved_verdict, validate_verdict


ARTICLE = "https://news.example/article"
SALE = "https://project.example/"
BLOCKED = "https://publisher.example/report"
OLD = "https://old.example/report"
NEW = "https://new.example/report"
RISKY = "https://sources.example/report"
MISSING = "https://sources.example/missing"
LATEST_EDITION = "https://sources.example/figures"
TIMEOUT = "https://unavailable.example/report"
ADULT = "https://retired.example/story"
WITHOUT_EXTERNAL = "https://news.example/without-external-links"


class EditorialReportTest(unittest.TestCase):
    def test_first_pass_reports_numbered_article_and_named_blog_redirects(self):
        from link_cinderella.workflow import advance_audit

        numbered = "https://citygazette.archive.example/html/business/5734528_walletnews.html"
        front = "https://www.citygazette.example/"
        blog = "https://audiofield.example/blog/"
        gaming = "https://games.example/"
        moved = "https://other.example/photo/blog/"
        intact = "https://photo.example/blog/"
        body = (f'<article><p><a href="{numbered}">City Gazette on this</a> covered mobile wallets. '
                f'See the <a href="{blog}">AudioField blog</a> and the <a href="{moved}">photo blog</a>.</p></article>')
        overview = (b'<title>The City Gazette | Local News, Sports and Politics</title>'
                    b'<meta name="description" content="Local news, sports, business, politics and opinion for the city.">'
                    b'<main><h1>Local news</h1><p>Latest stories and local coverage from the newsroom.</p></main>')
        casino = (b'<title>Welcome to Game Club</title><meta property="og:type" content="website">'
                  b'<main><h1>Live Casino and Slots</h1><p>Play online slots with a daily jackpot and free spins. '
                  b'Our sportsbook offers betting odds on every game.</p></main>')
        photos = (b'<title>Photo Blog</title><meta property="og:type" content="article">'
                  b'<main><h1>Photo Blog</h1><p>The official blog of our photo sharing service.</p></main>')
        pages = {
            ARTICLE: Response(ARTICLE, ARTICLE, 200, "text/html", body.encode()),
            numbered: Response(numbered, front, 200, "text/html", overview,
                               history=[{"url": numbered, "to": front, "status": 301}]),
            blog: Response(blog, gaming, 200, "text/html", casino,
                           history=[{"url": blog, "to": gaming, "status": 301}]),
            moved: Response(moved, intact, 200, "text/html", photos,
                            history=[{"url": moved, "to": intact, "status": 301}]),
        }

        class Client:
            def fetch(self, url, limit=2_000_000):
                return pages[url]

        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "audit"
            run(root, Options(urls=[ARTICLE], staged_workflow=True, managed_workflow=True, guided_review=True,
                              capture_for_review=True, max_recovery_requests=0, assistant_search=False),
                fetcher=Client())
            pass_1 = advance_audit(root)
            with Path(pass_1["primary_report_path"]).open(encoding="utf-8-sig", newline="") as stream:
                rows = {row["url"]: row["conclusion"] for row in csv.DictReader(stream)}
        self.assertEqual(rows, {blog: "Replacement", numbered: "Cited material lost"})

    def test_bookmaker_offer_is_reported_for_a_replacement_but_not_for_an_intact_source(self):
        body = f'<article><p><a href="{OLD}">Health project</a> and <a href="{NEW}">Live sports</a></p></article>'
        stream = '<main><h1>Live sports</h1><p>Watch today’s football.</p><a href="https://operator.example/">CƯỢC 8XBET</a></main>'

        class Client:
            def fetch(self, url, limit=2_000_000):
                if url == ARTICLE:
                    return Response(url, url, 200, "text/html", body.encode())
                return Response(url, NEW, 200, "text/html", stream.encode(),
                                history=[{"url": OLD, "status": 301, "to": NEW}] if url == OLD else [])

        class Review:
            totals = {}

            def review(self, references, destinations):
                return {i: {"state": "replaced" if r["url"] == OLD else "preserved", "article_quote": r["anchor"],
                            "destination_quote": "Live sports", "reason": "The landing page offers live sports."}
                        for i, r in enumerate(references)}

        with TemporaryDirectory() as temp:
            out = Path(temp) / "report"
            run(out, Options(urls=[ARTICLE], max_recovery_requests=0), fetcher=Client(), reviewer=Review())
            for name in ("full", "short"):
                with (out / f"link-cinderella-results-{name}.csv").open(encoding="utf-8-sig", newline="") as src:
                    rows = {r["url"]: r for r in csv.DictReader(src)}
                self.assertIn("8XBET", rows[OLD]["what_we_found"])
                self.assertNotIn("8XBET", rows[NEW]["what_we_found"])
                if name == "full":
                    self.assertIn("sports_betting_promotion", rows[OLD]["warning_types"])
                    self.assertEqual(rows[NEW]["material_outcome"], "preserved")
            summary = (out / "REPORT.md").read_text(encoding="utf-8")
            self.assertIn("Bookmaker promotions (1)", summary)
            self.assertIn(f"Health project — {OLD}", summary)

    def test_report_preserves_independent_facts_and_recommends_actions(self):
        sale_page = "https://www.hugedomains.com/domain_profile.cfm?d=project.example"
        adult_page = "https://videos-porn.example/category/porn-video/"
        body = "<article><p>Source links " + " ".join(
            f'<a href="{url}">Citation</a>'
            for url in (SALE, BLOCKED, OLD, RISKY, MISSING, LATEST_EDITION, TIMEOUT, ADULT)) + "</p></article>"
        document = b"<main><h1>Original report</h1><p>The cited report.</p></main>"
        responses = {
            ARTICLE: Response(ARTICLE, ARTICLE, 200, "text/html", body.encode()),
            WITHOUT_EXTERNAL: Response(WITHOUT_EXTERNAL, WITHOUT_EXTERNAL, 200, "text/html",
                                       b'<article><p><a href="/article">Our article</a>.</p></article>'),
            SALE: Response(SALE, sale_page, 403, problem="access_challenge", access_provider="Cloudflare",
                           history=[{"url": SALE, "status": 302, "to": sale_page}]),
            BLOCKED: Response(BLOCKED, BLOCKED, 403),
            OLD: Response(OLD, NEW, 200, "text/html", document,
                          history=[{"url": OLD, "status": 301, "to": NEW}]),
            RISKY: Response(RISKY, RISKY, 200, "text/html", document +
                            b'<footer hidden><a href="https://games.example/">Casino</a></footer>'),
            MISSING: Response(MISSING, MISSING, 404, "text/html", b"<title>Page not found - Online Casino</title>"),
            LATEST_EDITION: Response(LATEST_EDITION, LATEST_EDITION, 200, "text/html",
                                     b"<main><h1>Figures</h1><p>Figures for 2025.</p></main>"),
            TIMEOUT: Response(TIMEOUT, TIMEOUT, problem="timeout", error="timeout"),
            ADULT: Response(ADULT, adult_page, 403, problem="access_challenge",
                            history=[{"url": ADULT, "status": 301, "to": adult_page}]),
        }

        class Client:
            def fetch(self, url, limit=2_000_000):
                return responses[url]

        class Review:
            totals = {}

            def review(self, references, destinations):
                outcomes = {
                    OLD: {"state": "preserved", "reason": "Цитируемый текст сохранился.",
                          "article_quote": "Citation", "destination_quote": "The cited report."},
                    LATEST_EDITION: {"state": "citation_lost", "reason": "Открываются цифры за 2025 год.",
                                     "article_quote": "Citation", "destination_quote": "Figures for 2025."},
                }
                outcomes[RISKY] = outcomes[OLD]
                return {index: outcomes[ref["fetch_url"]] for index, ref in enumerate(references)
                        if ref["fetch_url"] in outcomes}

        with TemporaryDirectory() as temp:
            out = Path(temp) / "report"
            run(out, Options(urls=[ARTICLE, WITHOUT_EXTERNAL], max_recovery_requests=0, assistant_search=False),
                fetcher=Client(), reviewer=Review())
            report = json.loads((out / "report.json").read_bytes())
            reviews = {ref["fetch_url"]: ref["editorial_review"] for ref in report["occurrences"]}
            classifications = {ref["fetch_url"]: ref["classification"] for ref in report["occurrences"]}
            self.assertEqual(reviews[SALE]["action"]["kind"], "replace_or_remove")
            self.assertEqual(reviews[BLOCKED]["action"]["kind"], "recheck")
            self.assertEqual([(item["kind"], item["confidence"]) for item in reviews[SALE]["findings"]],
                             [("route", "confirmed"), ("access", "confirmed"), ("material", "not_established")])
            self.assertEqual([item["confidence"] for item in reviews[BLOCKED]["findings"]],
                             ["confirmed", "not_established"])
            self.assertEqual(reviews[OLD]["action"]["url"], NEW)
            self.assertEqual(classifications[OLD]["route"], "different_domain")
            self.assertEqual(classifications[OLD]["material"], "preserved")
            self.assertEqual(classifications[OLD]["publisher"], "not_established")
            self.assertEqual(classifications[SALE]["access"], "domain_sale_redirect")
            self.assertEqual(classifications[BLOCKED]["material"], "not_established")
            self.assertEqual(classifications[RISKY]["warnings"], ["suspicious_insertions"])
            self.assertEqual(classifications[RISKY]["material"], "preserved")
            self.assertEqual(reviews[RISKY]["action"]["kind"], "review_destination")
            insertion = next(item for item in reviews[RISKY]["findings"] if item["kind"] == "environment")
            self.assertEqual(insertion["confidence"], "confirmed")
            self.assertEqual(insertion["label"], "Suspicious insertions on the page")
            self.assertNotIn("confidence", reviews[BLOCKED]["action"])
            with (out / "link-cinderella-results-full.csv").open(encoding="utf-8-sig", newline="") as stream:
                reader = csv.DictReader(stream)
                rows = {row["url"]: row for row in reader}
                self.assertEqual(reader.fieldnames[:6], ["article_url", "anchor", "url", "observed_destination_url",
                                                       "what_we_found", "conclusion"])
                self.assertNotIn("recommended_action", reader.fieldnames)
                self.assertNotIn("recommended_url", reader.fieldnames)
                self.assertNotIn("publisher_relation", reader.fieldnames)
            with (out / "link-cinderella-results-short.csv").open(encoding="utf-8-sig", newline="") as stream:
                short_reader = csv.DictReader(stream)
                self.assertEqual(short_reader.fieldnames, reader.fieldnames[:6])
                self.assertEqual(list(short_reader), [{key: row[key] for key in short_reader.fieldnames}
                                                      for row in rows.values()])
            row = rows[BLOCKED]
            self.assertIn("Confirmed — The final URL returned HTTP 403.", row["what_we_found"])
            self.assertIn("Undetermined — Availability of the cited material.", row["what_we_found"])
            self.assertEqual(row["conclusion"], "Access restricted")
            self.assertEqual(row["observed_destination_url"], BLOCKED)
            self.assertEqual(rows[SALE]["conclusion"], "Redirect to a domain sale listing")
            self.assertEqual(rows[SALE]["observed_destination_url"], sale_page)
            self.assertEqual(rows[TIMEOUT]["observed_destination_url"], "")
            self.assertIn(insertion["label"], rows[RISKY]["what_we_found"])
            self.assertEqual(rows[OLD]["route_outcome"], "different_domain")
            self.assertEqual(rows[OLD]["material_outcome"], "preserved")
            self.assertEqual(rows[OLD]["observed_destination_url"], NEW)
            self.assertEqual(rows[OLD]["conclusion"], rows[RISKY]["conclusion"])
            self.assertEqual(rows[MISSING]["conclusion"], "Address unavailable")
            self.assertEqual(rows[MISSING]["warning_types"], "gambling_content")
            self.assertIn("HTTP 404", rows[MISSING]["what_we_found"])
            self.assertIn("Signs of gambling content", rows[MISSING]["what_we_found"])
            self.assertEqual(rows[ADULT]["warning_types"], "adult_destination_address")
            self.assertIn("Signs of adult content in the destination URL", rows[ADULT]["what_we_found"])
            self.assertEqual(rows[LATEST_EDITION]["conclusion"], "Cited material lost")
            self.assertIn("Открываются цифры за 2025 год.", rows[LATEST_EDITION]["what_we_found"])
            markdown = (out / "REPORT.md").read_text(encoding="utf-8")
            self.assertTrue(markdown.startswith("# Link Cinderella audit summary for news.example\n"))
            self.assertIn("Support email — `andrey@sergeenkov.com`", markdown)
            self.assertIn("[Support Link Cinderella (optional donation)](https://sergeenkov.com/support/)", markdown)
            for label, csv_name in (("Main (short CSV)", "link-cinderella-fixes.csv"),
                                    ("Supplementary (extended CSV)", "link-cinderella-results-full.csv"),
                                    ("Compact export of all links (CSV)", "link-cinderella-results-short.csv")):
                self.assertIn(f"[{label}]({csv_name})", markdown)
                self.assertIn(f"`{out.resolve() / csv_name}`", markdown)
            self.assertIn(f"`{out.resolve() / 'report.json'}`", markdown)
            self.assertIn("1 link to an inaccessible page", markdown)
            self.assertIn("Read 2 articles. Found 8 outgoing editorial links in 1 article.", markdown)
            self.assertIn("denied access", markdown)
            self.assertIn("Ask your agent to recheck what these links open now.", markdown)
            self.assertNotIn("| Article and link |", markdown)
            self.assertNotIn("<br>", markdown)
            self.assertNotIn(NEW, markdown)
            self.assertIn("1 warning for suspicious insertions", markdown)
            self.assertIn("1 warning for signs of gambling content", markdown)
            self.assertIn("1 warning for signs of adult content", markdown)

    def test_destination_requires_current_evidence_and_preserves_fragment_scope(self):
        original = OLD + "#appendix"
        response = {"requested_url": OLD, "final_url": OLD, "http_status": 200,
                    "availability": {"state": "readable"}, "findings": []}
        self.assertEqual(observed_destination_url(response, original), original)
        redirect = {"url": OLD, "to": NEW, "status": 302, "fragment": "section-2"}
        deferred = response | {"final_url": NEW, "history": [redirect], "http_status": None,
                               "fetch_problem": "deferred"}
        self.assertEqual(observed_destination_url(deferred, original), NEW + "#section-2")
        browser = {"final_url": NEW + "#section-3", "main_status": 200}
        self.assertEqual(observed_destination_url(deferred | {"browser": browser}, original), browser["final_url"])
        shell = response | {"findings": [{"kind": "html_redirect"}]}
        self.assertEqual(observed_destination_url(shell, original), "")
        self.assertEqual(observed_destination_url(deferred | {"fetch_problem": "redirect_loop"}, original), "")

    def test_conclusion_uses_known_finding_without_upgrading_historical_evidence(self):
        blocked = {"material": "not_established", "route": "no_redirect_recorded",
                   "access": "access_restricted", "warnings": []}
        dated = {"material": "route_replacement", "at": "2026-10-31"}
        self.assertEqual(conclusion_label(blocked | {"dated": dated}), "Replacement at observation date")
        self.assertEqual(conclusion_label(blocked | {"access": "domain_parked"}), "Parked domain")
        self.assertEqual(conclusion_label(blocked | {"warnings": ["possible_phishing"]}), "Signs of phishing")
        self.assertEqual(conclusion_label(blocked | {"access": "readable"}), "Material status undetermined")

    def test_same_text_same_address_can_have_a_different_publisher(self):
        ref = {"article_title": "Funding news", "anchor": "Original report",
               "context": "The original report was published by Original News.",
               "url": OLD, "fetch_url": OLD}
        destination = analyze_destination(Response(
            OLD, OLD, 200, "text/html",
            b"<main><h1>Original report</h1><p>Published here by Archive Review.</p></main>"))
        item = _build_review_item(0, ref, destination)
        proof = next(key for key, value in item["destination_evidence"].items() if "Archive Review" in value)
        raw = {"state": "preserved", "article_evidence_id": "a2", "destination_evidence_id": proof,
               "explanation": "Цитируемый текст сохранился.",
               "publisher_relation": "different_publisher", "publisher_article_evidence_id": "a2",
               "publisher_destination_evidence_id": proof,
               "publisher_explanation": "Материал разместил Archive Review, исходным издателем был Original News."}
        result = validate_verdict(item, raw, "chat-assistant")
        self.assertEqual(result["publisher"]["relation"], "different_publisher")
        self.assertEqual(validate_saved_verdict(item, result)["publisher"], result["publisher"])
        classified = classify_link(ref | {"semantic": result, "editorial_review": {"findings": []}},
                                   destination | {"availability": {"state": "readable"}})
        self.assertEqual(classified["material"], "preserved")
        self.assertEqual(classified["route"], "no_redirect_recorded")
        self.assertEqual(classified["publisher"], "different_publisher")
        self.assertTrue(validate_verdict(item, raw | {"publisher_destination_evidence_id": "missing"},
                                         "chat-assistant")["evidence_error"])
