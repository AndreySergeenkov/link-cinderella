from pathlib import Path
from tempfile import TemporaryDirectory
import json
import unittest

from link_cinderella.continuation import _preserve_reviews, resume
from link_cinderella.html import analyze_destination, sale_page
from link_cinderella.net import Fetcher, Response
from link_cinderella.run import Options, _refresh_observation, run
from link_cinderella.semantic import review_candidates


ARTICLE = "https://news.example/a"
TARGET = "https://example.com/"


class ReviewCoverageTest(unittest.TestCase):
    def test_direct_document_redirect_to_homepage_keeps_migrations_distinct(self):
        target = TARGET + "lessons/article/choosing-growth-investments/"

        class Origin:
            def __init__(self, title, fragment):
                self.title = title
                self.fragment = fragment

            def fetch(self, url):
                if url == ARTICLE:
                    body = f'<article><p>Read the original article <a href="{target}">Choosing Growth Investments</a>.</p></article>'
                    return Response(url, url, 200, "text/html", body.encode())
                hop = {"url": target, "to": TARGET, "status": 301}
                if self.fragment:
                    hop["fragment"] = "choosing-growth-investments"
                page = f"<title>{self.title}</title><main><h1>{self.title}</h1><p>Get started with a free class.</p></main>"
                return Response(url, TARGET, 200, "text/html", page.encode(), [hop])

        with TemporaryDirectory() as temp:
            for index, (title, fragment, expected) in enumerate((
                ("Investment School", False, 1), ("Choosing Growth Investments", False, 0),
                ("Investment School", True, 0),
            )):
                out = Path(temp) / str(index)
                summary = run(out, Options(urls=[ARTICLE]), fetcher=Origin(title, fragment))
                self.assertEqual(summary["direct_citation_loss_addresses"], expected)
                self.assertEqual(summary["semantic_queue"], 1 - expected)
                occurrence, = json.loads((out / "capture.json").read_bytes())["occurrences"]
                self.assertEqual(bool(occurrence["editorial_review"].get("citation_loss")), bool(expected))

    def test_named_event_link_to_periodical_is_compared_with_current_primary_role(self):
        class Origin:
            def __init__(self, headline):
                self.headline = headline

            def fetch(self, url):
                if url == ARTICLE:
                    body = f'<article><p>At <a href="{TARGET}">Example 2013</a>, I went to a publisher’s booth.</p></article>'
                else:
                    body = ('<title>Your technology magazine</title><meta property="og:type" content="website">'
                            '<meta name="description" content="Latest opinions from our technology magazine">'
                            f'<main><h1>{self.headline}</h1><p>Explore our coverage of technology.</p></main>')
                return Response(url, url, 200, "text/html", body.encode())

        with TemporaryDirectory() as temp:
            for i, (headline, expected) in enumerate((("Our technology desk", 1), ("Example 2013 Conference Schedule", 0))):
                out = Path(temp) / str(i)
                summary = run(out, Options(urls=[ARTICLE]), fetcher=Origin(headline))
                self.assertEqual(summary["substitution_addresses"], expected)
                self.assertEqual(summary["semantic_queue"], 1 - expected)

    def test_sports_homepage_is_confirmed_only_for_incompatible_editorial_context(self):
        class Origin:
            def __init__(self, context):
                self.context = context

            def fetch(self, url):
                if url == ARTICLE:
                    body = f'<article><p><a href="{TARGET}">Some report</a> {self.context}</p></article>'
                else:
                    body = ('<title>Watch live football</title><meta property="og:type" content="website">'
                            '<meta name="description" content="Watch live football with match schedules">'
                            '<main><h1>Live football matches</h1><p>Upcoming fixtures and times.</p></main>')
                return Response(url, url, 200, "text/html", body.encode())

        with TemporaryDirectory() as temp:
            for i, (context, expected) in enumerate((
                ("tracks changes in the cryptocurrency market.", 1),
                ("links to the football broadcast covering the cryptocurrency market sponsor.", 0),
            )):
                out = Path(temp) / str(i)
                summary = run(out, Options(urls=[ARTICLE]), fetcher=Origin(context))
                self.assertEqual(summary["substitution_addresses"], expected)
                self.assertEqual(summary["semantic_queue"], 1 - expected)

    def test_partial_review_keeps_unseen_results_pending_and_spreads_priority(self):
        friends = ["https://source.example/a", "https://source.example/b", "https://other.example/"]
        observations = {}
        refs = []
        for i, url in enumerate(friends):
            final = "https://product.example/" if i < 2 else "https://different.example/"
            decision = analyze_destination(Response(url, final, 200, "text/html",
                                                    b"<title>Managed AI employees</title><p>AI for office work.</p>"))
            _refresh_observation(decision)
            observations[url] = decision
            refs.append({"fetch_url": url, "context": "A decentralized blockchain network.", "review_complete": True,
                         "semantic": {"state": "not_established", "reason": "No verdict"}})
        _preserve_reviews(Path(), {"summary": {"semantic_enabled": True}, "occurrences": refs})
        self.assertTrue(all(not ref.get("review_complete") for ref in refs))
        candidates, _ = review_candidates(refs, observations)
        self.assertEqual(list(candidates), [0, 2, 1])

    def test_legacy_partial_report_preserves_proved_verdicts_only(self):
        accepted = {"review_pending": True, "semantic": {"state": "replaced", "reason": "Proof inspected",
                                                        "article_quote": "Expected service", "destination_quote": "Different service"}}
        failed = {"review_complete": True, "semantic": {"state": "not_established", "model": "test-model",
                                                         "reason": "OpenRouter: HTTP 503"}}
        _preserve_reviews(Path(), {"summary": {"semantic_enabled": True}, "occurrences": [accepted, failed]})
        self.assertTrue(accepted["review_complete"])
        self.assertFalse(accepted.get("review_pending"))
        self.assertFalse(failed.get("review_complete"))

    def test_sale_landers_require_the_listed_domain_and_offer(self):
        sale = sale_page(TARGET, "This domain is for sale - Marketplace", "THIS DOMAIN IS FOR SALE example.com Get price and details")
        self.assertEqual(sale["kind"], "sale")
        self.assertIsNone(sale_page(TARGET, "This domain is for sale - Marketplace",
                                     "THIS DOMAIN IS FOR SALE different.com Get price and details"))
        park = sale_page(TARGET, "example.com - a cool domain parked on Park.io", "Interested in this domain? Get in touch")
        self.assertEqual(park["kind"], "parking")
        self.assertIsNone(sale_page(TARGET, "example.com - a cool domain parked on Park.io", "First steps in web development"))

    def test_first_party_closure_notice_in_primary_text(self):
        notice = b"<p>We announce that Example Global has decided to wind down its operations.</p>"
        for url, markup, expected in (
            (TARGET, notice, "service_closed"),
            (TARGET, b'<meta property="og:type" content="article">' + notice, "readable"),
            (TARGET + 'story', notice, "readable"),
        ):
            decision = analyze_destination(Response(url, url, 200, "text/html", markup))
            _refresh_observation(decision)
            self.assertEqual(decision["availability"]["state"], expected)

    def test_resumes_literal_redirect_even_when_browser_is_disabled(self):
        lander = TARGET + "lander"
        listing = "https://forsale.godaddy.com/forsale/example.com"

        class Origin:
            def fetch(self, url):
                if url == ARTICLE:
                    body = f'<article><p>See the <a href="{TARGET}">service</a>.</p></article>'.encode()
                    return Response(url, url, 200, "text/html", body)
                return Response(url, url, 200, "text/html", b'<script>window.location.href="/lander"</script>')

        class NoOrigin:
            def fetch(self, url):
                raise AssertionError(f"Unexpected origin request {url}")

        class Recovery(Fetcher):
            def fetch(self, url, limit=2_000_000):
                if url != lander:
                    raise AssertionError(f"Unexpected recovery URL {url}")
                self.requests += 1
                return Response(url, listing, 403, history=[{"status": 307, "url": url, "to": listing}])

        with TemporaryDirectory() as temp:
            out = Path(temp) / "run"
            before = run(out, Options(urls=[ARTICLE], max_recovery_requests=0), fetcher=Origin())
            self.assertEqual(before["pending_client_redirects"], 1)
            after = resume(out, fetcher=NoOrigin(), recovery_fetcher=Recovery())
            self.assertEqual(after["pending_client_redirects"], 0)
            self.assertEqual(after["destination_availability"], {"domain_sale_redirect": 1})

    def test_literal_redirect_uses_recovery_budget_before_guessed_aliases(self):
        unavailable = "https://blocked.example/"
        lander = TARGET + "lander"
        listing = "https://forsale.godaddy.com/forsale/example.com"

        class Origin:
            def fetch(self, url):
                if url == ARTICLE:
                    body = (f'<article><p><a href="{unavailable}">timed out source</a> and '
                            f'<a href="{TARGET}">another service</a>.</p></article>').encode()
                    return Response(url, url, 200, "text/html", body)
                if url == unavailable:
                    return Response(url, url, problem="timeout")
                return Response(url, url, 200, "text/html", b'<script>window.location.href="/lander"</script>')

        class Recovery(Fetcher):
            def fetch(self, url, limit=2_000_000):
                if url != lander:
                    raise AssertionError(f"A guessed URL consumed the budget: {url}")
                self.requests += 1
                return Response(url, listing, 403, history=[{"status": 307, "url": url, "to": listing}])

        with TemporaryDirectory() as temp:
            s = run(Path(temp) / "run", Options(urls=[ARTICLE], max_recovery_requests=1),
                    fetcher=Origin(), recovery_fetcher=Recovery())
            self.assertEqual(s["destination_availability"], {"timeout": 1, "domain_sale_redirect": 1})
            self.assertEqual(s["pending_client_redirects"], 0)
