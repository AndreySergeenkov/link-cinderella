"""Find a citation's publisher address using identifiers from the original URL."""
import json
import re
from urllib.parse import quote, unquote, urlencode, urlsplit

from .destination_recovery import public_lookup_url
from .domain_change import site_domain
from .editorial_report import UNRESOLVED_ROUTE_STATES
from .html import compact
from .net import checked_at, url_for_fetch
from .pmc import verify_pmc_copies


CROSSREF_WORKS = "https://api.crossref.org/works"
DOI = re.compile(r"10\.\d{4,9}/[a-z0-9._;()/:-]+", re.I)
PUBLISHER_DOI_PATH = re.compile(r"/doi/(?:(?:abs|full|pdf|epdf)/)?(.+)", re.I)
PNAS_CONTENT_PATH = re.compile(r"/content/(\d{1,5})/(\d{1,5})/(\d{1,7})(?:\.(?:full|abstract|short|pdf)(?:\.pdf)?)?/?")
MAX_LOOKUPS = 20
UNAVAILABLE = UNRESOLVED_ROUTE_STATES | {"explicitly_unavailable"}


def _url_doi(url):
    parts = urlsplit(url)
    path = unquote(parts.path).rstrip("/")
    if parts.hostname in {"doi.org", "dx.doi.org"}:
        value = path.lstrip("/")
    else:
        match = PUBLISHER_DOI_PATH.fullmatch(path)
        value = match[1] if match else ""
    return value.lower() if DOI.fullmatch(value) else ""


def _lookup_url(doi, coordinates):
    if doi:
        return f"{CROSSREF_WORKS}/{quote(doi, safe='/')}"
    params = {"filter": "issn:0027-8424", "query.bibliographic": "PNAS " + " ".join(coordinates), "rows": 8}
    return f"{CROSSREF_WORKS}?{urlencode(params)}"


def _work_record(work, doi, coordinates, at):
    if not isinstance(work, dict):
        return None
    identifier = str(work.get("DOI", "")).lower()
    if not DOI.fullmatch(identifier) or (doi and identifier != doi):
        return None
    primary = (work.get("resource") or {}).get("primary") or {}
    url = primary.get("URL", "")
    try:
        url = url_for_fetch(url) if url else ""
    except ValueError:
        url = ""
    if coordinates:
        page = re.split(r"\s*[-–—]\s*", str(work.get("page", "")), maxsplit=1)[0]
        identity = (str(work.get("volume", "")), str(work.get("issue", "")), page)
        if (identity != coordinates or work.get("type") != "journal-article"
                or "0027-8424" not in (work.get("ISSN") or []) or site_domain(url) != "pnas.org"):
            return None
    if not url.startswith("https://") or not public_lookup_url(url, {}) or _url_doi(url) != identifier:
        url = f"https://doi.org/{quote(identifier, safe='/')}"
    titles = work.get("title") or []
    title = compact(str(titles[0]))[:300] if isinstance(titles, list) and titles else ""
    return {"doi": identifier, "url": url, "title": title, "checked_at": at,
            "registry_url": _lookup_url(identifier, ())}


def _crossref_record(response, doi, coordinates):
    try:
        message = json.loads(response.body)["message"]
        works = [message] if doi else message["items"]
        records = {}
        for work in works:
            if record := _work_record(work, doi, coordinates, response.at or checked_at()):
                records[record["doi"]] = record
    except (ValueError, TypeError, KeyError, AttributeError):
        return None
    return {"record": next(iter(records.values())) if len(records) == 1 else None}


def citation_lookups(destinations):
    for source, destination in destinations.items():
        if (destination["availability"]["state"] not in UNAVAILABLE
                or destination["technical_state"] == "not_checked" or destination.get("verified_copy")):
            continue
        parts = urlsplit(source)
        pnas = site_domain(source) == "pnas.org"
        lookup_source = parts._replace(query="").geturl() if pnas and parts.query == "rss=1" else source
        if not public_lookup_url(lookup_source, destination):
            continue
        doi = _url_doi(source)
        legacy = PNAS_CONTENT_PATH.fullmatch(parts.path) if pnas else None
        if not (doi or legacy):
            continue
        yield source, destination, doi, legacy.groups() if legacy else ()


def collect_citation_alternatives(destinations, recovery, evidence_dir, progress=None, *, track_pending=False):
    lookups = 0
    by_doi = {}
    crossref_paused = False
    selected, checked = set(), set()
    candidates = citation_lookups(destinations)
    if track_pending:
        # Give unattempted identifiers a slot before retrying temporary provider failures.
        order = {"retry": 1, "checked": 2}
        candidates = sorted(candidates, key=lambda row: order.get(row[1].get("citation_lookup"), 0))
    for source, destination, doi, coordinates in candidates:
        parts = urlsplit(source)
        lookup = _lookup_url(doi, coordinates)
        registry_checked = track_pending and destination.setdefault("citation_lookup", "pending") == "checked"
        if track_pending and not registry_checked:
            if lookup not in selected and len(selected) >= MAX_LOOKUPS:
                continue
            selected.add(lookup)
        cache_key = "@cited-work:" + lookup
        saved = destination.get("citation_alternative") or destination.get("registry_citation")
        cached = {"record": saved} if saved else recovery._cached(cache_key)
        if (not registry_checked and cached is None and lookup not in checked and not crossref_paused and lookups < MAX_LOOKUPS
                and recovery.stats["fetch_calls"] < recovery.max_requests
                and recovery.stop_reason not in {"byte_limit", "request_limit"}):
            response = recovery.fetch(lookup, limit=100_000)
            lookups += 1
            if track_pending:
                destination["citation_lookup"] = "retry"
            if response.status in {401, 403, 429, 503} or response.problem == "deferred":
                crossref_paused = True
            elif (response.status == 200 and response.transport_verified and response.final_url == lookup
                  and not response.error and not response.problem and not response.truncated):
                cached = _crossref_record(response, doi, coordinates)
                if cached is not None:
                    recovery._remember(cache_key, cached, 86400)
            elif track_pending and (response.status in {404, 410} and not response.problem and not response.error
                                    and response.transport_verified and response.final_url == lookup):
                checked.add(lookup)
        if record := (cached or {}).get("record"):
            doi = record["doi"]
            url = record["url"]
            if (site_domain(url), urlsplit(url).path.rstrip("/")) != (site_domain(source), parts.path.rstrip("/")):
                destination["citation_alternative"] = record
            else:
                destination["registry_citation"] = record
            if track_pending:
                checked.add(lookup)
        if track_pending and lookup in checked:
            destination["citation_lookup"] = "checked"
        # A registry result can be complete while a public copy is still unavailable.
        if doi and (doi in by_doi or len(by_doi) < MAX_LOOKUPS):
            by_doi.setdefault(doi, []).append(destination)
    verify_pmc_copies(by_doi, recovery, evidence_dir)
    if progress and lookups:
        progress(f"Checked {lookups} publication identifiers in Crossref.")
