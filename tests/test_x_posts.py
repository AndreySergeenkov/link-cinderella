import csv
import gzip
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from link_cinderella.artifacts import SHORT_REPORT_CSV
from link_cinderella.agent_review import AssistantReview
from link_cinderella.html import parse_article
from link_cinderella.net import Fetcher, Response
from link_cinderella.recovery import deferred_hosts
from link_cinderella.run import Options, run
from link_cinderella.semantic import classify_review
from link_cinderella.x_posts import assess_post, check_public_embed, observe_tombstone, post_url, short_link_hop, verify_post


POST = "https://twitter.com/old_name/status/42"
FINAL = "https://x.com/new_name/status/42"
SHORT = "https://t.co/short"


def observation(original=POST, final=FINAL, status=200, title=""):
    return {"requested_url": original, "final_url": final, "http_status": status, "title": title,
            "history": [{"url": original, "status": 301, "to": final}] if final != original else []}


def rich_embed(permalink=FINAL, *, author="new_name", quote="Text from X"):
    return json.dumps({"type": "rich", "url": FINAL, "author_name": "Test Author",
                       "author_url": "https://x.com/" + author,
                       "html": f'<blockquote class="twitter-tweet"><p>{quote}</p> Test Author '
                               f'<a href="{permalink}">date</a></blockquote>'}).encode()


class XPostTest(unittest.TestCase):
    def test_shortener_html_is_followed_and_recorded_as_http_200(self):
        destination = "https://x.com/author/status/123"
        script_url = json.dumps(destination).replace("/", "\\/")
        body = (f'<head><noscript><meta http-equiv="refresh" content="0;URL={destination}"></noscript></head>'
                f'<script>window.opener = null; location.replace({script_url})</script>').encode()
        def response(content):
            wire = Mock(status=200)
            wire.getheader.side_effect = lambda key, default=None: "text/html" if key == "Content-Type" else default
            wire.read.return_value = content
            return wire
        with patch.object(Fetcher, "_open") as opened:
            opened.return_value.getresponse.side_effect = [response(body), response(b"<title>Real post</title>")]
            fetched = Fetcher(interval=0, max_attempts=1).fetch(SHORT)
        self.assertEqual((fetched.requested_url, fetched.final_url, fetched.body), (SHORT, destination, b"<title>Real post</title>"))
        self.assertEqual(fetched.history[0]["status"], 200)
        self.assertEqual(fetched.history[0]["kind"], "short_link_html")
        self.assertEqual(post_url({"requested_url": SHORT, "final_url": destination, "history": fetched.history}), destination)
        for url, markup in [(FINAL, body), (SHORT, body.replace(b"0;URL", b"1;URL")),
                            (SHORT, body.replace(b"0;URL=https://x.com", b"0;URL=https://news.example")),
                            (SHORT, body.replace(b"window.opener = null;", b"if(condition)"))]:
            self.assertIsNone(short_link_hop(Response(url, url, 200, "text/html", markup)))

    def test_recognizes_only_post_paths_and_observed_short_links(self):
        for url in [FINAL, POST + "?s=21", "https://mobile.twitter.com/i/web/status/42",
                    "https://x.com/i/status/42", FINAL + "/photo/1"]:
            self.assertEqual(assess_post(observation(url, url))["id"], "42")
        for url in ["https://x.com/new_name", "https://x.com/hashtag/news", "https://x.com/intent/tweet?url="+POST,
                    FINAL.replace("x.com", "x.com.example.org"), FINAL.replace("x.com", "user@x.com"),
                    FINAL + "/analytics", "https://x.com/search?q=" + POST, "https://[invalid"]:
            self.assertIsNone(assess_post(observation(url, url)))
        self.assertEqual(post_url(observation(SHORT)), FINAL)
        self.assertFalse(post_url(observation(SHORT) | {"history": []}))
        self.assertFalse(post_url(observation(SHORT) | {"transport_verified": False}))
        external = "https://news.example.org/story"
        self.assertFalse(post_url(observation(SHORT, external)))
        self.assertFalse(post_url(observation(SHORT) | {"browser": {"final_url": external, "main_status": 200}}))
        changed = observation(SHORT, FINAL, title='Other author on X: "Another post" / X')
        changed["history"].append({"url": FINAL, "status": 302, "to": FINAL+"1"})
        changed["final_url"] = FINAL+"1"
        self.assertEqual(assess_post(changed)["id"], "42")
        self.assertEqual(assess_post(changed)["state"], "unverified")

    def test_requires_matching_id_and_text_or_explicit_loss(self):
        title = 'Test Author on X: "Working link" / X'
        ok = observation(title=title)
        self.assertEqual(assess_post(ok)["quote"], "Working link")
        for obs in [observation(title="Post / X"), observation(final=FINAL+"1", title=title),
                    observation(final="https://x.com/i/flow/login", title=title),
                    observation(status=403, title=title), observation(status=429, title=title),
                    observation(status=404), ok | {"transport_verified": False},
                    ok | {"fetch_problem": "access_challenge"}]:
            self.assertEqual(assess_post(obs)["state"], "unverified")
        self.assertEqual(assess_post(observation(status=410))["state"], "missing")
        for restricted in ("protected", "suspended"):
            case = observation(title="Post / X") | {"excerpt": f"Post Conversation This post is from a {restricted} account."}
            post = verify_post(case, None, None)
            self.assertEqual((post["state"], post["restriction"]), ("unverified", restricted))
        for body, state in [
            ('<main><div data-testid="tombstone">This Post was deleted by its author.</div></main>', "missing"),
            ('<main><article><div data-testid="tombstone">This Post was deleted.</div></article></main>', "unverified"),
            ('<main><div data-testid="emptyState">This content may be private or deleted.</div></main>', "unverified")]:
            case = observation()
            observe_tombstone(case, body.encode(), "http")
            self.assertEqual(assess_post(case)["state"], state)

    def test_oembed_checks_author_text_and_outer_permalink(self):
        class Embed:
            def fetch(self, url, limit):
                self.endpoint = url
                return Response(url, self.final or url, self.status, "application/json", self.body)
        client = Embed()
        with TemporaryDirectory() as tmp:
            for body, status, final, state in [
                (rich_embed(), 200, "", "available"), (rich_embed(FINAL+"1"), 200, "", "unverified"),
                (rich_embed(FINAL+"1", quote=f'<a href="{FINAL}">quoted post</a>'), 200, "", "unverified"),
                (rich_embed(author="wrong"), 200, "", "unverified"), (rich_embed(quote=""), 200, "", "unverified"),
                (rich_embed(), 200, "https://unrelated.example/oembed", "unverified"),
                (b"not JSON", 200, "", "unverified"), (b"", 404, "", "unverified")]:
                case = observation(final="https://x.com/i/flow/login")
                client.body, client.status, client.final = body, status, final
                check_public_embed(case, client, Path(tmp))
                self.assertEqual(assess_post(case)["state"], state)
                self.assertEqual(parse_qs(urlsplit(client.endpoint).query)["url"], ["https://x.com/i/status/42"])
                if state == "available":
                    proof = case["metadata_sources"][0]
                    self.assertEqual(gzip.decompress((Path(tmp)/Path(proof["evidence"]).name).read_bytes()), body)
                else:
                    self.assertNotIn("metadata_sources", case)
            for case in [observation(status=403), observation(status=429), observation(final=FINAL+"1"),
                         observation() | {"fetch_problem": "deferred"}]:
                check_public_embed(case, None, Path(tmp))
                self.assertNotIn("x_oembed_check", case)

    def test_embedded_article_preserves_all_links_and_their_source_context(self):
        body = f'<article><blockquote class="twitter-tweet"><p>Text <a href="{SHORT}">photo</a></p>Author ' \
               f'<a href="{FINAL}">date</a></blockquote></article>'
        _, _, refs = parse_article(body, "https://news.example/story", exported=True)
        self.assertEqual([r.fetch_url for r in refs], [SHORT, FINAL])
        self.assertTrue(all("Author" in r.context for r in refs))
        self.assertEqual(assess_post(observation() | {"excerpt": refs[0].context})["state"], "unverified")

    def test_public_embed_can_confirm_an_id_from_an_old_http_link_during_a_local_network_pause(self):
        class Embed:
            def fetch(self, url, limit):
                return Response(url, url, 200, "application/json", rich_embed())

        old = POST.replace("https:", "http:")
        case = observation(old, old, None) | {"fetch_problem": "deferred", "pause_reason": "transient_error",
                                              "transport_verified": False}
        with TemporaryDirectory() as tmp:
            check_public_embed(case, Embed(), Path(tmp))
        case["x_post"] = assess_post(case)
        self.assertEqual(case["x_post"]["state"], "available")
        self.assertEqual(case["x_post"]["source"], "oembed")
        self.assertIsNone(case["http_status"])
        self.assertEqual(deferred_hosts([case], {}), {})

    def test_scan_reports_deterministic_outcome_and_external_short_link(self):
        article = "https://news.example/story"
        external = "https://source.example/research"
        post_short = "https://t.co/post"
        urls = [POST, post_short, SHORT, POST]

        class Network(Fetcher):
            def fetch(self, url, limit=2_000_000):
                if url == article:
                    anchors = "".join(f'<p>Reference <a href="{u}">source</a></p>' for u in urls)
                    return Response(url, url, 200, "text/html", f"<article>{anchors}</article>".encode())
                if url in {SHORT, post_short, POST}:
                    final = external if url == SHORT else FINAL
                    return Response(url, final, 410 if url == SHORT else 200, "text/html", b"<title>Research archive</title>",
                                    history=[{"url": url, "status": 301, "to": final}])
                if url.startswith("https://publish.x.com/oembed?"):
                    return Response(url, url, 200, "application/json", rich_embed())
                raise AssertionError(url)

        with TemporaryDirectory() as tmp:
            root = Path(tmp)/"audit"
            run(root, Options(urls=[article], http_workers=1, max_recovery_requests=0,
                              capture_for_review=True, assistant_search=True), fetcher=Network())
            review = AssistantReview(root)
            self.assertFalse(review.items)
            review.finish()
            report = json.loads((review.final/"report.json").read_bytes())
            dest = {d["requested_url"]: d for d in report["destinations"]}
            refs = report["occurrences"]
            self.assertEqual([r["fetch_url"] for r in refs], urls)
            for ref in refs:
                if ref["fetch_url"] == SHORT:
                    self.assertNotIn("x_post_status", ref["classification"])
                    self.assertEqual(ref["editorial_review"]["destination_url"], external)
                    continue
                self.assertEqual(ref["classification"]["x_post_status"], "available")
                self.assertEqual(ref["classification"]["route"], "same_platform")
                self.assertNotIn("review_pending", ref)
                self.assertNotIn("substitution", ref["editorial_review"])
                self.assertNotIn("destination_search", dest[ref["fetch_url"]])
                self.assertEqual(ref["editorial_review"]["destination_url"], FINAL)
            old = refs[0] | {"review_complete": True, "semantic": {"state": "replaced", "model": "old"}}
            candidates, rules = classify_review([old], dest)
            self.assertFalse(candidates)
            self.assertEqual(rules[0]["state"], "preserved")
            with (review.final/SHORT_REPORT_CSV).open(encoding="utf-8-sig", newline="") as handle:
                self.assertEqual(sum(row["conclusion"] == "X post available" for row in csv.DictReader(handle)), 3)
