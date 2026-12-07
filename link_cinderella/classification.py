"""Classify observed link outcomes without combining separate kinds of evidence."""

from collections import Counter
from .destination_recovery import identified_source
from .x_posts import LABELS as POST_LABELS, platform_redirect

VERSION = 8
SUSPICIOUS_INSERTIONS = "Suspicious insertions on the page"
GAMBLING_CONTENT = "Signs of gambling content"

CONCLUSION_LABELS = {
    "preserved": "Cited material preserved",
    "reachable_from_destination": "Cited material found on a separate page",
    "citation_lost": "Cited material lost",
    "content_replaced": "Replacement",
    "route_replacement": "Replacement",
    "service_closed": "Service discontinued",
    "pending_review": "Review pending",
    "not_established": "Material status undetermined",
}

_SALE_CONCLUSIONS = {
    "domain_sale_redirect": "Redirect to a domain sale listing",
    "domain_for_sale": "Domain for sale",
    "domain_parked": "Parked domain",
}

_DATED_CONCLUSIONS = {
    "preserved": "Material available at snapshot date",
    "citation_lost": "Cited material lost at observation date",
    "content_replaced": "Replacement at observation date",
    "route_replacement": "Replacement at observation date",
}

PUBLISHER_LABELS = {
    "same_publisher": "Original publisher confirmed",
    "official_transfer": "Official transfer confirmed",
    "attributed_copy": "Copy crediting the original publisher",
    "different_publisher": "Published by a different publisher",
}

WARNING_LABELS = {
    "possible_phishing": "Signs of phishing",
    "suspicious_insertions": SUSPICIOUS_INSERTIONS,
    "gambling_content": GAMBLING_CONTENT,
    "sports_betting_promotion": "Bookmaker promotion",
    "adult_destination_address": "Signs of adult content in the destination URL",
    "search_substitution_indicated": "Signs of replacement in search results",
    "purpose_changed": "Page purpose changed",
    "environment_changed": "Source environment changed",
}

_MATERIAL_STATES = {
    "preserved": "preserved",
    "citation_lost": "citation_lost",
    "replaced": "content_replaced",
    "closed": "service_closed",
}


def conclusion_label(classification):
    if state := classification.get("x_post_status"):
        return POST_LABELS[state]
    material = classification["material"]
    if material not in {"not_established", "pending_review"}:
        return CONCLUSION_LABELS[material]
    access, route = classification["access"], classification["route"]
    if access in _SALE_CONCLUSIONS:
        return _SALE_CONCLUSIONS[access]
    if access == "explicitly_unavailable" or route == "redirect_loop":
        return "Address unavailable"
    if "possible_phishing" in classification["warnings"]:
        return WARNING_LABELS["possible_phishing"]
    dated_material = (classification.get("dated") or {}).get("material")
    if dated_material in _DATED_CONCLUSIONS:
        return _DATED_CONCLUSIONS[dated_material]
    if "suspicious_insertions" in classification["warnings"]:
        return SUSPICIOUS_INSERTIONS
    if classification.get("source_identified") and material == "not_established":
        return "Source identified (original link unverified)"
    if access == "access_restricted":
        return "Access restricted"
    if route == "different_domain":
        return "Redirect to another domain"
    return CONCLUSION_LABELS[material]


def _material(ref, decision):
    semantic = ref["semantic"]
    review = ref["editorial_review"]
    if item := review.get("substitution"):
        return "route_replacement" if item["kind"] == "route" else "content_replaced"
    if review.get("citation_loss"):
        return "citation_lost"
    if ref.get("review_pending"):
        return "pending_review"
    state = semantic["state"]
    if decision["availability"]["state"] == "service_closed" and state != "preserved":
        return "service_closed"
    if semantic.get("article_quote") and semantic.get("destination_quote") and not semantic.get("evidence_error"):
        if state == "preserved" and semantic.get("destination_proof_kind") == "reachable_from_destination":
            return "not_established"
        return _MATERIAL_STATES.get(state, "not_established")
    return "not_established"


def _route(decision, kinds):
    if decision.get("fetch_problem") == "redirect_loop" or "redirect_loop" in kinds:
        return "redirect_loop"
    if decision.get("destination_change"):
        return "different_domain"
    browser = decision.get("browser") or {}
    if decision.get("history") or ("browser_navigation" in kinds and browser.get("main_status")):
        final = browser["final_url"] if browser.get("main_status") and browser.get("final_url") else decision.get("final_url", "")
        if platform_redirect(decision.get("requested_url", ""), final):
            return "same_platform"
        return "same_domain"
    if kinds & {"html_redirect", "unverified_tls_redirect"}:
        return "unconfirmed"
    return "no_redirect_recorded"


def classify_link(ref, decision):
    semantic = ref["semantic"]
    review = ref["editorial_review"]
    availability = decision["availability"]
    kinds = {finding["kind"] for finding in decision["findings"] if finding.get("surface") != "assistant"}
    access = availability["state"]
    if access == "domain_sale_page":
        access = "domain_parked" if (availability.get("evidence") or {}).get("kind") == "parking" else "domain_for_sale"
    warnings = {alert["kind"] for alert in semantic.get("alerts", []) if alert["kind"] in WARNING_LABELS}
    labels = {finding.get("label") for finding in review["findings"]}
    if SUSPICIOUS_INSERTIONS in labels:
        warnings.add("suspicious_insertions")
    if GAMBLING_CONTENT in labels:
        warnings.add("gambling_content")
    if WARNING_LABELS["sports_betting_promotion"] in labels:
        warnings.add("sports_betting_promotion")
    if WARNING_LABELS["search_substitution_indicated"] in labels:
        warnings.add("search_substitution_indicated")
    warnings.update(kinds & {"possible_phishing", "adult_destination_address"})
    publisher = (semantic.get("publisher") or {}).get("relation", "")
    classification = {
        "material": _material(ref, decision),
        "route": _route(decision, kinds),
        "access": access,
        "publisher": publisher if publisher in PUBLISHER_LABELS else "not_established",
        "warnings": [kind for kind in WARNING_LABELS if kind in warnings],
    }
    if identified_source(decision):
        classification["source_identified"] = True
    if post := decision.get("x_post"):
        classification["x_post_status"] = post["state"]
        classification["material"] = "preserved" if post["state"] == "available" else "not_established"
        return classification
    if dated := review.get("dated_substitution") or semantic.get("dated_review"):
        material = (_MATERIAL_STATES.get(dated.get("state"), "content_replaced")
                    if dated.get("kind") != "route" else "route_replacement")
        classification["dated"] = {"material": material, "at": dated["at"]}
    return classification


def classification_counts(references):
    counts = {key: Counter() for key in ("material", "route", "access", "publisher", "warnings", "dated")}
    for ref in references:
        item = ref["classification"]
        for key in ("material", "route", "access", "publisher"):
            counts[key][item[key]] += 1
        counts["warnings"].update(item["warnings"])
        if dated := item.get("dated"):
            counts["dated"][dated["material"]] += 1
    return {key: dict(counter) for key, counter in counts.items()}
