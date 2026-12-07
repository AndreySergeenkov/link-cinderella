"""Read search results for unresolved public destination URLs."""
from collections import defaultdict
import json
from html import unescape
from urllib.parse import urlsplit

from .artifacts import assistant_search_path, digest
from .destination_recovery import identified_source, observed_destination_url, public_lookup_url
from .editorial_report import UNRESOLVED_ROUTE_STATES, dated_substitution, route_substitution
from .html import compact
from .net import checked_at, url_for_fetch


MAX_CANDIDATES = 3
ASSISTANT_PENDING = "awaiting_assistant"
SEARCH_COMPLETE = {"matched", "no_exact_match", "unavailable"}


def _search_hit(url, title, snippet):
    if not all(isinstance(value, str) for value in (url, title, snippet)):
        return None
    try:
        url = url_for_fetch(url)
    except ValueError:
        return None
    if not public_lookup_url(urlsplit(url)._replace(query="").geturl(), {}) or len(url) > 1500:
        return None
    title = compact(unescape(title))[:300]
    snippet = compact(unescape(snippet))[:600]
    return {"url": url, "title": title, "snippet": snippet} if title or snippet else None


def _complete_results(search):
    return search.get("state") in SEARCH_COMPLETE and (
        search["state"] != "no_exact_match" or "candidates" in search)


def _destinations_by_target(references, destinations):
    groups = defaultdict(list)
    for ref in references:
        groups[ref["fetch_url"]].append(ref)
    by_target = defaultdict(list)
    for source, decision in destinations.items():
        target = observed_destination_url(decision, source)
        if not target and decision.get("final_url") in {None, "", source}:
            target = source
        target = url_for_fetch(target) if target else ""
        previous = decision.get("destination_search") or {}
        if previous and previous.get("target") != target:
            decision.pop("destination_search")
        if (decision["availability"]["state"] not in UNRESOLVED_ROUTE_STATES or not target
                or not public_lookup_url(target, decision) or identified_source(decision)
                or any(route_substitution(ref, decision) or dated_substitution(ref, decision) for ref in groups[source])):
            continue
        by_target[target].append(decision)
    return by_target


def queue_assistant_search(references, destinations):
    for decision in destinations.values():
        if decision.get("destination_search", {}).get("state") in {ASSISTANT_PENDING, "pending", "not_configured"}:
            decision.pop("destination_search")
    for target, decisions in _destinations_by_target(references, destinations).items():
        saved = next((d["destination_search"] for d in decisions
                      if _complete_results(d.get("destination_search", {}))), None)
        for decision in decisions:
            decision["destination_search"] = saved or {"state": ASSISTANT_PENDING, "target": target}


def assistant_search_targets(destinations):
    from .x_posts import post_url
    return list(dict.fromkeys(search["target"] for d in destinations
                              if (search := d.get("destination_search", {})).get("state") == ASSISTANT_PENDING
                              and not post_url(d) and not identified_source(d)))


def assistant_search_record_path(folder, target):
    path = folder / (digest(target.encode("utf-8")) + ".json")
    if path.resolve() != path:
        raise ValueError("Unexpected web search record path")
    return path


def load_assistant_search(root, revision, targets):
    folder = assistant_search_path(root, revision)
    results = {}
    for target in targets:
        path = assistant_search_record_path(folder, target)
        if path.is_file():
            stored = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(stored, dict) or stored.get("target") != target or stored.get("state") not in SEARCH_COMPLETE:
                raise ValueError("The saved search record does not match the URL")
            results[target] = stored
    return results


def apply_assistant_search(destinations, results):
    for d in destinations:
        search = d.get("destination_search", {})
        if search.get("state") == ASSISTANT_PENDING:
            if search.get("target") in results:
                d["destination_search"] = results[search["target"]]
            elif identified_source(d):
                d.pop("destination_search")


def validate_assistant_search(raw, targets):
    if not isinstance(raw, dict) or not isinstance(raw.get("target"), str) or raw["target"] not in targets:
        raise ValueError("Use an exact URL from the web search queue")
    target, state = raw["target"], raw.get("state")
    if not isinstance(state, str) or state not in SEARCH_COMPLETE:
        raise ValueError("Web search status must be matched, no_exact_match, or unavailable")
    outcome = {"state": state, "target": target, "checked_at": checked_at(), "provider": "Assistant web search"}
    if state == "matched":
        values = {key: raw.get(key, "") for key in ("url", "title", "snippet")}
        if any(not isinstance(value, str) for value in values.values()) or url_for_fetch(values["url"]) != target:
            raise ValueError("The result URL must match the queued URL")
        title, snippet = compact(values["title"])[:300], compact(values["snippet"])[:600]
        if not (title or snippet):
            raise ValueError("Provide a title or snippet from the search results")
        outcome["result"] = {"url": target, "title": title, "snippet": snippet}
    elif state == "no_exact_match":
        entries = raw.get("candidates", [])
        if not isinstance(entries, list) or len(entries) > MAX_CANDIDATES:
            raise ValueError(f"Provide up to {MAX_CANDIDATES} other search results")
        candidates = {}
        for entry in entries:
            hit = _search_hit(entry.get("url"), entry.get("title", ""), entry.get("snippet", "")) if isinstance(entry, dict) else None
            if not hit or hit["url"] == target:
                raise ValueError("Each candidate needs a different public URL and a title or snippet")
            candidates.setdefault(hit["url"], hit)
        outcome["candidates"] = list(candidates.values())
    elif state == "unavailable":
        reason = raw.get("reason")
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("Provide a reason why web search was unavailable")
        outcome["reason"] = compact(reason)[:300]
    return outcome
