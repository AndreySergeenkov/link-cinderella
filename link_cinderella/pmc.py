"""Verify public PMC copies through the repository's supported machine interfaces."""
import json
import re
from urllib.parse import urlencode

from defusedxml import ElementTree
from defusedxml.common import DefusedXmlException

from .artifacts import digest, save_gzip


CONVERTER = "https://pmc.ncbi.nlm.nih.gov/tools/idconv/api/v1/articles/"
ARTICLES = "https://pmc.ncbi.nlm.nih.gov/articles/"
EUTILS = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/"
PMCID = re.compile(r"PMC[1-9][0-9]*")
BODY_TERMS = ("study", "analysis", "results", "research", "patients", "model")


def _available(response, url):
    return (response.status == 200 and response.transport_verified and not response.error
            and not response.problem and not response.truncated and response.final_url == url)


def _article_ids(dois, recovery):
    matches = {}
    missing = []
    for doi in dois:
        cached = recovery._cached("@pmcid:" + doi)
        if cached is None:
            missing.append(doi)
        elif PMCID.fullmatch(str(cached.get("pmcid", ""))):
            matches[doi] = cached["pmcid"]
    if not missing:
        return matches
    url = CONVERTER + "?" + urlencode({"ids": ",".join(missing), "idtype": "doi",
                                       "format": "json", "tool": "LinkCinderella"})
    response = recovery.fetch(url, limit=100_000)
    if not _available(response, url):
        return matches
    try:
        data = json.loads(response.body)
    except ValueError:
        return matches
    if not isinstance(data, dict) or data.get("status") != "ok" or not isinstance(data.get("records"), list):
        return matches
    identifiers = {}
    for row in data["records"]:
        if not isinstance(row, dict):
            continue
        doi = str(row.get("doi", "")).lower()
        pmcid = str(row.get("pmcid", ""))
        if (doi in missing and doi == str(row.get("requested-id", "")).lower() and not row.get("errmsg")
                and str(row.get("live", "")).lower() != "false" and PMCID.fullmatch(pmcid)):
            identifiers.setdefault(doi, set()).add(pmcid)
    for doi, values in identifiers.items():
        if len(values) == 1:
            matches[doi] = values.pop()
            recovery._remember("@pmcid:" + doi, {"pmcid": matches[doi]}, 86400)
    return matches


def _record_kind(response, url, doi, pmcid):
    if not _available(response, url):
        return ""
    try:
        root = ElementTree.fromstring(response.body)
    except (ElementTree.ParseError, DefusedXmlException, ValueError):
        return ""
    articles = root.findall("article")
    if root.tag != "pmc-articleset" or len(articles) != 1:
        return ""
    article = articles[0]
    ids = article.findall("front/article-meta/article-id")
    if ({(node.text or "").strip().lower() for node in ids if node.get("pub-id-type") == "doi"} != {doi}
            or {(node.text or "").strip() for node in ids if node.get("pub-id-type") == "pmcid"} != {pmcid}):
        return ""
    flags = {node.findtext("meta-name"): node.findtext("meta-value")
             for node in article.findall("front/article-meta/custom-meta-group/custom-meta")}
    if not (flags.get("pmc-status-live") == "yes" and flags.get("pmc-status-released") == "yes"
            and flags.get("pmc-status-embargo") == "no" and flags.get("pmc-prop-legally-suppressed") == "no"):
        return ""
    paragraphs = article.findall("body/p") + article.findall("body//sec/p")
    if sum(len("".join(p.itertext()).strip()) >= 80 for p in paragraphs) >= 2:
        return "article_xml"
    # Some public articles allow reading but exclude distribution of full-text XML.
    return "public_pdf" if flags.get("pmc-prop-has-pdf") == "yes" else ""


def _body_index(pmcids, recovery):
    ids = " OR ".join(pmcid[3:] + "[UID]" for pmcid in sorted(pmcids))
    words = " OR ".join(term + "[ARTI]" for term in BODY_TERMS)
    url = EUTILS + "esearch.fcgi?" + urlencode({"db": "pmc", "term": f"({ids}) AND ({words})",
                                               "retmode": "json", "retmax": len(pmcids), "tool": "LinkCinderella"})
    response = recovery.fetch(url, limit=100_000)
    if _available(response, url):
        try:
            result = json.loads(response.body)["esearchresult"]
            translation = result.get("querytranslation", "")
            if (not result.get("errorlist") and not result.get("warninglist") and isinstance(translation, str)
                    and "[UID]" in translation and "[Body - All Words]" in translation and "[All Fields]" not in translation
                    and isinstance(result.get("idlist"), list)):
                return {"PMC" + i for i in result["idlist"] if isinstance(i, str)} & pmcids, response
        except (ValueError, TypeError, KeyError, AttributeError):
            pass
    return set(), response


def _proof(response, evidence_dir):
    checksum = digest(response.body)
    filename = checksum + ".response.gz"
    save_gzip(evidence_dir / filename, response.body)
    return {"source_url": response.final_url, "checked_at": response.at,
            "sha256": checksum, "evidence": "evidence/" + filename}


def verify_pmc_copies(by_doi, recovery, evidence_dir):
    def has_budget():
        return recovery.stats["fetch_calls"] < recovery.max_requests and recovery.stop_reason != "byte_limit"

    if not by_doi or not has_budget():
        return
    pending = {}
    for doi, pmcid in _article_ids(by_doi, recovery).items():
        remaining = recovery.max_requests - recovery.stats["fetch_calls"]
        if not has_budget() or (pending and remaining == 1):
            break
        url = EUTILS + "efetch.fcgi?" + urlencode({"db": "pmc", "id": pmcid[3:], "retmode": "xml", "tool": "LinkCinderella"})
        response = recovery.fetch(url, limit=2_000_000)
        kind = _record_kind(response, url, doi, pmcid)
        if not kind:
            continue
        record = {"provider": "PubMed Central", "doi": doi, "pmcid": pmcid, "url": f"{ARTICLES}{pmcid}/"}
        if kind == "public_pdf":
            pending[pmcid] = record, response
        else:
            proof = record | _proof(response, evidence_dir) | {"proof_kind": "article_xml"}
            for destination in by_doi[doi]:
                destination["verified_copy"] = proof
    if pending and has_budget():
        matched, search = _body_index(set(pending), recovery)
        if matched:
            index = _proof(search, evidence_dir)
            for pmcid in matched:
                record, response = pending[pmcid]
                proof = record | _proof(response, evidence_dir) | {"proof_kind": "released_and_indexed", "body_index": index}
                for destination in by_doi[record["doi"]]:
                    destination["verified_copy"] = proof
