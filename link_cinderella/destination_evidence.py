"""Collect and import independently obtained observations of exact destinations."""
from contextlib import nullcontext
from dataclasses import asdict, fields
from datetime import datetime
import gzip
import hashlib
import json
from pathlib import Path
import re
from urllib.parse import urlsplit

from .artifacts import write_json
from .browser import BrowserRenderer, BrowserResult, is_internal_page
from .html import analyze_destination
from .net import Fetcher, HostPause, Response, access_mode, url_for_fetch
from .semantic import mark_runtime_error


FORMAT = "link-cinderella/destinations/1"
FORMATS = (FORMAT, "news-link-audit/destinations/1")
HTML_TYPES = {"text/html", "application/xhtml+xml", ""}
BODY_LIMIT = 2_500_000
MAX_BATCH = 100


def _write_body(folder, body, suffix):
    if not body:
        return ""
    name = hashlib.sha256(body).hexdigest() + suffix + ".gz"
    path = folder / "evidence" / name
    if not path.exists():
        path.write_bytes(gzip.compress(body, mtime=0))
    return "evidence/" + name


def save_bundle(folder, source, observations, *, requests=0, received_bytes=0):
    """Write a portable manifest and immutable HTTP/DOM bytes."""
    folder = Path(folder).resolve()
    folder.mkdir(parents=True, exist_ok=False)
    (folder / "evidence").mkdir()
    records = []
    for response, browser in observations:
        record = asdict(response)
        record["body"] = _write_body(folder, record["body"], ".response")
        if browser is not None:
            rendered = asdict(browser)
            rendered["dom"] = _write_body(folder, rendered["dom"], ".dom")
            record["browser"] = rendered
        records.append(record)
    manifest = {"format": FORMAT, "source": source, "observations": records,
                "requests": requests, "received_bytes": received_bytes}
    write_json(folder / "destinations.json", manifest)
    return manifest


def collect_bundle(folder, urls, *, render_js=False, browser_executable=None,
                   max_requests=80, max_bytes=20_000_000, progress=None):
    """Use a fresh application browser for public pages and stop on access refusals."""
    folder = Path(folder)
    if folder.exists():
        raise ValueError("The bundle directory already exists")
    urls = list(dict.fromkeys(url_for_fetch(url) for url in urls))
    if not 1 <= len(urls) <= MAX_BATCH:
        raise ValueError(f"Provide between 1 and {MAX_BATCH} unique URLs")
    if not 1 <= max_requests <= 1_000 or not 1 <= max_bytes <= 100_000_000:
        raise ValueError("The bundle limit is 1,000 requests and 100 MB")
    client = Fetcher(timeout=6, max_attempts=1, request_limit=max_requests, byte_limit=max_bytes)
    renderer = (BrowserRenderer(executable=browser_executable, fetcher=client)
                if render_js else nullcontext(None))
    observations = []
    with renderer as browser:
        for url in urls:
            response = client.fetch(url)
            mode = access_mode(response)
            refused = bool(mode or response.problem == "access_challenge"
                           or response.status in {401, 403, 429} or _access_page(response.body))
            if refused and (host := urlsplit(response.final_url).hostname):
                client.deferred.setdefault(host, HostPause(response.status, "access_challenge",
                                                          response.retry_after, response.access_provider))
            after = None
            if (browser and response.status == 200 and response.body and not response.truncated
                    and not refused and not response.error and response.media_type in HTML_TYPES):
                after = browser.render(response)
            observations.append((response, after))
            if progress:
                status = f"HTTP {response.status}" if response.status is not None else ""
                detail = response.error or response.problem or ("The destination returned an access challenge" if refused else "")
                progress(f"{url} — {'. '.join(part for part in (status, detail) if part)}")
    return save_bundle(folder, "Link Cinderella / isolated worker", observations,
                       requests=client.requests, received_bytes=client.received_bytes)


def _read_body(folder, value, suffix):
    if not value:
        return b""
    match = re.fullmatch(r"evidence/([a-f0-9]{64})\." + suffix + r"\.gz", str(value))
    if not match:
        raise ValueError("Invalid evidence file path")
    path = folder / value
    if path.resolve() != path or path.stat().st_size > BODY_LIMIT + 50_000:
        raise ValueError("Unexpected compressed evidence path or size")
    try:
        with gzip.open(path, "rb") as handle:
            content = handle.read(BODY_LIMIT + 1)
    except (EOFError, OSError) as exc:
        raise ValueError("The bundle contains invalid compressed evidence") from exc
    if len(content) > BODY_LIMIT or hashlib.sha256(content).hexdigest() != match[1]:
        raise ValueError("The evidence failed SHA-256 verification or exceeds the limit")
    return content


def _timestamp(value):
    try:
        date = datetime.fromisoformat(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("Invalid observation timestamp") from exc
    if date.utcoffset() is None:
        raise ValueError("The observation timestamp must include a time zone")
    return date


def _same_route(response):
    current = response.requested_url
    for hop in response.history:
        if (not isinstance(hop, dict) or url_for_fetch(hop.get("url", "")) != current
                or hop.get("status") not in {301, 302, 303, 307, 308}):
            return False
        current = url_for_fetch(hop.get("to", ""))
    return current == response.final_url


def _browser_page(response, after):
    if (not after or after.main_status != 200 or not after.dom
            or is_internal_page(after.final_url)
            or after.state not in {"rendered", "partial"} or not isinstance(after.navigation, list)
            or not after.navigation or not isinstance(after.visible_text, str) or not after.visible_text.strip()):
        return False
    first, last = after.navigation[0], after.navigation[-1]
    if (not isinstance(first, dict) or not isinstance(last, dict)
            or url_for_fetch(first.get("url", "")) not in {response.requested_url, response.final_url}
            or url_for_fetch(last.get("final_url") or last.get("url", "")) != after.final_url
            or last.get("status") != 200):
        return False
    page = Response(response.requested_url, after.final_url, after.main_status, "text/html", after.dom)
    return not _application_error(after.visible_text) and _readable(page)


def _application_error(text):
    observation = {"visible_text": text}
    mark_runtime_error(observation)
    return observation.get("runtime_error", False)


def _readable(response):
    if access_mode(response) or _access_page(response.body):
        return False
    decision = analyze_destination(response)
    return (decision["technical_state"] == "loaded" and bool(decision["excerpt"])
            and not _application_error(f"{decision['title']} {decision['excerpt']}"))


def _title_only(response):
    if access_mode(response) or _access_page(response.body):
        return False
    page = analyze_destination(response)
    return (page["technical_state"] == "loaded" and bool(page["title"])
            and not _application_error(page["title"]))


def _access_page(body):
    prefix = body[:24_000].lower()
    return any(marker in prefix for marker in (
        b"sorry, you have been blocked", b"enable javascript and cookies to continue",
        b"vercel security checkpoint", b"<title>just a moment",
    ))


def import_bundles(bundles, destinations, evidence_dir, *, previous=False):
    """Fill current gaps or attach a dated comparison without changing the current observation."""
    from .run import _merge_browser
    selected = {}
    unsuccessful = {}
    response_fields = {f.name for f in fields(Response)} - {"body"}
    browser_fields = {f.name for f in fields(BrowserResult)} - {"dom"}
    for bundle in bundles:
        folder = Path(bundle).resolve()
        manifest = folder / "destinations.json"
        if manifest.resolve() != manifest:
            raise ValueError("Unexpected bundle manifest path")
        with manifest.open("rb") as handle:
            raw = handle.read(4_000_001)
        if len(raw) > 4_000_000:
            raise ValueError("The bundle manifest is too large")
        data = json.loads(raw)
        if not isinstance(data, dict) or data.get("format") not in FORMATS:
            raise ValueError("Unknown destination bundle format")
        source = data.get("source")
        rows = data.get("observations")
        if not isinstance(source, str) or not source.strip() or not isinstance(rows, list) or len(rows) > MAX_BATCH:
            raise ValueError("Invalid source or observation list")
        for row in rows:
            if (not isinstance(row, dict) or not isinstance(row.get("requested_url"), str)
                    or not isinstance(row.get("final_url"), str)):
                raise ValueError("The bundle contains an observation missing its original or final URL")
            target = url_for_fetch(row["requested_url"])
            old = destinations.get(target)
            if not old:
                continue
            old_browser = old.get("browser") or {}
            browser_failed = old_browser.get("runtime_error") or old_browser.get("state") == "failed"
            missing = old["technical_state"] in {"unverified", "not_checked"}
            if not previous and not missing and not (old["technical_state"] == "loaded" and browser_failed):
                continue
            if (not previous and old_browser.get("main_status") == 200 and old_browser.get("visible_text")
                    and not browser_failed):
                continue
            observed_at = _timestamp(row.get("at"))
            if previous:
                if not old.get("at") or observed_at >= _timestamp(old["at"]):
                    continue
                stored = (old.get("previous_capture") or {}).get("at")
                if stored and observed_at <= _timestamp(stored):
                    continue
            elif old.get("at") and observed_at < _timestamp(old["at"]):
                continue
            if target in selected and observed_at <= selected[target][0]:
                continue
            response = Response(**{key: row[key] for key in response_fields if key in row},
                                body=_read_body(folder, row.get("body"), "response"))
            response.requested_url = target
            response.final_url = url_for_fetch(response.final_url)
            if (urlsplit(response.final_url).scheme == "https" and response.transport_verified is not True
                    or not isinstance(response.history, list)):
                continue
            route_complete = _same_route(response)
            if not route_complete and (not previous or response.history):
                continue
            rendered = row.get("browser")
            after = None
            if isinstance(rendered, dict):
                if not isinstance(rendered.get("state"), str) or not isinstance(rendered.get("final_url"), str):
                    raise ValueError("Invalid browser observation")
                after = BrowserResult(**{key: rendered[key] for key in browser_fields if key in rendered},
                                      dom=_read_body(folder, rendered.get("dom"), "dom"))
                after.final_url = url_for_fetch(after.final_url)
            html = response.status == 200 and response.media_type in HTML_TYPES
            direct = html and _readable(response)
            if not _browser_page(response, after):
                after = None
            title_only = previous and not (after or direct) and html and _title_only(response)
            terminal_missing = not previous and missing and response.status in {404, 410} and not (response.error or response.problem)
            if not after and not ((missing or previous) and direct) and not (title_only or terminal_missing):
                if not previous and (response.problem or response.error or response.status in {401, 403, 405, 429}):
                    prior_retry = unsuccessful.get(target)
                    previous_at = (old.get("latest_retry") or {}).get("at")
                    if (not prior_retry or prior_retry[0] < observed_at) and (
                            not previous_at or _timestamp(previous_at) < observed_at):
                        unsuccessful[target] = observed_at, response
                continue
            origin = {"source": source[:200], "observed_at": response.at,
                      "manifest_sha256": hashlib.sha256(raw).hexdigest(), "route_complete": route_complete}
            if title_only:
                origin["content_scope"] = "title_only"
            selected[target] = observed_at, origin, response, after

    for target, (_, origin, response, after) in selected.items():
        old = destinations[target]
        decision = analyze_destination(response)
        decision["destination_provenance"] = origin
        if response.body:
            decision["raw_evidence"] = _write_body(evidence_dir.parent, response.body, ".response")
            decision["body_sha256"] = hashlib.sha256(response.body).hexdigest()
        if after:
            _merge_browser(decision, response, after, evidence_dir)
        if previous:
            # Keep both raw surfaces as evidence. The prior result can never
            # supply a current status or satisfy a present-day verdict.
            old["previous_capture"] = {
                key: value for key, value in decision.items()
                if key in {"requested_url", "final_url", "http_status", "at", "title", "excerpt", "history",
                           "page_metadata", "transport_verified", "fetch_problem",
                           "browser", "raw_evidence", "body_sha256", "findings", "destination_provenance"}
            }
            continue
        decision["prior_observation"] = old
        if old.get("previous_capture"):
            decision["previous_capture"] = old["previous_capture"]
        destinations[target] = decision
    for target, (at, response) in unsuccessful.items():
        imported = selected.get(target)
        if imported and imported[0] >= at:
            continue
        retry = {"at": response.at, "final_url": response.final_url, "http_status": response.status,
                 "problem": response.problem, "note": response.error, "access_provider": response.access_provider}
        if response.body:
            retry["raw_evidence"] = _write_body(evidence_dir.parent, response.body, ".response")
        destinations[target]["latest_retry"] = retry
    return set(selected)
