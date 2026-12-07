"""Describe each citation using the evidence already available in the run."""

import re
from urllib.parse import unquote, urlsplit

from .classification import (GAMBLING_CONTENT, PUBLISHER_LABELS, SUSPICIOUS_INSERTIONS,
                             WARNING_LABELS)
from .destination_recovery import identified_source, observed_destination_url, observed_http_route
from .domain_change import site_domain
from .html import GAMBLING as GAMBLING_TEXT, GAMBLING_CATEGORIES, compact
from .net import url_for_fetch


JAVASCRIPT_LABELS = {
    "rendered": "Checked the rendered DOM.",
    "partial": "JavaScript check was partial.",
    "failed": "JavaScript check failed.",
    "http_only": "Checked the initial HTML in selective rendering mode.",
    "budget_pending": "Checked the initial HTML. The browser limit was reached.",
    "redirect_followed": "Checked the destination of a direct redirect in the initial JavaScript.",
    "disabled": "Checked the initial HTML. Browser rendering is disabled.",
    "not_rendered": "Checked the initial HTML. JavaScript execution was not recorded for this URL.",
    "no_document": "HTML is unavailable for JavaScript checks.",
    "not_applicable": "JavaScript checks do not apply to this format.",
    "not_checked": "Destination check pending.",
}


def javascript_coverage(decision, browser_enabled):
    browser = decision.get("browser") or {}
    if browser.get("runtime_error"):
        return "failed"
    if browser.get("state") in {"rendered", "partial", "failed"}:
        return browser["state"]
    policy = (decision.get("browser_policy") or {}).get("state")
    if policy in {"http_only", "budget_pending", "redirect_followed"}:
        return policy
    if decision["technical_state"] == "not_checked":
        return "not_checked"
    if decision["technical_state"] == "non_html":
        return "not_applicable"
    if decision["technical_state"] == "loaded":
        return "not_rendered" if browser_enabled else "disabled"
    return "no_document"


CONFIDENCE_LABELS = {
    "confirmed": "Confirmed",
    "indicated": "Signs detected",
    "not_established": "Undetermined",
}

ACTION_TEXT = {
    "urgent_review": "Recheck this destination promptly. Replace or remove the link if the risk is confirmed.",
    "replace_or_remove": "Find a working source. Consider removing the link if one is unavailable.",
    "update_url": "Update the link to the verified URL.",
    "review_destination": "Check whether a more suitable URL exists.",
    "source_identified": "The cited work has been identified. Access through the original link is unconfirmed.",
    "recheck": "Mark the link for another check.",
    "keep": "Keep the link.",
}

MATERIAL = {
    "preserved": "The cited material is available.",
    "replaced": "The link opens different content from the material cited.",
    "citation_lost": "The cited material is no longer available at the original link.",
}

ACCESS_FAILURE = {
    "dns_error": "DNS returned no usable address.",
    "tls_certificate_error": "The destination certificate failed verification.",
    "tls_error": "The TLS connection could not be established.",
    "timeout": "The destination timed out.",
    "network_error": "The connection to the destination was interrupted.",
    "server_error": "The destination returned a server error.",
    "download_limit": "The full response exceeded the download limit.",
    "identity_only": "The destination title or metadata was retrieved.",
    "empty_or_unreadable": "The destination returned an HTTP response without extractable text.",
    "file_received": "The destination returned a file.",
    "readable": "The destination text was retrieved.",
}

GAMBLING = {"gambling_title", "gambling_link_cluster", "gambling_promotional_links",
            "gambling_editorial_cluster", "gambling_page_signals"}
HIDDEN_GAMBLING = {"hidden_gambling_links", "browser_hidden_gambling"}
NON_GAMBLING_ROLE = re.compile(
    r"\b(?:embass(?:y|ies)|education(?:al)? (?:project|community|cent(?:er|re))|"
    r"payment (?:app(?:lication)?|service|platform)|lending protocol|wallet recover(?:y|ies)|"
    r"(?:mixing|privacy(?:[ -]enhancing)?) (?:app(?:lication)?|protocol|service)|mix (?:your )?coins|"
    r"(?:coin|transaction) shuffling|shuffled (?:transaction )?outputs|"
    r"community cent(?:er|re))\b|плат[её]жн\w+ (?:сервис|приложен\w+|платформ\w+)", re.I)
EXCHANGE_ROLE = re.compile(r"\b(?:digital asset|cryptocurrency|crypto|bitcoin) exchange\b", re.I)
CLAIMS_CONTEXT = re.compile(r"\b(?:claims portal|customer claims?|file (?:a|your) claim|bankruptcy claims?)\b", re.I)
FOOD_ORDERING_ROLE = re.compile(r"\b(?:food (?:delivery|ordering)|(?:order|ordering) (?:your )?food)\b", re.I)
INVESTOR_RELATIONS = re.compile(r"\binvestor relations\b", re.I)
LEGAL_PRACTICE = re.compile(r"\b(?:criminal defense|grand jury subpoenas?|federal sentencing)\b", re.I)
GAMBLING_OFFER = re.compile(r"\b(?:jackpot|deposit|withdrawal|free spins?|wagering|odds)\b", re.I)
DIRECT_DOCUMENT = re.compile(r"\b(?:original|full) (?:article|report|document|paper|lesson|study)\b|"
                             r"\b(?:оригинал|полный текст) (?:статьи|отч[её]та|документа|исследования)\b", re.I)
DOCUMENT_PATH = re.compile(r"/(?:articles?|lessons?|docs?|documents?|reports?|publications?|papers?)/|\.pdf$", re.I)
NUMBERED_ARTICLE = re.compile(r"/\d{6,}[_-][^/]+\.html?$", re.I)
SITE_OVERVIEW = re.compile(r"\b(?:about us|our (?:advantage|services|products)|get started|sign up|"
                           r"welcome to|learn how|find out more|contact us|financial education)\b", re.I)
EVENT_PROGRAM = re.compile(r"\b(?:conference|summit|convention|exhibitor|booth|keynote)\b", re.I)
PERIODICAL = re.compile(r"\b(?:magazine|news publication|news outlet|newspaper)\b", re.I)
SPORT_STREAM = re.compile(r"\b(?:trực tiếp bóng đá|live football|football (?:streaming|live))\b", re.I)
SPORT_CONTEXT = re.compile(r"\b(?:football|soccer|sports?|streaming|broadcast|match highlights|trực tiếp bóng đá)\b", re.I)
BETTING_ACTIVITY = re.compile(r"\b(?:slots?|tragamonedas|togel|judi|máquina tragaperras|live casino|casino live|"
                              r"sports betting|sportsbook|wagering|nổ hũ)\b", re.I)
BETTING_TITLE = re.compile(r"\b(?:casino|slots?|tragamonedas|togel|juega gratis|juego con dinero real|đá gà)\b", re.I)
NON_BETTING_SOURCE = re.compile(
    r"\b(?:bitcoin ATMs?|cryptocurrency (?:market|exchange)|crypto debit card|bitcoin prices?|price of bitcoin|"
    r"blockchain (?:solutions|protocol|network|company|projects?)|bitcoin blockchain|cryptographic anonymity|"
    r"L2 protocol|swapp?(?:ing)? (?:a |the )?token|cryptocurrency transactions?|gas fees|trading pair|"
    r"fractionali[sz](?:ed|ing) NFTs?|think[ -]tanks?|public policy institute|(?:USDTs?|tether)\b.{0,60}\bprice)\b", re.I)

UNRESOLVED_ROUTE_STATES = {"access_restricted", "identity_only", "empty_or_unreadable", "tls_certificate_error",
                           "tls_error", "dns_error", "timeout", "network_error", "server_error", "unverified"}


def _finding(kind, statement, confidence="confirmed", *, label=""):
    finding = {"kind": kind, "statement": statement, "confidence": confidence}
    if label:
        finding["label"] = label
    return finding


def format_finding(finding):
    statement = finding["statement"]
    if label := finding.get("label"):
        statement = f"{label}. {statement}"
        if finding["confidence"] == "indicated" and label.startswith("Signs of "):
            return statement
    return f"{CONFIDENCE_LABELS[finding['confidence']]} — {statement}"


def _proved_new_url(ref, decision):
    source = ref["fetch_url"]
    browser = decision.get("browser") or {}
    if browser.get("main_status") == 200 and browser.get("navigation") and not browser.get("runtime_error"):
        final = browser.get("final_url")
        evidence = browser.get("dom_evidence")
    else:
        final = decision.get("final_url") if decision.get("http_status") == 200 and decision.get("history") else ""
        evidence = decision.get("raw_evidence")
        if (final and browser.get("dom_evidence") and not browser.get("runtime_error")
                and (browser.get("final_url") or "").partition("#")[0] == final.partition("#")[0]):
            evidence = browser["dom_evidence"]
        if final and "#" not in final:
            fragment = next((hop["fragment"] for hop in reversed(decision["history"]) if "fragment" in hop), "")
            if fragment:
                final = urlsplit(final)._replace(fragment=fragment).geturl()
    if not final:
        return "", None
    try:
        if url_for_fetch(final) != url_for_fetch(source):
            return final, evidence
    except ValueError:
        pass
    return "", None


def _casino_identity(decision, final):
    if (decision.get("final_url") != final or urlsplit(final).scheme != "https"
            or decision.get("transport_verified") is not True
            or decision.get("http_status") not in range(200, 300)
            or decision.get("fetch_problem") or decision.get("truncated") or not decision.get("raw_evidence")):
        return {}
    title = decision.get("title") or ""
    metadata = decision.get("page_metadata") or {}
    if metadata.get("og:type") == "article" or metadata.get("article:published_time"):
        return {}
    if GAMBLING_TEXT.search(title):
        for key in ("og:description", "description"):
            text = metadata.get(key) or ""
            if sum(bool(pattern.search(text)) for pattern in GAMBLING_CATEGORIES) >= 2:
                return {"title": title, key: text, "evidence_file": decision["raw_evidence"]}
    path = urlsplit(final)
    if metadata.get("og:type") == "website" and path.path in {"", "/"} and not path.query:
        for finding in decision.get("findings", []):
            if finding.get("kind") != "gambling_page_signals":
                continue
            copy = " ".join(finding["evidence"])
            if GAMBLING_OFFER.search(copy) and sum(bool(pattern.search(copy)) for pattern in GAMBLING_CATEGORIES) >= 3:
                return {"title": title, "offer": copy, "evidence_file": decision["raw_evidence"]}
    return {}


def _browser_moved_to_other_page(decision, final):
    browser = decision.get("browser") or {}
    return (browser.get("main_status") in range(200, 300) and not browser.get("runtime_error")
            and browser.get("final_url", "").partition("#")[0] != final)


def casino_redirect_identity(decision):
    """Positive metadata evidence on a verified cross-domain HTTP route."""
    route = decision.get("observed_route") or {}
    source = route.get("from_url")
    if not source or source != decision.get("requested_url"):
        return {}
    final = route["to_url"]
    source_domain, target_domain = site_domain(source), site_domain(final)
    if not target_domain or source_domain == target_domain or _browser_moved_to_other_page(decision, final):
        return {}
    return _casino_identity(decision, final)


def route_priority(ref):
    text = " ".join(ref.get(key) or "" for key in ("anchor", "context", "section_heading"))
    return any(known.search(text) for known in (NON_GAMBLING_ROLE, EXCHANGE_ROLE, FOOD_ORDERING_ROLE))


def _direct_citation_loss(ref, decision):
    """A verified redirect to a site overview can prove loss of the direct citation."""
    route = decision.get("observed_route") or {}
    if route.get("from_url") != ref["fetch_url"] or decision.get("availability", {}).get("state") != "readable":
        return None
    final = urlsplit(route["to_url"])
    original = urlsplit(route["from_url"])
    browser = decision.get("browser") or {}
    if (not decision.get("raw_evidence") or decision.get("transport_verified") is not True
            or decision.get("http_status") != 200 or decision.get("fetch_problem") or decision.get("truncated")
            or final.path.rstrip("/") or final.query
            or urlsplit(ref.get("url") or "").fragment or any(hop.get("fragment") for hop in route["hops"])
            or (browser.get("main_status") == 200 and not browser.get("runtime_error")
                and browser.get("final_url", "").partition("#")[0] != route["to_url"])):
        return None
    context = compact(ref.get("context") or "")
    anchor = compact(ref.get("anchor") or "")
    words = re.findall(r"[^\W\d_]{4,}", anchor.casefold())
    slug = set(re.findall(r"[^\W\d_]{4,}", unquote(original.path).casefold()))
    named = len(set(words) & slug) >= 2
    metadata = decision.get("page_metadata") or {}
    if metadata.get("og:type") == "article" or metadata.get("article:published_time") or metadata.get("datePublished"):
        return None
    title = decision.get("title") or ""
    description = metadata.get("description", "")
    same_publisher = site_domain(route["to_url"]) == site_domain(route["from_url"])
    publisher = site_domain(route["to_url"]).split(".", 1)[0]
    # Some news sites published numbered articles on a branded service subdomain.
    branded_archive = (len(publisher) >= 6 and (original.hostname or "").split(".", 1)[0] == publisher
                       and publisher in re.sub(r"\W", "", title.casefold())
                       and publisher in re.sub(r"\W", "", anchor.casefold()))
    numbered_news = (NUMBERED_ARTICLE.search(original.path) and (same_publisher or branded_archive)
                     and re.search(r"\b(?:local|latest|breaking) news\b", description, re.I)
                     and len(re.findall(r"\b(?:news|sports|politics|business|opinion|entertainment)\b", description, re.I)) >= 4)
    if numbered_news:
        return {"kind": "direct_citation", "statement": f"The numbered article link opens the {final.hostname} news homepage.",
                "article_quote": (context or anchor)[:400], "evidence": route | {"title": title, "homepage_quote": description,
                                                                                 "evidence_file": decision["raw_evidence"]}}
    if not same_publisher or not DOCUMENT_PATH.search(original.path) or not (
        named or (len(set(words)) >= 3 and DIRECT_DOCUMENT.search(context))
    ):
        return None
    headings = [b["text"] for b in decision.get("context_blocks", [])
                if b["kind"] == "heading" and b.get("primary", True)]
    site_copy = next((s for s in [metadata.get("description", ""), *headings,
                                 *(b["text"] for b in decision.get("context_blocks", [])[:12]
                                   if b.get("primary", True))] if SITE_OVERVIEW.search(s)), "")
    if not site_copy or not headings:
        return None
    # An article sometimes moves to a new root. A matching title or substantial
    # subject overlap is a reason to leave the case for contextual review.
    for text in [title, *headings]:
        tokens = set(re.findall(r"[^\W\d_]{4,}", text.casefold()))
        if (anchor and anchor.casefold() in text.casefold()) or (words and len(set(words) & tokens) >= max(2, len(set(words)) - 1)):
            return None
    return {"kind": "direct_citation", "statement": f"The link opens the {final.hostname} homepage in place of the cited material.",
            "article_quote": (context or anchor)[:400], "evidence": route | {"title": title, "homepage_quote": site_copy,
                                                                             "evidence_file": decision["raw_evidence"]}}


def homepage_role(decision):
    title = decision.get("title") or ""
    metadata = decision.get("page_metadata") or {}
    description = metadata.get("og:description") or metadata.get("description", "")
    page_type = metadata.get("og:type")
    if page_type == "article" or (page_type != "website" and metadata.get("article:published_time")):
        return "", ""
    if SPORT_STREAM.search(title) and SPORT_STREAM.search(description):
        return "sports", description
    if BETTING_TITLE.search(title) and BETTING_ACTIVITY.search(description):
        return "betting", description
    if page_type == "website" and PERIODICAL.search(title) and PERIODICAL.search(description):
        return "periodical", description
    return "", ""


def _substitution_by_site_identity(ref, decision):
    """Use an affirmative clash between the quoted purpose and the page identity."""
    final = decision.get("final_url") or ""
    endpoint = urlsplit(final)
    if (endpoint.path.rstrip("/") or endpoint.query or decision.get("availability", {}).get("state") != "readable"
            or not decision.get("raw_evidence") or decision.get("transport_verified") is not True
            or decision.get("http_status") != 200 or decision.get("fetch_problem") or decision.get("truncated")):
        return None
    browser = decision.get("browser") or {}
    if browser.get("main_status") == 200 and not browser.get("runtime_error") and browser.get("final_url") != final:
        return None
    anchor = compact(ref.get("anchor") or "")
    context = compact(ref.get("context") or "")
    position = context.casefold().find(anchor.casefold())
    if len(anchor) < 4 or position < 0:
        return None
    role, description = homepage_role(decision)
    title = decision.get("title") or ""
    headings = [b["text"] for b in decision.get("context_blocks", [])
                if b["kind"] == "heading" and b.get("primary", True)]
    nearby = context[max(0, position - 260):position + len(anchor) + 260]
    if (role == "periodical" and re.search(r"\b(?:19|20)\d{2}\b", anchor) and EVENT_PROGRAM.search(nearby)
            and not any(EVENT_PROGRAM.search(h) for h in headings)):
        statement = "The article cites an event. This URL opens a publisher's homepage."
    elif role in {"sports", "betting"} and NON_BETTING_SOURCE.search(nearby) and not (
        GAMBLING_TEXT.search(context) or SPORT_CONTEXT.search(context) or any(
            anchor.casefold() in h.casefold() and NON_BETTING_SOURCE.search(h) for h in headings)
    ):
        statement = ("The link opens a football streaming page unrelated to the citation."
                     if role == "sports" else "The link opens a gambling page unrelated to the citation.")
    else:
        return None
    return {"kind": "content", "statement": statement,
            "article_quote": nearby, "evidence": {"url": final, "title": title, "description": description,
                                                        "evidence_file": decision["raw_evidence"]}}


def page_citation_finding(ref, decision):
    return _substitution_by_site_identity(ref, decision) or _direct_citation_loss(ref, decision)


def named_route_peer(ref, decision, peers):
    """Reuse the cited identity only for the same URL and literal source name."""
    if not peers or not decision.get("observed_route") or not GAMBLING_TEXT.search(decision.get("title") or ""):
        return None
    domain = site_domain(ref["fetch_url"])
    names = {domain, domain.partition(".")[0]} - {""}
    if (compact(ref.get("anchor") or "").casefold() not in names
            or GAMBLING_TEXT.search(ref.get("context") or "")):
        return None
    for peer in peers:
        if peer["article_url"] == ref["article_url"] or compact(peer.get("anchor") or "").casefold() not in names:
            continue
        if proof := route_substitution(peer, decision):
            evidence = proof["evidence"]
            # Only gambling identity has enough independent route evidence to
            # carry across an unqualified mention of the same named source.
            if "destination_identity" in evidence and GAMBLING_TEXT.search(evidence["destination_identity"].get("title", "")):
                return proof | {"article_quote": compact(ref.get("context") or ref["anchor"])[:400],
                                "evidence": evidence | {"supporting_article": peer["article_url"],
                                                        "supporting_quote": proof["article_quote"]}}
    return None


def route_substitution(ref, decision):
    route = decision.get("observed_route") or {}
    if not route or route.get("from_url") != ref["fetch_url"]:
        return None
    final = route["to_url"]
    if _browser_moved_to_other_page(decision, final):
        return None
    nearby = [compact(ref.get(key) or "") for key in
              ("anchor", "context", "section_heading", "article_title", "context_before", "context_after")]
    proof = route
    source = urlsplit(route["from_url"])
    domain = site_domain(route["from_url"])
    final_domain = site_domain(final)
    brand = (domain or "").split(".", 1)[0]
    title = decision.get("title") or ""
    verified_page = ((decision.get("transport_verified") is True or decision.get("archived_endpoint"))
                     and urlsplit(final).scheme == "https"
                     and isinstance(decision.get("http_status"), int) and 200 <= decision["http_status"] < 300
                     and not decision.get("fetch_problem"))
    claims_host = urlsplit(final).hostname
    branded_claims = (final_domain and claims_host == "claims." + final_domain
                      and len(brand) >= 3 and brand == final_domain.split(".", 1)[0]
                      and decision.get("raw_evidence") and title.strip().casefold() == brand.casefold())
    role_pattern = NON_GAMBLING_ROLE
    if (route.get("address_signal") == "claims_portal" and domain
            and source.hostname in {domain, "www." + domain} and not (source.path.rstrip("/") or source.query)
            and verified_page and (claims_host == "claims." + domain or branded_claims)):
        if CLAIMS_CONTEXT.search(" ".join(nearby[:2])):
            return None
        role_pattern = EXCHANGE_ROLE
        statement = f"The link to the exchange redirects to a claims subdomain at {final}."
        company = re.compile(rf"\b{re.escape(brand)}(?: [\w-]+){{0,3}} (?:limited|ltd\.?|inc\.?|llc|corporation)\b", re.I)
        if company.fullmatch(nearby[0]):
            role_pattern = company
            statement = f"The link to the company site redirects to a claims portal at {final}."
    elif (verified_page and decision.get("raw_evidence") and final_domain != domain and INVESTOR_RELATIONS.search(title)
          and not any(INVESTOR_RELATIONS.search(text) for text in nearby[:2])):
        role_pattern = FOOD_ORDERING_ROLE
        proof = route | {"destination_identity": {"title": title, "evidence_file": decision["raw_evidence"]}}
        statement = f"The link to a food ordering service redirects to an investor relations page at {final}."
    elif (verified_page and decision.get("raw_evidence") and not decision.get("truncated") and len(brand) >= 4
          and final_domain != domain and LEGAL_PRACTICE.search(title)
          and LEGAL_PRACTICE.search((decision.get("page_metadata") or {}).get("description", ""))
          and not any(LEGAL_PRACTICE.search(text) for text in nearby)):
        role_pattern = re.compile(rf"\b(?:using|used) {re.escape(brand)}\b.{{0,64}}\b(?:write|publish)\b", re.I)
        proof = route | {"destination_identity": {"title": title, "evidence_file": decision["raw_evidence"]}}
        statement = f"The link to a publishing tool redirects to a criminal defense blog at {final}."
    elif final_domain != domain and not any(GAMBLING_TEXT.search(text) for text in nearby):
        if route.get("address_signal") == "gambling_path":
            statement = f"The link redirects to a gambling section at {final}."
        elif identity := casino_redirect_identity(decision):
            proof = route | {"destination_identity": identity}
            statement = f"The link redirects to {final}. The destination presents online gambling."
            if len(brand) >= 4 and re.fullmatch(rf"{re.escape(brand)}[’']?s? blog", nearby[0], re.I):
                role_pattern = re.compile(rf"\b{re.escape(brand)}[’']?s? blog\b", re.I)
        else:
            return None
    else:
        return None
    for text in nearby:
        if role := role_pattern.search(text):
            quote = text[max(0, role.start() - 140):role.end() + 140]
            return {"kind": "route", "statement": statement, "article_quote": quote, "evidence": proof}
    return None


def dated_substitution(ref, decision):
    old = decision.get("previous_capture") or {}
    provenance = old.get("destination_provenance") or {}
    public = decision.get("public_route") or {}
    record = public.get("record") if public.get("state") == "recorded" else None
    candidates = []
    if provenance.get("route_complete") and old.get("at") and old.get("requested_url") == ref["fetch_url"]:
        # Older validated imports did not retain the transport flag separately.
        candidates.append(({"transport_verified": True} | old, provenance.get("source") or "Saved HTTP response"))
    if record:
        candidates.append((record, "urlscan"))
    if archived := (decision.get("archived_route") or {}).get("record"):
        candidates.append((archived, archived["provider"]))
    for observation, provider in sorted(candidates, key=lambda item: item[0]["at"], reverse=True):
        if (published := (ref.get("published_at") or "")[:10]) and observation["at"][:10] < published:
            continue
        route = observed_http_route(observation)
        if route and (finding := route_substitution(ref, observation | {"observed_route": route})):
            if endpoint := observation.get("archived_endpoint"):
                finding["evidence"] = finding["evidence"] | {"archived_endpoint": endpoint}
            return finding | {"at": observation["at"], "source": provider,
                              "record_url": observation.get("record_url", "")}
    return None


def editorial_review(ref, decision, fragment_exists=None, *, peers=()):
    if post := decision.get("x_post"):
        action = {"available": "keep", "missing": "replace_or_remove", "unverified": "recheck"}[post["state"]]
        confidence = "not_established" if post["state"] == "unverified" else "confirmed"
        findings = [_finding("x_post", post["reason"], confidence) | {"evidence": post}]
        instruction = ACTION_TEXT[action]
        if ref.get("article_source_scope") == "separate_copy" or ref.get("article_state") in {"export_only", "snapshot_only"}:
            findings.append(_finding("article", "The link was found in a saved copy of the article."))
            if action == "replace_or_remove":
                instruction = "Check the link in the live article first. " + instruction
        result = {"findings": findings, "action": {"kind": action, "text": instruction}}
        if url := observed_destination_url(decision, ref.get("url") or ref["fetch_url"]):
            result["destination_url"] = url
        return result
    sem = ref["semantic"]
    availability = decision["availability"]["state"]
    kinds = {f["kind"] for f in decision["findings"] if f.get("surface") != "assistant"}
    findings = []
    observed = decision.get("observed_route") or {}
    state = sem["state"]
    indirect_only = sem.get("destination_proof_kind") == "reachable_from_destination"
    proved_material = (state in MATERIAL and not sem.get("evidence_error") and not indirect_only
                       and sem.get("article_quote") and sem.get("destination_quote"))
    substitution = ({"kind": "content", "statement": sem.get("reason") or MATERIAL["replaced"]}
                    if proved_material and state == "replaced" else None)
    if not substitution and not (proved_material and state == "preserved"):
        substitution = route_substitution(ref, decision) or named_route_peer(ref, decision, peers)
    page_finding = page_citation_finding(ref, decision) if not (substitution or proved_material) else None
    direct_loss = page_finding if page_finding and page_finding["kind"] == "direct_citation" else None
    if page_finding and not direct_loss:
        substitution = page_finding
    dated = None
    if not substitution and not proved_material and availability in UNRESOLVED_ROUTE_STATES:
        dated_review = sem.get("dated_review") or {}
        if dated_review.get("state") in {"replaced", "citation_lost"}:
            dated = dated_review | {
                "kind": "content", "article_quote": sem["article_quote"],
                "evidence": {"evidence_file": dated_review["evidence_file"], "url": dated_review["url"],
                             "destination_quote": sem["destination_quote"]},
            }
        else:
            dated = dated_substitution(ref, decision)
        if dated:
            description = ("loss of the cited material" if dated.get("state") == "citation_lost" else "a replacement")
            findings.append(_finding("history", f"The record from {dated['at'][:10]} confirms {description}. " + dated["statement"])
                            | {"article_quote": dated["article_quote"], "evidence": dated["evidence"]})
        elif dated_review.get("state") == "preserved":
            findings.append(_finding("history", f"The cited material was available on {dated_review['at'][:10]}.")
                            | {"article_quote": sem["article_quote"], "evidence": dated_review})
        elif archive := (decision.get("archived_route") or {}).get("record"):
            findings.append(_finding("history", f"The archived HTTP response from {archive['at'][:10]} records a redirect to {archive['final_url']}.")
                            | {"evidence": archive})
        elif (public := decision.get("public_route") or {}).get("state") in {"indicated", "recorded"}:
            record = public["record"]
            findings.append(_finding("history", f"The urlscan record from {record['at'][:10]} points to {record['final_url']}.",
                                     "confirmed" if public["state"] == "recorded" else "indicated") | {"evidence": record})
    route_requires_review = bool(observed and (observed.get("address_signal")
                                 or (decision.get("destination_change") and availability in UNRESOLVED_ROUTE_STATES)))
    if availability == "domain_sale_redirect":
        sale = decision["availability"]["evidence"]
        findings.append(_finding("route", f"The link opens a sale listing for the domain {sale['listed_domain']}.") |
                        {"evidence": sale})
    elif availability == "domain_sale_page":
        sale = decision["availability"]["evidence"]
        message = (f"The domain {sale['listed_domain']} is parked. The page offers a way to make a domain inquiry."
                   if sale.get("kind") == "parking" else f"The link opens a sale listing for {sale['listed_domain']}.")
        findings.append(_finding("route", message) | {"evidence": sale})
    elif substitution and substitution.get("evidence"):
        findings.append(_finding("substitution", substitution["statement"]) |
                        {"article_quote": substitution["article_quote"], "evidence": substitution["evidence"]})
    elif route_requires_review:
        findings.append(_finding("route", f"The HTTP response records a redirect to {observed['to_url']}.") | {"evidence": observed})
        if observed.get("address_signal") == "gambling_path":
            findings.append(_finding("route", "The destination URL indicates a gambling section.", "indicated"))
    elif "specific_to_generic_redirect" in kinds:
        findings.append(_finding("route", "The URL of a specific item redirects to a homepage or a general section."))
    elif change := decision.get("destination_change"):
        findings.append(_finding("route", f"The link redirects from {change['from_domain']} to {change['to_domain']}."))
    elif "html_redirect" in kinds and "browser_navigation" not in kinds:
        findings.append(_finding("route", "The initial HTML specifies a redirect."))
        findings.append(_finding("route", "Final redirect destination.", "not_established"))
    if decision.get("fetch_problem") == "redirect_loop" or "redirect_loop" in kinds:
        findings.append(_finding("route", "Redirect loop."))

    browser = decision.get("browser") or {}
    terminal = browser.get("main_status")
    status = terminal if terminal in {404, 410} else decision.get("http_status")
    if availability == "domain_sale_redirect":
        status = sale["listing_status"]
    if availability in {"domain_sale_redirect", "access_restricted"} and decision.get("fetch_problem") == "deferred":
        findings.append(_finding("access", "The request to the final URL was deferred after an access restriction."))
    elif availability in {"domain_sale_redirect", "access_restricted"} and status in {401, 402, 403, 405, 429}:
        findings.append(_finding("access", f"The final URL returned HTTP {status}."))
    elif availability == "access_restricted":
        findings.append(_finding("access", "The destination returned an access challenge."))
    elif availability == "explicitly_unavailable":
        findings.append(_finding("access", f"The final URL returned HTTP {status}."))
    elif proved_material and state == "citation_lost" and re.match(r"^404\b", sem["destination_quote"]):
        error_title = sem["destination_quote"]
        if ((terminal == 200 and error_title == browser.get("title")) or
            (status == 200 and error_title == decision.get("title") and decision.get("transport_verified"))):
            findings.append(_finding("access", "The page shows a 404 message with HTTP 200 (soft 404)."))
    elif availability == "service_closed":
        findings.append(_finding("access", "The page announces that the service has shut down."))
    elif availability in ACCESS_FAILURE and (availability != "readable" or not findings):
        findings.append(_finding("access", ACCESS_FAILURE[availability]))

    if availability in UNRESOLVED_ROUTE_STATES:
        related = next((item for item in decision.get("supplemental", [])
                        if item.get("reused_observation") and item.get("transport_verified") is True
                        and item.get("history") and item.get("raw_evidence")), None)
        if related:
            findings.append(_finding("related", f"A redirect was observed for the URL variant {related['requested_url']} "
                                     f"to {related['final_url']}.")
                            | {"evidence": related})

    new_url, target_evidence = _proved_new_url(ref, decision) if proved_material and state == "preserved" else ("", None)
    if proved_material:
        statement = sem.get("reason") or MATERIAL[state]
        findings.append(_finding("material", statement))
    elif direct_loss:
        findings.append(_finding("material", direct_loss["statement"]) |
                        {"article_quote": direct_loss["article_quote"], "evidence": direct_loss["evidence"]})
    else:
        statement = ("Availability of the cited material at the original URL." if decision.get("verified_copy")
                     else "Availability of the cited material.")
        if indirect_only:
            statement += " The saved evidence shows the material on a separate page reached by another click."
        elif sem.get("model") and sem.get("reason") and not (ref.get("review_pending") or sem.get("dated_review")):
            statement += f" {sem['reason']}"
        findings.append(_finding("material", statement, "not_established"))
        if ref.get("review_pending"):
            findings.append(_finding("review", "Semantic review of the destination is pending."))
    if publisher := sem.get("publisher"):
        if label := PUBLISHER_LABELS.get(publisher["relation"]):
            findings.append(_finding("publisher", publisher["summary"], label=label) |
                            {"evidence": publisher["evidence"]})
    fragment_missing = False
    if new_url:
        proposed = urlsplit(new_url)
        fragment = proposed.fragment or urlsplit(ref.get("url", ref["fetch_url"])).fragment
        if fragment:
            if fragment_exists and target_evidence and fragment_exists(target_evidence, unquote(fragment)):
                new_url = proposed._replace(fragment=fragment).geturl()
                findings.append(_finding("fragment", "The link to the specific section was verified.")
                                | {"evidence": target_evidence})
            else:
                fragment_missing = True
                findings.append(_finding("fragment", "Link to the specific section at the new URL.", "not_established"))

    if "sports_betting_promotion" in kinds and (substitution or sem.get("alerts")):
        landing = (browser.get("final_url") if browser.get("main_status") else None) or decision.get("final_url")
        offer = next((f["evidence"] for f in decision["findings"] if f["kind"] == "sports_betting_promotion"
                      and f.get("evidence", {}).get("page_url") == landing), None)
        if offer:
            findings.append(_finding("environment", f"The page promotes betting through the link “{offer['anchor']}”.",
                                     label=WARNING_LABELS["sports_betting_promotion"]) | {"evidence": offer})
    if "possible_phishing" in kinds:
        findings.insert(0, _finding("risk", "The page may ask for wallet recovery credentials.",
                                    "indicated", label=WARNING_LABELS["possible_phishing"]))
    if kinds & HIDDEN_GAMBLING:
        findings.append(_finding("environment", "The page contains hidden casino links.",
                                 label=SUSPICIOUS_INSERTIONS))
    elif "gambling_link_cluster" in kinds and (cluster := next((f.get("evidence") for f in decision["findings"]
                                                                if f["kind"] == "gambling_link_cluster"), None)):
        findings.append(_finding("environment", "The page contains a cluster of gambling links.",
                                 label=SUSPICIOUS_INSERTIONS)
                        | {"evidence": cluster})
    elif proved_material and state == "preserved" and "gambling_promotional_links" in kinds:
        findings.append(_finding("environment", "The page contains casino promotions outside a clearly marked advertising block.",
                                 "indicated", label=SUSPICIOUS_INSERTIONS))
    elif availability == "explicitly_unavailable" and "gambling_error_page" in kinds:
        evidence = next(f["evidence"] for f in decision["findings"] if f["kind"] == "gambling_error_page")
        statement = ("The error page contains gambling links." if evidence["links"]
                     else "The error page title refers to gambling.")
        findings.append(_finding("environment", statement,
                                 "indicated", label=GAMBLING_CONTENT) | {"evidence": evidence})
    elif kinds & GAMBLING:
        findings.append(_finding("environment", "The page title, text, or links indicate this topic.",
                                 "indicated", label=GAMBLING_CONTENT))
    for alert in sem.get("alerts", []):
        if alert["kind"] in {"environment_changed", "purpose_changed"}:
            findings.append(_finding("environment", alert["summary"], "indicated") |
                            {"evidence": alert["evidence"]})
    if "adult_destination_address" in kinds:
        findings.append(_finding("environment", "The final URL shows clear signs of adult content.",
                                 "indicated", label=WARNING_LABELS["adult_destination_address"]))
    if "page_redirected_to_image" in kinds:
        findings.append(_finding("environment", "The redirect leads to a URL that suggests a change in purpose.", "indicated"))

    historical = (decision.get("historical_context") or {}).get("record") or {}
    if historical.get("at") and not proved_material:
        findings.append(_finding("history", f"An archived snapshot is available from {historical['at'][:10]}."))
    recent = (decision.get("recent_snapshot") or {}).get("record") or {}
    if recent.get("at"):
        findings.append(_finding("history", f"Saved destination copy from {recent['at'][:10]} ({recent['provider']})."))
    if ref.get("article_state") == "partial":
        findings.append(_finding("article", "The link was found in the available article preview."))
    search = decision.get("destination_search") or {}
    if result := search.get("result"):
        indexed_text = " · ".join(item for item in (result["title"], result["snippet"]) if item)
        original = " ".join(ref.get(key) or "" for key in ("anchor", "context", "section_heading"))
        mismatch = (bool(NON_GAMBLING_ROLE.search(original)) and not GAMBLING_TEXT.search(original)
                    and GAMBLING_TEXT.search(result["title"])
                    and sum(bool(pattern.search(result["snippet"])) for pattern in GAMBLING_CATEGORIES) >= 2)
        label = WARNING_LABELS["search_substitution_indicated"] if mismatch else ""
        findings.append(_finding("search", f"Search results ({search['provider']}) for {result['url']} "
                                 f"on {search['checked_at'][:10]} showed “{indexed_text}”.",
                                 "indicated", label=label) | {"evidence": search})
    if copy := decision.get("verified_copy"):
        proof = ("PubMed Central lists a released public PDF and confirms that the article body is indexed"
                 if copy.get("proof_kind") == "released_and_indexed" else "PubMed Central returned the article text")
        findings.append(_finding("verified_copy", f"{proof} for DOI {copy['doi']}. Read the copy at {copy['url']}") |
                        {"evidence": copy})
    elif citation := decision.get("citation_alternative"):
        title = f" “{citation['title']}”" if citation.get("title") else ""
        findings.append(_finding("citation_alternative", f"Crossref lists another address for the same work{title} "
                                 f"(DOI {citation['doi']}). Check {citation['url']}.") | {"evidence": citation})
    elif citation := decision.get("registry_citation"):
        findings.append(_finding("registry_citation", f"Crossref identifies the cited work (DOI {citation['doi']}).") |
                        {"evidence": citation})
    if ref.get("article_state") in {"snapshot_only", "export_only"} or (
            ref.get("article_state") == "partial" and ref.get("article_source_scope") == "separate_copy"):
        findings.append(_finding("article", "The link was found in a saved copy of the article."))
        findings.append(_finding("article", "Presence of the link in the live article.", "not_established"))

    from .semantic import review_priority

    priority_review = not proved_material and ref.get("review_pending") and review_priority(ref, decision) >= 3
    if "possible_phishing" in kinds:
        action = "urgent_review"
    elif (availability in {"domain_sale_redirect", "domain_sale_page", "service_closed"}
          or (availability == "explicitly_unavailable" and status == 410)
          or substitution or direct_loss
          or (proved_material and state in {"replaced", "citation_lost"})):
        action = "replace_or_remove"
    elif priority_review or fragment_missing or any(f["kind"] == "environment" for f in findings) or (
            (route_requires_review or "specific_to_generic_redirect" in kinds) and not proved_material):
        action = "review_destination"
    elif new_url:
        action = "update_url"
    elif not proved_material and identified_source(decision):
        action = "source_identified"
    else:
        action = "keep" if proved_material and state == "preserved" else "recheck"

    recommendation = {"kind": action, "text": ACTION_TEXT[action]}
    if priority_review and action == "review_destination":
        recommendation["text"] = "This link is queued for priority semantic review. A recommendation follows review."
    if dated and action in {"recheck", "review_destination"}:
        explanation = ("The dated response shows the cited material was unavailable." if dated.get("state") == "citation_lost"
                       else "The dated response shows a replacement.")
        recommendation["text"] = "Prioritize this link for rechecking. " + explanation
    if action == "update_url":
        recommendation["url"] = new_url
    if ref.get("article_source_scope") == "separate_copy" or ref.get("article_state") in {"snapshot_only", "export_only"}:
        if action in {"urgent_review", "replace_or_remove", "update_url"}:
            recommendation["text"] = "Check the link in the live article first. " + recommendation["text"]
    result = {"findings": findings, "action": recommendation}
    if destination_url := observed_destination_url(decision, ref.get("url") or ref["fetch_url"]):
        result["destination_url"] = destination_url
    if substitution:
        result["substitution"] = substitution
    if dated:
        result["dated_substitution"] = dated
    if direct_loss:
        result["citation_loss"] = direct_loss
    return result
