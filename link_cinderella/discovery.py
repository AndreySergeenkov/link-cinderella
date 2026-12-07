from __future__ import annotations

import csv
import json
from collections import deque
from dataclasses import dataclass, field
from datetime import date, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

from bs4 import BeautifulSoup
from defusedxml import ElementTree
from defusedxml.common import DefusedXmlException
from xml.etree.ElementTree import ParseError

from .net import Fetcher, same_site, site_host, url_for_fetch

INVENTORY_LIMIT = 10_000


def publication_day(value: str) -> str:
    try:
        return date.fromisoformat(value.strip()[:10]).isoformat()
    except ValueError:
        try:
            return parsedate_to_datetime(value).date().isoformat()
        except (ValueError, TypeError, OverflowError):
            return ""


@dataclass
class Article:
    url: str
    origins: list[str] = field(default_factory=list)
    title: str = ""
    date: str = ""
    html: str = ""
    prefer_export: bool = False
    captured_at: str = ""


@dataclass
class Inventory:
    limit: int
    articles: dict[str, Article] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)
    truncated: bool = False
    retain_overflow: bool = False
    date_from: str = ""
    date_to: str = ""
    undated: dict[str, Article] = field(default_factory=dict)
    discovery_capped: bool = False

    def add(self, raw: str, origin: str, *, title: str = "", date: str = "", html: str = "",
            prefer_export: bool = False, captured_at: str = "") -> None:
        try:
            url = url_for_fetch(raw)
        except ValueError:
            self.notes.append(f"{origin}: skipped an invalid URL: {raw[:160]}")
            return
        if self.date_from or self.date_to:
            if not publication_day(date) and html:
                from .html import published_date
                date = published_date(BeautifulSoup(html, "html.parser"))
            day = publication_day(date)
            if not day and url not in self.articles:
                if len(self.undated) >= INVENTORY_LIMIT and url not in self.undated:
                    self.discovery_capped = True
                    return
                article = self.undated.setdefault(url, Article(url))
                self._apply(article, origin, title, "", html, prefer_export, captured_at)
                return
            if day:
                if (self.date_from and day < self.date_from) or (self.date_to and day > self.date_to):
                    self.undated.pop(url, None)
                    return
        article = self.articles.get(url)
        if article is None:
            if len(self.articles) >= (INVENTORY_LIMIT if self.retain_overflow else self.limit):
                self.discovery_capped = self.retain_overflow
                self.truncated = True
                return
            article = self.articles[url] = self.undated.pop(url, Article(url))
            self.truncated = len(self.articles) > self.limit
        self._apply(article, origin, title, date, html, prefer_export, captured_at)

    @staticmethod
    def _apply(article: Article, origin: str, title: str, date: str, html: str,
               prefer_export: bool, captured_at: str) -> None:
        if origin not in article.origins:
            article.origins.append(origin)
        article.title = article.title or title
        article.date = article.date or date
        if html and (not article.html or prefer_export and not article.prefer_export):
            article.html = html
            article.prefer_export = prefer_export
            article.captured_at = captured_at


def read_input(path: Path, inventory: Inventory, archive_base: str = "", article_url: str = "") -> None:
    from .archive_import import FORMATS, read_archive_input

    origin = f"file {path.name}"
    if path.is_file() and path.stat().st_size > 100_000_000:
        raise ValueError(f"{path.name}: the file exceeds 100 MB. Split the export into smaller files")
    ext = path.suffix.lower()
    if path.is_dir() or ext in FORMATS:
        read_archive_input(path, inventory, archive_base, article_url)
        return
    if ext == ".xml":
        try:
            data = ElementTree.parse(path).getroot()
        except (ParseError, DefusedXmlException) as exc:
            raise ValueError(f"{path.name}: invalid XML: {exc}") from exc
        if data.findall("./channel/item/{*}status"):
            for item in data.findall("./channel/item"):
                if item.findtext("{*}status") != "publish":
                    continue
                kind = item.findtext("{*}post_type", "")
                if kind in {"attachment", "revision", "nav_menu_item", "page"}:
                    continue
                content = next((child.text or "" for child in item if child.tag.endswith("}encoded")
                                and "modules/content" in child.tag), "")
                date_value = item.findtext("{*}post_date", "") or item.findtext("{*}post_date_gmt", "")
                inventory.add(item.findtext("link", ""), origin, title=item.findtext("title", ""),
                              date=date_value if publication_day(date_value) else item.findtext("pubDate", ""),
                              html=content, prefer_export=bool(content))
        else:
            for url, date_value in publication_records(data):
                inventory.add(url, origin, date=date_value)
        return
    with path.open(encoding="utf-8-sig", newline="") as handle:
        if ext == ".csv":
            reader = csv.DictReader(handle)
            fields = {name.strip().lower(): name for name in (reader.fieldnames or [])}
            url_field = next((fields[name] for name in ("url", "article_url", "link") if name in fields), None)
            if url_field is None:
                raise ValueError(f"{path.name}: CSV requires a url, article_url, or link column")
            html_field = fields.get("html", fields.get("content_html", ""))
            for row in reader:
                if row.get(url_field):
                    body = row.get(html_field) or ""
                    inventory.add(row[url_field], origin, title=row.get(fields.get("title", "")) or "",
                                  date=row.get(fields.get("date", "")) or row.get(fields.get("published_at", "")) or "",
                                  html=body, prefer_export=bool(body),
                                  captured_at=row.get(fields.get("captured_at", "")) or "")
        elif ext == ".txt":
            for line in handle:
                line = line.strip()
                if line and not line.startswith("#"):
                    inventory.add(line, origin)
        else:
            raise ValueError(f"{path.name}: supported inputs are TXT, CSV, XML/WXR, HTML, HTML directories, ZIP, XLSX, JSON, and JSONL")


def local_name(name: str) -> str:
    return name.rsplit("}", 1)[-1]


def publication_records(node):
    kind = local_name(node.tag)
    if kind == "urlset":
        for entry in node.findall("./{*}url"):
            url = entry.findtext("{*}loc", "").strip()
            if url:
                yield url, entry.findtext("./{*}news/{*}publication_date", "")
    elif kind in {"rss", "RDF"}:
        for entry in node.findall(".//{*}item"):
            url = entry.findtext("{*}link", "").strip()
            if url:
                yield url, entry.findtext("{*}pubDate", "") or entry.findtext("{*}date", "")
    elif kind == "feed":
        for entry in node.findall("./{*}entry"):
            for link in entry.findall("{*}link"):
                if link.get("rel", "alternate") == "alternate" and link.get("href"):
                    yield link.get("href"), entry.findtext("{*}published", "")


def _walk_maps(urls: list[str], inventory: Inventory, fetcher: Fetcher, allowed_site: str = "") -> None:
    queue = deque(urls)
    walked: set[str] = set()
    while queue and len(walked) < 32:
        given = queue.popleft()
        try:
            url = url_for_fetch(given)
        except ValueError:
            inventory.notes.append(f"Sitemap or feed: skipped an invalid URL {given[:160]}")
            continue
        if url in walked:
            continue
        walked.add(url)
        r = fetcher.fetch(url, limit=5_000_000)
        if r.status != 200 or r.truncated or r.error:
            inventory.notes.append(f"Sitemap or feed {url}: {r.error or ('response truncated' if r.truncated else f'HTTP {r.status}')}")
            continue
        try:
            tree = ElementTree.fromstring(r.body)
        except (ParseError, DefusedXmlException):
            inventory.notes.append(f"Sitemap or feed {url}: the response is not recognized as XML")
            continue
        if local_name(tree.tag) == "sitemapindex":
            children = [m.text.strip() for m in tree.findall("./{*}sitemap/{*}loc") if m.text]
            queue.extend(urljoin(r.final_url, child) for child in children)
        else:
            origin = f"sitemap {url}" if local_name(tree.tag) == "urlset" else f"feed {url}"
            for candidate, date_value in publication_records(tree):
                if not allowed_site or same_site(candidate, allowed_site):
                    inventory.add(candidate, origin, date=date_value)
        if inventory.discovery_capped or (inventory.truncated and not inventory.retain_overflow):
            break
    if queue:
        inventory.notes.append(f"Sitemaps or feeds still to collect: {len(queue)}")


def _wordpress_posts_endpoint(endpoint: str):
    base = urlsplit(url_for_fetch(endpoint))
    if base.path.rstrip("/").endswith("/wp-json"):
        base = base._replace(path=base.path.rstrip("/") + "/wp/v2/posts")
    return base


def wordpress_article(endpoint: str, url: str, fetcher: Fetcher) -> str:
    base = _wordpress_posts_endpoint(endpoint)
    article_url = url_for_fetch(url)
    slug = urlsplit(article_url).path.strip("/").rsplit("/", 1)[-1]
    if not slug:
        return ""
    query = dict(parse_qsl(base.query, keep_blank_values=True))
    query.update(slug=slug, _fields="link,content", per_page="5")
    r = fetcher.fetch(urlunsplit(base._replace(query=urlencode(query))), limit=3_000_000)
    if r.status != 200 or r.error or r.truncated:
        return ""
    try:
        records = json.loads(r.body)
    except (ValueError, UnicodeError):
        return ""
    if not isinstance(records, list):
        return ""
    for record in records:
        if not isinstance(record, dict) or not isinstance(record.get("link"), str):
            continue
        try:
            matches = url_for_fetch(record["link"]) == article_url
        except ValueError:
            continue
        content = record.get("content")
        if matches and isinstance(content, dict) and isinstance(content.get("rendered"), str):
            return content["rendered"]
    return ""


def _wp_posts(endpoint: str, inventory: Inventory, fetcher: Fetcher, host: str = "") -> None:
    base = _wordpress_posts_endpoint(endpoint)
    per_page = 100 if inventory.retain_overflow else min(100, inventory.limit + 1)
    interval = {}
    if inventory.date_from and inventory.date_from != "0001-01-01":
        interval["after"] = (date.fromisoformat(inventory.date_from) - timedelta(days=1)).isoformat() + "T23:59:59"
    if inventory.date_to and inventory.date_to != "9999-12-31":
        interval["before"] = (date.fromisoformat(inventory.date_to) + timedelta(days=1)).isoformat() + "T00:00:00"
    for page in range(1, 21):
        query = parse_qsl(base.query, keep_blank_values=True)
        query.extend({"per_page": per_page, "page": page, "_fields": "id,link,date,date_gmt,title", **interval}.items())
        url = urlunsplit(base._replace(query=urlencode(query)))
        r = fetcher.fetch(url, limit=3_000_000)
        try:
            records = json.loads(r.body)
        except (ValueError, UnicodeError):
            records = None
        if isinstance(records, dict) and records.get("code") == "rest_post_invalid_page_number" and page > 1:
            return
        if r.status != 200 or not isinstance(records, list) or r.truncated or r.error:
            inventory.notes.append(f"WordPress API {endpoint}: {r.error or 'no article list was returned'}")
            return
        for record in records:
            if not isinstance(record, dict) or not isinstance(record.get("link"), str):
                continue
            link = record["link"]
            if not host or same_site(link, host):
                inventory.add(link, f"WordPress API {endpoint}", date=str(record.get("date") or record.get("date_gmt") or ""))
        if len(records) < per_page or inventory.discovery_capped or (inventory.truncated and not inventory.retain_overflow):
            return
    inventory.notes.append(f"WordPress API {endpoint}: reached the limit of 20 API pages")


def discover(inventory: Inventory, fetcher: Fetcher, *, site: str = "", maps: list[str] | None = None,
             section_urls: list[str] | None = None, wp_api: str = "") -> str:
    root = url_for_fetch(site if "://" in site else f"https://{site}") if site else ""
    host = site_host(root)
    if section_urls:
        _discover_sections(section_urls, inventory, fetcher, host)
        return host
    public_maps: list[str] = []
    feeds: list[str] = []
    if root:
        base = urlunsplit((*urlsplit(root)[:2], "/", "", ""))
        robots = fetcher.fetch(urljoin(base, "robots.txt"), limit=250_000)
        for line in robots.body.decode("utf-8", "replace").splitlines() if robots.status == 200 else []:
            key, _, address = line.partition(":")
            if key.strip().lower() == "sitemap" and address.strip():
                public_maps.append(urljoin(base, address.strip()))
        if not public_maps:
            public_maps.extend(urljoin(base, path) for path in ("sitemap.xml", "sitemap_index.xml"))
        home = fetcher.fetch(base)
        if home.status == 200 and not home.error:
            soup = BeautifulSoup(home.body, "html.parser")
            for link in soup.select("link[href]"):
                rel = link.get("rel", [])
                address = urljoin(home.final_url, link["href"])
                address_host = site_host(address)
                if address_host != "api." + host and not same_site(address, host):
                    continue
                if not wp_api and "https://api.w.org/" in rel:
                    if urlsplit(address).query:
                        parts = urlsplit(address)
                        query = urlencode(dict(parse_qsl(parts.query)) | {"rest_route": "/wp/v2/posts"})
                        wp_api = urlunsplit(parts._replace(query=query))
                    else:
                        wp_api = address.rstrip("/") + "/wp/v2/posts"
                if link.get("type") in {"application/rss+xml", "application/atom+xml"}:
                    feeds.append(address)
    if wp_api:
        _wp_posts(wp_api, inventory, fetcher, host)
    _walk_maps(list(dict.fromkeys([*(maps or []), *public_maps, *feeds])), inventory, fetcher, host)
    return host


def _discover_sections(urls: list[str], inventory: Inventory, fetcher: Fetcher, host: str) -> None:
    original = inventory.articles | inventory.undated
    inventory.articles = {}
    inventory.undated.clear()
    inventory.truncated = False
    for url in urls:
        page = url_for_fetch(url)
        scoped_host = host or site_host(page)
        origin = f"section {url}"
        path_prefix = urlsplit(page).path.rstrip("/")
        visited = set()
        while page and page not in visited and len(visited) < 20:
            if not same_site(page, scoped_host):
                inventory.notes.append(f"{origin}: URL is outside the selected site")
                break
            visited.add(page)
            r = fetcher.fetch(page)
            if r.status != 200 or r.error or r.truncated or not same_site(r.final_url, scoped_host):
                inventory.notes.append(f"{origin}: could not read page {page} ({r.error or r.status})")
                break
            soup = BeautifulSoup(r.body, "html.parser")
            for link in soup.select("article a[href], h2 a[href], h3 a[href], a[itemprop=url][href]"):
                try:
                    candidate = url_for_fetch(link["href"], r.final_url)
                except ValueError:
                    continue
                if not same_site(candidate, scoped_host) or urlsplit(candidate).path.rstrip("/") in {
                    "", path_prefix, urlsplit(r.final_url).path.rstrip("/"),
                }:
                    continue
                card = link.find_parent(["article", "li"])
                stamp = card.select_one("time[datetime]") if card else None
                date_value = stamp["datetime"] if stamp else ""
                previous = original.get(candidate)
                if previous:
                    inventory.add(candidate, origin, date=previous.date or date_value, title=previous.title,
                                  html=previous.html, prefer_export=previous.prefer_export, captured_at=previous.captured_at)
                    if candidate in inventory.articles:
                        record = inventory.articles[candidate]
                        record.origins = list(dict.fromkeys([*previous.origins, *record.origins]))
                else:
                    inventory.add(candidate, origin, date=date_value)
            next_link = soup.select_one('link[rel~=next][href], a[rel~=next][href]')
            try:
                page = url_for_fetch(next_link["href"], r.final_url) if next_link else ""
            except ValueError:
                page = ""
            next_path = urlsplit(page).path.rstrip("/")
            if page and next_path != path_prefix and not next_path.startswith(path_prefix + "/"):
                inventory.notes.append(f"{origin}: the next page is outside the section path")
                break
        if page and len(visited) >= 20:
            inventory.notes.append(f"{origin}: reached the limit of 20 section pages")
