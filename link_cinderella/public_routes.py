"""Look up existing public URL observations. Never submit a scan."""
from datetime import datetime, timedelta, timezone
import json
import os
import re
from urllib.parse import urlencode

from .destination_recovery import observed_http_route, public_lookup_url, route_endpoint_changed
from .editorial_report import UNRESOLVED_ROUTE_STATES, route_substitution
from .net import url_for_fetch


API = "https://urlscan.io/api/v1/"
SCAN_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")


def _time(value):
    stamp = datetime.fromisoformat(value)
    if stamp.tzinfo is None:
        raise ValueError("The record lacks a time zone")
    return stamp.astimezone(timezone.utc)


def _search_record(body, target, since, now):
    records = []
    for item in json.loads(body)["results"][:5]:
        try:
            task, page = item["task"], item["page"]
            if (task.get("visibility", "public") != "public" or url_for_fetch(task["url"]) != target
                    or not SCAN_ID.fullmatch(task["uuid"])):
                continue
            final = url_for_fetch(page["url"])
            stamp = _time(task["time"])
            if not since <= stamp <= now or not route_endpoint_changed(target, final):
                continue
            records.append({"requested_url": target, "final_url": final, "at": stamp.isoformat(),
                            "title": str(page.get("title") or "")[:300], "id": task["uuid"],
                            "record_url": f"https://urlscan.io/result/{task['uuid']}/"})
        except (ValueError, KeyError, AttributeError, TypeError):
            continue
    return max(records, key=lambda record: record["at"], default=None)


def _recorded_route(body, record):
    """Use only contiguous main-document redirects with recorded Location headers."""
    try:
        result = json.loads(body)
        task = result["task"]
        target, final = record["requested_url"], record["final_url"]
        if (task["uuid"] != record["id"] or task.get("visibility", "public") != "public"
                or _time(task["time"]) != _time(record["at"]) or url_for_fetch(task["url"]) != target
                or url_for_fetch(result["page"]["url"]) != final):
            return None
        documents = [item["request"] for item in result["data"]["requests"]
                     if isinstance(item.get("request"), dict) and item["request"].get("type") == "Document"]
        first = documents[0]
        if (not first.get("frameId") or not first.get("requestId") or first.get("redirectResponse")
                or first["request"]["method"] != "GET" or url_for_fetch(first["request"]["url"]) != target):
            return None
        current, history = target, []
        for event in documents[1:]:
            if event.get("frameId") != first["frameId"]:
                continue
            if event.get("requestId") != first["requestId"] or len(history) >= 10:
                return None
            redirect = event["redirectResponse"]
            next_url = url_for_fetch(event["request"]["url"])
            headers = redirect["headers"]
            locations = [value for name, value in headers.items() if name.lower() == "location"]
            if (event["request"]["method"] != "GET" or url_for_fetch(redirect["url"]) != current
                    or redirect["status"] not in {301, 302, 303, 307, 308} or len(locations) != 1
                    or any(name.lower() == "non-authoritative-reason" for name in headers)
                    or url_for_fetch(locations[0], current) != next_url
                    or redirect.get("fromServiceWorker") or redirect.get("fromDiskCache")):
                return None
            history.append({"url": current, "to": next_url, "status": redirect["status"], "location": locations[0]})
            current = next_url
            if current == final:
                observation = record | {"history": history}
                return observation if observed_http_route(observation) else None
    except (ValueError, KeyError, IndexError, AttributeError, TypeError):
        return None
    return None


def _usable(response):
    return response.status == 200 and not (response.error or response.truncated)


def _pause(response):
    if response.problem == "budget_exhausted":
        return "The shared recovery budget was reached. Raise the limit and resume the audit."
    if response.status in {403, 429, 500, 502, 503, 504} or response.error:
        return "The public urlscan index is temporarily unavailable. Remaining lookups are deferred."
    return ""


def collect_public_routes(references, destinations, recovery, progress=None):
    confirmed = {ref["fetch_url"] for ref in references
                 if route_substitution(ref, destinations[ref["fetch_url"]])}
    now = datetime.now(timezone.utc)
    since = now - timedelta(days=60)
    api_key = os.environ.get("URLSCAN_API_KEY", "").strip()
    pause_search = pause_detail = ""
    checked = 0
    for target, decision in destinations.items():
        if (target in confirmed or decision["availability"]["state"] not in UNRESOLVED_ROUTE_STATES
                or not public_lookup_url(target, decision)):
            continue
        key = "@urlscan-route:" + target
        saved = decision.get("public_route") or {}
        outcome = saved if saved.get("state") in {"no_record", "recorded", "indicated"} else recovery._cached(key)
        if outcome is None:
            if pause_search:
                decision["public_route"] = {"state": "pending", "reason": pause_search}
                continue
            exact = target.replace('"', '\\"')
            query = urlencode({"q": f'task.url.keyword:"{exact}" AND date:[{since.date()} TO *]', "size": 5})
            response = recovery.fetch(API + "search/?" + query, limit=65_536, urlscan=True)
            if not _usable(response):
                pause_search = _pause(response)
                decision["public_route"] = {"state": "pending" if pause_search else "unavailable",
                                            "reason": pause_search or "Could not read the urlscan results."}
                continue
            try:
                record = _search_record(response.body, target, since, now)
            except (ValueError, AttributeError, KeyError, TypeError):
                decision["public_route"] = {"state": "unavailable", "reason": "Could not parse the urlscan results."}
                continue
            outcome = {"state": "indicated", "record": record} if record else {"state": "no_record"}
            recovery._remember(key, outcome, 3600)
            checked += 1
        if outcome["state"] == "indicated" and api_key and outcome.get("detail_state") != "checked" and not pause_detail:
            record = outcome["record"]
            response = recovery.fetch(API + "result/" + record["id"] + "/", limit=393_216, urlscan=True, urlscan_key=api_key)
            if _usable(response):
                if route := _recorded_route(response.body, record):
                    outcome = {"state": "recorded", "record": route}
                else:
                    outcome = outcome | {"detail_state": "checked"}
                recovery._remember(key, outcome, 3600)
            else:
                pause_detail = _pause(response) or ("The detailed urlscan record is unavailable." if response.status == 401 else "")
        if outcome["state"] == "indicated" and pause_detail and outcome.get("detail_state") != "checked":
            outcome = outcome | {"detail_state": "pending", "detail_reason": pause_detail}
        decision["public_route"] = outcome
    if progress and checked:
        progress(f"Checked {checked} URLs in the public urlscan index.")
