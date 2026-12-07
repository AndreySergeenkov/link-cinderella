from __future__ import annotations

import gzip
import hashlib
import io
import json
import math
import re
import sqlite3
import time
from collections import Counter
from contextlib import closing
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlencode, urlsplit

from bs4 import BeautifulSoup

from . import article_time

from .discovery import Article, INVENTORY_LIMIT
from .destination_recovery import identified_source, pending_client_redirect
from .html import compact, parse_article
from .net import Fetcher, HostPause, Response, checked_at, retry_deadline, saved_pause_until, site_host, url_for_fetch
from .settings import MAX_BROWSER_CHECKS, MAX_DESTINATIONS


RECOVERY_STOPS = {"byte_limit", "request_limit", "service_pause"}
RECOVERY_SERVICES = {"archive.org", "web.archive.org", "index.commoncrawl.org", "data.commoncrawl.org",
                     "urlscan.io"}


def default_recovery_requests(article_count: int) -> int:
    return max(80, 8 * article_count)


def default_recovery_bytes(article_count: int) -> int:
    return max(40_000_000, 12_000_000 * article_count)


def destination_timeout(record):
    return (record.get("fetch_problem") in {"time_limit", "timeout"}
            and (record.get("availability") or {}).get("state") not in {
                "readable", "explicitly_unavailable", "domain_sale_redirect", "domain_sale_page", "service_closed",
            })


def destination_deferred(record):
    return ((record.get("fetch_problem") == "deferred"
             or (destination_timeout(record) and not record.get("timeout_retry")))
            and (record.get("x_post") or {}).get("state") not in {"available", "missing"}
            and not identified_source(record))


def destination_pending(record, ready_deferred=None):
    if destination_deferred(record):
        return ready_deferred is None or record["requested_url"] in ready_deferred
    return record.get("technical_state") == "not_checked"


def _paused_host(record):
    return record.get("paused_host") or urlsplit(record.get("final_url") or record["requested_url"]).hostname


def _operator_source_retry(record):
    return record.get("pause_reason") in {"access_challenge", "rate_limited"} or bool(record.get("access_provider"))


def pending_collection(article_queue, destinations, recovery):
    hosts = {}
    work = {"articles": len(article_queue), "links": 0, "browser": 0}
    limits = recovery.get("rate_limits", {})
    for record in destinations:
        work["links"] += destination_pending(record)
        work["browser"] += (record.get("browser_policy") or {}).get("state") == "budget_pending" and not identified_source(record)
        if not destination_deferred(record):
            continue
        host = _paused_host(record)
        host_pause = limits.get(host, {})
        until = max(saved_pause_until(record.get("pause_until"), record.get("at"), record.get("pause_reason"),
                                      record.get("retry_after")), host_pause.get("until", 0))
        group = hosts.setdefault(host, {"count": 0, "until": 0, "reason": ""})
        group["count"] += 1
        reason = "timeout" if destination_timeout(record) else record.get("pause_reason") or "site_pause"
        reasons = group.setdefault("reasons", {})
        reasons[reason] = reasons.get(reason, 0) + 1
        if destination_timeout(record):
            group["timeouts"] = group.get("timeouts", 0) + 1
        if _operator_source_retry(record):
            group["operator_only"] = group.get("operator_only", 0) + 1
        if until >= group["until"]:
            group.update(until=until, reason=host_pause.get("reason") or record.get("pause_reason", ""),
                         provider=host_pause.get("provider") or record.get("access_provider", ""),
                         retry_after=host_pause.get("retry_after") or record.get("retry_after", ""),
                         status=host_pause.get("status") or record.get("http_status"))
    return work, hosts


def deferred_hosts(destinations, recovery):
    return pending_collection((), destinations, recovery)[1]


def deferred_status(hosts, *, now=None):
    now = time.time() if now is None else now
    waiting = [group["until"] for group in hosts.values() if group["until"] > now]
    automatic = [group["until"] for group in hosts.values()
                 if group["until"] > now and group["count"] > group.get("operator_only", 0)]
    reasons = Counter()
    for group in hosts.values():
        reasons.update(group.get("reasons") or {group.get("reason") or "site_pause": group["count"]})
    return {"total": sum(group["count"] for group in hosts.values()),
            "timeouts": sum(group.get("timeouts", 0) for group in hosts.values()),
            "ready": sum(group["count"] for group in hosts.values() if group["until"] <= now),
            "ready_automatic": sum(group["count"] - group.get("operator_only", 0)
                                   for group in hosts.values() if group["until"] <= now),
            "reasons": dict(reasons),
            "retry_after": datetime.fromtimestamp(min(waiting), timezone.utc).isoformat() if waiting else None,
            "automatic_retry_at": min(automatic, default=None)}


def deferred_retry_note(deferred):
    total = deferred["total"]
    if not total:
        return ""
    label = "1 URL" if total == 1 else f"{total:,} URLs"
    note = f"Checks for {label} were deferred. You can ask your assistant to retry them in this same audit."
    if timeouts := deferred.get("timeouts", 0):
        label = "1 URL" if timeouts == 1 else f"{timeouts:,} URLs"
        note += f" The retry queue includes {label} that timed out."
    ready = deferred["ready"]
    if ready == total:
        return note + (" It can be retried now." if total == 1 else " All can be retried now.")
    if ready:
        return note + f" {ready:,} can be retried now, and the rest after their site pauses end."
    return note + " Retry these checks after the site pauses end."


def ready_deferred_urls(destinations, hosts, now, *, operator_requested=False):
    return {d["requested_url"] for d in destinations
            if destination_deferred(d) and hosts[_paused_host(d)]["until"] <= now
            and (operator_requested or not _operator_source_retry(d))}


def operator_waiting(articles, destinations, references):
    """List articles and sources that still need an operator-requested check."""
    articles_due = [a["url"] for a in articles if a.get("operator_retry") and a["state"] in {"unread", "partial"}]
    undetermined = {r["fetch_url"] for r in references
                    if (r.get("classification") or {}).get("material") in {"not_established", "pending_review"}}
    sources = []
    for d in destinations:
        post_state = (d.get("x_post") or {}).get("state")
        if d["requested_url"] not in undetermined or post_state in {"available", "missing"} or identified_source(d):
            continue
        access = d.get("availability", {}).get("state")
        if access in {"access_restricted", "timeout", "network_error", "dns_error", "tls_certificate_error",
                      "tls_error", "server_error"} or destination_timeout(d) or destination_deferred(d) or post_state == "unverified":
            sources.append(d["requested_url"])
    return articles_due, sources


def resumable_collection(summary, work, deferred, *, deferred_only=False):
    """Count the collection work eligible now, within the hard limits of an audit."""
    links = deferred["ready"] if deferred_only else work["links"] - deferred["total"] + deferred["ready_automatic"]
    return {
        "articles": work["articles"] if not deferred_only and summary.get("articles_discovered", 0) < INVENTORY_LIMIT else 0,
        "links": links if summary.get("checked_destinations", 0) < MAX_DESTINATIONS else 0,
        "browser": work["browser"] if not deferred_only and summary.get("browser_budget_used", 0) < MAX_BROWSER_CHECKS else 0,
    }


def unattempted_collection(summary, work, deferred):
    """Coverage gaps where the requested primary checks have yet to run."""
    return bool(work["articles"] or work["browser"] or work["links"] > deferred["total"]
                or (summary.get("inventory_coverage") or {}).get("discovery_capped"))


def recovery_queue(articles, destinations, references, recovery):
    """Find the work that a later pass can pick up from saved evidence."""
    from .x_posts import post_url
    legacy = not articles or "pending_reason" not in articles[0]
    legacy_pending = legacy and (recovery.get("stop_reason") in RECOVERY_STOPS
                                 or recovery.get("bytes", 0) >= recovery.get("byte_limit", float("inf"))
                                 or recovery.get("requests", 0) >= recovery.get("request_limit", float("inf")))
    unread = [a for a in articles if not a.get("operator_retry") and a["state"] in {"unread", "partial"}
              and (a.get("pending_reason") in RECOVERY_STOPS or legacy_pending)]
    settled = set()
    counts = Counter(articles=len(unread))
    for decision in destinations:
        if post_url(decision) or identified_source(decision):
            settled.add(decision["requested_url"])
            continue
        route = decision.get("public_route") or {}
        if (route.get("detail_state") == "pending" or any(
                (decision.get(key) or {}).get("state") == "pending"
                for key in ("historical_context", "recent_snapshot", "public_route", "archived_route"))):
            counts["archives"] += 1
        if pending_client_redirect(decision):
            counts["redirects"] += 1
        if decision.get("destination_recovery_stop"):
            counts["destinations"] += 1
        if decision.get("citation_lookup") in {"pending", "retry"}:
            counts["citations"] += 1
    review = [r for r in references if r.get("second_pass", {}).get("page", {}).get("budget_exhausted")
              and r.get("semantic", {}).get("state") == "not_established" and r.get("fetch_url") not in settled]
    counts["review"] = len(review)
    return unread, review, {key: value for key, value in counts.items() if value}


def recovery_status(summary: dict) -> dict:
    prior = summary.get("recovery") or {}
    counts = summary.get("pending_recovery")
    if counts is None:
        counts = {
            "articles": (summary.get("stop_notice") or {}).get("unread_articles", 0)
                        if prior.get("stop_reason") in RECOVERY_STOPS else 0,
            "archives": sum(summary.get(key, {}).get("pending", 0) for key in (
                "destination_history", "recent_destination_snapshots", "archived_destination_routes",
                "public_destination_routes")),
            "redirects": summary.get("pending_client_redirects", 0),
            "destinations": summary.get("destination_recovery_stops", 0),
        }
    counts = {key: value for key, value in counts.items() if value and key != "search"}
    pending = sum(counts.values())
    if not pending:
        return {"pending": 0, "state": "complete"}
    result = {"pending": pending, "work": counts}
    paused_until = max(prior.get("pause_until", 0), max((
        pause["until"] for host, pause in prior.get("rate_limits", {}).items() if host in RECOVERY_SERVICES
    ), default=0))
    if prior.get("request_limit") == 0:
        return result | {"state": "disabled", "message": "Network recovery is disabled."}
    if paused_until > time.time():
        stamp = datetime.fromtimestamp(paused_until, timezone.utc).isoformat(timespec="seconds")
        return result | {"state": "paused", "retry_after": stamp,
                         "message": f"A recovery service paused requests. Retry after {stamp}."}
    if (prior.get("stop_reason") in {"byte_limit", "request_limit"}
            or max(prior.get("requests", 0), prior.get("fetch_calls", 0)) >= prior.get("request_limit", float("inf"))
            or prior.get("bytes", 0) >= prior.get("byte_limit", float("inf"))):
        return result | {"state": "budget", "message": "The recovery request or data limit was reached. "
                                                       "Increase the limit to continue these checks."}
    if prior.get("resume_stalled"):
        return result | {"state": "stalled", "message": "The last automatic retry closed no pending checks. "
                                                         "Retry manually when the service is available."}
    return result | {"state": "ready", "message": "Supplementary checks can continue within the current recovery limits."}


def megabytes(value: float | None) -> int | None:
    if value is None:
        return None
    if not math.isfinite(value) or value <= 0 or not math.isfinite(value * 1_000_000):
        raise ValueError("Provide a positive data limit in MB")
    return max(1, int(value * 1_000_000))


def same_article(first: str, second: str) -> bool:
    """Archives may normalize scheme, www and the final slash, but not a story path or query."""
    try:
        a, b = urlsplit(url_for_fetch(first)), urlsplit(url_for_fetch(second))
        return (site_host(first), a.path.rstrip("/"), a.query) == (site_host(second), b.path.rstrip("/"), b.query)
    except ValueError:
        return False


def replay_parts(url: str) -> tuple[str, str]:
    parts = urlsplit(url)
    match = re.fullmatch(r"/web/(\d{14})(?:id_)?/(https?://.+)", parts.path + ("?" + parts.query if parts.query else ""))
    if parts.hostname != "web.archive.org" or not match:
        raise ValueError("The archive response is not an exact snapshot of the page")
    datetime.strptime(match[1], "%Y%m%d%H%M%S")
    return match[1], match[2]


class ArticleRecovery:
    """Bounded, serial retrieval of article copies. The cache contains locators, never article bodies."""

    def __init__(self, fetcher: Fetcher, cache: Path, *, max_requests: int | None, source_runs: list[Path],
                 max_bytes: int | None = None, previous: dict | None = None):
        self.fetcher, self.cache = fetcher, cache
        previous = previous or {}
        self.automatic_budget = max_requests is None
        self.max_requests = (max(default_recovery_requests(0), previous.get("request_limit", 0))
                             if self.automatic_budget else max_requests)
        self.automatic_byte_budget = max_bytes is None
        self.byte_limit = (max(default_recovery_bytes(0), previous.get("byte_limit", 0))
                           if self.automatic_byte_budget else max_bytes)
        self.archive_seconds = previous.get("article_archive_seconds", 0.0)
        self.auto_archive_seconds = previous.get("automatic_article_archive_seconds", self.archive_seconds)
        self.retry_article_seconds = article_time.ARTICLE_SECONDS
        self.article_wait_limited = False
        self.previous_bytes = previous.get("bytes", 0)
        self.lookups: dict[str, dict] = {}
        self.saved: dict[str, tuple[Path, dict, dict]] = {}
        self.saved_destinations: dict[str, list[tuple[Path, dict, dict]]] = {}
        self.stats: Counter = Counter()
        self.stats.update({name: previous.get(name, 0) for name in ("cache_hits", "no_snapshot", "failures")})
        self.stats["fetch_calls"] = previous.get("fetch_calls", previous.get("requests", 0))
        now = time.time()
        if isinstance(fetcher, Fetcher):
            fetcher.requests = previous.get("requests", 0)
            fetcher.received_bytes = self.previous_bytes
            for host, record in previous.get("rate_limits", {}).items():
                if record["until"] > now and (host not in fetcher.deferred or fetcher.deferred[host].until < record["until"]):
                    fetcher.deferred[host] = HostPause(**record)
        self.failures = 0
        self.paused = ""
        self.stop_reason = ""
        self.pause_until = 0.0
        self.events: list[dict] = []
        self.notes: set[str] = set()
        self.sources: Counter = Counter(previous.get("recovered", {}))
        self.service_checked = False
        if previous.get("pause_until", 0) > now:
            self.paused = previous.get("paused") or "The archive service is temporarily paused"
            self.stop_reason = "service_pause"
            self.pause_until = previous["pause_until"]
            self.service_checked = True
        # Read each selected manifest once, then look up articles in constant time.
        if source_runs:
            from .artifacts import completed_run, verified_report
            from .history import saved_destination_copy
            for folder in source_runs:
                folder = folder.resolve()
                manifest = completed_run(folder)
                report = verified_report(folder, manifest)
                for article in report["articles"]:
                    if article.get("archive_file"):
                        self.saved.setdefault(article["url"], (folder, manifest, article))
                for destination in report["destinations"]:
                    if snapshot := saved_destination_copy(destination):
                        self.saved_destinations.setdefault(destination["requested_url"], []).append(
                            (folder, manifest["protected_files"], snapshot))

    def restore_previous_destinations(self, destinations, evidence_dir):
        from .continuation import _copy_checked
        from .editorial_report import UNRESOLVED_ROUTE_STATES
        from .history import observation_time

        restored = set()
        for target, sources in self.saved_destinations.items():
            decision = destinations.get(target)
            if not decision or decision["availability"]["state"] not in UNRESOLVED_ROUTE_STATES:
                continue
            observed_at = observation_time(decision.get("at"))
            attached_at = observation_time((decision.get("previous_capture") or {}).get("at"))
            if not observed_at:
                continue
            for folder, protected, old in sorted(sources, key=lambda source: observation_time(source[2]["at"]), reverse=True):
                captured = observation_time(old["at"])
                if not captured < observed_at or (attached_at and captured <= attached_at):
                    continue
                names = [name for name in (old.get("raw_evidence"), (old.get("browser") or {}).get("dom_evidence")) if name]
                if not names or any(not re.fullmatch(r"evidence/[a-f0-9]{64}\.(?:response|dom)\.gz", name)
                                    or name not in protected for name in names):
                    continue
                for name in names:
                    path = evidence_dir / Path(name).name
                    if not path.exists():
                        _copy_checked(folder / name, path, protected[name])
                decision["previous_capture"] = old
                self.sources["saved destinations"] += 1
                restored.add(target)
                break
        return restored

    def configure(self, article_count: int) -> None:
        if self.automatic_budget:
            self.max_requests = max(self.max_requests, default_recovery_requests(article_count))
        if self.automatic_byte_budget:
            self.byte_limit = max(self.byte_limit, default_recovery_bytes(article_count))
        if isinstance(self.fetcher, Fetcher):
            self.fetcher.request_limit = self.max_requests
            self.fetcher.byte_limit = self.byte_limit

    def _cached(self, url: str) -> dict | None:
        if url in self.lookups:
            return self.lookups[url]
        if not self.cache.is_file():
            return None
        try:
            with closing(sqlite3.connect(self.cache, timeout=article_time.timeout(5))) as db:
                row = db.execute("SELECT value, expires FROM locators WHERE url = ?", (url,)).fetchone()
        except sqlite3.Error:
            self.notes.add("The snapshot location cache is unavailable. Current limits apply.")
            return None
        if row and row[1] > time.time():
            value = json.loads(row[0])
            # Older releases kept absence and transport errors for hours. Refresh those entries.
            if value == {} or "error" in value:
                return None
            self.stats["cache_hits"] += 1
            self.lookups[url] = value
            return self.lookups[url]
        return None

    def _remember(self, url: str, value: dict, ttl: int) -> None:
        self.lookups[url] = value
        self.cache.parent.mkdir(parents=True, exist_ok=True)
        try:
            with closing(sqlite3.connect(self.cache, timeout=article_time.timeout(5))) as db:
                db.execute("CREATE TABLE IF NOT EXISTS locators (url TEXT PRIMARY KEY, value TEXT, expires REAL)")
                db.execute("DELETE FROM locators WHERE expires < ?", (time.time(),))
                db.execute("INSERT OR REPLACE INTO locators VALUES (?, ?, ?)",
                           (url, json.dumps(value, ensure_ascii=False), time.time() + ttl))
                db.commit()
        except sqlite3.Error:
            self.notes.add("The snapshot location cache is unavailable. Current limits apply.")

    def fetch(self, url: str, limit: int = 2_000_000, *, diagnostic_tls: bool = False,
              archive_only: bool = False, common_crawl: bool = False,
              span: tuple[int, int] | None = None, urlscan: bool = False, urlscan_key: str = "",
              archive_capture: bool = False, related: bool = False) -> Response:
        if self.stats["fetch_calls"] >= self.max_requests:
            self.stop_reason = "request_limit"
            self.notes.add("The shared recovery request limit was reached. The remaining queue is in the report.")
            return Response(url, url, error="The recovery request limit was reached", problem="budget_exhausted")
        self.stats["fetch_calls"] += 1
        if diagnostic_tls:
            # Diagnostic socket access must not inherit a host's failed normal
            # handshake, but shares the same request/data budget.
            method = getattr(self.fetcher, 'fetch_tls_diagnostic', None)
            result = method(url, limit=limit) if callable(method) else Response(url,url,error='TLS diagnostics are unavailable')
        elif common_crawl:
            result = self.fetcher.fetch_common_crawl(url, limit, span)
        elif urlscan:
            result = self.fetcher.fetch_urlscan(url, limit, api_key=urlscan_key)
        elif archive_capture:
            result = self.fetcher.fetch_archive_capture(url, limit)
        elif archive_only:
            result = self.fetcher.fetch_archive(url, limit=limit)
        elif related:
            result = self.fetcher.fetch_related(url, limit=limit)
        else:
            result = self.fetcher.fetch(url, limit=limit)
        self.events.append({"url": url, "status": result.status, "at": result.at,
                            "bytes": len(result.body), "problem": result.problem, "error": result.error})
        if result.problem == "budget_exhausted":
            self.stop_reason = ("byte_limit" if isinstance(self.fetcher, Fetcher)
                                and self.fetcher.received_bytes >= self.byte_limit else "request_limit")
            self.notes.add(result.error)
        return result

    def recover(self, article: Article, *, operator_retry: bool = False) -> dict | None:
        saved = self.saved.get(article.url)
        if saved:
            folder, manifest, record = saved
            filename = record["archive_file"]
            if not re.fullmatch(r"[a-f0-9]{64}\.html\.gz", filename):
                raise ValueError("Invalid saved article path")
            path = folder / "articles" / filename
            expected = manifest["archive_files"].get(filename)
            if path.is_file() and path.resolve() == path and expected:
                packed = path.read_bytes()
                if len(packed) != expected["bytes"] or hashlib.sha256(packed).hexdigest() != expected["sha256"]:
                    raise ValueError("The saved article does not match the manifest")
                with gzip.GzipFile(fileobj=io.BytesIO(packed), mode="rb") as handle:
                    body = handle.read(5_000_001)
                if len(body) <= 5_000_000:
                    from .artifacts import capture_data_name
                    data = self._accept(body, article.url, record.get("source_date") or "",
                                        "saved run", str(folder / capture_data_name(manifest)),
                                        exported=record.get("selector") == "CMS export")
                    if data:
                        data["source_saved_at"] = manifest["finished_at"]
                        return data
        if not self.max_requests:
            return None
        if self.paused:
            self.stats["skipped_after_pause"] += 1
            return None
        # Budget the start of automatic lookups. A snapshot already being fetched
        # keeps the time remaining for its article, even near the batch threshold.
        if not operator_retry and self.auto_archive_seconds >= article_time.AUTOMATIC_ARCHIVE_SECONDS:
            self.article_wait_limited = True
            return None
        start = time.monotonic()
        try:
            with article_time.window(self.retry_article_seconds if operator_retry else article_time.ARTICLE_SECONDS):
                article_time.remaining()
                return self._archive_copy(article)
        except article_time.DeadlineExpired:
            self.article_wait_limited = True
            return None
        finally:
            elapsed = time.monotonic() - start
            self.archive_seconds += elapsed
            if not operator_retry:
                self.auto_archive_seconds += elapsed

    def _archive_copy(self, article):
        if not self.service_checked:
            self.service_checked = True
            prior = self._cached("@wayback-service")
            if prior:
                self.paused = prior["pause"]
                self.stop_reason = "service_pause"
                self.pause_until = prior.get("until", 0.0)
                self.notes.add("The archive service is still paused. Retry later or provide article copies.")
        if self.paused:
            self.stats["skipped_after_pause"] += 1
            return None
        locator = self._cached(article.url)
        if locator is None:
            api_url = "https://archive.org/wayback/available?" + urlencode({"url": article.url})
            response = self.fetch(api_url, limit=100_000)
            if response.status != 200 or response.error or response.truncated:
                self._failure(response)
                return None
            try:
                closest = json.loads(response.body).get("archived_snapshots", {}).get("closest", {})
                locator = {"snapshot": closest["url"]} if closest.get("available") and str(closest.get("status")) == "200" else {"no_snapshot": True}
                if "snapshot" in locator:
                    _, original = replay_parts(locator["snapshot"])
                    if not same_article(original, article.url):
                        raise ValueError("The snapshot belongs to a different URL")
            except (ValueError, TypeError, AttributeError, KeyError) as exc:
                self.notes.add(f"The archive returned invalid data: {exc}")
                self._failure(response)
                return None
            self.failures = 0
            self._remember(article.url, locator, 7 * 86400 if "snapshot" in locator else 5 * 60)
        snapshot = locator.get("snapshot")
        if not snapshot:
            self.stats["no_snapshot"] += 1
            return None
        try:
            stamp, original = replay_parts(snapshot)
            if not same_article(original, article.url):
                raise ValueError("The cache points to a different article")
        except ValueError as exc:
            self.notes.add(str(exc))
            return None
        raw_url = f"https://web.archive.org/web/{stamp}id_/{original}"
        article_time.remaining()
        response = self.fetch(raw_url, limit=5_000_000)
        try:
            actual_stamp, actual_url = replay_parts(response.final_url)
            valid_url = same_article(actual_url, article.url)
        except ValueError:
            valid_url = False
        if response.status != 200 or response.error or response.truncated or not valid_url:
            self._failure(response)
            return None
        self.failures = 0
        date = datetime.strptime(actual_stamp, "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc).isoformat()
        data = self._accept(response.body, article.url, date, "Wayback", response.final_url)
        if not data:
            self.notes.add("Skipped a snapshot with no identifiable article body.")
        return data

    def _accept(self, body: bytes, url: str, date: str, kind: str, source_url: str, *, exported: bool = False) -> dict | None:
        if body.startswith(b"\x1f\x8b"):
            try:
                with gzip.GzipFile(fileobj=io.BytesIO(body)) as handle:
                    body = handle.read(5_000_001)
            except (OSError, EOFError):
                return None
            if len(body) > 5_000_000:
                return None
        title, selector, links = parse_article(body, url, exported=exported)
        soup = BeautifulSoup(body, "html.parser")
        nodes = [soup] if exported else soup.select(selector) if selector else []
        if not nodes or max(len(compact(node.get_text(" ", strip=True))) for node in nodes) < 200:
            return None
        return {"body": body, "title": title, "selector": selector, "occurrences": links,
                "source_date": date, "source_kind": kind, "source_url": source_url,
                "source_scope": "historical_copy", "current_link_presence": "not_established"}

    def _failure(self, response: Response) -> None:
        if response.problem == "time_limit":
            raise article_time.DeadlineExpired("Article archive wait limit reached")
        self.failures += 1
        self.stats["failures"] += 1
        if (response.status == 429 or response.pause_reason
                or response.problem in {"rate_limited", "access_challenge", "deferred", "budget_exhausted"}
                or self.failures >= 2):
            self.paused = response.error or "Repeated archive service errors"
            if response.problem != "budget_exhausted":
                self.stop_reason = "service_pause"
                self.notes.add("The archive service is paused after an access failure. Retry later or provide a CMS export.")
                now = time.time()
                self.pause_until = max(now + 15 * 60, retry_deadline(response.retry_after, default_seconds=15 * 60))
                self._remember("@wayback-service", {"pause": self.paused, "until": self.pause_until},
                               math.ceil(self.pause_until - now))

    def summary(self) -> dict:
        now = time.time()
        deferred = self.fetcher.deferred if isinstance(self.fetcher, Fetcher) else {}
        rate_limits = {host: asdict(pause) for host, pause in deferred.items()
                       if pause.until > now}
        return {**self.stats, "article_archive_seconds": self.archive_seconds,
                "automatic_article_archive_seconds": self.auto_archive_seconds,
                "requests": self.fetcher.requests if isinstance(self.fetcher, Fetcher) else self.stats["fetch_calls"],
                "bytes": self.fetcher.received_bytes if isinstance(self.fetcher, Fetcher) else self.previous_bytes + sum(e["bytes"] for e in self.events),
                "request_limit": self.max_requests, "byte_limit": self.byte_limit, "automatic_budget": self.automatic_budget,
                "automatic_byte_budget": self.automatic_byte_budget,
                "recovered": dict(self.sources), "paused": self.paused,
                "stop_reason": self.stop_reason, "pause_until": self.pause_until, "rate_limits": rate_limits,
                "cache": str(self.cache), "notes": sorted(self.notes)}


def stop_notice(summary: dict, unread_articles: int, waiting_articles: int = 0) -> dict | None:
    """Give the CLI, chat and report the same short explanation and applicable next steps."""
    if not unread_articles:
        return None
    reason = summary.get("stop_reason", "")
    export = "Provide a CMS export or a public API URL."
    if waiting_articles == unread_articles:
        reason = "operator_retry"
        message = "Article text is still unavailable after the bounded checks."
        actions = ["Ask to retry the articles in waiting/articles.txt when convenient.", export]
    elif summary.get("request_limit") == 0:
        reason = "disabled"
        message = "Network recovery for article copies is disabled."
        actions = ["Enable recovery and check the remaining articles.", export]
    elif reason == "request_limit":
        message = f"Article copy recovery reached the request limit ({summary['request_limit']})."
        actions = ["Raise the request limit and resume the saved run.", export]
    elif reason == "byte_limit":
        message = f"Article copy recovery reached its data limit of {summary['byte_limit'] / 1_000_000:g} MB."
        actions = ["Raise the data limit and resume the saved run.", export]
    elif reason == "service_pause" or summary.get("paused"):
        reason = "service_pause"
        message = "Article copy recovery is paused because the archive service restricted access or timed out."
        minutes = max(1, int((summary.get("pause_until", 0) - time.time() + 59) // 60))
        retry = f"Retry after the pause ends (about {minutes} min)." if summary.get("pause_until") else "Retry after the pause ends."
        actions = [retry, export]
    else:
        reason = "copies_unavailable"
        message = "Article text was unavailable for some URLs in the sources checked."
        actions = [export, "Provide a saved audit with copies of these articles."]
    notice = {"reason": reason, "message": f"{message} Articles still to collect: {unread_articles}.",
              "unread_articles": unread_articles, "actions": actions,
              "remaining_urls_file": "unread-articles.txt"}
    if reason == "byte_limit":
        notice["suggested_recovery_mb"] = max(1, math.ceil(summary["byte_limit"] * 2 / 1_000_000))
    return notice
