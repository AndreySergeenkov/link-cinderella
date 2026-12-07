from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
import gzip
import json
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from warcio.statusandheaders import StatusAndHeaders
from warcio.warcwriter import WARCWriter

from link_cinderella.net import Fetcher, Response
from link_cinderella.run import Options, run


ARTICLE = "https://news.example/audit"
TARGET = "https://example.us/"
PORTAL = "https://claims.example.com/"
ARCHIVE = "https://web.archive.org"
CASINO = "https://casino.example/crypto-casinos/"


class Origin:
    def fetch(self, url):
        if url == ARTICLE:
            body = f'<article><p>The <a href="{TARGET}">Example</a> cryptocurrency exchange opened.</p></article>'
            return Response(url, url, 200, "text/html", body.encode())
        assert url == TARGET, url
        return Response(url, url, 403, problem="access_challenge")


class Archive(Fetcher):
    def __init__(self, synthetic_redirect=False):
        super().__init__(interval=0, max_attempts=1)
        self.stamp = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(days=2)
        self.synthetic_redirect = synthetic_redirect
        self.calls = []

    def fetch_archive_capture(self, url, limit):
        self.calls.append(url)
        self.requests += 1
        stamp = self.stamp.strftime("%Y%m%d%H%M%S")
        if "/cdx/" in url:
            rows = [["timestamp", "original", "statuscode"], [stamp, TARGET.replace("https:", "http:"), "301"],
                    [stamp, TARGET, "301"]]
            return Response(url, url, 200, "application/json", json.dumps(rows).encode())
        headers = {"Memento-Datetime": format_datetime(self.stamp, usegmt=True), "X-Archive-Src": "example.warc.gz"}
        if url == f"{ARCHIVE}/web/{stamp}id_/{TARGET}":
            if self.synthetic_redirect:
                headers.clear()
            return Response(url, url, 301, response_headers=headers | {"Location": f"{ARCHIVE}/web/{stamp}id_/{PORTAL}"})
        assert url == f"{ARCHIVE}/web/{stamp}id_/{PORTAL}", url
        return Response(url, url, 200, "text/html", b"<title>Example</title>", response_headers=headers)

    def fetch_common_crawl(self, url, limit, span=None):
        self.requests += 1
        body = b'[{"id":"CC-MAIN-2026-43"}]' if url.endswith("/collinfo.json") else b""
        return Response(url, url, 200 if body else 404, "application/json", body)


class ArchiveRoutesTest(unittest.TestCase):
    def test_bounded_gzip_prefix_supplies_archived_title(self):
        from link_cinderella.archive_routes import HEAD_LIMIT, _save_identity

        html = b"<title>Example - Investor Relations</title>" + b"<p>text</p>" * HEAD_LIMIT
        packed_prefix = gzip.compress(html)[:-8]
        with TemporaryDirectory() as temp:
            result = {}
            _save_identity(result, packed_prefix, "text/html", {"url": PORTAL}, Path(temp))
            self.assertEqual(result["title"], "Example - Investor Relations")
            evidence = (Path(temp) / Path(result["raw_evidence"]).name).read_bytes()
            self.assertEqual(gzip.decompress(evidence), html[:HEAD_LIMIT])

    def test_requires_real_capture_and_keeps_live_access_status(self):
        for synthetic in (False, True):
            with self.subTest(synthetic=synthetic), TemporaryDirectory() as temp:
                out = Path(temp) / "run"
                archive = Archive(synthetic)
                summary = run(out, Options(urls=[ARTICLE], find_archived_redirects=True),
                              fetcher=Origin(), recovery_fetcher=archive)
                self.assertEqual(summary["substitution_addresses"], 0)
                self.assertEqual(summary["dated_route_substitution_addresses"], int(not synthetic))
                self.assertEqual(summary["archived_destination_routes"], {"no_record" if synthetic else "recorded": 1})
                report = json.loads((out / "capture.json").read_bytes())
                observation, = report["destinations"]
                self.assertEqual(observation["http_status"], 403)
                self.assertEqual(len(archive.calls), 2 if synthetic else 3)
                if not synthetic:
                    proof = report["occurrences"][0]["editorial_review"]["dated_substitution"]
                    self.assertEqual(proof["source"], "Wayback")
                    self.assertEqual(proof["evidence"]["to_url"], PORTAL)
                    self.assertEqual(proof["at"], archive.stamp.isoformat())
                    from link_cinderella.reuse import SavedCapture
                    saved = SavedCapture(out)
                    evidence = Path(temp) / "reused"
                    evidence.mkdir()
                    route = saved.archived_route(TARGET, evidence)
                    self.assertEqual(route, observation["archived_route"])
                    self.assertTrue((evidence / Path(route["record"]["raw_evidence"]).name).is_file())
                    self.assertIsNone(saved.archived_route(TARGET + "other", evidence))

    def test_warc_redirect_checks_original_url_and_reads_only_record_range(self):
        from link_cinderella.common_crawl import CommonCrawl
        from link_cinderella.recovery import ArticleRecovery

        stamp = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(days=2)
        filename = "crawl-data/CC-MAIN-2026-43/segments/123.1/warc/example.warc.gz"
        for original in (TARGET, TARGET.replace("https:", "http:")):
            with self.subTest(original=original), TemporaryDirectory() as temp:
                packed = BytesIO()
                writer = WARCWriter(packed, gzip=True)
                response = StatusAndHeaders("301 Moved Permanently", [("Location", CASINO)], protocol="HTTP/1.1")
                writer.write_record(writer.create_warc_record(original, "response", payload=BytesIO(),
                                    warc_headers_dict={"WARC-Date": stamp.isoformat()}, http_headers=response))
                data = packed.getvalue()
                end = 15 + len(data) - 1

                class Crawl(Fetcher):
                    def fetch_common_crawl(self, url, limit, span=None):
                        if url.endswith("/collinfo.json"):
                            return Response(url, url, 200, "application/json", b'[{"id":"CC-MAIN-2026-43"}]')
                        if "-index?" in url:
                            row = {"timestamp": stamp.strftime("%Y%m%d%H%M%S"), "url": TARGET, "status": "301",
                                   "filename": filename, "offset": "15", "length": str(len(data))}
                            return Response(url, url, 200, "application/json", json.dumps(row).encode())
                        assert span == (15, end) and limit == len(data)
                        return Response(url, url, 206, body=data, response_headers={"Content-Range": f"bytes 15-{end}/{end + 50}"})

                recovery = ArticleRecovery(Crawl(), Path(temp) / "cache.db", max_requests=5, source_runs=[])
                result = CommonCrawl(recovery).find(TARGET, stamp - timedelta(days=1), redirect=True)
                self.assertEqual(result["state"], "available" if original == TARGET else "unreadable")
                if original == TARGET:
                    self.assertEqual(result["target"], CASINO)
