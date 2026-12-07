import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from zipfile import ZipFile

from link_cinderella.discovery import Inventory, read_input
from link_cinderella.net import Response
from link_cinderella.run import Options, run


PUBLICATION = "https://news.example/closed/article"
REFERENCE = "https://refs.example/report"
ARTICLE = f'<article><nav><a href="https://banner.example/promo">Promo</a></nav><p>See the <a href="{REFERENCE}">report</a>.</p></article>'


class ArchiveImportTest(unittest.TestCase):
    def scan(self, root, source, *, urls=None, archive_base="", checkpoint=False):
        requests = []
        live = "https://news.example/live/excel"

        class Client:
            def fetch(self, url, limit=2_000_000):
                requests.append(url)
                if url == live:
                    return Response(url, url, 200, "text/html", ARTICLE.encode())
                if url == REFERENCE:
                    return Response(url, url, 200, "text/html", b"<article>The referenced report.</article>")
                raise AssertionError(f"Unexpected network request: {url}")

        out = root / "run"
        run(out, Options(inputs=[source], urls=urls or [], archive_base=archive_base,
                         checkpoint_dir=(root / "checkpoint") if checkpoint else None, max_recovery_requests=0),
            fetcher=Client())
        return json.loads((out / "capture.json").read_bytes()), requests

    def assert_copy(self, output, requests, url=PUBLICATION):
        self.assertEqual(requests, [REFERENCE])
        article, = output["articles"]
        self.assertEqual((article["url"], article["state"], article["http_status"]), (url, "export_only", None))
        self.assertEqual(article["current_link_presence"], "not_established")
        self.assertEqual([entry["fetch_url"] for entry in output["occurrences"]], [REFERENCE])
        return article

    def test_html_folder_uses_canonical_and_resolves_relative_links_with_base(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "archives" / "2023"
            source.mkdir(parents=True)
            (source / "edition.html").write_text(
                f'<html><head><link rel="canonical" href="{PUBLICATION}">'
                '<base href="https://refs.example/"><meta property="article:published_time" content="2023-01-04">'
                f'</head><body>{ARTICLE.replace(REFERENCE, "report")}</body></html>', encoding="utf-8")
            report, requests = self.scan(root, source.parent, checkpoint=True)
            article = self.assert_copy(report, requests)
            self.assertEqual(article["date"], "2023-01-04")
            self.assertEqual(report["occurrences"][0]["published_at"], "2023-01-04")

    def test_zip_reads_nested_manifest_and_skips_non_html_files(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            archive = root / "archive.zip"
            with ZipFile(archive, "w") as writer:
                writer.writestr("editorial/pages/news.html", ARTICLE)
                writer.writestr("editorial/manifest.csv", f"file,url,date,captured_at\n"
                                f"pages/news.html,{PUBLICATION},2020-01-02,2026-11-19T07:00:00Z\n")
                writer.writestr("editorial/logo.png", b"unused")
            report, requests = self.scan(root, archive)
            article = self.assert_copy(report, requests)
            self.assertEqual(article["source_date"], "2026-11-19T07:00:00Z")
            self.assertEqual(report["occurrences"][0]["published_at"], "2020-01-02")
            self.assertFalse((root / "editorial").exists())

    def test_json_and_ghost_wrapper_supply_the_published_body(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "posts.json"
            source.write_text(json.dumps({"db": [{"data": {"posts": [
                {"status": "published", "slug": "post", "html": ARTICLE, "published_at": "2021-11-10"},
                {"status": "draft", "slug": "draft", "html": ARTICLE},
            ]}}]}), encoding="utf-8")
            report, requests = self.scan(root, source, archive_base="https://news.example/archive")
            article = self.assert_copy(report, requests, "https://news.example/archive/post/")
            self.assertEqual(article["date"], "2021-11-10")

    def test_json_collection_and_jsonl_accept_rendered_content(self):
        row = {"link": PUBLICATION, "content": {"rendered": ARTICLE}, "title": {"rendered": "Publication"}}
        for suffix, data in ((".json", {"items": [row]}), (".jsonl", row)):
            with self.subTest(suffix=suffix), TemporaryDirectory() as temp:
                root = Path(temp)
                source = root / ("publications" + suffix)
                source.write_text(json.dumps(data) + "\n", encoding="utf-8")
                report, requests = self.scan(root, source)
                article = self.assert_copy(report, requests)
                self.assertEqual(article["title"], "Publication")

    def test_xlsx_reads_article_sheet_and_route_urls_without_text_through_http(self):
        workbook = Path(__file__).parent / "fixtures" / "archive-import.xlsx"
        with TemporaryDirectory() as temp:
            report, requests = self.scan(Path(temp), workbook)
        self.assertEqual(requests, [REFERENCE, "https://news.example/live/excel"])
        self.assertEqual([article["state"] for article in report["articles"]], ["export_only", "live"])
        self.assertEqual(report["articles"][0]["source_date"], "2026-11-19T09:00:00")
        self.assertEqual(report["occurrences"][0]["published_at"], "2023-04-12")

    def test_single_html_can_use_explicit_url_when_metadata_is_missing(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            page = root / "article.html"
            page.write_text(ARTICLE, encoding="utf-8")
            report, requests = self.scan(root, page, urls=[PUBLICATION])
            self.assert_copy(report, requests)

    def test_archive_keeps_unknown_source_urls_and_unsafe_paths_out_of_inventory(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "not-identified.html"
            source.write_text(ARTICLE, encoding="utf-8")
            inventory = Inventory(25)
            read_input(source, inventory)
            self.assertFalse(inventory.articles)
            self.assertIn("manifest.csv", inventory.notes[0])
            archive = root / "escaped.zip"
            with ZipFile(archive, "w") as writer:
                writer.writestr("../out.html", ARTICLE)
            with self.assertRaisesRegex(ValueError, "relative path"):
                read_input(archive, inventory)
