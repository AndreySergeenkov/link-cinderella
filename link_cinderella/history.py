"""Historical destination context, sharing the article-recovery budget."""
from collections import Counter
from datetime import datetime, timedelta, timezone
import gzip
import io
import hashlib
import json
from pathlib import Path
from urllib.parse import urlencode, urlsplit

from .artifacts import completed_run, file_record, save_gzip, verified_report, write_json
from .destination_recovery import public_lookup_url
from .editorial_report import UNRESOLVED_ROUTE_STATES
from .html import analyze_destination
from .net import Response, url_for_fetch
from .recovery import replay_parts, same_article
from .semantic import mark_runtime_error


SNAPSHOT_LIMIT = 2_000_000


def observation_time(value):
    try:
        parsed = datetime.fromisoformat(value or "")
    except (TypeError, ValueError):
        return None
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)


def dated_destination_content(decision):
    """Return dated text for the exact original URL, independent of its live status."""
    target = decision["requested_url"]
    old = decision.get("previous_capture") or {}
    browser = old.get("browser") or {}
    from_browser = (browser.get("main_status") == 200 and browser.get("dom_evidence")
                    and browser.get("visible_text") and not browser.get("runtime_error"))
    previous = {
        "requested_url": old.get("requested_url"),
        "at": old.get("at"),
        "url": (browser if from_browser else old).get("final_url"),
        "title": (browser if from_browser else old).get("title"),
        "text": browser.get("visible_text") if from_browser else old.get("excerpt"),
        "evidence_file": browser.get("dom_evidence") if from_browser else old.get("raw_evidence"),
        "source": old.get("destination_provenance", {}).get("source") or "Saved run",
    }
    copy = (decision.get("recent_snapshot") or {}).get("record") or {}
    snapshot = {"requested_url": copy.get("requested_url"), "at": copy.get("at"),
                "url": copy.get("snapshot_url"), "title": copy.get("title"), "text": copy.get("excerpt"),
                "evidence_file": copy.get("evidence_file"), "source": copy.get("provider")}
    candidates = (record for record in (previous, snapshot) if record["requested_url"] == target
                  and observation_time(record["at"]) and record["evidence_file"] and record["text"])
    return max(candidates, key=lambda record: observation_time(record["at"]), default=None)


def saved_destination_copy(decision):
    """Read the verified envelope of a previously captured response."""
    old = decision.get("previous_capture") or {}
    browser = decision.get("browser") or {}
    dom = (browser.get("main_status") == 200 and browser.get("visible_text") and browser.get("dom_evidence")
           and not browser.get("runtime_error") and not browser.get("internal_error"))
    html = (decision.get("http_status") == 200 and decision.get("raw_evidence") and decision.get("excerpt")
            and decision.get("transport_verified") is True and not decision.get("truncated") and not decision.get("fetch_problem"))
    if (dom or html) and decision.get("availability", {}).get("state") == "readable":
        keys = ("requested_url", "at", "final_url", "http_status", "title", "excerpt",
                "history", "page_metadata", "raw_evidence", "transport_verified")
        old = {key: decision[key] for key in keys if key in decision}
        if dom:
            old["browser"] = {key: browser[key] for key in ("main_status", "title", "visible_text", "final_url", "dom_evidence")}
    if old.get("requested_url") != decision["requested_url"] or not observation_time(old.get("at")):
        return None
    old = old | {"destination_provenance": old.get("destination_provenance") or {"source": "Saved run"}}
    return old if dated_destination_content({"requested_url": decision["requested_url"], "previous_capture": old}) else None


def publication_date(reference):
    try:
        return datetime.fromisoformat(reference.get("published_at", "")[:10])
    except ValueError:
        return None


def _matches(snapshot, target, published):
    timestamp, original = replay_parts(snapshot)
    captured = datetime.strptime(timestamp, "%Y%m%d%H%M%S")
    if not same_article(original, target) or abs((captured - published).days) > 366:
        raise ValueError("The archive returned a different URL or a snapshot outside the date range")
    return timestamp, original, captured


def find_snapshot(recovery, evidence_dir, target, published, *, newer_than=None):
    if not published:
        return {"state": "no_date", "reason": "The article publication date could not be established"}
    if not recovery.service_checked:
        recovery.service_checked = True
        if service := recovery._cached("@wayback-service"):
            recovery.paused = service["pause"]
            recovery.pause_until = service["until"]
            recovery.stop_reason = "service_pause"
    if recovery.paused:
        return {"state": "pending", "reason": recovery.paused}
    if recovery.stop_reason in {"byte_limit", "request_limit"}:
        return {"state": "pending", "reason": "The recovery lookup limit was reached"}

    locator_url = "https://archive.org/wayback/available?" + urlencode(
        {"url": target, "timestamp": published.strftime("%Y%m%d")})
    key = "@destination-history:" + locator_url
    cached = recovery._cached(key)
    try:
        if cached is None:
            locator = recovery.fetch(locator_url, limit=200_000, archive_only=True)
            if locator.status != 200 or locator.error or locator.truncated:
                return _archive_failure(recovery, locator)
            closest = json.loads(locator.body).get("archived_snapshots", {}).get("closest") or {}
            snapshot = closest.get("url", "") if closest.get("available") and str(closest.get("status")) == "200" else ""
            cached = {"snapshot": snapshot}
            recovery._remember(key, cached, 30 * 24 * 3600 if snapshot else 3600)
        if not cached["snapshot"]:
            return {"state": "no_snapshot", "reason": "Wayback returned no snapshot near the publication date"}
        timestamp, original, captured = _matches(cached["snapshot"], target, published)
        if newer_than is not None:
            if url_for_fetch(original) != target or captured.replace(tzinfo=timezone.utc) <= newer_than:
                return {"state": "no_snapshot", "reason": "Wayback returned no recent snapshot of the exact URL"}
        replay = f"https://web.archive.org/web/{timestamp}id_/{original}"
        response = recovery.fetch(replay, limit=SNAPSHOT_LIMIT, archive_only=True)
        if response.status != 200 or response.error:
            return _archive_failure(recovery, response)
        _, actual_url, actual_date = _matches(response.final_url, target, published)
        if newer_than is not None:
            actual_date = actual_date.replace(tzinfo=timezone.utc)
            if url_for_fetch(actual_url) != target or actual_date <= newer_than:
                return {"state": "no_snapshot", "reason": "Wayback returned a different page or an older snapshot"}
        body = response.body
        if body.startswith(b"\x1f\x8b") and not response.truncated:
            with gzip.GzipFile(fileobj=io.BytesIO(body)) as handle:
                body = handle.read(SNAPSHOT_LIMIT + 1)
        if response.truncated or len(body) > SNAPSHOT_LIMIT:
            return {"state": "snapshot_limit", "reason": f"The archive snapshot exceeds {SNAPSHOT_LIMIT / 1_000_000:g} MB"}
        return _record_snapshot(evidence_dir, target, actual_date, body, response.media_type, response.final_url, "Wayback")
    except (ValueError, KeyError, OSError, TypeError, AttributeError, EOFError) as exc:
        return {"state": "unreadable", "reason": str(exc)}


def _record_snapshot(evidence_dir, target, captured, body, media, url, provider):
    is_pdf = body.lstrip()[:5] == b"%PDF-"
    if is_pdf:
        from .pdf_text import extract_pdf
        page = extract_pdf(body)
    else:
        from .destination_evidence import _access_page
        page = analyze_destination(Response(target, target, 200, media, body))
        text = {"visible_text": page["excerpt"]}
        mark_runtime_error(text)
        if page["technical_state"] != "loaded" or not page["excerpt"] or text.get("runtime_error") or _access_page(body):
            return {"state": "unreadable", "reason": "The snapshot has no readable destination text"}
    digest = hashlib.sha256(body).hexdigest()
    filename = digest + ".response.gz"
    if not (evidence_dir / filename).exists():
        save_gzip(evidence_dir / filename, body)
    record = {"requested_url": target, "at": captured.isoformat(), "snapshot_url": url, "provider": provider,
              "evidence_file": f"evidence/{filename}", "sha256": digest,
              "media_type": "application/pdf" if is_pdf else "text/html", "title": page.get("title", ""),
              "excerpt": page.get("excerpt", ""), "description": page.get("page_metadata", {}).get("description", ""),
              "note": "Historical content as of the snapshot date. Current content requires separate verification."}
    if is_pdf:
        record["pages_read"] = page.get("pages_read", 0)
    if page.get("reason"):
        return {"state": "unreadable", "reason": page["reason"], "document": record}
    return {"state": "available", "record": record}


def recent_snapshot_candidate(decision):
    return (decision.get("availability", {}).get("state") in UNRESOLVED_ROUTE_STATES
            and decision["technical_state"] != "not_checked"
            and public_lookup_url(decision["requested_url"], decision))


def collect_recent_snapshots(destinations, recovery, evidence_dir, progress=None, *, call_limit=None):
    from .common_crawl import CommonCrawl

    unresolved = [decision for decision in destinations.values() if recent_snapshot_candidate(decision)]
    unresolved.sort(key=lambda d: not d.get("observed_route"))
    now = datetime.now(timezone.utc)
    common_crawl = CommonCrawl(recovery)
    started = recovery.stats["fetch_calls"]
    recovered = set()
    if progress and unresolved:
        progress(f"Looking up recent snapshots for {len(unresolved)} unique URLs within the shared budget.")
    for decision in unresolved:
        if decision.get("recent_snapshot", {}).get("record"):
            continue
        prior = dated_destination_content(decision)
        if call_limit is not None and (
            decision.get("recent_snapshot", {}).get("state") == "no_snapshot"
            or (prior and observation_time(prior["at"]) > now - timedelta(days=60))
        ):
            continue
        if call_limit is not None and recovery.stats["fetch_calls"] - started >= call_limit:
            decision["recent_snapshot"] = {"state": "pending", "reason": "Queued for a snapshot lookup"}
            continue
        if recovery.stop_reason in {"byte_limit", "request_limit"} or (recovery.paused and common_crawl.paused):
            decision["recent_snapshot"] = {"state": "pending", "reason": "Saved in the queue when archive search paused"}
            continue
        cutoff = now - timedelta(days=60)
        if (old := (decision.get("previous_capture") or {}).get("at")):
            try:
                cutoff = max(cutoff, datetime.fromisoformat(old).astimezone(timezone.utc))
            except ValueError:
                pass
        target = decision["requested_url"]
        wayback = find_snapshot(recovery, evidence_dir, target, now.replace(tzinfo=None), newer_than=cutoff)
        if wayback["state"] == "available":
            decision["recent_snapshot"] = wayback
            recovered.add(target)
            continue
        result = common_crawl.find(target, cutoff)
        if result["state"] == "available":
            outcome = _record_snapshot(evidence_dir, target, result["at"], result["body"], result["media_type"],
                                       result["url"], "Common Crawl")
            if record := outcome.get("record") or outcome.get("document"):
                record.update(warc_range=result["range"], collection=result["collection"])
        else:
            outcome = result
            if wayback["state"] == "pending" and outcome["state"] != "pending":
                outcome = outcome | {"state": "pending"}
        decision["recent_snapshot"] = outcome | {"wayback_reason": wayback.get("reason", "")}
        if outcome.get("record"):
            recovered.add(target)
    return recovered


def _archive_failure(recovery, response):
    reason = response.error or f"The archive returned HTTP {response.status}"
    if response.problem != "archive_redirect_outside" and response.status not in {404, 410}:
        recovery._failure(response)
    if recovery.paused or recovery.stop_reason in {"byte_limit", "request_limit"}:
        state = "pending"
    elif response.status in {404, 410}:
        state = "no_snapshot"
    elif response.problem in {"archive_redirect_outside", "redirect_loop"}:
        state = "unreadable"
    else:
        state = "pending"
    return {"state": state, "reason": reason}


def collect_destination_history(references, destinations, recovery, evidence_dir, *, previous=None, progress=None):
    from .x_posts import post_url
    dates = {}
    for ref in references:
        target = ref["fetch_url"]
        observed = destinations[target]
        if post_url(observed):
            continue
        browser = observed.get("browser") or {}
        if (observed["technical_state"] != "unverified" or browser.get("main_status") in {404, 410}
                or (browser.get("main_status") == 200 and browser.get("visible_text") and not browser.get("runtime_error"))):
            continue
        published = publication_date(ref)
        old = dates.get(target)
        dates[target] = min(published, old) if published and old else published or old

    if dates and progress:
        progress(f"Looking up historical snapshots for {len(dates)} unique URLs.")
    for target, published in dates.items():
        decision = destinations[target]
        old = decision.get("historical_context") or ((previous or {}).get(target) or {}).get("historical_context")
        date_key = published.date().isoformat() if published else ""
        retry_pdf = (old and old["state"] == "unreadable" and not old.get("pdf_reader")
                     and urlsplit(target).path.lower().endswith(".pdf"))
        if old and old.get("publication") == date_key and old["state"] != "pending" and not retry_pdf:
            decision["historical_context"] = old
        else:
            result = find_snapshot(recovery, evidence_dir, target, published)
            decision["historical_context"] = result | {"publication": date_key, "pdf_reader": True}
    for ref in references:
        observation = destinations[ref["fetch_url"]].get("historical_context") or {}
        record = observation.get("record")
        published = publication_date(ref)
        if record and published and abs((datetime.fromisoformat(record["at"]) - published).days) <= 366:
            ref.setdefault("historical_baseline", record)


def historical_counts(destinations):
    return dict(Counter(d["historical_context"]["state"] for d in destinations.values() if d.get("historical_context")))


def history_data(root, manifest):
    name = manifest.get('history_index')
    if not name:
        return {'records': {}, 'usage': {'requests': 0, 'bytes': 0}}
    path = root / name
    if path.resolve() != path or file_record(path) != manifest['protected_files'].get(name):
        raise ValueError('The historical context does not match the manifest')
    return json.loads(path.read_text(encoding='utf-8'))


def reference_key(ref):
    return hashlib.sha256((ref['article_url'] + '\n' + ref['fetch_url']).encode()).hexdigest()


def collect_history(root: Path, index: int, *, fetcher=None):
    from .continuation import audit_lock
    from .recovery import ArticleRecovery
    from .reuse import ReusingFetcher, SavedCapture
    root = root.resolve()
    with audit_lock(root):
        manifest = completed_run(root)
        report = verified_report(root, manifest)
        if not 0 <= index < len(report['occurrences']):
            raise ValueError('Unknown link ID')
        ref = report['occurrences'][index]
        if ref.get('historical_baseline'):
            return {'available': True, 'cached': True, 'record': ref['historical_baseline']}
        published = publication_date(ref)
        data = history_data(root, manifest)
        key = reference_key(ref)
        if key in data['records']:
            return {'available': True, 'cached': True, 'record': data['records'][key]}
        base = report['summary'].get('recovery', {})
        usage = data['usage']
        previous = dict(base)
        for field in ('requests', 'fetch_calls', 'bytes'):
            previous[field] = base.get(field, 0) + usage.get('requests' if field == 'fetch_calls' else field, 0)
        settings = manifest.get('options') or {}
        cache = Path(settings.get('recovery_cache') or root.parent / '.recovery-cache.sqlite3')
        client = fetcher or ReusingFetcher(SavedCapture(root), root.parent / 'diagnostic-responses')
        recovery = ArticleRecovery(client, cache, max_requests=base.get('request_limit', 20),
                                   max_bytes=base.get('byte_limit', 20_000_000), source_runs=[], previous=previous)
        recovery.configure(1)
        before_requests, before_bytes = client.requests, client.received_bytes
        result = find_snapshot(recovery, root / "evidence", ref["fetch_url"], published)
        if record := result.get("record"):
            name = record["evidence_file"]
            data["records"][key] = record
            manifest["protected_files"][name] = file_record(root / name)
            outcome = {"available": True, "cached": False, "record": record}
        else:
            outcome = {"available": False, "reason": result["reason"]}
            if document := result.get("document"):
                name = document["evidence_file"]
                manifest["protected_files"][name] = file_record(root / name)
                outcome["document"] = document
        usage['requests'] += client.requests - before_requests
        usage['bytes'] += client.received_bytes - before_bytes
        raw = json.dumps(data, ensure_ascii=False, indent=2).encode()
        name = 'evidence/history-' + hashlib.sha256(raw).hexdigest() + '.json'
        path = root / name
        if not path.exists():
            path.write_bytes(raw)
        manifest['history_index'] = name
        manifest['protected_files'][name] = file_record(path)
        manifest['summary']['additional_history'] = usage
        write_json(root / 'run.json', manifest)
        return outcome | {'additional_usage': usage}
