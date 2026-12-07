from __future__ import annotations

import json
import tempfile
import unittest
from urllib.parse import parse_qs, urlsplit
from collections import Counter
from pathlib import Path
from unittest.mock import Mock, patch

from link_cinderella.discovery import Inventory, discover
from link_cinderella.html import analyze_destination, parse_article
from link_cinderella.net import Fetcher, Response, url_for_fetch
from link_cinderella.run import Options, cleanup, existing_archive, run


SOURCE = "https://news.example/one"
SECOND = "https://news.example/two"
DESTINATION = "https://references.example/topic?edition=2"
VISIBLE = b'<html><title>Original report</title><main>Original material</main><aside>Sponsored <a href="https://casino.example/">Online casino</a></aside></html>'
HIDDEN = b'<html><title>Original report</title><style>.extra { display: none }</style><main>Original material</main><footer class="extra"><a href="https://casino.example/">Online casino</a></footer></html>'


def html(url: str, body: bytes, *, status: int = 200, final: str = "") -> Response:
    return Response(url, final or url, status, "text/html", body)


class FixtureFetcher:
    def __init__(self, responses: dict[str, Response]):
        self.responses = responses
        self.requests: Counter[str] = Counter()

    def fetch(self, url: str, limit: int = 2_000_000) -> Response:
        self.requests[url] += 1
        return self.responses[url]


class AuditTest(unittest.TestCase):
    def test_text_blocks_are_combined_and_menu_is_excluded(self):
        source = f'''<div class="article-content-wrapper">
          <div class="document-body"><p>Statistics: <a href="{DESTINATION}#methods">methodology</a></p></div>
          <div class="document-body"><header><a href="https://ignored.example/a">menu</a></header>
          <p>Use the <a href="{DESTINATION}#results">results</a>.</p></div>
          </div>'''
        _, selector, refs = parse_article(source, SOURCE)
        self.assertEqual(selector, ".article-content-wrapper .document-body")
        self.assertEqual([r.anchor for r in refs], ["methodology", "results"])
        self.assertEqual({r.fetch_url for r in refs}, {DESTINATION})
        self.assertTrue(refs[0].url.endswith("#methods"))
        self.assertIn("Statistics:", refs[0].context)

    def test_only_article_attachments_and_body_links_survive_source_filter(self):
        source = '''<header><a download href="https://noise.example/global.pdf">Global</a></header>
          <article><header><a href="https://docs.example/report.pdf">Download PDF</a>
          <a href="https://noise.example/author">Author profile</a>
          <a href="https://noise.example/image-ad.pdf"><img src="banner.png"></a>
          <div aria-label="Advertisement"><a download href="https://noise.example/ad.pdf">Download</a></div>
          <a rel="sponsored" href="https://noise.example/paid.pdf">Download PDF</a></header>
          <div class="article__body [&amp;_.ad-wrapper]:hidden"><p>Use
          <a rel="sponsored" href="https://docs.example/citation">this source</a>.</p>
          <div class="ad_wrapper"><a href="https://noise.example/banner">Banner ad</a></div>
          <div data-ad-unit="right-rail"><a href="https://noise.example/native">Promotion</a></div>
          </div></article>
          <div class="template-content"><section class="cards-module"><div class="cards-grid">
          <a href="https://noise.example/extra-grid">Unrelated card</a></div></section></div>'''
        for exported in (False, True):
            with self.subTest(exported=exported):
                _, _, refs = parse_article(source, SOURCE, exported=exported)
                self.assertEqual([ref.fetch_url for ref in refs],
                                 ["https://docs.example/report.pdf", "https://docs.example/citation"])
                self.assertEqual(refs[1].rel, "sponsored")

    def test_directory_cards_are_the_primary_content_and_skip_promoted_cards(self):
        source = '''<div class="template-content"><section class="cards-module"><div class="cards-grid">
          <a href="https://partner.example/project"><article><h2>Research partner</h2></article></a>
          <a class="sponsored-card" href="https://noise.example/card">Ad card</a>
          <a href="https://noise.example/label"><article><small>Advertisement</small><p>Offer</p></article></a>
          <a rel="SPONSORED" href="https://noise.example/paid">Paid placement</a></div></section>
          <aside class="cards-module"><div class="cards-grid">
          <a href="https://noise.example/sidebar">Sidebar</a></div></aside></div>'''
        _, _, refs = parse_article(source, SOURCE)
        self.assertEqual([ref.fetch_url for ref in refs], ["https://partner.example/project"])

    def test_template_modules_include_editorial_prose_and_webinar_buttons(self):
        source = """<div class="template-content">
          <div class="hero-module"><div class="rich-text"><p>Our partner
          <a href="https://partner.example/research">Research partner</a>.</p></div></div>
          <div class="cards-module"><div class="cards-grid">
          <a href="https://reference.example/card">Source card</a></div></div>
          <div class="text-media-module"><div class="rich-text"><ul>
          <li><a href="https://reference.example/ranking">Independent ranking</a></li>
          </ul></div></div>
          <div class="cta-module"><div class="buttons">
          <a href="https://events.example/webinar">Register for the webinar</a>
          <a href="https://noise.example/sale" title="Links to an External Advertiser site">Ad</a></div></div>
          <div class="faq-module"><div class="faq-module__item--content">
          <p>See the <a href="https://reference.example/statistics">official statistics</a>.</p></div></div>
          <div class="related-articles"><div class="text-media-module">
          <div class="rich-text"><a href="https://noise.example/sidebar">Sidebar promotion</a></div></div></div>
          <footer><a href="https://noise.example/footer">Footer link</a></footer></div>"""
        for exported in (False, True):
            with self.subTest(exported=exported):
                _, _, refs = parse_article(source, SOURCE, exported=exported)
                self.assertEqual({ref.fetch_url for ref in refs}, {"https://partner.example/research",
                                 "https://reference.example/card", "https://reference.example/ranking",
                                 "https://events.example/webinar", "https://reference.example/statistics"})

    def test_full_export_uses_the_article_body_and_omits_layout_banners(self):
        source = '''<body><div class="banner-content"><a href="https://noise.example/install">Install</a></div>
          <article><div class="article-content-wrapper"><div class="document-body"><p>
          <a href="https://docs.example/citation">Named source</a></p></div></div></article>
          <div><a href="https://noise.example/related">Related content</a></div></body>'''
        _, selector, refs = parse_article(source, SOURCE, exported=True)
        self.assertEqual(selector, "CMS export")
        self.assertEqual([ref.fetch_url for ref in refs], ["https://docs.example/citation"])

    def test_generic_article_detection_prefers_main_over_other_article_elements(self):
        source = '''<article><a href="https://noise.example/teaser">Teaser</a></article>
          <main><article><a href="https://docs.example/citation">Named source</a></article></main>'''
        _, _, refs = parse_article(source, SOURCE)
        self.assertEqual([ref.fetch_url for ref in refs], ["https://docs.example/citation"])

    def test_govuk_news_uses_govspeak_body_without_layout_links(self):
        source = """<main><div class="gem-c-govspeak"><div class="govspeak">
          <p>See the <a href="https://commission.example/details">commission's decision</a>.</p>
          <p>Read the <a href="/government/news/another">earlier announcement</a>.</p></div></div>
          <div><a href="https://noise.example/share">Share</a></div></main>"""
        _, selector, refs = parse_article(source, "https://www.gov.uk/government/news/statement")
        self.assertEqual(selector, "main .gem-c-govspeak .govspeak")
        self.assertEqual([ref.fetch_url for ref in refs], ["https://commission.example/details"])

    def test_visible_ad_and_hidden_gambling_are_different(self):
        visible = analyze_destination(html(DESTINATION, VISIBLE))
        hidden = analyze_destination(html(DESTINATION, HIDDEN))
        self.assertEqual(visible["findings"], [])
        self.assertEqual(hidden["source_state"], "not_established")
        finding = hidden["findings"][0]
        self.assertEqual(finding["kind"], "hidden_gambling_links")
        self.assertIn("display: none", finding["evidence"][0]["hidden_by"])
        self.assertIn("casino.example", finding["evidence"][0]["html"])

    def test_responsive_menu_and_labelled_ads_are_not_hidden_insertions(self):
        page = b'''<title>Tools</title><style>.hidden {display:none}</style>
          <nav class="hidden md:block"><a href="https://casino.example/">Casino</a></nav>
          <nav><a href="https://casino.example/">Casino</a></nav>
          <div aria-label="Advertising"><a href="https://first.example/">Casino</a>
          <a href="https://second.example/">Casino</a><a href="https://third.example/">Casino</a></div>'''
        self.assertEqual(analyze_destination(html(DESTINATION, page))["findings"], [])

    def test_casino_links_around_preserved_content_are_reported(self):
        page = b'''<title>Blockchain explorer</title><main>Explorer</main><footer>
          <a href="https://first.example/">Best Casinos Not On Gamstop</a>
          <a href="https://second.example/">Casino Europei</a>
          <a href="https://third.example/">Online Casinos</a></footer>'''
        result = analyze_destination(html(DESTINATION, page))
        self.assertEqual(result["source_state"], "not_established")
        self.assertEqual(result["findings"][0]["kind"], "gambling_link_cluster")

    def test_only_a_form_request_is_a_phishing_signal(self):
        article = html(DESTINATION, b'<main>Never enter a seed phrase in a form.</main>')
        page = html(DESTINATION, b'<form><label for="q">Enter recovery phrase</label><textarea id="q"></textarea></form>')
        self.assertEqual(analyze_destination(article)["findings"], [])
        self.assertEqual(analyze_destination(page)["findings"][0]["kind"], "possible_phishing")

    def test_preflight_and_unavailable_are_not_semantic_approval(self):
        r = html(DESTINATION, b'<title>Just a moment...</title>')
        self.assertEqual(analyze_destination(r)["technical_state"], "unverified")
        r.status = 404
        self.assertEqual(analyze_destination(r)["source_state"], "unavailable")

    def test_access_interstitial_with_http_200_is_not_destination_content(self):
        r = html(DESTINATION, b'<meta http-equiv="refresh" content="5; url=/report?bm-verify=example">')
        r.response_headers = {"Server": "AkamaiGHost"}
        decision = analyze_destination(r)
        self.assertEqual(decision["technical_state"], "unverified")
        self.assertEqual(decision["access_provider"], "Akamai")
        self.assertEqual(decision["source_state"], "not_established")

    def test_editorial_index_keeps_internal_gambling_headings_after_first_article(self):
        r = html(DESTINATION, b'''<title>Former project</title>
            <article><h2>General technology news</h2><p>First neutral story.</p></article>
            <article><h2><a href="/a">How online casinos operate</a></h2></article>
            <article><h2><a href="/b">Casino payment systems</a></h2></article>
            <article><h2><a href="/c">Online gambling security</a></h2></article>''')
        observed = analyze_destination(r)
        self.assertNotIn("casino", observed["excerpt"].lower())
        self.assertIn("gambling_editorial_cluster", {finding["kind"] for finding in observed["findings"]})
        self.assertIn("Casino payment systems", {block["text"] for block in observed["blocks"]})

    def test_access_challenge_and_deferred_request_have_distinct_statuses(self):
        first = "https://news.example/first"
        second = "https://news.example/second"
        with patch.object(Fetcher, "_open") as opened:
            response = opened.return_value.getresponse.return_value
            response.status = 429
            headers = {"x-vercel-mitigated": "challenge", "Retry-After": "30"}
            response.getheader.side_effect = lambda name, default=None: headers.get(name, default)
            response.read.return_value = b"Vercel Security Checkpoint"
            fetcher = Fetcher()
            refused = fetcher.fetch(first)
            deferred = fetcher.fetch(second)
        self.assertEqual((refused.status, refused.problem), (429, "access_challenge"))
        self.assertEqual((deferred.status, deferred.problem, deferred.retry_after), (None, "deferred", "30 s"))
        self.assertEqual(opened.call_count, 1)

    def test_http_host_matches_own_url_at_each_redirect(self):
        first = "https://first.example:443/a"
        second = "https://second.example/b"
        with patch.object(Fetcher, "_open") as opened:
            connection = opened.return_value
            r1, r2 = Mock(status=301), Mock(status=200)
            r1.getheader.side_effect = lambda name, default=None: second if name == "Location" else default
            r2.getheader.side_effect = lambda name, default=None: default
            r2.read.return_value = b"ok"
            connection.getresponse.side_effect = [r1, r2]
            result = Fetcher().fetch(first)
        self.assertEqual((result.status, result.final_url), (200, second))
        self.assertEqual([call.kwargs["headers"]["Host"] for call in connection.request.call_args_list],
                         ["first.example", "second.example"])

    def test_repeated_403_challenges_pause_only_affected_host_and_are_reported(self):
        same = [f"https://protected.example/post/{n}" for n in range(6)]
        other = "https://open.example/article"
        with tempfile.TemporaryDirectory() as folder, patch.object(Fetcher, "_open") as opened:
            challenge = Mock(status=403)
            challenge.getheader.side_effect = lambda name, default=None: "challenge" if name == "cf-mitigated" else default
            challenge.read.return_value = b"Just a moment"
            good = Mock(status=200)
            good.getheader.side_effect = lambda name, default=None: default
            good.read.return_value = b"<article><p>A readable article.</p></article>"
            def connection(url):
                return Mock(getresponse=Mock(return_value=good if url == other else challenge))

            opened.side_effect = connection
            out = Path(folder) / "audit"
            summary = run(out, Options(urls=[*same, other], max_recovery_requests=0))
            report = (out / "COLLECTION.md").read_text(encoding="utf-8")
        access = summary["access_groups"][0]
        self.assertEqual((access["article_responses"], access["articles_deferred"]), (2, 4))
        self.assertEqual((access["host"], access["provider"]), ("protected.example", "Cloudflare"))
        self.assertEqual(opened.call_count, 3)
        self.assertEqual(summary["article_states"], {"unread": 6, "live": 1})
        self.assertIn("CSV or WXR export", report)
        self.assertIn("4 deferred", report)

    def test_public_wordpress_can_supply_the_exact_unread_article(self):
        cms = "https://cms.example/wp-json/wp/v2/posts"
        body = f'<p>Source <a href="{DESTINATION}">the study</a>.</p>'

        class Network:
            def fetch(self, url, limit=2_000_000):
                if url == SOURCE:
                    return Response(url, url, 403, "text/html")
                if url == DESTINATION:
                    return html(url, b"<title>The study</title>")
                if url.startswith(cms + "?"):
                    query = parse_qs(urlsplit(url).query)
                    rows = ([{"link": "https://news.example/different", "content": {"rendered": "<p>No match</p>"}},
                             {"link": SOURCE, "content": {"rendered": body}}] if "slug" in query else [])
                    return Response(url, url, 200, "application/json", json.dumps(rows).encode())
                raise AssertionError(url)

        with tempfile.TemporaryDirectory() as folder:
            out = Path(folder) / "audit"
            summary = run(out, Options(urls=[SOURCE], wp_api=cms), fetcher=Network(), recovery_fetcher=Network())
            article = json.loads((out / "capture.json").read_text(encoding="utf-8"))["articles"][0]
        self.assertEqual(summary["occurrences"], 1)
        self.assertEqual((article["state"], article["http_status"], article["content_origin"]),
                         ("export_only", 403, "public WordPress API"))

    def test_third_party_sitemap_entries_are_data_not_destination_requests(self):
        root = "https://news.example/"
        sitemap = root + "index.xml"
        child = root + "posts.xml"
        fetcher = FixtureFetcher({
            root + "robots.txt": Response(root, root, 200, "text/plain", f"Sitemap: {sitemap}\n".encode()),
            root: html(root, b"<title>News</title>"),
            sitemap: Response(sitemap, sitemap, 200, "application/xml", f"<sitemapindex><sitemap><loc>{child}</loc></sitemap></sitemapindex>".encode()),
            child: Response(child, child, 200, "application/xml", f"<urlset><url><loc>{SOURCE}</loc></url><url><loc>{DESTINATION}</loc></url></urlset>".encode()),
        })
        inventory = Inventory(10)
        self.assertEqual(discover(inventory, fetcher, site=root), "news.example")
        self.assertEqual(list(inventory.articles), [SOURCE])
        self.assertEqual(fetcher.requests[DESTINATION], 0)

    def test_fetcher_blocks_private_names_and_preserves_url_parts(self):
        self.assertEqual(url_for_fetch("HTTPS://Example.org/p?b=2&a=1#part"), "https://example.org/p?b=2&a=1")
        row = (2, 1, 6, "", ("127.0.0.1", 443))
        with patch("link_cinderella.net.socket.getaddrinfo", return_value=[row]), patch("link_cinderella.net.socket.create_connection") as connect:
            result = Fetcher().fetch("https://public-looking.example/")
            self.assertIn("Local or special-purpose", result.error)
            connect.assert_not_called()

    def test_repeat_occurrences_and_safe_cleanup(self):
        first = f'<article><p>One <a href="{DESTINATION}">report</a></p></article>'.encode()
        second = f'<article><p>Two <a href="{DESTINATION}">data</a></p></article>'.encode()
        fetcher = FixtureFetcher({SOURCE: html(SOURCE, first), SECOND: html(SECOND, second),
                                  DESTINATION: html(DESTINATION, HIDDEN)})
        with tempfile.TemporaryDirectory() as folder:
            out = Path(folder).resolve() / "completed"
            s = run(out, Options(urls=[SOURCE, SECOND]), fetcher=fetcher)
            self.assertEqual((s["archive_articles"], s["occurrences"], s["unique_destinations"]), (2, 2, 1))
            self.assertEqual(fetcher.requests[DESTINATION], 1)
            report = json.loads((out / "capture.json").read_text(encoding="utf-8"))
            proof = out / report["destinations"][0]["evidence_file"]
            snapshot = proof.read_bytes()
            self.assertEqual(len(json.loads(snapshot)["occurrences"]), 2)
            protected = {p: p.read_bytes() for p in [out / "COLLECTION.md", out / "capture.json", out / "collected-links.csv", *list((out / "evidence").glob("*"))]}
            self.assertGreater(cleanup(out, confirmed=False)["archive_bytes"], 0)
            proof.write_bytes(b"tampered")
            with self.assertRaisesRegex(ValueError, "evidence changed"):
                cleanup(out, confirmed=True)
            self.assertEqual(len(existing_archive(out)[0]), 2)
            proof.write_bytes(snapshot)
            cleaned = cleanup(out, confirmed=True)
            self.assertEqual(cleaned["deleted_files"], 2)
            self.assertEqual(cleaned["released_bytes"], s["archive_bytes"])
            self.assertEqual(existing_archive(out), ([], 0))
            self.assertTrue(all(p.read_bytes() == data for p, data in protected.items()))
            self.assertEqual(cleanup(out, confirmed=True)["deleted_files"], 0)


if __name__ == "__main__":
    unittest.main()
