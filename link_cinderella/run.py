from __future__ import annotations

import gzip
import json
import re
from collections import Counter
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from contextlib import contextmanager, nullcontext
from dataclasses import asdict, dataclass, field, fields, replace
from datetime import date
from itertools import islice
from pathlib import Path
from time import monotonic
from typing import Callable, Iterable, Protocol
from urllib.parse import urlsplit, unquote

from bs4 import BeautifulSoup

from .article_read import fetch_article, read_article
from .artifacts import (AUDITED_ARTICLES_TXT, COLLECTION_FILES, FIXES_REPORT_CSV, NEW_FIXES_CSV, REPORT_CARD_HTML, REPORT_FILES, RUN_FORMAT, SHORT_REPORT_CSV,
                        WAITING_FILES, cleanup_archive, completed_run,
                        copy_verified as _copy_verified, digest as _digest, existing_archive,
                        file_digest as _file_digest, file_record as _record,
                        is_reparse as _is_reparse, queue_source_digest, read_verified_gzip, can_write_report, save_gzip as _save_gz,
                        verified_report, write_json as _json)
from .browser import BrowserRenderer, BrowserResult, native_browser_eligible
from .browser_queue import PAUSED_BROWSER, BrowserQueue
from .report_card import render_report_card
from .archive_routes import collect_archived_routes
from .archive_import import archive_base_url, folder_fingerprint
from .discovery import Article, Inventory, INVENTORY_LIMIT, discover, read_input
from .classification import VERSION as CLASSIFICATION_VERSION, classification_counts, classify_link
from .citation_alternatives import citation_lookups, collect_citation_alternatives
from .checkpoint import Checkpoint, CheckpointFetcher, CheckpointRenderer
from .editorial_report import editorial_review, homepage_role, javascript_coverage
from .destination_recovery import (DESTINATION_RECOVERY_PROBLEMS, follow_client_redirect, identified_source, literal_client_redirect,
                                   pending_client_redirect, recover_destination, reuse_related_observation)
from .destination_search import (apply_assistant_search, assistant_search_targets, load_assistant_search,
                                 queue_assistant_search)
from .report_output import (completion_note, format_size, lost_source_count, report_highlights, write_collection,
                            write_collected_links, write_csv, write_summary)
from .html import (GAMBLING, analyze_destination, destination_blocks, gambling_error_page, reference_data,
                   refresh_content_findings, unlabelled_gambling_evidence)
from .net import Fetcher, HostPause, Response, access_mode, checked_at, same_site, site_host
from .public_routes import collect_public_routes
from .quick_retry import QuickRetries
from .x_posts import assess_post, observe_tombstone, post_url, short_link_hop, verify_post
from .recovery import (RECOVERY_STOPS, ArticleRecovery, deferred_status, destination_deferred, destination_pending, destination_timeout,
                       megabytes, operator_waiting, pending_collection, recovery_queue, recovery_status, resumable_collection,
                       stop_notice, unattempted_collection)
from .history import collect_destination_history, collect_recent_snapshots, historical_counts, recent_snapshot_candidate
from .reuse import ReusingFetcher, ReusingRenderer, SavedCapture
from .semantic import (DEFAULT_MODEL, SavedVerdictReviewer, SemanticReviewer, classify_review,
                       completed_semantic_verdict, mark_runtime_error, needs_material_recheck, review_priority)
from .settings import BROWSER_ENV, MAX_BROWSER_CHECKS, MAX_DESTINATIONS, get_setting


DEFAULT_HTTP_WORKERS = 6
MAX_HTTP_WORKERS = 8
DEFAULT_BROWSER_WORKERS = 3
MAX_BROWSER_WORKERS = 4
HTTP_BATCH_SIZE = 16
PASS_COLLECTION_SECONDS = 12 * 60
FIRST_PASS_BROWSER_CHECKS = 12


@dataclass
class Options:
    urls: list[str] = field(default_factory=list)
    inputs: list[Path] = field(default_factory=list)
    archive_base: str = ""
    site: str = ""
    maps: list[str] = field(default_factory=list)
    sections: list[str] = field(default_factory=list)
    wp_api: str = ""
    max_articles: int = 25
    max_links: int = 200
    render_js: bool = False
    adaptive_js: bool = False
    checkpoint_dir: Path | None = None
    max_browser: int = 100
    browser_executable: str | None = None
    semantic: bool = False
    model: str = DEFAULT_MODEL
    model_budget: float = 0.2
    capture_for_review: bool = False
    find_recent_destinations: bool = False
    find_destination_search: bool = True  # Saved option for DOI and publication identifier lookup.
    find_public_redirects: bool = False
    find_archived_redirects: bool = False
    max_recovery_requests: int | None = None
    max_recovery_bytes: int | None = None
    source_runs: list[Path] = field(default_factory=list)
    recovery_cache: Path | None = None
    reuse_run: Path | None = None
    response_store: Path | None = None
    date_from: str = ""
    date_to: str = ""
    preview: bool = False
    assistant_search: bool = True
    article_scope: int | None = None
    http_workers: int = DEFAULT_HTTP_WORKERS
    browser_workers: int = DEFAULT_BROWSER_WORKERS
    find_destination_history: bool = False
    managed_workflow: bool = False
    guided_review: bool = False
    require_review_receipts: bool = False
    staged_workflow: bool = False

    @classmethod
    def from_interface(cls, arguments, **overrides):
        """Share scan settings after the CLI or MCP adapter resolves its input paths and audit IDs."""
        values = {f.name: arguments[f.name] for f in fields(cls) if f.name in arguments}
        values.update(overrides)
        values.update(capture_for_review=not values["semantic"],
                      browser_executable=values.get("browser_executable") or get_setting(BROWSER_ENV),
                      max_recovery_bytes=megabytes(arguments["max_recovery_mb"]))
        return cls(**values)


class Reviewer(Protocol):
    totals: dict

    def review(self, references: list[dict], destinations: dict[str, dict]) -> dict[int, dict]: ...


def run(out: Path, options: Options, *, fetcher: Fetcher | None = None,
        renderer: BrowserRenderer | None = None, reviewer: Reviewer | None = None,
        recovery_fetcher: Fetcher | None = None,
        progress: Callable[[str], None] | None = None, _seed: dict | None = None) -> dict:
    options = replace(options, source_runs=list(options.source_runs))
    if not (1 <= options.max_articles <= INVENTORY_LIMIT and 1 <= options.max_links <= MAX_DESTINATIONS):
        raise ValueError("Limits are 1 to 10,000 articles and 1 to 50,000 destination URLs")
    if options.article_scope is not None and not 1 <= options.article_scope <= INVENTORY_LIMIT:
        raise ValueError("The requested scope must be between 1 and 10,000 articles")
    if not 0 <= options.max_browser <= MAX_BROWSER_CHECKS:
        raise ValueError("The browser limit must be between 0 and 10,000")
    if not 1 <= options.http_workers <= MAX_HTTP_WORKERS:
        raise ValueError(f"The HTTP worker limit must be between 1 and {MAX_HTTP_WORKERS}")
    if not 1 <= options.browser_workers <= MAX_BROWSER_WORKERS:
        raise ValueError(f"The browser worker limit must be between 1 and {MAX_BROWSER_WORKERS}")
    if options.adaptive_js:
        options.render_js = True
    if options.max_recovery_requests is not None and not 0 <= options.max_recovery_requests <= 100_000:
        raise ValueError("The recovery request limit must be between 0 and 100,000")
    if options.max_recovery_bytes is not None and options.max_recovery_bytes < 1:
        raise ValueError("The data limit must be positive")
    for boundary in (options.date_from, options.date_to):
        if boundary:
            try:
                if date.fromisoformat(boundary).isoformat() != boundary:
                    raise ValueError()
            except ValueError:
                raise ValueError("Use YYYY-MM-DD for date limits") from None
    if options.date_from and options.date_to and options.date_from > options.date_to:
        raise ValueError("The start date is after the end date")
    if not _seed and not any((options.urls, options.inputs, options.site, options.maps, options.sections, options.wp_api, options.reuse_run)):
        raise ValueError("Provide a domain, URL, file, section, sitemap, or WordPress API")
    checkpoint = None
    archive_base = archive_base_url(options.archive_base)
    if options.checkpoint_dir and not _seed:
        paths = [Path(path).resolve() for path in options.inputs]
        inputs = [(str(path), folder_fingerprint(path) if path.is_dir() else _file_digest(path)) for path in paths]
        job = ["1", options.urls, inputs, options.site, options.maps, options.sections,
               options.wp_api, str(options.reuse_run or "")]
        if archive_base:
            job.append(archive_base)
        if options.date_from or options.date_to:
            job.extend([options.date_from, options.date_to])
        identity = json.dumps(job, ensure_ascii=False)
        checkpoint = Checkpoint(options.checkpoint_dir, _digest(identity.encode()))
    saved_capture = None
    scoped_reuse = False
    if options.reuse_run and not _seed:
        scoped_reuse = bool(options.urls)
        saved_capture = SavedCapture(Path(options.reuse_run))
        if not any((options.urls, options.inputs, options.site, options.maps, options.sections, options.wp_api)):
            options.urls = list(saved_capture.articles)
            options.max_articles = max(options.max_articles, len(options.urls))
            options.max_links = max(options.max_links, len(saved_capture.destinations))
            options.render_js = options.render_js or saved_capture.report['summary'].get('browser_enabled', False)
            if not options.browser_executable:
                options.browser_executable = (saved_capture.manifest.get('options') or {}).get('browser_executable')
        if fetcher is None:
            fetcher = ReusingFetcher(saved_capture, Path(options.response_store) if options.response_store else out.parent / (out.name + '.responses'))
        if saved_capture.source not in options.source_runs:
            options.source_runs.append(saved_capture.source)
    if fetcher is None:
        fetcher = CheckpointFetcher(checkpoint, "http", timeout=6) if checkpoint else Fetcher(timeout=6)
    inventory = Inventory(options.article_scope or options.max_articles, retain_overflow=options.article_scope is None,
                          date_from=options.date_from, date_to=options.date_to)
    for url in options.urls if not _seed else []:
        previous_article = saved_capture.articles.get(url) if saved_capture else None
        inventory.add(url, "Requested URLs", date=previous_article.get("date", "") if previous_article else "")
    explicit_article = options.urls[0] if len(options.urls) == len(options.inputs) == 1 else ""
    for path in options.inputs if not _seed else []:
        read_input(path, inventory, archive_base, explicit_article)
    if recovery_fetcher is None and saved_capture:
        recovery_store = Path(options.response_store) if options.response_store else out.parent / (out.name + '.responses')
        recovery_fetcher = ReusingFetcher(saved_capture, recovery_store / 'recovery')
    recovery_fetcher = recovery_fetcher or Fetcher(timeout=8, interval=1, request_limit=options.max_recovery_requests,
                                                  byte_limit=options.max_recovery_bytes)
    if isinstance(fetcher, Fetcher) and isinstance(recovery_fetcher, Fetcher):
        recovery_fetcher.share_host_state(fetcher)
    recovery = ArticleRecovery(recovery_fetcher, options.recovery_cache or out.resolve().parent / ".recovery-cache.sqlite3",
                               max_requests=options.max_recovery_requests, source_runs=options.source_runs,
                               max_bytes=options.max_recovery_bytes,
                               previous=_seed["report"]["summary"].get("recovery") if _seed else None)
    if _seed and isinstance(fetcher, Fetcher):
        for host, group in _seed.get("deferred_hosts", {}).items():
            until = group["until"] or 1.0
            current = fetcher.deferred.get(host)
            if not current or current.until < until:
                fetcher.deferred[host] = HostPause(group["status"], group["reason"], group["retry_after"],
                                                   group["provider"], until)
    if _seed:
        if _seed.get("article_wait_seconds") is not None:
            recovery.retry_article_seconds = _seed["article_wait_seconds"]
        for item in _seed["pending"]:
            locator = item.get("recovery_locator")
            if locator and (locator.get("snapshot") or not _seed.get("retry_waiting")):
                recovery.lookups[item["url"]] = locator
    if options.preview:
        reviewer = None
    elif options.semantic and reviewer is None:
        reviewer = SemanticReviewer(options.model, options.model_budget)
    can_parallelize = (type(fetcher) in (Fetcher, CheckpointFetcher)
                       and fetcher.request_limit is None and fetcher.byte_limit is None)
    use_http_pool = can_parallelize and options.http_workers > 1 and not options.preview
    network = ThreadPoolExecutor(max_workers=options.http_workers) if use_http_pool else nullcontext()
    browser_tasks = nullcontext()
    if options.render_js and renderer is None and not options.preview:
        browser_settings = {"timeout": 2.2, "interval": fetcher.interval, "max_attempts": 1}
        browser_fetcher = (CheckpointFetcher(checkpoint, "browser-http", **browser_settings)
                           if checkpoint else Fetcher(**browser_settings))
        if isinstance(fetcher, Fetcher):
            browser_fetcher.share_host_state(fetcher)
        @contextmanager
        def open_worker_browser():
            with BrowserRenderer(executable=options.browser_executable, fetcher=browser_fetcher) as worker:
                yield CheckpointRenderer(checkpoint, worker) if checkpoint else worker

        browser = BrowserRenderer(executable=options.browser_executable, fetcher=browser_fetcher)
        worker_count = min(options.browser_workers, options.http_workers, options.max_browser)
        if use_http_pool and worker_count > 1:
            browser_tasks = BrowserQueue(worker_count, open_worker_browser, browser_fetcher.host_paused)
    else:
        browser = nullcontext(renderer)
    with browser as renderer, network as http_pool, browser_tasks as browser_queue:
        if saved_capture and renderer:
            renderer = ReusingRenderer(saved_capture, renderer)
        if checkpoint and renderer:
            renderer = CheckpointRenderer(checkpoint, renderer)
        return _run(out, options, inventory, fetcher, renderer, reviewer, recovery, progress, _seed, checkpoint,
                    scoped_reuse=scoped_reuse, http_pool=http_pool, browser_queue=browser_queue)


def _first_http(fetcher, url):
    started = monotonic()
    return fetcher.fetch(url, allow_retry=False), started


def _start_batch(fetcher: Fetcher, pool: ThreadPoolExecutor | None, urls: Iterable[str], *, articles=False,
                 article_deadline=float("inf"), first_http=False) -> dict[str, Future]:
    if pool is None:
        return {}
    pending = {url: Future() for url in urls}
    by_host: dict[str | None, list[str]] = {}
    for url in pending:
        by_host.setdefault(urlsplit(url).hostname, []).append(url)

    def fetch_host(host, group):
        try:
            with fetcher.publisher_batch(host) if articles and len(group) > 1 else nullcontext():
                for url in group:
                    if articles:
                        result = fetch_article(fetcher, url) if monotonic() < article_deadline else (None, 0)
                    elif first_http:
                        result = _first_http(fetcher, url)
                    else:
                        result = fetcher.fetch(url)
                    pending[url].set_result(result)
        except BaseException as exc:
            for url in group:
                if not pending[url].done():
                    pending[url].set_exception(exc)

    for host, group in by_host.items():
        pool.submit(fetch_host, host, group)
    return pending


def _article_responses(work, fetcher, http_pool, positions, *, deadline):
    batch_size = HTTP_BATCH_SIZE if http_pool else 1
    for offset in range(0, len(work), batch_size):
        batch = work[offset:offset + batch_size]
        urls = (article.url for article in batch if not article.html and article.url not in positions)
        responses = (_start_batch(fetcher, http_pool, urls, articles=True, article_deadline=deadline)
                     if monotonic() < deadline else {})
        for article in batch:
            future = responses.get(article.url)
            response, elapsed = future.result() if future is not None else (None, 0)
            yield article, response, elapsed


def _queue_article(article: Article, directory: Path, archived: dict) -> dict:
    item = asdict(article)
    body = item.pop("html").encode("utf-8")
    if body:
        name = f"{_digest(body)}.html.gz"
        if name not in archived:
            _save_gz(directory / name, body)
            archived[name] = _record(directory / name)
        item["archive_file"] = name
    return item


def _queued_article(item: dict, directory: Path, archived: dict) -> Article:
    article = Article(**{k: v for k, v in item.items() if k != "archive_file"})
    name = item.get("archive_file")
    if name in archived:
        with gzip.open(directory / name, "rt", encoding="utf-8") as handle:
            article.html = handle.read()
    return article


def _render_destination(dest: Response, decision: dict, options: Options, renderer: BrowserRenderer | None,
                        browser_checked: int, evidence_dir: Path, *, native_attempted: bool = False,
                        queue_render: Callable[[], None] | None = None) -> tuple[int, bool]:
    if renderer and dest.body and not dest.error and dest.status == 200 and not dest.truncated and dest.media_type in {
        "text/html", "application/xhtml+xml", "",
    }:
        skip_browser = False
        if options.adaptive_js and not native_attempted:
            from .browser_policy import browser_reason
            reason = browser_reason(dest.body, decision)
            skip_browser = not reason
            decision["browser_policy"] = {
                "state": "http_only" if skip_browser else "browser",
                "reason": reason or "Selective rendering used the initial HTML",
            }
        if not skip_browser and (native_attempted or browser_checked < options.max_browser):
            browser_checked += int(not native_attempted)
            if queue_render is not None:
                queue_render()
                return browser_checked, True
            after = renderer.render(dest)
            _merge_browser(decision, dest, after, evidence_dir)
        elif not skip_browser and not decision.get("browser"):
            decision["browser_policy"] = {"state": "budget_pending"}
    return browser_checked, False


def _apply_queued_browser(decision, response, after, evidence_dir):
    _merge_browser(decision, response, after, evidence_dir)
    if after.problem == PAUSED_BROWSER:
        decision["browser_policy"] = {"state": "budget_pending", "reason": after.problem}


def _render_saved_destination(response, decision, options, renderer, browser_checked, evidence_dir, browser_queue):
    def enqueue():
        def apply(after):
            _apply_queued_browser(decision, response, after, evidence_dir)

        browser_queue.submit(response, apply)

    return _render_destination(response, decision, options, renderer, browser_checked, evidence_dir,
                               queue_render=enqueue if browser_queue else None)


def _check_destination(target: str, options: Options, fetcher: Fetcher, renderer: BrowserRenderer | None,
                       recovery: ArticleRecovery, evidence_dir: Path, browser_checked: int, progress,
                       *, client_redirects: dict, saved_capture=None, retain_raw: bool = False,
                       initial_response: Response | None = None, initial_analysis: dict | None = None,
                       browser_queue: BrowserQueue | None = None, defer_native: bool = False) -> tuple[dict, int]:
    imported = saved_capture.imported_destination(target) if saved_capture else None
    if imported:
        return imported, browser_checked
    dest = initial_response if initial_response is not None else fetcher.fetch(target)
    # Older checkpoints may contain the shortener's original HTML response.
    if (hop := short_link_hop(dest)) and hop["to"] != dest.final_url:
        landing = fetcher.fetch(hop["to"])
        dest = replace(landing, requested_url=target, history=[*dest.history, hop, *landing.history])
    observation = {"requested_url": target, "final_url": dest.final_url, "history": dest.history,
                   "transport_verified": dest.transport_verified}
    if post_url(observation):
        decision = initial_analysis if initial_analysis is not None and dest is initial_response else analyze_destination(dest)
        observe_tombstone(decision, dest.body, "http")
        post = verify_post(decision, fetcher, evidence_dir)
        if (post["state"] == "unverified" and not post.get("restriction") and renderer and not fetcher.host_paused(dest.final_url)
                and not access_mode(dest)):
            browser_checked, _ = _render_destination(dest, decision, options, renderer, browser_checked, evidence_dir)
        _finish_destination(target, decision, dest, options, fetcher, evidence_dir, retain_raw)
        return decision, browser_checked
    from .destination_recovery import expand_truncated_response
    dest, expanded = expand_truncated_response(dest, recovery)
    paused_browser = initial_response is not None and renderer and fetcher.host_paused(dest.final_url)
    if paused_browser:
        renderer = None
    native_allowed = not defer_native and renderer is not None and browser_checked < options.max_browser
    if browser_queue and native_allowed and (
        access_mode(dest) == "javascript_challenge" or native_browser_eligible(dest)
    ):
        # Native transports open their own sockets and run outside the shared HTTP client.
        browser_queue.drain()
        if fetcher.host_paused(dest.final_url):
            renderer = None
    native_attempted = False
    if native_allowed and renderer and callable(getattr(type(fetcher),'fetch_browser_tls',None)):
        tls_page=fetcher.fetch_browser_tls(dest)
        if tls_page is not None:
            browser_checked+=1
            native_attempted=True
            dest=tls_page
            if isinstance(fetcher, ReusingFetcher):
                fetcher.remember_transport(target, dest, browser_tls=True)
    if native_allowed and renderer and browser_checked < options.max_browser and callable(getattr(type(renderer),'fetch_native',None)):
        native = renderer.fetch_native(dest)
        if native is not None:
            dest = native
            native_attempted = True
            browser_checked += 1
            if isinstance(fetcher, ReusingFetcher):
                fetcher.remember_transport(target, dest)
    if progress and len(dest.attempts) > 1:
        progress(f"Retrying destination {target}: {dest.error or dest.status}.")
    decision = initial_analysis if initial_analysis is not None and dest is initial_response else analyze_destination(dest)
    if paused_browser and dest.body and dest.status == 200 and not dest.truncated and dest.media_type in {
        "text/html", "application/xhtml+xml", "",
    }:
        decision["browser_policy"] = {"state": "budget_pending", "reason": PAUSED_BROWSER}
    if expanded:
        decision["expanded_read"] = expanded
    if native_allowed and renderer and browser_checked < options.max_browser and callable(getattr(type(renderer),'render_challenge',None)):
        after = renderer.render_challenge(dest)
        if after is not None:
            browser_checked += 1
            _merge_browser(decision,dest,after,evidence_dir)
    def apply_rendering(after):
        _apply_queued_browser(decision, dest, after, evidence_dir)
        _finish_destination(target, decision, dest, options, fetcher, evidence_dir, retain_raw)

    def queue_render():
        browser_queue.submit(dest, apply_rendering)

    queued = False
    if not follow_client_redirect(decision, dest, recovery, client_redirects):
        browser_checked, queued = _render_destination(
            dest, decision, options, renderer, browser_checked, evidence_dir, native_attempted=native_attempted,
            queue_render=queue_render if browser_queue else None)
    if not queued:
        _finish_destination(target, decision, dest, options, fetcher, evidence_dir, retain_raw)
    return decision, browser_checked


def _finish_destination(target, decision, dest, options, fetcher, evidence_dir, retain_raw, *, collect_metadata=True):
    if collect_metadata:
        from .enrichment import enrich_destination
        if decision.get("browser") and post_url(decision):
            verify_post(decision, fetcher, evidence_dir)
        enrich_destination(decision, fetcher, evidence_dir)
    homepage = not urlsplit(dest.final_url).path.rstrip("/")
    to_home = homepage and dest.history and urlsplit(target).path.rstrip("/")
    typed_home = homepage and homepage_role(decision)[0]
    if dest.body and (retain_raw or options.capture_for_review or decision["findings"] or decision.get("x_post") or decision.get("client_redirect")
                      or to_home or typed_home
                      or decision["technical_state"] == "missing"
                      or (decision.get("browser_policy") or {}).get("state") == "budget_pending"):
        digest = _digest(dest.body)
        filename = f"{digest}.response.gz"
        _save_gz(evidence_dir / filename, dest.body)
        decision.update(raw_evidence=f"evidence/{filename}", body_sha256=digest)


def _run(out: Path, options: Options, inventory: Inventory, fetcher: Fetcher,
         renderer: BrowserRenderer | None, reviewer: Reviewer | None,
         recovery: ArticleRecovery,
         progress: Callable[[str], None] | None, seed: dict | None = None, checkpoint=None,
         *, scoped_reuse: bool = False, http_pool: ThreadPoolExecutor | None = None,
         browser_queue: BrowserQueue | None = None) -> dict:
    out = out.resolve()
    out.mkdir(parents=True, exist_ok=False)
    archive_dir = out / "articles"
    evidence_dir = out / "evidence"
    archive_dir.mkdir()
    evidence_dir.mkdir()
    saved_capture = fetcher.saved if isinstance(fetcher, ReusingFetcher) else None
    first_pass = options.staged_workflow and (not seed or seed.get("first_pass")) and not options.preview
    deadline = monotonic() + PASS_COLLECTION_SECONDS if options.staged_workflow else float("inf")
    destination_options = replace(options, max_browser=min(options.max_browser, FIRST_PASS_BROWSER_CHECKS)) if first_pass else options
    quick = (QuickRetries(fetcher, min(2, options.http_workers))
             if first_pass and type(fetcher) in {Fetcher, CheckpointFetcher}
             and fetcher.byte_limit is None and fetcher.request_limit is None else None)
    if saved_capture and not scoped_reuse:
        saved_capture.stage_evidence(evidence_dir)
    _json(out / "run.json", {"format": RUN_FORMAT, "state": "running", "started_at": checked_at()})

    if seed:
        from .continuation import stage_saved
        archive_files = stage_saved(out, seed)
        publisher = seed.get("publisher", "")
        saved_articles = seed["report"]["articles"]
        for saved in saved_articles:
            saved.setdefault("pending_reason", "")
            saved.setdefault("recovery_locator", {})
        references = seed["report"]["occurrences"]
        destinations = {destination["requested_url"]: destination for destination in seed["report"]["destinations"]}
        checked = seed["report"]["summary"]["checked_destinations"]
        browser_checked = seed["report"]["summary"].get(
            "browser_budget_used", sum("browser" in destination for destination in destinations.values()))
        eligible = seed["report"].get("article_queue", [])
        take = 0 if seed.get("deferred_only") else max(0, options.max_articles - len(saved_articles))
        planned = [_queued_article(item, archive_dir, archive_files) for item in eligible[:take]]
        queue = eligible[take:]
        work = [Article(a["url"], title=a["title"], date=a.get("date", "")) for a in seed["pending"]] + planned
        coverage = dict(seed["report"]["summary"].get("inventory_coverage") or {})
        notes = seed["report"]["summary"]["inventory_notes"]
    else:
        publisher = discover(inventory, fetcher, site=options.site, maps=options.maps,
                             section_urls=options.sections, wp_api=options.wp_api)
        saved_articles, references, archive_files, destinations = [], [], {}, {}
        checked = browser_checked = 0
        eligible = list(inventory.articles.values())
        take = 0 if options.preview else options.max_articles
        work = eligible[:take]
        queue = [_queue_article(article, archive_dir, archive_files) for article in eligible[take:]]
        notes = inventory.notes
        coverage = {"date_from": options.date_from, "date_to": options.date_to, "sections": options.sections,
                    "public_discovery": bool(options.site or options.maps or options.sections or options.wp_api),
                    "date_unknown": len(inventory.undated), "date_unknown_examples": list(inventory.undated)[:10],
                    "discovery_capped": inventory.discovery_capped, "preview": options.preview,
                    "article_scope": options.article_scope,
                    "planned_sample": [a.url for a in eligible[:min(options.max_articles, 10)]]}
    coverage["preview"] = options.preview
    recovery.configure(len(saved_articles) + len(work) - (len(seed["pending"]) if seed else 0))
    client_redirects: dict = {}
    touched = set()
    prior_destinations = {}
    deferred_only = bool(seed and seed.get("deferred_only"))
    if seed:
        ready_deferred = seed.get("ready_deferred", set())
        retry_order = destinations
        if ready_deferred:
            # Old HTTP t.co links can return repeated 520s while HTTPS short links still resolve.
            retry_order = sorted(destinations, key=lambda url: url in ready_deferred and url.startswith("http://t.co/")
                                 and destinations[url].get("pause_reason") == "transient_error")
        for target in retry_order:
            decision = destinations[target]
            if (deferred_only and target not in ready_deferred) or identified_source(decision):
                continue
            was_pending = destination_pending(decision)
            if monotonic() >= deadline:
                break
            retry_source = (seed.get("retry_waiting") or seed.get("retry_unresolved")) and target in ready_deferred
            if (retry_source or destination_pending(decision, ready_deferred)) and (not was_pending or checked < options.max_links):
                destinations[target], browser_checked = _check_destination(
                    target, options, fetcher, renderer, recovery, evidence_dir, browser_checked, progress,
                    client_redirects=client_redirects, browser_queue=browser_queue)
                refreshed = destinations[target]
                if (refreshed.get("fetch_problem") == "deferred" and destination_deferred(refreshed)
                        and target in ready_deferred and not refreshed.get("history")):
                    for key in ("pause_reason", "paused_host", "pause_until", "retry_after", "access_provider"):
                        decision[key] = refreshed.get(key)
                    destinations[target] = decision
                    continue
                if decision.get("supplemental"):
                    prior_destinations[target] = decision
                    refreshed["supplemental"] = decision["supplemental"]
                if options.staged_workflow and decision.get("citation_lookup") == "checked":
                    for key in ("citation_lookup", "registry_citation", "citation_alternative"):
                        if key in decision:
                            refreshed[key] = decision[key]
                if decision.get("timeout_retry"):
                    refreshed["timeout_retry"] = decision["timeout_retry"]
                elif destination_timeout(decision) and refreshed.get("fetch_problem") != "deferred":
                    refreshed["timeout_retry"] = {
                        "initial_at": decision["at"], "initial_problem": decision["fetch_problem"],
                        "initial_attempts": decision.get("attempts", []),
                    }
                checked += int(was_pending) - int(destination_pending(refreshed))
                touched.add(target)
            elif pending_client_redirect(decision) or (renderer and (decision.get("browser_policy") or {}).get("state") == "budget_pending"):
                retry_redirect = pending_client_redirect(decision)
                if recovery.stop_reason in {"request_limit", "byte_limit"} and (retry_redirect or browser_checked >= options.max_browser):
                    continue
                raw = decision.get("raw_evidence")
                if not raw or not (out / raw).is_file():
                    continue
                with gzip.open(out / raw, "rb") as handle:
                    body = handle.read()
                response = Response(target, decision["final_url"], decision["http_status"],
                                    decision.get("media_type", ""), body, history=decision["history"],
                                    at=decision["at"], problem=decision.get("fetch_problem", ""),
                                    transport_verified=decision.get("transport_verified", True))
                followed = follow_client_redirect(decision, response, recovery, client_redirects)
                host_paused = isinstance(fetcher, Fetcher) and fetcher.host_paused(response.final_url)
                if not followed and (not renderer or browser_checked >= options.max_browser or host_paused):
                    if retry_redirect and not pending_client_redirect(decision):
                        touched.add(target)
                    continue
                decision["findings"] = [finding for finding in decision["findings"] if finding.get("surface") != "assistant"]
                if not followed:
                    decision.pop("browser_policy", None)
                    browser_checked, _ = _render_saved_destination(
                        response, decision, options, renderer, browser_checked, evidence_dir, browser_queue)
                touched.add(target)
        if browser_queue:
            browser_queue.drain()
        _reopen_reviews(references, touched, reset_second_pass=True)
    def check_new_targets(targets):
        nonlocal checked, browser_checked
        pending = iter(targets)
        while (monotonic() < deadline and checked < options.max_links
               and (batch := list(islice(pending, options.max_links - checked)))):
            futures = _start_batch(fetcher, http_pool, batch, first_http=quick is not None)
            responses = {}
            # Parse completed pages while slower hosts respond. Follow-ups and limited
            # browser slots still use discovery order and see all host pauses in this batch.
            urls = {future: url for url, future in futures.items()}
            for future in as_completed(urls):
                response = future.result()
                if quick is not None:
                    response, started = response
                    quick.submit(response, started)
                analysis = analyze_destination(response) if response.status == 200 and not response.truncated else None
                responses[urls[future]] = response, analysis
            for target in batch:
                response, analysis = responses.pop(target, (None, None))
                if quick is not None:
                    if response is None:
                        response, started = _first_http(fetcher, target)
                        quick.submit(response, started)
                    if repeat := quick.take(target):
                        response, analysis = repeat, None
                decision, browser_checked = _check_destination(
                    target, destination_options, fetcher, renderer, recovery, evidence_dir, browser_checked, progress,
                    client_redirects=client_redirects, saved_capture=saved_capture, retain_raw=reviewer is not None,
                    initial_response=response, initial_analysis=analysis, browser_queue=browser_queue,
                    defer_native=quick is not None)
                checked += int(not destination_pending(decision))
                destinations[target] = decision
                touched.add(target)
        if saved_capture:
            for target in targets:
                decision = destinations[target]
                previous_capture = (saved_capture.destinations.get(target) or {}).get("previous_capture")
                if previous_capture:
                    decision.setdefault("previous_capture", previous_capture)
                if options.find_archived_redirects and not decision.get("archived_route"):
                    if archived := saved_capture.archived_route(target, evidence_dir):
                        decision["archived_route"] = archived

    positions = {a["url"]: i for i, a in enumerate(saved_articles)}
    replaced_previews = set()
    new_targets = []
    destination_batch_size = HTTP_BATCH_SIZE if http_pool else 1
    article_responses = _article_responses(work, fetcher, http_pool, positions, deadline=deadline)
    for i, (article, initial_response, live_seconds) in enumerate(article_responses, start=1):
        if monotonic() >= deadline:
            queue[:0] = [_queue_article(remaining, archive_dir, archive_files) for remaining in work[i - 1:]
                         if remaining.url not in positions]
            break
        if progress:
            progress(f"Article {i}/{len(work)}. Checked {checked} unique destinations.")
        if not article.html and saved_capture:
            article.html, article.captured_at = saved_capture.editor_copy(article.url)
        previous = saved_articles[positions[article.url]] if article.url in positions else None
        retry_article = bool(seed and (seed.get("retry_waiting") or seed.get("retry_unresolved"))
                             and previous and previous.get("operator_retry"))
        reading = read_article(article, publisher=publisher, wp_api=options.wp_api, fetcher=fetcher, recovery=recovery,
                               previous=previous, retry_live=retry_article, continued_at=seed["manifest"]["finished_at"] if previous else "",
                               progress=progress, initial_response=initial_response, live_seconds=live_seconds)
        response = reading.response
        state = reading.state
        if previous and previous["state"] == "partial":
            if state == "unread" or state == "partial" and retry_article:
                previous.update(pending_reason=recovery.stop_reason if recovery.stop_reason in RECOVERY_STOPS else "",
                                recovery_locator=recovery.lookups.get(article.url, {}))
                continue
            replaced_previews.add(article.url)
        archived = ""
        body_hash = ""
        if state != "unread":
            body_hash = _digest(reading.body)
            archived = f"{body_hash}.html.gz"
            path = archive_dir / archived
            if archived not in archive_files:
                _save_gz(path, reading.body)
                archive_files[archived] = _record(path)
        live_gone = response.status in {404, 410} and not response.error
        retry_finished = live_gone and (not recovery.max_requests or recovery.lookups.get(article.url, {}).get("no_snapshot"))
        saved = {
            "url": article.url, "live_url": response.final_url, "title": reading.title or article.title,
            "date": reading.publication, "origins": article.origins, "state": state, "note": reading.note,
            "http_status": response.status, **response.access_details(),
            "content_origin": reading.content_origin,
            **reading.provenance,
            "selector": reading.selector, "archive_file": archived, "body_sha256": body_hash,
            "outbound_occurrences": len(reading.occurrences),
            "operator_retry": state in {"unread", "partial"} and (
                recovery.article_wait_limited or response.problem in {"time_limit", "timeout", "access_challenge", "deferred", "rate_limited"}
                or retry_article and not retry_finished),
            "completeness": {"partial": "preview", "export_only": "editor_or_provider_copy", "unread": "unavailable"}.get(state, "unknown"),
            "pending_reason": recovery.stop_reason if state in {"unread", "partial"} and recovery.stop_reason in RECOVERY_STOPS else "",
            "recovery_locator": recovery.lookups.get(article.url, {}) if state in {"unread", "partial"} else {},
        }
        if previous:
            saved["origins"] = previous["origins"]
        if article.url in positions:
            saved_articles[positions[article.url]] = saved
        else:
            saved_articles.append(saved)
        for occurrence in reading.occurrences:
            target = occurrence.fetch_url
            if target not in destinations:
                destinations[target] = {
                    "requested_url": target, "final_url": "", "http_status": None, "at": "",
                    "technical_state": "not_checked", "source_state": "not_established",
                    "note": "The destination check limit was reached", "findings": [],
                }
                new_targets.append(target)
                if len(new_targets) == destination_batch_size:
                    check_new_targets(new_targets)
                    new_targets.clear()
            reference = {"article_url": article.url, "article_title": reading.title or article.title,
                               "article_state": state, "article_live_url": response.final_url,
                               "article_body_sha256": body_hash, "article_checked_at": response.at,
                               **{f"article_{k}": v for k, v in reading.provenance.items()},
                               **reference_data(occurrence)}
            if not reference["published_at"] and reading.publication:
                reference["published_at"] = reading.publication
            references.append(reference)

    check_new_targets(new_targets)
    if browser_queue:
        browser_queue.drain()
    if quick is not None:
        quick.closed.set()
        for target in tuple(quick.pending):
            if not (repeat := quick.take(target)) or post_url(destinations[target]):
                continue
            decision = analyze_destination(repeat)
            gained = int(destination_pending(destinations[target])) - int(destination_pending(decision))
            if gained > 0 and checked >= options.max_links:
                continue
            if renderer and repeat.status == 200 and repeat.body and repeat.media_type in {
                "text/html", "application/xhtml+xml", "",
            }:
                decision["browser_policy"] = {"state": "budget_pending"}
            _finish_destination(target, decision, repeat, options, fetcher, evidence_dir,
                                retain_raw=True, collect_metadata=False)
            destinations[target] = decision
            checked += gained
    if replaced_previews:
        references = [ref for ref in references
                      if ref["article_url"] not in replaced_previews or ref["article_state"] != "partial"]
        used = {ref["fetch_url"] for ref in references}
        for target in destinations.keys() - used:
            discarded = destinations.pop(target)
            checked -= int(not destination_pending(discarded))
    # A literal hop supplied by a page is checked during the ordinary pass.
    # Guessed aliases and diagnostic fallbacks only use the budget left afterwards.
    followup_destinations = ({target: destinations[target] for target in touched} if deferred_only else destinations)
    followup_references = ([ref for ref in references if ref["fetch_url"] in touched] if deferred_only else references)
    for target, decision in followup_destinations.items():
        if post_url(decision):
            continue
        if reuse_related_observation(decision, destinations):
            continue
        problem = decision.get("fetch_problem")
        if (problem not in DESTINATION_RECOVERY_PROBLEMS or (decision.get("browser") or {}).get("main_status") == 200
                or (seed and decision.get("destination_recovery_version") and not decision.get("destination_recovery_stop"))):
            continue
        if first_pass or monotonic() >= deadline:
            if recovery.max_requests:
                decision.setdefault("destination_recovery_stop", "Alternate address checks are scheduled for a later pass.")
            continue
        if target in prior_destinations:
            previous = prior_destinations[target]
        elif seed and decision.get("destination_recovery_stop"):
            previous = dict(decision)
            decision.pop("destination_recovery_stop", None)
        else:
            previous = fetcher.saved.destinations.get(target) if isinstance(fetcher, ReusingFetcher) else None
        response = Response(target, decision["final_url"], problem=problem)
        recover_destination(decision, response, recovery, evidence_dir, previous,
                            refresh=target in prior_destinations)
    if callable(getattr(type(fetcher), "adopt_verdict", None)):
        for reference in references:
            fetcher.adopt_verdict(reference, destinations[reference["fetch_url"]])
    recovered_destinations = set()
    if (recovery.saved_destinations or options.assistant_search or options.find_destination_search or options.find_recent_destinations
            or options.find_public_redirects or options.find_archived_redirects):
        for decision in destinations.values():
            _refresh_observation(decision)
        recovered_destinations = recovery.restore_previous_destinations(followup_destinations, evidence_dir)
    if options.find_destination_search:
        if first_pass or monotonic() >= deadline:
            if recovery.max_requests:
                for _, decision, _, _ in citation_lookups(followup_destinations):
                    decision.setdefault("citation_lookup", "pending")
        else:
            collect_citation_alternatives(followup_destinations, recovery, evidence_dir, progress,
                                          track_pending=bool(options.staged_workflow and recovery.max_requests))
    if options.find_public_redirects and not first_pass:
        collect_public_routes(followup_references, followup_destinations, recovery, progress)
    if options.find_recent_destinations and not first_pass:
        # Share the existing budget with the search for archived HTTP routes.
        remaining = max(0, recovery.max_requests - recovery.stats["fetch_calls"])
        limit = min(remaining, max(1, remaining // 3)) if options.find_archived_redirects else None
        recovered_destinations.update(collect_recent_snapshots(followup_destinations, recovery, evidence_dir, progress, call_limit=limit))
    _reopen_reviews(references, recovered_destinations)
    if options.find_archived_redirects and not first_pass:
        collect_archived_routes(followup_references, followup_destinations, recovery, evidence_dir, progress)
    if options.find_destination_history and not first_pass:
        collect_destination_history(followup_references, followup_destinations, recovery, evidence_dir,
                                    previous=saved_capture.destinations if saved_capture else None, progress=progress)
    if options.assistant_search:
        queue_assistant_search(followup_references, followup_destinations)
    if saved_capture and scoped_reuse:
        saved_capture.stage_evidence(evidence_dir, observations=(list(destinations.values()), references))
    if isinstance(reviewer, SemanticReviewer):
        from .review_pass import prepare_collection_evidence
        prepare_collection_evidence(out, references, destinations, recovery)
    events = [*seed.get("recovery_events", []), *recovery.events] if seed else recovery.events
    if events:
        _json(evidence_dir / "article-recovery.json", events)
    settings = asdict(options)
    for key in ("inputs", "source_runs"):
        settings[key] = [str(path.resolve()) for path in settings[key]]
    settings["recovery_cache"] = str(options.recovery_cache.resolve()) if options.recovery_cache else None
    for key in ('reuse_run', 'response_store', 'checkpoint_dir'):
        settings[key] = str(Path(settings[key]).resolve()) if settings[key] else None
    browser_enabled = renderer is not None or bool(seed and seed["report"]["summary"].get("browser_enabled"))
    return _finish(out, saved_articles, references, destinations, archive_files, reviewer, browser_enabled,
                   bool(queue or coverage.get("discovery_capped") or (
                       seed and "article_queue" not in seed["report"] and seed["report"]["summary"]["inventory_capped"])),
                   notes,
                   progress, recovery_summary=recovery.summary(),
                   scan_options=settings, publisher=publisher,
                   revision=seed["revision"] if seed else 0,
                   article_queue=queue, inventory_coverage=coverage,
                   browser_budget_used=browser_checked,
                   checkpoint_summary=checkpoint.summary() if checkpoint else None,
                   reuse_summary=saved_capture.summary() if saved_capture else None,
                   publication_dir=seed["source"] if seed else None,
                   automatic_recovery_count=seed.get("automatic_recovery_count") if seed else None,
                   approved_reviewer=reviewer is None or type(reviewer) is SemanticReviewer,
                   targeted_retry=bool(seed and options.staged_workflow and seed.get("deferred_only")))


def _finish(out: Path, saved_articles: list[dict], references: list[dict], destinations: dict[str, dict],
            archive_files: dict[str, dict], reviewer: Reviewer | None, browser_enabled: bool,
            inventory_capped: bool, inventory_notes: list[str],
            progress: Callable[[str], None] | None, *, external_archive: dict | None = None,
            recovery_summary: dict | None = None, scan_options: dict | None = None,
            publisher: str = "", revision: int = 0, reuse_summary: dict | None = None,
            checkpoint_summary: dict | None = None, article_queue: list[dict] | None = None,
            inventory_coverage: dict | None = None, browser_budget_used: int | None = None,
            verified_gzip: dict[str, dict] | None = None, publication_dir: Path | None = None,
            automatic_recovery_count: int | None = None, approved_reviewer: bool = True,
            interim_export: bool = False, pass_report: bool = False, prior_fixes: set | None = None,
            targeted_retry: bool = False) -> dict:
    evidence_dir = out / "evidence"
    fragment_index = {}

    def fragment_exists(evidence_name: str, fragment: str) -> bool:
        if not re.fullmatch(r"evidence/[a-f0-9]{64}\.(?:response|dom)\.gz", evidence_name):
            return False
        if evidence_name not in fragment_index:
            path = out / evidence_name
            if not path.is_file() or path.resolve() != path:
                return False
            with gzip.open(path, "rb") as handle:
                document = BeautifulSoup(handle.read(), "html.parser")
            fragment_index[evidence_name] = {node["id"] for node in document.select("[id]")} | {
                node["name"] for node in document.select("a[name]")}
        return fragment in fragment_index[evidence_name]

    for destination in destinations.values():
        search_state = (destination.get("destination_search") or {}).get("state")
        if search_state in {"pending", "not_configured"} or (search_state == "awaiting_assistant" and identified_source(destination)):
            destination.pop("destination_search")
        reuse_related_observation(destination, destinations)
        _refresh_observation(destination)
        destination["javascript_state"] = javascript_coverage(destination, browser_enabled)
    groups: dict[str, list[dict]] = {}
    if progress and reviewer:
        progress(f"Semantic review covers {len(references)} link occurrences and {len(destinations)} unique destinations.")
    candidates, decisions = classify_review(references, destinations)
    semantic = reviewer.review(references, destinations) if reviewer else {}
    semantic_queue = Counter()
    for index, ref in enumerate(references):
        original = destinations[ref["fetch_url"]]
        verdict = decisions[index] if original.get("x_post") else semantic.get(index) or {}
        previous = ref.get("material_recheck") or ref.get("semantic") or verdict
        stale_verdict = index in candidates and needs_material_recheck(verdict, original)
        if index in candidates and (not completed_semantic_verdict(verdict) or stale_verdict):
            ref["review_pending"] = True
            semantic_queue[review_priority(ref, original)] += 1
            if needs_material_recheck(previous, original):
                ref["material_recheck"] = previous
                ref.pop("review_complete", None)
                if not verdict or stale_verdict:
                    verdict = {"state": "not_established", "reason": "The destination needs another review"}
        else:
            ref.pop("review_pending", None)
            ref.pop("material_recheck", None)
        fallback = ref["semantic"] if ref.get("review_complete") else {"state": original["source_state"], "reason": original["note"]}
        ref["semantic"] = verdict or fallback
    for ref in references:
        groups.setdefault(ref["fetch_url"], []).append(ref)
        alerts = ref["semantic"].get("alerts", [])
        if not alerts:
            continue
        destination = destinations[ref['fetch_url']]
        known = {(finding['kind'], finding['summary']) for finding in destination['findings']}
        for alert in alerts:
            if (alert['kind'], alert['summary']) not in known:
                destination['findings'].append(alert | {'article_url': ref['article_url'], 'surface': 'assistant'})
    for target, decision in destinations.items():
        from .domain_change import refresh_domain_change
        refresh_domain_change(decision,groups[target])
        for ref in groups[target]:
            ref["editorial_review"] = editorial_review(ref, decision, fragment_exists, peers=groups[target])
            ref["classification"] = classify_link(ref, decision)
        decision.pop("archive_follow_up", None)
        if (not identified_source(decision) and not decision.get("recent_snapshot") and recent_snapshot_candidate(decision)
                and any(ref["classification"]["material"] == "not_established" and not ref["classification"].get("dated")
                        for ref in groups[target])):
            decision["archive_follow_up"] = "optional"
        decision.pop("evidence_file", None)
        has_review_proof = any(ref["semantic"]["state"] in {"replaced", "citation_lost", "preserved"}
                               or any(ref["editorial_review"].get(kind) for kind in ("substitution", "citation_loss", "dated_substitution"))
                               for ref in groups[target])
        if (decision["findings"] or decision.get("previous_capture")
                or decision["availability"]["state"] not in {"readable", "file_received"} or has_review_proof):
            filename = _digest(target.encode()) + ".json"
            _json(evidence_dir / filename, {"observation": decision, "occurrences": groups[target]})
            decision["evidence_file"] = f"evidence/{filename}"

    substitutions = {target: {item["kind"] for ref in refs
                              if (item := ref["editorial_review"].get("substitution"))}
                     for target, refs in groups.items()}
    search_states = {search["target"]: search["state"] for destination in destinations.values()
                     if (search := destination.get("destination_search"))}
    files = list(evidence_dir.iterdir())
    summary = {
        "articles_discovered": len(saved_articles),
        "article_states": dict(Counter(a["state"] for a in saved_articles)),
        "archive_articles": sum(bool(a["archive_file"]) for a in saved_articles),
        "archive_files": len(archive_files),
        "archive_bytes": sum(f["bytes"] for f in archive_files.values()),
        "archive_path": "articles", "evidence_path": "evidence",
        "occurrences": len(references), "unique_destinations": len(destinations),
        "technical_states": dict(Counter(destination["technical_state"] for destination in destinations.values())),
        "destination_availability": dict(Counter(
            destination["availability"]["state"] for destination in destinations.values())),
        "x_posts": dict(Counter(post["state"] for destination in destinations.values()
                                if (post := destination.get("x_post")))),
        "semantic_enabled": reviewer is not None,
        "semantic_states": dict(Counter(reference["semantic"]["state"] for reference in references)),
        "substitution_addresses": sum(bool(kinds) for kinds in substitutions.values()),
        "route_substitution_addresses": sum("route" in kinds for kinds in substitutions.values()),
        "direct_citation_loss_addresses": sum(any(ref["editorial_review"].get("citation_loss") for ref in refs)
                                               for refs in groups.values()),
        "dated_substitution_addresses": sum(any(ref["editorial_review"].get("dated_substitution") for ref in refs)
                                            for refs in groups.values()),
        "dated_route_substitution_addresses": sum(any(
            (ref["editorial_review"].get("dated_substitution") or {}).get("kind") == "route" for ref in refs)
            for refs in groups.values()),
        "public_destination_routes": dict(Counter(
            destination["public_route"]["state"] for destination in destinations.values()
            if destination.get("public_route"))),
        "destination_search": dict(Counter(search_states.values())),
        "search_candidate_destinations": sum(bool((destination.get("destination_search") or {}).get("candidates"))
                                             for destination in destinations.values()),
        "citation_alternatives": sum(bool(destination.get("citation_alternative"))
                                     for destination in destinations.values()),
        "verified_copy_destinations": sum(bool(destination.get("verified_copy")) for destination in destinations.values()),
        "archived_destination_routes": dict(Counter(
            destination["archived_route"]["state"] for destination in destinations.values()
            if destination.get("archived_route"))),
        "editorial_actions": dict(Counter(reference["editorial_review"]["action"]["kind"] for reference in references)),
        "classification_version": CLASSIFICATION_VERSION,
        "classification_counts": classification_counts(references),
        "destination_domain_changes": sum(bool(destination.get("destination_change"))
                                          for destination in destinations.values()),
        "preserved_on_different_domain": sum(
            (destination.get("destination_change") or {}).get("material_states") == ["preserved"]
            for destination in destinations.values()),
        "semantic_usage": reviewer.totals if reviewer else {},
        "semantic_queue": sum(semantic_queue.values()),
        "priority_semantic_queue": sum(total for priority, total in semantic_queue.items() if priority >= 3),
        "pending_client_redirects": sum(pending_client_redirect(destination) for destination in destinations.values()),
        "browser_enabled": browser_enabled,
        "browser_budget_used": browser_budget_used if browser_budget_used is not None else sum(
            "browser" in destination for destination in destinations.values()),
        "browser_states": dict(Counter(destination["browser"]["state"] for destination in destinations.values()
                                       if "browser" in destination)),
        "browser_policy": dict(Counter(destination["browser_policy"]["state"] for destination in destinations.values()
                                       if destination.get("browser_policy"))),
        "javascript_coverage": dict(Counter(destination["javascript_state"] for destination in destinations.values())),
        "native_js_observations": {
            "pages": sum((destination.get("browser") or {}).get("transport_profile") == "native_js"
                         for destination in destinations.values()),
            "bytes": sum((destination.get("browser") or {}).get("transport_bytes", 0)
                         for destination in destinations.values()),
            "connections": sum((destination.get("browser") or {}).get("transport_connections", 0)
                               for destination in destinations.values()),
        },
        "destination_recovery_stops": sum(bool(destination.get("destination_recovery_stop"))
                                         for destination in destinations.values()),
        "destinations_with_findings": sum(bool(destination["findings"]) or destination["technical_state"] == "missing"
                                          for destination in destinations.values()),
        "imported_destination_observations": sum(bool(destination.get("destination_provenance"))
                                                 for destination in destinations.values()),
        "previous_destination_observations": sum(bool(destination.get("previous_capture"))
                                                 for destination in destinations.values()),
        "destination_history": historical_counts(destinations),
        "optional_archive_destinations": sum(bool(destination.get("archive_follow_up"))
                                             for destination in destinations.values()),
        "recent_destination_snapshots": dict(Counter(
            destination["recent_snapshot"]["state"] for destination in destinations.values()
            if destination.get("recent_snapshot"))),
        "inventory_capped": inventory_capped,
        "inventory_notes": inventory_notes,
        "access_groups": _access_groups(saved_articles, destinations),
        "automatic_retries": sum(max(0, len(item.get("attempts", [])) - 1)
                                 for item in [*saved_articles, *destinations.values()]),
        "recovery": recovery_summary or {},
        "reused_verdicts": sum(bool(ref.get("review_complete")) for ref in references),
    }
    if reuse_summary:
        summary['reuse'] = reuse_summary
    if checkpoint_summary:
        summary["checkpoint"] = checkpoint_summary
    unread = [a["url"] for a in saved_articles if a["state"] in {"unread", "partial"}]
    articles_due, sources_due = operator_waiting(saved_articles, destinations.values(), references)
    summary["stop_notice"] = stop_notice(summary["recovery"], len(unread), len(articles_due))
    article_queue = article_queue or []
    summary["inventory_coverage"] = dict(inventory_coverage or {}) | {
        "eligible": len(saved_articles) + len(article_queue), "queued": len(article_queue)}
    summary["pending_work"], summary["deferred_hosts"] = pending_collection(article_queue, destinations.values(), summary["recovery"])
    summary["deferred_timeout_destinations"] = sum(group.get("timeouts", 0) for group in summary["deferred_hosts"].values())
    summary["checked_destinations"] = len(destinations) - summary["pending_work"]["links"]
    _, _, pending_recovery = recovery_queue(saved_articles, destinations.values(), references, summary["recovery"])
    summary["pending_recovery"] = pending_recovery
    if targeted_retry:
        summary["targeted_retry"] = True
    if (scan_options or {}).get("staged_workflow") and revision == 0 and summary["recovery"].get("request_limit"):
        summary["pass_lookups_pending"] = bool(destinations and any(
            scan_options.get(key) for key in ("find_recent_destinations", "find_public_redirects",
                                             "find_archived_redirects", "find_destination_history")))
    if (automatic_recovery_count is not None and sum(pending_recovery.values()) >= automatic_recovery_count
            and recovery_status(summary)["state"] == "ready"):
        summary["recovery"]["resume_stalled"] = True
    pending = out / "unread-articles.txt"
    pending.write_text("\n".join(unread) + ("\n" if unread else ""), encoding="utf-8")
    extra_reports = [pending]
    summary["waiting"] = {"articles": len(articles_due), "sources": len(sources_due)}
    for name, urls in zip(WAITING_FILES, (articles_due, sources_due)):
        file = out / name
        file.parent.mkdir(exist_ok=True)
        file.write_text("".join(url + "\n" for url in urls), encoding="utf-8")
        extra_reports.append(file)
    if external_archive is not None:
        summary["external_archive"] = external_archive
    final = can_write_report(summary)
    if final and (scan_options or {}).get("managed_workflow"):
        work = summary["pending_work"]
        deferred = deferred_status(summary["deferred_hosts"])
        guided = scan_options.get("guided_review")
        if guided:
            summary["review_workflow_verified"] = approved_reviewer
        pending = (interim_export or (guided and not approved_reviewer)
                   or unattempted_collection(summary, work, deferred)
                   or any(resumable_collection(summary, work, deferred).values())
                   or recovery_status(summary)["state"] == "ready")
        summary["managed_report_state"] = "interim" if pending else "final"
        if not pending:
            summary["completion_note"] = completion_note(summary)
    if pass_report:
        summary["pass_number"] = revision + 1
        summary["continuation_available"] = bool(
            summary["semantic_queue"] or summary["destination_search"].get("awaiting_assistant")
            or any(summary["pending_work"].values()) or pending_recovery or any(summary["waiting"].values())
            or summary.get("pass_lookups_pending"))
        summary["managed_report_state"] = "interim" if summary["continuation_available"] else "final"
        if not summary["continuation_available"]:
            summary["completion_note"] = completion_note(summary)
        final = True
    summary["artifact_kind"] = "report" if final else "collection"
    if final:
        hosts = {site_host(article["url"]) for article in saved_articles} - {""}
        scope = f"for {next(iter(hosts))}" if len(hosts) == 1 else "for the article sample"
        summary["report_title"] = f"Link Cinderella audit results (full) {scope}"
        summary["short_report_title"] = f"Link Cinderella audit results (short) {scope}"
        summary["summary_title"] = f"Link Cinderella audit summary {scope}"
        summary["lost_source_urls"] = lost_source_count(references)
        summary["report_highlights"] = report_highlights(summary, references)
    data_file, csv_file, markdown = (out / name for name in (REPORT_FILES if final else COLLECTION_FILES))
    data = {"summary": summary, "articles": saved_articles, "article_queue": article_queue,
            "occurrences": references, "destinations": list(destinations.values())}
    if not final and references and not summary["inventory_coverage"].get("preview"):
        from .agent_review import saved_queue
        raw_names = {f"evidence/{file.name}" for file in files
                     if re.fullmatch(r"[0-9a-f]{64}\.(?:response|dom)\.gz", file.name)}
        data["assistant_queue"] = saved_queue(out, references, destinations, summary["semantic_enabled"], raw_names)
    _json(data_file, data)
    if final:
        short_csv = out / SHORT_REPORT_CSV
        fixes_csv = out / FIXES_REPORT_CSV
        article_urls = out / AUDITED_ARTICLES_TXT
        card = out / REPORT_CARD_HTML
        new_fixes = out / NEW_FIXES_CSV if prior_fixes is not None else None
        write_csv(csv_file, short_csv, fixes_csv, references, destinations, new_fixes=new_fixes,
                  prior_fixes=prior_fixes, staged=pass_report)
        if new_fixes is not None:
            extra_reports.append(new_fixes)
        article_urls.write_text("".join(f"{article['url']}\n" for article in saved_articles), encoding="utf-8")
        interim = summary.get("managed_report_state") == "interim" or (
            "managed_report_state" not in summary and (any(summary["pending_work"].values())
            or summary["inventory_coverage"].get("discovery_capped") or recovery_status(summary)["pending"]))
        card.write_text(render_report_card(summary, interim=bool(interim)), encoding="utf-8")
        extra_reports.extend((short_csv, fixes_csv, article_urls, card))
        write_summary(markdown, summary, destinations, publication_dir=publication_dir, references=references)
    else:
        write_collected_links(csv_file, references, destinations)
        write_collection(markdown, summary, saved_articles + article_queue)
    protected = {}
    verified_gzip = verified_gzip or {}
    for file in [*files, data_file, csv_file, markdown, *extra_reports]:
        name = file.relative_to(out).as_posix()
        # Content-addressed files are immutable. Their verified digest was established as they were copied.
        protected[name] = verified_gzip[name] if name in verified_gzip else _record(file)
    queue_source = ({"assistant_queue_source": queue_source_digest(protected, data_file.name, data["assistant_queue"]["evidence"])}
                    if "assistant_queue" in data else {})
    _json(out / "run.json", {"format": RUN_FORMAT, "state": "complete" if final else "saved", "finished_at": checked_at(), **queue_source,
                            "options": scan_options, "publisher": publisher, "revision": revision,
                            "summary": summary, "archive_files": archive_files, "protected_files": protected})
    return summary


def _refresh_observation(observation: dict) -> None:
    from .access_diagnosis import destination_availability, diagnose_access
    from .destination_recovery import refresh_address_findings
    if browser := observation.get("browser"):
        mark_runtime_error(browser)
        if browser.get("internal_error"):
            observation["findings"] = [f for f in observation["findings"] if f.get("surface") != "browser_dom"
                             and f["kind"] not in {"browser_navigation", "browser_hidden_gambling"}]
    minimum_links = {"hidden_gambling_links": 1, "browser_hidden_gambling": 1,
                     "gambling_promotional_links": 1, "gambling_link_cluster": 3}
    findings = []
    for finding in observation["findings"]:
        minimum = minimum_links.get(finding["kind"])
        evidence = finding.get("evidence")
        if minimum and isinstance(evidence, list) and all(isinstance(item, dict) for item in evidence):
            evidence = unlabelled_gambling_evidence(evidence)
            if len(evidence) < minimum:
                continue
            finding = finding | {"evidence": evidence}
        findings.append(finding)
    observation["findings"] = findings
    refresh_content_findings(observation)
    refresh_address_findings(observation)
    from .domain_change import refresh_domain_change
    refresh_domain_change(observation)
    diagnose_access(observation)
    observation["availability"] = destination_availability(observation)
    if post := assess_post(observation):
        observation["x_post"] = post
        observation.pop("destination_search", None)
    else:
        observation.pop("x_post", None)
    target = urlsplit(observation.get("final_url", ""))
    requested_host = site_host(observation["requested_url"])
    # A blocked landing page can still expose an explicit adult destination in
    # the recorded redirect. Keep this as an address signal, never a body verdict.
    if (site_host(observation.get('final_url', '')) != requested_host
            and 'porn' in (target.hostname or '').lower()
            and re.search(r'(?:^|[/_-])(?:porn(?:[-_]?video)?|xxx|sex[-_]?video)(?:[/_.-]|$)',
                          unquote(target.path), re.I)
            and 'porn' not in requested_host
            and not any(f['kind'] == 'adult_destination_address' for f in observation['findings'])):
        observation['findings'].append({'kind':'adult_destination_address', 'severity':'warning',
            'summary':'The redirect URL shows clear signs of adult content. The destination page may be inaccessible',
            'evidence':observation['final_url']})


def _reparse_saved_articles(out, articles, refs, destinations, files, publisher):
    from .article_read import _read_article
    by_article = {}
    for ref in refs:
        by_article.setdefault(ref["article_url"], []).append(ref)
    result = []
    new_links = 0
    changed = 0
    for article in articles:
        url = article["url"]
        prior = by_article.get(url, [])
        name = article.get("archive_file")
        if name not in files:
            result.extend(prior)
            continue
        body = read_verified_gzip(out / "articles" / name, files[name], error="The article copy does not match the manifest")
        parser_url = (article.get("live_url") or url) if article["state"] == "live" else url
        exported = article["state"] == "export_only" or article.get("selector") == "CMS export"
        title, selector, occurrences, access, publication = _read_article(body, parser_url, publisher, exported=exported)
        if not selector or (access and article["state"] != "partial"):
            result.extend(prior)
            continue
        old_by_key = {(ref["url"], ref["anchor"], ref["context"]): ref for ref in prior}
        updated = []
        for item in occurrences:
            target = item.fetch_url
            if target not in destinations:
                destinations[target] = {"requested_url": target, "final_url": "", "http_status": None, "at": "",
                                        "technical_state": "not_checked", "source_state": "not_established",
                                        "note": "The link was found when reparsing the saved article",
                                        "findings": [], "title": "", "excerpt": ""}
                new_links += 1
            data = reference_data(item)
            if not data["published_at"]:
                data["published_at"] = article.get("date") or publication
            key = (data["url"], data["anchor"], data["context"])
            existing = old_by_key.get(key)
            if existing:
                updated.append(existing)
                continue
            updated.append({"article_url": url, "article_title": title or article["title"],
                            "article_state": article["state"], "article_live_url": article["live_url"],
                            "article_body_sha256": article["body_sha256"],
                            "article_checked_at": article.get("source_date") or "",
                            **{"article_" + key: article[key] for key in
                               ("source_scope", "source_date", "source_kind", "source_url", "current_link_presence")
                               if key in article}, **data})
        def identity(ref):
            return ref["url"], ref["anchor"], ref["context"]
        if Counter(map(identity, prior)) == Counter(map(identity, updated)):
            result.extend(prior)
            continue
        changed += 1
        article["outbound_occurrences"] = len(updated)
        result.extend(updated)
    used = {ref["fetch_url"] for ref in result}
    return result, {url: destination for url, destination in destinations.items() if url in used}, new_links, changed


def _reopen_reviews(references, changed, *, reset_second_pass=False):
    if not changed:
        return
    for ref in references:
        if ref["fetch_url"] in changed:
            ref.pop("review_complete", None)
            ref.pop("semantic", None)
            ref.pop("material_recheck", None)
            if reset_second_pass:
                ref.pop("second_pass", None)


def _upgrade_saved_observations(destinations, evidence_files, read_body):
    for destination in destinations:
        raw = destination.get("raw_evidence", "")
        if ("blocks" not in destination and raw in evidence_files and destination.get("technical_state") == "missing"
                and destination.get("http_status") in {404, 410}
                and destination.get("media_type") in {"text/html", "application/xhtml+xml", ""}
                and destination.get("transport_verified") and not destination.get("fetch_problem")
                and not any(f["kind"] == "gambling_error_page" for f in destination["findings"])):
            destination["blocks"] = []
            if finding := gambling_error_page(read_body(raw, 2_500_000)):
                destination["findings"].append(finding)
        if (raw in evidence_files and not destination.get("client_redirect")
                and not (destination.get("title") or destination.get("excerpt"))
                and destination.get("http_status") == 200 and destination.get("technical_state") == "loaded"):
            body = read_body(raw, 16_385)
            response = Response(destination["requested_url"], destination["final_url"], 200,
                                destination.get("media_type", ""), body, problem=destination.get("fetch_problem", ""),
                                truncated=destination.get("truncated", False),
                                transport_verified=destination.get("transport_verified", True))
            if hop := literal_client_redirect(destination, response):
                destination["client_redirect"] = hop | {"problem": "pending", "status": None}
        if ("blocks" not in destination and raw in evidence_files and destination.get("http_status") == 200
                and not destination.get("truncated")):
            body = read_body(raw, 5_000_001)
            refreshed = analyze_destination(Response(
                destination["requested_url"], destination["final_url"], 200,
                destination.get("media_type", ""), body, truncated=len(body) > 5_000_000))
            destination["blocks"] = refreshed.get("blocks", [])
            if "document" in refreshed:
                for field in ("document", "title", "excerpt", "note"):
                    destination[field] = refreshed[field]
            kinds = {f["kind"] for f in destination["findings"]}
            destination["findings"].extend(f for f in refreshed["findings"] if f["kind"] not in kinds)
            if refreshed["source_state"] == "closed":
                destination.update(source_state="closed", note=refreshed["note"])
        browser = destination.get("browser") or {}
        dom = browser.get("dom_evidence", "")
        if post_url(destination) and not destination.get("x_tombstone") and (
                assess_post(destination)["state"] == "unverified"):
            if dom in evidence_files:
                observe_tombstone(destination, read_body(dom, 2_500_000), "browser")
            if raw in evidence_files:
                observe_tombstone(destination, read_body(raw, 2_500_000), "http")
        if "blocks" not in browser and dom in evidence_files and browser.get("main_status") == 200:
            browser["blocks"] = destination_blocks(read_body(dom, 2_500_000))


def review_saved(source: Path, out: Path, *, model: str = DEFAULT_MODEL, budget: float = 0.2,
                 validation_only: bool = False, reviewer: Reviewer | None = None,
                 progress: Callable[[str], None] | None = None, keep_archive_at_source: bool = False,
                 capture_for_review: bool = False, destination_bundles: tuple[Path, ...] = (),
                 find_destination_history: bool = False, previous_bundles: tuple[Path, ...] = (),
                 reparse_articles: bool = False, find_recent_destinations: bool = False,
                 find_public_redirects: bool = False, find_archived_redirects: bool = False,
                 find_destination_search: bool = False, assistant_search: bool = False,
                 source_runs: tuple[Path, ...] = (), publication_dir: Path | None = None,
                 prepared_destinations: dict[str, dict] | None = None, interim_export: bool = False,
                 pass_report: bool = False, prior_fixes: set | None = None) -> dict:
    """Re-evaluate a closed capture. Network lookups require explicit options."""
    source = source.resolve()
    manifest = completed_run(source)
    original_report = verified_report(source, manifest)
    report = original_report
    proof, proof_manifest = source, manifest
    if reparse_articles and (not capture_for_review or keep_archive_at_source):
        raise ValueError("Reparsing articles prepares a new run for review")
    lookups = (find_destination_history or find_recent_destinations or find_public_redirects
               or find_archived_redirects or find_destination_search)
    if destination_bundles or previous_bundles or lookups or source_runs or assistant_search:
        if validation_only or reviewer is not None or not capture_for_review:
            raise ValueError("Importing destination evidence prepares a run for chat review")
        from .continuation import _preserve_reviews, reviewed_path
        if not original_report["summary"].get("semantic_enabled"):
            reviewed = reviewed_path(source)
            if (reviewed / "run.json").is_file():
                proof, proof_manifest = reviewed, completed_run(reviewed)
                report = verified_report(proof, proof_manifest)
        _preserve_reviews(source, report)
    elif reviewer is None and not validation_only:
        for ref in report["occurrences"]:
            if capture_for_review and completed_semantic_verdict(ref.get("semantic", {})):
                ref["review_complete"] = True
            else:
                ref.pop("review_complete", None)
    saved_destinations = report["destinations"]
    search_results = load_assistant_search(source, manifest.get("revision", 0), assistant_search_targets(saved_destinations))
    apply_assistant_search(saved_destinations, search_results)
    saved_summary = report["summary"]
    if validation_only and not saved_summary.get("semantic_enabled"):
        raise ValueError("The source audit has no saved semantic verdicts to revalidate")
    selected_reviewer = None
    if validation_only:
        selected_reviewer = SavedVerdictReviewer(saved_summary["semantic_usage"])
    elif not capture_for_review:
        selected_reviewer = reviewer or SemanticReviewer(model, budget)
    from .agent_review import AssistantReview

    approved_reviewer = (type(selected_reviewer) in (AssistantReview, SemanticReviewer)
                         or (validation_only and saved_summary.get("review_workflow_verified") is True))
    out = out.resolve()
    out.mkdir(parents=True, exist_ok=False)
    (out / "articles").mkdir()
    (out / "evidence").mkdir()
    _json(out / "run.json", {"format": RUN_FORMAT, "state": "running", "started_at": checked_at()})
    archive_files = {}
    files, archive_size = existing_archive(source)
    external_archive = None
    if keep_archive_at_source:
        external_archive = {"run_path": str(source), "files": len(files), "bytes": archive_size}
    for file in files if not keep_archive_at_source else []:
        expected = manifest["archive_files"][file.name]
        _copy_verified(file, out / "articles" / file.name, expected)
        archive_files[file.name] = expected
    archive_names = {article["url"]: article.get("archive_file", "") for article in original_report["articles"]}
    for article in report["articles"]:
        name = archive_names.get(article["url"], "")
        article["archive_file"] = name if name in archive_files else ""
    verified_gzip = {}
    for name, expected in (manifest["protected_files"] | proof_manifest["protected_files"]).items():
        if not re.fullmatch(r"evidence/(?:[0-9a-f]{64}\.(?:response|dom)\.gz|history-[a-f0-9]{64}\.json|article-recovery\.json)", name):
            continue
        file = (proof if name in proof_manifest["protected_files"] else source) / name
        _copy_verified(file, out / name, expected)
        if name.endswith(".gz"):
            verified_gzip[name] = expected
    if prepared_destinations is None:
        def read_copied(name, limit):
            with gzip.open(out / name, "rb") as handle:
                return handle.read(limit)

        _upgrade_saved_observations(report["destinations"], verified_gzip, read_copied)
    else:
        # Publish the same evidence that determined the assistant's review queue.
        report["destinations"] = list(prepared_destinations.values())
    note = ("Revalidated existing evidence locally." if validation_only else
            "Reviewed saved HTTP responses and DOM.")
    if capture_for_review:
        note = "Prepared saved evidence for the assistant."
    notes = [*saved_summary["inventory_notes"], note]
    destinations = {destination["requested_url"]: destination for destination in report["destinations"]}
    if reparse_articles:
        if progress:
            progress(f"Reparsing {len(report['articles'])} saved articles.")
        report["occurrences"], destinations, added, changed = _reparse_saved_articles(
            out, report["articles"], report["occurrences"], destinations, archive_files, manifest.get("publisher", ""))
        notes.append(f"Reparsing updated links in {changed} articles and queued {added} new URLs.")
    if destination_bundles:
        from .destination_evidence import import_bundles
        imported = import_bundles(destination_bundles, destinations, out / "evidence")
        _reopen_reviews(report["occurrences"], imported)
        notes.append(f"Imported new observations for {len(imported)} URLs. "
                     "Prior responses are available for comparison. The import used local bundles.")
    if previous_bundles:
        from .destination_evidence import import_bundles
        previous = import_bundles(previous_bundles, destinations, out / "evidence", previous=True)
        notes.append(f"Added dated responses for {len(previous)} destinations.")
    recovery_stats = dict(saved_summary.get('recovery', {}))
    scan_options = dict(manifest.get("options") or {})
    scan_options.pop("search_providers", None)
    if not pass_report:
        # A standalone review has its own output directory and no earlier pass reports.
        scan_options.pop("staged_workflow", None)
    if lookups or source_runs or assistant_search:
        prior_events = out / "evidence/article-recovery.json"
        events = json.loads(prior_events.read_text(encoding="utf-8")) if prior_events.is_file() else []
        recovery = ArticleRecovery(Fetcher(timeout=8, interval=0.7, max_attempts=1),
                                   Path(recovery_stats.get("cache") or out.parent / ".recovery-cache.sqlite3"),
                                   max_requests=recovery_stats.get("request_limit"),
                                   max_bytes=recovery_stats.get("byte_limit"),
                                   source_runs=list(source_runs), previous=recovery_stats)
        recovery.configure(len(report["articles"]))
        if (find_recent_destinations or find_public_redirects or find_archived_redirects
                or find_destination_search or source_runs or assistant_search):
            for decision in destinations.values():
                _refresh_observation(decision)
        restored = set()
        if source_runs:
            restored = recovery.restore_previous_destinations(destinations, out / "evidence")
            if restored:
                notes.append(f"Retrieved dated copies for {len(restored)} URLs from earlier audits.")
        if find_destination_search:
            scan_options["find_destination_search"] = True
        if find_destination_search or assistant_search:
            collect_citation_alternatives(destinations, recovery, out / "evidence", progress)
        if find_public_redirects:
            collect_public_routes(report["occurrences"], destinations, recovery, progress)
            scan_options["find_public_redirects"] = True
            notes.append("Looked up existing urlscan records for unresolved URLs.")
        if find_archived_redirects:
            collect_archived_routes(report["occurrences"], destinations, recovery, out / "evidence", progress)
            scan_options["find_archived_redirects"] = True
        if find_recent_destinations:
            restored.update(collect_recent_snapshots(destinations, recovery, out / "evidence", progress))
            scan_options["find_recent_destinations"] = True
        _reopen_reviews(report["occurrences"], restored)
        if source_runs:
            sources = scan_options.get("source_runs") or []
            scan_options["source_runs"] = list(dict.fromkeys([*sources, *(str(folder.resolve()) for folder in source_runs)]))
        if find_destination_history:
            collect_destination_history(report["occurrences"], destinations, recovery, out / "evidence", progress=progress)
            scan_options["find_destination_history"] = True
        if recovery.events:
            _json(prior_events, events + recovery.events)
        recovery_stats |= recovery.summary()
        if find_destination_history or find_recent_destinations:
            notes.append("Looked up archived responses for unique unresolved destinations.")
    if assistant_search:
        for decision in destinations.values():
            _refresh_observation(decision)
        queue_assistant_search(report["occurrences"], destinations)
        scan_options["assistant_search"] = True
    if callable(getattr(type(selected_reviewer), 'additional_recovery', None)):
        extra = selected_reviewer.additional_recovery()
        for key in ('requests', 'bytes'):
            recovery_stats[key] = recovery_stats.get(key, 0) + extra.get(key, 0)
        recovery_stats['historical_context'] = extra
    if callable(getattr(type(selected_reviewer), "stage_review_evidence", None)):
        selected_reviewer.stage_review_evidence(out / "evidence")
        usage = selected_reviewer.second_pass_usage()
        for key in ("requests", "bytes"):
            recovery_stats[key] = recovery_stats.get(key, 0) + usage[key]
        recovery_stats["second_pass"] = usage
    return _finish(out, report["articles"], report["occurrences"],
                   destinations, archive_files, selected_reviewer,
                   saved_summary.get("browser_enabled", False) or bool(
                       destination_bundles and any(destination.get("browser") for destination in destinations.values())),
                   saved_summary["inventory_capped"], notes, progress,
                   external_archive=external_archive, recovery_summary=recovery_stats,
                   scan_options=scan_options, publisher=manifest.get("publisher", ""),
                   revision=manifest.get("revision", 0), reuse_summary=saved_summary.get('reuse'),
                   checkpoint_summary=saved_summary.get("checkpoint"), article_queue=report.get("article_queue"),
                   inventory_coverage=saved_summary.get("inventory_coverage"),
                   browser_budget_used=saved_summary.get("browser_budget_used"),
                   verified_gzip=verified_gzip, publication_dir=publication_dir,
                   approved_reviewer=approved_reviewer, interim_export=interim_export, pass_report=pass_report,
                   prior_fixes=prior_fixes, targeted_retry=pass_report and saved_summary.get("targeted_retry", False))


def _merge_browser(decision: dict, initial: Response, after: BrowserResult, evidence_dir: Path) -> None:
    browser = decision["browser"] = {
        "state": after.state, "final_url": after.final_url, "title": after.title, "visible_text": after.visible_text,
        "navigation": after.navigation, "main_status": after.main_status, "problem": after.problem,
        "skipped_requests": after.skipped_requests, "resource_errors": after.resource_errors,
        "limited_resources": after.limited_resources,
        'transport_profile':after.transport_profile, 'transport_bytes':after.transport_bytes,
        'transport_connections':after.transport_connections,
        'transport_version':after.transport_version,
    }
    mark_runtime_error(browser)
    if not after.dom:
        return
    digest = _digest(after.dom)
    filename = f"{digest}.dom.gz"
    _save_gz(evidence_dir / filename, after.dom)
    browser.update(dom_evidence=f"evidence/{filename}", dom_sha256=digest)
    if browser.get("internal_error"):
        return
    if post_url(decision):
        observe_tombstone(decision, after.dom, "browser")
    all_findings = decision["findings"]
    if after.final_url != initial.final_url and after.main_status:
        all_findings.append({"kind": "browser_navigation", "severity": "signal",
                             "summary": "The browser navigated to a different URL", "evidence": after.navigation})
    if after.main_status and 200 <= after.main_status < 300:
        dom_response = Response(initial.requested_url, after.final_url, after.main_status, "text/html", after.dom)
        known = {f["kind"] for f in all_findings}
        analyzed = analyze_destination(dom_response)
        browser["blocks"] = analyzed.get("blocks", [])
        browser.update({key: analyzed.get(key, {} if key == 'page_metadata' else [])
                        for key in ('page_metadata', 'context_blocks')})
        for finding in analyzed["findings"]:
            if finding["kind"] not in known and finding["kind"] != "html_redirect":
                all_findings.append(finding | {"surface": "browser_dom"})
    candidates = [a for a in after.hidden_anchors if GAMBLING.search(a["anchor"])
                  and not same_site(a["href"], site_host(after.final_url))]
    hidden = unlabelled_gambling_evidence(candidates, after.dom, after.final_url)[:12]
    if hidden:
        all_findings.append({"kind": "browser_hidden_gambling", "severity": "warning",
                             "summary": "The browser found hidden elements containing gambling links", "evidence": hidden})


def _access_groups(articles: list[dict], destinations: dict[str, dict]) -> list[dict]:
    groups = {}
    for kind, entries, url_key in (("articles", articles, "live_url"),
                                   ("destinations", destinations.values(), "final_url")):
        for entry in entries:
            problem = entry.get("fetch_problem", "")
            if problem not in {"access_challenge", "rate_limited", "deferred", "timeout", "network_error", "server_error"}:
                continue
            host = entry.get("paused_host") or urlsplit(entry.get(url_key, "")).hostname
            if not host:
                continue
            reason = entry.get("pause_reason") or problem
            provider = entry.get("access_provider", "")
            row = groups.setdefault((host, reason, provider), {
                "host": host, "reason": reason, "provider": provider, "paused": False, "retry_after": "",
                "article_responses": 0, "articles_deferred": 0, "articles_recovered": 0,
                "destination_responses": 0, "destinations_deferred": 0,
                "http_requests": 0,
            })
            row["paused"] |= bool(entry.get("pause_reason")) or problem == "deferred"
            row["retry_after"] = entry.get("retry_after") or row["retry_after"]
            count = kind + "_deferred" if problem == "deferred" else kind.removesuffix("s") + "_responses"
            row[count] += 1
            row["http_requests"] += sum(a.get("requests", 0) for a in entry.get("attempts", []))
            if kind == "articles" and entry.get("state") in {"export_only", "snapshot_only"}:
                row["articles_recovered"] += 1
    for row in groups.values():
        guidance = []
        if row["reason"] == "rate_limited":
            guidance.append("Retry after the indicated delay or agree on a time with the site owner.")
        if row["article_responses"] or row["articles_deferred"]:
            guidance.append("For articles, provide a recent CSV or WXR export or a public WordPress API URL.")
            guidance.append("Import a dated copy to show the article as of the snapshot date.")
        if row["destination_responses"] or row["destinations_deferred"]:
            guidance.append("For destinations, recheck later or verify the URL with the site owner.")
        row["guidance"] = guidance
    return sorted(groups.values(), key=lambda x: (x["host"], x["reason"], x["provider"]))


def cleanup(root: Path, *, confirmed: bool) -> dict:
    if confirmed:
        from .continuation import audit_lock
        with audit_lock(root.resolve()):
            return cleanup_archive(root, confirmed=True)
    return cleanup_archive(root, confirmed=False)
