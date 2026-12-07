"""Bounded supplementary observations; never substitute them for the exact URL."""
from copy import deepcopy
from dataclasses import replace
from datetime import datetime
import gzip
import hashlib
import ipaddress
import re
import time
from urllib.parse import parse_qs, unquote, urlsplit, urlunsplit

from .html import analyze_destination
from .net import saved_pause_until, site_host, url_for_fetch

VERSION = 1
LARGE_RESPONSE_LIMIT = 5_000_000
GENERIC_DESTINATIONS = {"", "/hc/en-us", "/hc/en-gb", "/hc/ru", "/blog", "/news", "/help", "/support"}
GENERAL_PAGE = re.compile(r"/(?:[a-z]{2}(?:-[a-z]{2})?/)?(?:about|company|home|contact|help|support|blog|news)$")
REDIRECT_CODES = {301, 302, 303, 307, 308}
ON_LOAD = re.compile(r"(?:window\s*\.\s*)?onload\s*=\s*function\s*\(\s*\)\s*\{\s*(.*?)\s*\}\s*;?", re.S)
ASSIGN_LOCATION = re.compile(r"""(?:window\s*\.\s*)?location(?:\s*\.\s*href)?\s*=\s*(["'])([^"'\\\s<>]{1,2048})\1\s*;?""")


def expand_truncated_response(seed, recovery):
    """Use the shared recovery budget for one larger read of an incomplete document."""
    if (seed.status != 200 or not seed.truncated or seed.error or seed.problem
            or len(seed.body) >= LARGE_RESPONSE_LIMIT or seed.media_type not in
            {"text/html", "application/xhtml+xml", "application/pdf", ""}):
        return seed, {}
    expanded = recovery.fetch(seed.final_url, limit=LARGE_RESPONSE_LIMIT)
    detail = {"initial_bytes": len(seed.body), "limit": LARGE_RESPONSE_LIMIT,
              "received_bytes": len(expanded.body), "problem": expanded.problem or expanded.error,
              "status": expanded.status, "at": expanded.at}
    if (expanded.status != 200 or expanded.error or expanded.problem
            or expanded.final_url != seed.final_url or len(expanded.body) <= len(seed.body)):
        return seed, detail
    return replace(expanded, requested_url=seed.requested_url, history=seed.history,
                   attempts=[*seed.attempts, *expanded.attempts]), detail


def _route_urls(start, final, route, *, short_links=False):
    from .x_posts import is_short_link_hop
    if not isinstance(route, list):
        return None
    urls = [start]
    for step in route:
        if not isinstance(step, dict) or step.get("url") != urls[-1]:
            return None
        if step.get("status") not in REDIRECT_CODES and not (short_links and is_short_link_hop(step)):
            return None
        urls.append(step.get("to"))
    if urls[-1] != final or not all(isinstance(url, str) and url for url in urls):
        return None
    try:
        return urls if all(url_for_fetch(url) == url for url in urls) else None
    except ValueError:
        return None


def _listed_host(url):
    target = urlsplit(url)
    if target.scheme != "https" or target.username is not None or target.port not in {None, 443}:
        return ""
    if site_host(url) == "hugedomains.com" and target.path.casefold() == "/domain_profile.cfm":
        names = parse_qs(target.query).get("d", [])
        name = names[0] if len(names) == 1 else ""
    elif target.hostname == "forsale.godaddy.com":
        parts = target.path.strip("/").split("/")
        name = unquote(parts[1]) if len(parts) == 2 and parts[0].casefold() == "forsale" else ""
    else:
        return ""
    return name.casefold().rstrip(".").removeprefix("www.")


def _browser_route(browser, final):
    """Use top-level requests only, including a denied last document."""
    navigation = browser.get("navigation") or []
    if (not isinstance(navigation, list) or not navigation or not all(isinstance(row, dict) for row in navigation)
            or navigation[0].get("url") != final):
        return None
    previous = final
    urls = []
    for step in navigation:
        end = step.get("final_url")
        start = step.get("url")
        if not start or not end or step.get("error") or step.get("status") is None:
            return None
        if start == end == previous:
            # The renderer serves the HTTP seed and replays redirected responses at their final URLs.
            if not urls:
                urls.append(final)
            continue
        route = _route_urls(start, end, step.get("history") or [])
        if not route or (not urls and end != final):
            return None
        urls.extend(route)
        previous = end
    last_status = navigation[-1]["status"]
    if (browser.get("final_url") != previous
            and not (browser.get("internal_error") and last_status in {401, 403, 405, 429})):
        return None
    return urls, last_status


def sale_redirect(decision):
    """Verify that navigation ends on a marketplace listing for a domain in the route."""
    final = decision.get("final_url", "")
    http_history = decision.get("history") or []
    # A denied or deferred connection to the listing cannot invalidate a previously received Location header.
    if not final or (decision.get("transport_verified") is False and
                     (decision.get("http_status") is not None or not http_history)):
        return None
    browser = decision.get("browser") or {}
    client = decision.get("client_redirect") or {}
    client_hop = client.get("from_url") == final and client.get("transport_verified") is True
    if not http_history and not browser.get("navigation") and not client_hop:
        return None
    urls = _route_urls(decision["requested_url"], final, http_history)
    if not urls:
        return None
    status = decision.get("http_status")
    evidence = {"http_history": http_history}
    if observed := _browser_route(browser, final):
        extra_urls, status = observed
        urls += extra_urls[1:]
        evidence["browser_navigation"] = browser["navigation"]
    elif browser.get("final_url") and not browser.get("internal_error") and browser["final_url"] != final:
        return None
    elif client_hop:
        route = _route_urls(client["to_url"], client["final_url"], client["http_history"])
        if route:
            urls += route
            status = client["status"]
            evidence["client_redirect"] = client
    listing_url = urls[-1]
    listed = _listed_host(listing_url)
    if not listed or listed not in {site_host(url) for url in urls[:-1]} or any(
            item.get("scope") == "unverified_tls_exact" and item.get("final_url") == listing_url
            for item in decision.get("supplemental", [])):
        return None
    return evidence | {"listing_url": listing_url, "listed_domain": listed, "listing_status": status,
                       "all_hops_https": all(urlsplit(url).scheme == "https" for url in urls)}


def literal_client_redirect(decision, seed):
    """Recognize the literal same-origin hop without executing a script."""
    if (seed.status != 200 or not seed.transport_verified or seed.error or seed.problem or seed.truncated
            or not 0 < len(seed.body) <= 16_384 or decision["technical_state"] != "loaded"
            or decision["excerpt"] or decision["title"]):
        return None
    from selectolax.lexbor import LexborHTMLParser

    html = LexborHTMLParser(seed.body)
    scripts = html.css("script")
    if len(scripts) != 1:
        return None
    node = scripts[0]
    if (node.parent.tag not in {"head", "body"} or "src" in node.attributes
            or (node.attributes.get("type") or "").lower() not in {"", "text/javascript", "application/javascript"}
            or html.css_first('meta[http-equiv="content-security-policy" i]')):
        return None
    script = node.text().strip()
    onload = ON_LOAD.fullmatch(script)
    assignment = ASSIGN_LOCATION.fullmatch(onload[1] if onload else script)
    if not assignment:
        return None
    try:
        target = url_for_fetch(assignment[2], seed.final_url)
    except ValueError:
        return None
    source = urlsplit(seed.final_url)
    destination = urlsplit(target)
    if target == seed.final_url or (source.scheme, source.netloc) != (destination.scheme, destination.netloc):
        return None
    return {"from_url": seed.final_url, "to_url": target, "script": script}


def follow_client_redirect(decision, seed, recovery, cache):
    """Follow the recognized hop within the recovery budget."""
    if not (hop := literal_client_redirect(decision, seed)):
        return False
    target = hop["to_url"]
    if target not in cache:
        response = recovery.fetch(target, limit=160_000)
        cache[target] = {"final_url": response.final_url, "http_history": response.history,
                         "status": response.status, "at": response.at, "problem": response.problem,
                         "transport_verified": response.transport_verified}
    decision["client_redirect"] = cache[target] | hop
    if sale_redirect(decision):
        decision["browser_policy"] = {"state": "redirect_followed"}
        return True
    return False


def pending_client_redirect(decision):
    return (decision.get("client_redirect") or {}).get("problem") in {"budget_exhausted", "pending"}


def variants(url):
    parts = urlsplit(url_for_fetch(url))
    host = parts.hostname or ''
    try:
        ipaddress.ip_address(host)
        return []
    except ValueError:
        pass
    if '.' not in host or host.count('.') > 2 and not host.startswith('www.'):
        return []
    alternate = host[4:] if host.startswith('www.') else 'www.' + host
    scheme = 'http' if parts.scheme == 'https' else 'https'
    return [urlunsplit((s, alternate, parts.path, parts.query, '')) for s in (scheme, parts.scheme)]


def reuse_related_observation(decision, destinations):
    """Attach an already checked www variant without turning it into exact evidence."""
    if (decision.get("fetch_problem") not in {"timeout", "network_error", "dns_error", "native_browser_error"}
            or (decision.get("browser") or {}).get("main_status") == 200):
        return False
    for url in reversed(variants(decision["requested_url"])):
        candidate = destinations.get(url) or {}
        if (candidate.get("requested_url") != url or candidate.get("http_status") != 200
                or candidate.get("transport_verified") is not True
                or not candidate.get("raw_evidence") or not candidate.get("excerpt")
                or candidate.get("fetch_problem") or candidate.get("truncated")):
            continue
        fields = ("requested_url", "final_url", "at", "http_status", "media_type", "history", "title",
                  "excerpt", "raw_evidence", "transport_verified")
        related = {key: candidate[key] for key in fields if key in candidate}
        related.update(scope="related_url", reused_observation=True)
        other = [item for item in decision.get("supplemental", [])
                 if item.get("fetch_problem") != "budget_exhausted" and item["requested_url"] != url]
        decision["supplemental"] = [related, *other]
        decision["destination_recovery_version"] = VERSION
        decision.pop("destination_recovery_stop", None)
        return True
    return False


def _record(response, scope, evidence_dir):
    observation = analyze_destination(response)
    for key in ('technical_state','source_state','findings'):
        observation.pop(key, None)
    observation['scope'] = scope
    if response.body:
        name = hashlib.sha256(response.body).hexdigest() + '.response.gz'
        path = evidence_dir / name
        if not path.exists():
            path.write_bytes(gzip.compress(response.body,mtime=0))
        observation['raw_evidence'] = 'evidence/' + name
    return observation


DESTINATION_RECOVERY_PROBLEMS = {"tls_certificate_error", "timeout", "network_error", "native_browser_error", "dns_error"}


def _fresh_supplemental(item, now):
    status = item.get("http_status") or 0
    if item.get("fetch_problem") not in {"time_limit", "timeout", "dns_error", "network_error", "deferred", "rate_limited",
                                         "native_browser_error", "access_challenge"} and status < 500 and status not in {
        401, 403, 408, 425, 429,
    }:
        return True
    until = saved_pause_until(item.get("pause_until"), item.get("at"), item.get("pause_reason"), item.get("retry_after"))
    if until:
        return until > now
    try:
        return datetime.fromisoformat(item.get("at") or "").timestamp() + 300 > now
    except ValueError:
        return False


def recover_destination(decision, seed, recovery, evidence_dir, previous=None, *, refresh=False):
    if (previous and previous.get('destination_recovery_version') == VERSION
            and not previous.get('destination_recovery_stop') and not refresh):
        for key in ('supplemental', 'destination_recovery_version', 'destination_recovery_stop'):
            if key in previous:
                decision[key] = deepcopy(previous[key])
        return
    if seed.problem not in DESTINATION_RECOVERY_PROBLEMS:
        return
    decision.pop('destination_recovery_stop', None)
    decision['destination_recovery_version'] = VERSION
    observations = decision['supplemental'] = []
    now = time.time()
    prior = (previous or {}).get('supplemental', [])
    cached = {(item['requested_url'], item['scope']): item for item in prior
              if item.get('fetch_problem') != 'budget_exhausted'}
    visited = set()
    def observe(url,scope,diagnostic=False):
        visited.add((url, scope))
        item=cached.get((url,scope))
        if item is None or refresh and not _fresh_supplemental(item, now):
            response=recovery.fetch(url,limit=250_000 if diagnostic else 500_000,diagnostic_tls=diagnostic)
            if response.problem == "budget_exhausted" and item is not None:
                observations.append(deepcopy(item))
                return {"fetch_problem": response.problem}
            item=_record(response,scope,evidence_dir)
        observations.append(deepcopy(item))
        return item
    if seed.problem == 'tls_certificate_error':
        item=observe(seed.final_url,'unverified_tls_exact',True)
        if item.get('history'):
            following = item['history'][-1]['to']
            # New hop gets ordinary certificate validation and public-address checks.
            if following != seed.final_url:
                observe(following,'unverified_route_destination')
    else:
        for candidate in variants(seed.requested_url):
            item=observe(candidate,'related_url')
            if item.get('fetch_problem') == 'budget_exhausted':
                break
            if item.get('fetch_problem') == 'dns_error':
                break  # Changing HTTP to HTTPS cannot fix the same unresolvable hostname.
            if item.get('http_status') == 200 and item.get('raw_evidence'):
                break
    observations.extend(deepcopy(item) for item in prior
                        if (item['requested_url'], item['scope']) not in visited
                        and item.get('fetch_problem') != 'budget_exhausted')
    if recovery.stop_reason in {'request_limit','byte_limit'}:
        decision['destination_recovery_stop'] = 'The recovery budget was reached. Additional observations were saved. Raise the limit and resume.'


def public_lookup_url(target, decision):
    from .x_posts import post_url
    if post_url(decision):
        return False
    parts = urlsplit(target)
    host = parts.hostname or ""
    return (not parts.query and len(target) <= 1500 and "." in host
            and not host.rsplit(".", 1)[-1].isdigit() and not host.endswith((".internal", ".local", ".localhost"))
            and not any(reason in decision.get("note", "") for reason in (
                "Local or special-purpose network address", "локальный или специальный сетевой адрес")))


def route_endpoint_changed(requested, final):
    source, target = urlsplit(requested), urlsplit(final)
    source_identity = source.netloc.removeprefix("www."), source.path.rstrip("/"), source.query
    target_identity = target.netloc.removeprefix("www."), target.path.rstrip("/"), target.query
    return source_identity != target_identity


def identified_source(decision):
    """A registry or repository identified the work while direct access was inconclusive."""
    record = decision.get("citation_alternative") or decision.get("registry_citation") or decision.get("verified_copy")
    if not record or not record.get("doi") or not record.get("url"):
        return False
    if decision.get("availability", {}).get("state") not in {
        "access_restricted", "unverified", "timeout", "network_error", "dns_error",
        "tls_certificate_error", "tls_error", "server_error",
    }:
        return False
    if any(f["kind"] in {"possible_phishing", "adult_destination_address", "specific_to_generic_redirect"}
           for f in decision.get("findings", ())):
        return False
    # An unexpected redirect still needs review even when the publication is known.
    source = decision["requested_url"]
    browser = decision.get("browser") or {}
    endpoints = [decision.get("final_url"), (decision.get("client_redirect") or {}).get("to_url")]
    if not browser.get("internal_error"):
        endpoints.append(browser.get("final_url"))
    return all(not route_endpoint_changed(source, url) or not route_endpoint_changed(record["url"], url)
               for url in endpoints if url)


def observed_http_route(decision):
    history = decision.get("history") or []
    requested = decision["requested_url"]
    final = decision.get("final_url", "")
    if not history or not _route_urls(requested, final, history) or not route_endpoint_changed(requested, final):
        return None
    target = urlsplit(final)
    endpoint = unquote(target.path).lower()
    category = ("gambling_path" if re.search(r"(?:^|/)(?:crypto-casinos|online-casinos|sportsbooks?|casino)(?:/|$)", endpoint)
                else "claims_portal" if (target.hostname or "").startswith("claims.") else "")
    return {"from_url": requested, "to_url": final, "hops": history,
            "at": decision.get("at", ""), "address_signal": category}


def observed_destination_url(decision, original):
    """Report the current HTTP or browser observation for this exact link."""
    requested = decision["requested_url"]
    final = decision.get("final_url") or ""
    history = decision.get("history") or []
    browser = decision.get("browser") or {}
    access = decision["availability"]
    if access["state"] == "domain_sale_redirect":
        return access["evidence"]["listing_url"]

    browser_url = browser.get("final_url") or ""
    if browser_url and browser.get("main_status") and not browser.get("internal_error"):
        try:
            if url_for_fetch(browser_url) != final or "#" in browser_url:
                return browser_url
        except ValueError:
            browser_url = ""
    else:
        browser_url = ""

    if not browser_url and decision.get("fetch_problem") == "redirect_loop":
        return ""
    client = decision.get("client_redirect") or {}
    client_history = client.get("http_history") or []
    if (client.get("from_url") == final and client.get("transport_verified") is True
            and (client.get("status") or client_history)
            and _route_urls(client["to_url"], client["final_url"], client_history)):
        fragment = next((hop["fragment"] for hop in reversed(client_history) if "fragment" in hop), "")
        return urlsplit(client["final_url"])._replace(fragment=fragment).geturl()

    if not browser_url and (client or any(f["kind"] == "html_redirect" for f in decision["findings"])):
        return ""
    if not (browser_url or decision.get("http_status")
            or (history and _route_urls(requested, final, history, short_links=True))):
        return ""
    try:
        if not final or url_for_fetch(final) != final:
            return ""
    except ValueError:
        return ""
    original_fragment = urlsplit(original).fragment
    fragment = next((hop["fragment"] for hop in reversed(history) if "fragment" in hop), original_fragment)
    if final == requested and fragment == original_fragment:
        return original
    return urlsplit(final)._replace(fragment=fragment).geturl()


def refresh_address_findings(decision):
    findings = decision['findings'] = [item for item in decision['findings']
                                      if item['kind'] not in {'domain_sale_address', 'specific_to_generic_redirect',
                                                              'http_destination_route', 'destination_recovery_limited'}]
    known = {f['kind'] for f in findings}
    if decision.get('destination_recovery_stop') and 'destination_recovery_limited' not in known:
        findings.append({'kind':'destination_recovery_limited','severity':'warning',
            'summary':decision['destination_recovery_stop'],
            'evidence':'scan --reuse-run <previous run> --max-recovery-mb <new limit>'})
    if decision.get('fetch_problem') == 'tls_certificate_error' and 'invalid_tls_certificate' not in known:
        findings.append({'kind':'invalid_tls_certificate','severity':'warning',
                         'summary':'HTTPS could not be verified because of a certificate error. Supplementary responses are assessed separately',
                         'evidence':decision.get('note','')})
    source = urlsplit(decision['requested_url'])
    final = urlsplit(decision.get('final_url',''))
    source_path, final_path = source.path.rstrip('/').lower(), final.path.rstrip('/').lower()
    decision.pop("observed_route", None)
    if observed := observed_http_route(decision):
        decision["observed_route"] = observed
        if observed["address_signal"]:
            findings.append({"kind": "http_destination_route", "severity": "signal",
                             "summary": "A redirect to a URL with a different purpose was recorded",
                             "evidence": observed})
    specific = (source_path not in GENERIC_DESTINATIONS and not GENERAL_PAGE.fullmatch(source_path) and (
        len([part for part in source_path.split('/') if part]) >= 2
        or source_path.endswith(('.pdf', '.html', '.htm'))))
    if (decision.get('history') and specific and (final_path in GENERIC_DESTINATIONS or GENERAL_PAGE.fullmatch(final_path))
            and not final.query and not final.fragment):
        findings.append({'kind':'specific_to_generic_redirect','severity':'warning',
            'summary':'The URL of a specific item redirects to a homepage or a general section. Content requires separate verification',
            'evidence':decision['history']})
    route = sale_redirect(decision)
    if route:
        findings.append({'kind': 'domain_sale_address', 'severity': 'warning',
                         'summary': f"The original link redirects to a domain sale listing for {route['listed_domain']}",
                         'evidence': route})
    for item in decision.get('supplemental', []):
        if item.get('scope')=='unverified_tls_exact' and item.get('history') and 'unverified_tls_redirect' not in known:
            findings.append({'kind':'unverified_tls_redirect','severity':'warning',
                'summary':'The certificate diagnostic response contains a redirect. The first hop is unauthenticated',
                'evidence':item['history']})
            known.add('unverified_tls_redirect')
