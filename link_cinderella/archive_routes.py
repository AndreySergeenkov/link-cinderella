"""Recover dated HTTP redirects from existing public archive captures."""
from collections import Counter
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import hashlib
import json
import re
from urllib.parse import urlencode, urljoin, urlsplit
import zlib

from bs4 import BeautifulSoup

from .artifacts import save_gzip
from .common_crawl import CommonCrawl
from .destination_recovery import REDIRECT_CODES, observed_http_route, public_lookup_url
from .editorial_report import UNRESOLVED_ROUTE_STATES, dated_substitution, route_priority, route_substitution
from .net import url_for_fetch
from .recovery import replay_parts


WAYBACK = "https://web.archive.org"
STAMP = "%Y%m%d%H%M%S"
NEAR = timedelta(hours=1)
HEAD_LIMIT = 65_536


def _date(stamp):
    return datetime.strptime(stamp, STAMP).replace(tzinfo=timezone.utc)


def _replay(stamp, target):
    return f"{WAYBACK}/web/{stamp}id_/{target}"


def _selection(location, target, stamp):
    try:
        location = urljoin(WAYBACK, location)
        selected, archived = replay_parts(location)
        if (urlsplit(location).scheme == "https" and url_for_fetch(archived) == target and selected != stamp
                and abs(_date(selected) - _date(stamp)) <= NEAR):
            return selected
    except ValueError:
        pass
    return None


def _capture(recovery, target, stamp, anchor):
    """Resolve at most one archive time-selection redirect for the same exact URL."""
    for _ in range(2):
        if recovery.paused or recovery.stop_reason in {"request_limit", "byte_limit"}:
            return None
        replay = _replay(stamp, target)
        response = recovery.fetch(replay, limit=HEAD_LIMIT, archive_capture=True)
        headers = response.response_headers
        if response.error or response.final_url != replay or response.status not in REDIRECT_CODES | {200}:
            if response.status in {403, 429, 503} or response.pause_reason:
                recovery._failure(response)
            return None
        if headers.get("Memento-Datetime"):
            try:
                if (not headers.get("X-Archive-Src") or not response.transport_verified
                        or parsedate_to_datetime(headers["Memento-Datetime"]) != _date(stamp)
                        or abs(_date(stamp) - anchor) > NEAR):
                    return None
            except (ValueError, TypeError):
                return None
            recovery.failures = 0
            return response, stamp
        if response.status not in REDIRECT_CODES or not (stamp := _selection(headers.get("Location", ""), target, stamp)):
            return None
    return None


def _recent_wayback(recovery, target, since, now):
    if not recovery.service_checked:
        recovery.service_checked = True
        if cached := recovery._cached("@wayback-service"):
            recovery.paused = cached["pause"]
            recovery.pause_until = cached["until"]
    if recovery.paused:
        return None
    parts = urlsplit(target)
    port = 443 if parts.scheme == "https" else 80
    path = "/?" if parts.path == "/" else re.escape(parts.path)
    original = rf"^{parts.scheme}://{re.escape(parts.netloc)}(?::{port})?{path}$"
    params = [("url", target), ("matchType", "exact"), ("output", "json"), ("fl", "timestamp,original,statuscode"),
              ("from", since.strftime(STAMP)), ("to", now.strftime(STAMP)), ("filter", "statuscode:30[12378]"),
              ("filter", "original:" + original), ("sort", "reverse"), ("limit", "6")]
    key = f"@wayback-redirect-index:{target}"
    if (cached := recovery._cached(key)) is None:
        result = recovery.fetch(WAYBACK + "/cdx/search/cdx?" + urlencode(params), limit=24_576, archive_capture=True)
        if result.status == 404 and not result.error:
            return []
        if result.status != 200 or result.error or result.truncated:
            recovery._failure(result)
            return None
        try:
            cached = {"rows": json.loads(result.body)[1:7]}
        except (ValueError, TypeError):
            recovery._failure(result)
            return None
        recovery.failures = 0
        recovery._remember(key, cached, 3600)
    matches = []
    for row in cached["rows"]:
        try:
            stamp, url, status = row
            if url_for_fetch(url) == target and since <= _date(stamp) <= now and int(status) in REDIRECT_CODES:
                matches.append((stamp, int(status)))
        except (ValueError, AttributeError, TypeError):
            continue
    return sorted(set(matches), reverse=True)


def _location(headers, current, stamp):
    if original := headers.get("X-Archive-Orig-Location"):
        return url_for_fetch(original, current), original
    rewritten = headers.get("Location", "")
    location = urljoin(WAYBACK, rewritten)
    replay_stamp, endpoint = replay_parts(location)
    if urlsplit(location).scheme != "https" or replay_stamp != stamp:
        raise ValueError("Wayback returned an archived redirect for a different date")
    return url_for_fetch(endpoint), rewritten


def _save_identity(record, body, media_type, proof, evidence_dir):
    if media_type not in {"text/html", "application/xhtml+xml"}:
        return
    if body.startswith(b"\x1f\x8b"):
        # A bounded replay can end before the gzip trailer. The decoded prefix
        # still supplies the title when its closing tag is present.
        try:
            body = zlib.decompressobj(16 + zlib.MAX_WBITS).decompress(body, HEAD_LIMIT)
        except zlib.error:
            return
    if not re.search(rb"</title\s*>", body, re.I):
        return
    soup = BeautifulSoup(body, "html.parser")
    if title := soup.title and soup.title.get_text(" ", strip=True):
        name = hashlib.sha256(body).hexdigest() + ".response.gz"
        save_gzip(evidence_dir / name, body)
        record.update(http_status=200, title=title[:300], raw_evidence="evidence/" + name, archived_endpoint=proof)


def _wayback_route(recovery, target, stamp, indexed_status, evidence_dir):
    anchor = _date(stamp)
    current, history, seen = target, [], set()
    record = {"requested_url": target, "at": anchor.isoformat(), "record_url": _replay(stamp, target),
              "provider": "Wayback", "history": history}
    for _ in range(5):
        if current in seen or not (capture := _capture(recovery, current, stamp, anchor)):
            break
        seen.add(current)
        response, actual_stamp = capture
        if not history and (response.status != indexed_status or actual_stamp != stamp):
            break
        if response.status == 200:
            proof = {"url": response.final_url, "at": _date(actual_stamp).isoformat(),
                     "warc": response.response_headers["X-Archive-Src"]}
            _save_identity(record, response.body, response.media_type, proof, evidence_dir)
            break
        try:
            following, location = _location(response.response_headers, current, actual_stamp)
        except ValueError:
            break
        history.append({"url": current, "to": following, "status": response.status, "location": location,
                        "captured_at": _date(actual_stamp).isoformat(), "archive_url": response.final_url,
                        "warc": response.response_headers["X-Archive-Src"]})
        current = following
    observation = record | {"final_url": current}
    return observation if observed_http_route(observation) else None


def _crawl_route(crawl, target, since, evidence_dir, follow=False):
    outcome = crawl.find(target, since, redirect=True)
    if outcome["state"] != "available":
        return None, outcome
    stamp = outcome["at"]
    current, history, seen = target, [], set()
    record = {"requested_url": target, "at": stamp.isoformat(), "provider": "Common Crawl",
              "record_url": outcome["url"], "history": history}
    for hop in range(4):
        seen.add(current)
        history.append({"url": current, "to": outcome["target"], "status": outcome["status"],
                        "location": outcome["location"], "archive_url": outcome["url"],
                        "range": outcome["range"], "captured_at": outcome["at"].isoformat()})
        current = outcome["target"]
        if not follow or current in seen or hop == 3:
            break
        outcome = crawl.find(current, stamp - NEAR, before=stamp + NEAR, redirect=True)
        if outcome["state"] == "available":
            continue
        if outcome["state"] == "no_snapshot":
            terminal = crawl.find(current, stamp - NEAR, before=stamp + NEAR)
            if terminal["state"] == "available":
                proof = {"url": terminal["url"], "at": terminal["at"].isoformat(), "range": terminal["range"]}
                _save_identity(record, terminal["body"][:HEAD_LIMIT], terminal["media_type"], proof, evidence_dir)
        break
    record["final_url"] = current
    return (record if observed_http_route(record) else None), outcome


def collect_archived_routes(references, destinations, recovery, evidence_dir, progress=None, *, crawl=None):
    groups = {}
    for ref in references:
        groups.setdefault(ref["fetch_url"], []).append(ref)
    queue = []
    for target, decision in destinations.items():
        if (decision["availability"]["state"] not in UNRESOLVED_ROUTE_STATES or not public_lookup_url(target, decision)
                or decision.get("archived_route", {}).get("state") in {"recorded", "no_record"}):
            continue
        refs = groups.get(target, ())
        if any(route_substitution(ref, decision) or dated_substitution(ref, decision) for ref in refs):
            continue
        queue.append((not any(route_priority(ref) for ref in refs), target, decision))
    queue.sort(key=lambda item: (item[0], urlsplit(item[1]).path != "/", item[1]))
    per_host = Counter()

    def rank(item):
        lower_priority, target, _ = item
        key = lower_priority, urlsplit(target).hostname
        per_host[key] += 1
        return lower_priority, per_host[key], item[1]

    queue.sort(key=rank)
    if progress and queue:
        progress(f"Looking up archived redirects for {len(queue)} unique URLs within the shared budget.")
    now = datetime.now(timezone.utc)
    since = now - timedelta(days=180)
    crawl = crawl if crawl is not None else CommonCrawl(recovery)
    for lower_priority, target, decision in queue:
        if recovery.stop_reason in {"request_limit", "byte_limit"} or (recovery.paused and crawl.paused):
            decision["archived_route"] = {"state": "pending", "reason": "Archive search is paused. Use resume to continue."}
            continue
        captures = _recent_wayback(recovery, target, since, now)
        replay_started = len(recovery.events)
        best = None
        for stamp, status in (captures or [])[:2]:
            if record := _wayback_route(recovery, target, stamp, status, evidence_dir):
                best = best or record
                observation = decision | {"archived_route": {"state": "recorded", "record": record}}
                if any(dated_substitution(ref, observation) for ref in groups[target]):
                    best = record
                    break
        if best:
            decision["archived_route"] = {"state": "recorded", "record": best}
        else:
            record, result = _crawl_route(crawl, target, since, evidence_dir, follow=not lower_priority)
            if record:
                decision["archived_route"] = {"state": "recorded", "record": record}
            else:
                replay_failed = any(event["error"] or event["status"] in {500, 502, 503, 504}
                                    for event in recovery.events[replay_started:] if "/web/" in event["url"])
                pending = (captures is None or replay_failed or result["state"] == "pending"
                           or recovery.stop_reason in {"request_limit", "byte_limit"})
                decision["archived_route"] = {"state": "pending" if pending else "no_record",
                                              "reason": ("The Wayback snapshot is temporarily unavailable" if replay_failed
                                                         else result.get("reason", ""))}
