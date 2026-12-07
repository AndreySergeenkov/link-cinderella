"""Explain observed access failures without pretending to know a remote WAF rule."""
import re
from urllib.parse import urlsplit


JAVASCRIPT_SHELL = re.compile(
    r"(?:you need to enable javascript to run this app|please enable javascript to continue)[.!]?", re.I)


def destination_availability(decision):
    """What the observation establishes about the exact address and its response."""
    browser = decision.get("browser") or {}
    status = decision.get("http_status")
    problem = decision.get("fetch_problem", "")
    technical = decision.get("technical_state")
    note = decision.get("note", "")
    route = next((item["evidence"] for item in decision["findings"]
                  if item["kind"] == "domain_sale_address"), None)
    if route:
        return {"state": "domain_sale_redirect",
                "reason": f"A redirect to a sale listing for {route['listed_domain']} was observed",
                "evidence": route}
    if technical == "missing" or browser.get("main_status") in {404, 410}:
        return {"state": "explicitly_unavailable", "reason": f"Final response HTTP {browser.get('main_status') or status}"}
    sale = next((item["evidence"] for item in decision["findings"] if item["kind"] == "domain_sale_page"), None)
    if sale:
        current_url = (browser.get("final_url") if browser.get("main_status") == 200 and not browser.get("runtime_error")
                       else decision.get("final_url"))
        if sale["url"] == current_url:
            return {"state": "domain_sale_page", "reason": f"The page offers the domain for sale: {sale['listed_domain']}",
                    "evidence": sale}
    if decision.get("source_state") == "closed":
        return {"state": "service_closed", "reason": note}
    visible = " ".join((browser.get("visible_text") or "").split())
    if (browser.get("main_status") == 200 and visible and not browser.get("runtime_error")
            and not JAVASCRIPT_SHELL.fullmatch(visible)):
        return {"state": "readable", "reason": "Retrieved text after JavaScript"}
    if decision.get("document", {}).get("text_available"):
        return {"state": "readable", "reason": "Retrieved a PDF text excerpt"}
    excerpt = " ".join((decision.get("excerpt") or "").split())
    if technical == "loaded" and excerpt and not decision.get("truncated") and not JAVASCRIPT_SHELL.fullmatch(excerpt):
        return {"state": "readable", "reason": "Retrieved text from the HTTP response"}
    provider = decision.get("access_provider", "")
    if provider or problem in {"access_challenge", "rate_limited"} or status in {401, 402, 403, 405, 429}:
        return {"state": "access_restricted", "reason": (problem or f"HTTP {status}"), "provider": provider}
    if decision.get("truncated") or problem == "budget_exhausted":
        return {"state": "download_limit", "reason": "The full response exceeded the limit"}
    if problem in {"dns_error", "tls_certificate_error", "tls_error", "timeout", "server_error", "network_error"}:
        return {"state": problem, "reason": note}
    if technical == "non_html":
        return {"state": "file_received", "reason": note}
    if browser.get("internal_error"):
        return {"state": "empty_or_unreadable", "reason": browser["problem"]}
    if status == 200:
        metadata = decision.get("page_metadata") or {}
        if decision.get("title") or metadata:
            return {"state": "identity_only", "reason": "The title or metadata is available. Destination text is unverified"}
        return {"state": "empty_or_unreadable", "reason": "HTTP 200 with no readable text"}
    return {"state": "unverified", "reason": note}


def diagnose_access(decision):
    browser=decision.get('browser') or {}
    if browser.get('main_status') in range(200,300) or decision.get('technical_state')=='loaded':
        decision.pop('access_diagnosis',None)
        return
    problem=decision.get('fetch_problem','')
    reason=decision.get('note','')
    mode=decision.get('access_mode','')
    if 'gaierror' in reason or 'getaddrinfo' in reason:
        problem='dns_error'
        decision['fetch_problem']=problem
    elif not problem and reason.startswith('SSLError:'):
        problem='tls_error'
        decision['fetch_problem']=problem
    diagnosis={'host':urlsplit(decision.get('final_url','')).hostname or '',
               'problem':problem,'retry_automatically':False}
    if problem=='dns_error':
        diagnosis.update(explanation='DNS returned no usable address. The failure occurred before the page could load.',
            actions=['Check the domain DNS and your local resolver, then retry the URL.',
                     'The recorded redirect chain can establish a change in destination.'])
    elif problem=='tls_certificate_error':
        diagnosis.update(explanation='The certificate for the exact HTTPS URL failed verification. The saved diagnostic response has unverified provenance.',
            actions=['Ask the destination owner to fix the certificate, then retry the URL.',
                     'If a new URL is verified, update the article link and keep the finding about the original URL.'])
        certificate=next((x['certificate_validity'] for x in decision.get('supplemental',[])
                          if x.get('scope')=='unverified_tls_exact' and x.get('certificate_validity')),None)
        if certificate:
            diagnosis['presented_certificate_validity']=certificate
    elif decision.get('access_provider')=='Cloudflare':
        diagnosis.update(explanation={'blocked':'Cloudflare denied the request.',
            'deferred':'The request to the final host was deferred after an earlier Cloudflare challenge.'}.get(problem if problem=='deferred' else mode,
            'Cloudflare returned an access challenge. The page text was inaccessible in this observation.'),
            rule_id='not_established', ray_id=decision.get('response_headers',{}).get('CF-Ray',''),
            at=decision.get('at',''), browser_resource_errors=browser.get('limited_resources',[]),
            actions=['Ask the destination owner to locate the request by time and CF-Ray in Security Events.',
                     'Ask the owner to grant access for the agreed IP and paths or provide an API or export.',
                     'Once access is available, resume the saved audit. Successful responses are reused.'])
    elif decision.get('access_provider') or decision.get('http_status') in {401, 402, 403, 405, 429}:
        explanation = ('This URL rejected the GET request.'
                       if decision.get('http_status') == 405 else
                       "The response restricted access. The cited material's availability is undetermined.")
        diagnosis.update(explanation=explanation,
            actions=['Ask the destination owner for a public URL, authorized access, or a dated copy.'])
    elif problem in {'timeout','native_browser_error','browser_tls_error','tls_error','network_error','server_error'}:
        diagnosis.update(explanation='Network and browser checks exhausted their allowed attempts.',
            actions=['Retry the unresolved URL later or obtain a fresh copy from the destination owner.'])
    else:
        return
    decision['access_diagnosis']=diagnosis
