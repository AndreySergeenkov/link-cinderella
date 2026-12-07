"""Resolve the publication text and its provenance before any outbound link checks."""
from __future__ import annotations

from dataclasses import dataclass
import time
from typing import Callable, Literal, NotRequired, TypedDict, cast
from urllib.parse import urlsplit

from bs4 import BeautifulSoup

from . import article_time

from .discovery import Article, wordpress_article
from .html import Occurrence, article_access, parse_article, published_date
from .net import Fetcher, Response, same_site, site_host
from .recovery import ArticleRecovery


class ArticleProvenance(TypedDict):
    source_scope: str
    source_date: str
    source_kind: str
    source_url: str
    current_link_presence: str
    source_saved_at: NotRequired[str]


@dataclass
class ArticleRead:
    response: Response
    body: bytes
    title: str
    selector: str
    occurrences: list[Occurrence]
    publication: str
    state: Literal["live", "export_only", "snapshot_only", "partial", "unread"]
    note: str
    content_origin: str
    provenance: ArticleProvenance


def _read_article(body: bytes, url: str, publisher: str, *, exported: bool = False):
    document = BeautifulSoup(body, "html.parser")
    access = article_access(document, exported=exported)
    publication = published_date(document)
    title, selector, links = parse_article(body, url, exported=exported, publisher_host=publisher,
                                           document=document, access=access, allow_preview=True, publication=publication)
    return title, selector, links, access, publication


def _response_from_previous(url: str, previous: dict, continued_at: str) -> Response:
    response = Response(url, previous["live_url"], previous["http_status"], error=previous["note"],
                        at=previous.get("source_date") or continued_at)
    for key in ("attempts", "response_headers", "retry_after", "access_provider", "pause_reason", "paused_host"):
        if key in previous:
            setattr(response, key, previous[key])
    response.problem = previous.get("fetch_problem", "")
    return response


def fetch_article(fetcher, url, *, wait_seconds=None):
    started = time.monotonic()
    with article_time.window(article_time.ARTICLE_SECONDS if wait_seconds is None else wait_seconds):
        try:
            article_time.remaining()
            response = fetcher.fetch(url)
            article_time.remaining()
        except article_time.DeadlineExpired as exc:
            response = Response(url, url, problem="time_limit", error=str(exc))
    return response, time.monotonic() - started


def read_article(article: Article, *, publisher: str, wp_api: str, fetcher: Fetcher, recovery: ArticleRecovery,
                 previous: dict | None = None, continued_at: str = "",
                 progress: Callable[[str], None] | None = None, initial_response: Response | None = None,
                 live_seconds: float = 0, retry_live: bool = False) -> ArticleRead:
    publication = article.date
    supplied = backup_preview = None
    invalid_copy = ""
    if article.html:
        html = article.html.encode("utf-8")
        copy_title, copy_selector, copy_links, access, detected_date = _read_article(
            html, article.url, publisher, exported=True)
        publication = publication or detected_date
        if copy_selector:
            if access == "preview":
                backup_preview = html, copy_title, copy_selector, copy_links
            else:
                supplied = html, copy_title, copy_selector, copy_links
        elif access == "challenge":
            invalid_copy = "The supplied file contains an access challenge"
    recovery.article_wait_limited = False
    recovered = None
    wait_seconds = recovery.retry_article_seconds if retry_live else article_time.ARTICLE_SECONDS
    fallback_end = time.monotonic() + max(0, wait_seconds - live_seconds)
    # When a previous live request consumed the entire window, going live first
    # again can leave a known archive copy permanently out of reach.
    archive_first = bool(retry_live and previous and not supplied and recovery.max_requests and
                         (previous.get("fetch_problem") == "time_limit" or
                          (previous.get("recovery_locator") or {}).get("snapshot")))
    if archive_first:
        with article_time.window(fallback_end - time.monotonic()):
            recovered = recovery.recover(article, operator_retry=True)
    if previous and (not retry_live or time.monotonic() >= fallback_end):
        response = _response_from_previous(article.url, previous, continued_at)
    elif supplied:
        response = Response(article.url, article.url)
    elif initial_response is not None:
        response = initial_response
    else:
        with article_time.window(fallback_end - time.monotonic()):
            response, _ = fetch_article(fetcher, article.url, wait_seconds=wait_seconds)
    if not previous and progress and len(response.attempts) > 1:
        progress(f"Retrying article {article.url}: {response.error or response.status}.")

    body = response.body
    note = response.error or (f"HTTP {response.status}" if response.status != 200 else "")
    title, selector, occurrences = "", "", []
    state = "unread"
    content_origin = ""
    live_preview = None
    provenance: ArticleProvenance = {"source_scope": "unavailable", "source_date": response.at,
                                      "source_kind": "live", "source_url": response.final_url,
                                      "current_link_presence": "not_established"}
    if response.truncated:
        note = "The article response was truncated. Extraction may be incomplete"
    if supplied:
        body, title, selector, occurrences = supplied
        state, content_origin = "export_only", "export"
        note = "Read the supplied article copy"
        provenance.update(source_scope="separate_copy", source_kind=content_origin,
                          source_url=article.url, source_date=article.captured_at)
    elif response.status == 200 and not response.error and not response.truncated:
        original = urlsplit(article.url)
        final = urlsplit(response.final_url)
        if not same_site(response.final_url, publisher or site_host(article.url)):
            note = "The article URL redirects outside the site"
        elif not (final.path.rstrip("/") or final.query) and (original.path.rstrip("/") or original.query):
            note = "The article URL redirects to the homepage"
        else:
            title, selector, occurrences, access, detected_date = _read_article(body, response.final_url, publisher)
            publication = publication or detected_date
            if access == "challenge":
                note = "The article URL returned an access challenge"
            elif selector and access == "preview":
                live_preview = body, title, selector, occurrences
                selector, occurrences = "", []
                note = "The site provides an article preview"
            if selector:
                state, content_origin = "live", "article page"
                provenance.update(source_scope="live", current_link_presence="checked")
    if state == "unread" and wp_api and (not publisher or same_site(article.url, publisher)):
        with article_time.window(fallback_end - time.monotonic()):
            try:
                article_time.remaining()
                alternate = wordpress_article(wp_api, article.url, recovery)
            except article_time.DeadlineExpired:
                recovery.article_wait_limited = True
                alternate = None
        if alternate:
            candidate = alternate.encode("utf-8")
            copy_title, copy_selector, copy_links, access, detected_date = _read_article(
                candidate, article.url, publisher, exported=True)
            if copy_selector and not access:
                body, title, selector, occurrences = candidate, copy_title, copy_selector, copy_links
                publication = publication or detected_date
                note = note or "Could not extract text from the live page"
                state, content_origin = "export_only", "public WordPress API"
                provenance.update(source_scope="separate_copy", source_kind=content_origin,
                                  source_url=wp_api, current_link_presence="not_established")
    if state == "unread" and not archive_first:
        with article_time.window(fallback_end - time.monotonic()):
            recovered = recovery.recover(article, operator_retry=retry_live)
    if state == "unread" and recovered:
        body, title, selector, occurrences = (recovered[k] for k in ("body", "title", "selector", "occurrences"))
        provenance = cast(ArticleProvenance, {
            k: v for k, v in recovered.items() if k.startswith("source_") or k == "current_link_presence"})
        state, content_origin = "snapshot_only", recovered["source_kind"]
        recovery.sources[content_origin] += 1
        if progress:
            progress(f"Retrieved an article copy from {content_origin}, dated {recovered['source_date']}.")
    if state == "unread" and (live_preview or backup_preview):
        body, title, selector, occurrences = live_preview or backup_preview
        state = "partial"
        content_origin = "live preview" if live_preview else "exported preview"
        note = "Checked links in the available preview. The full article is inaccessible."
        provenance.update(source_scope="partial_live" if live_preview else "separate_copy", source_kind=content_origin,
                          source_date=response.at if live_preview else article.captured_at,
                          current_link_presence="checked" if live_preview else "not_established")
    if invalid_copy:
        note = " ".join(filter(None, [note, invalid_copy + "."]))
    if state == "unread":
        content_origin = ""
        note = note or "Could not identify the article body"
    return ArticleRead(response, body, title, selector, occurrences, publication, state, note, content_origin, provenance)
