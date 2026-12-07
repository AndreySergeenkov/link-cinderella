"""Build one bounded follow-up packet from evidence already linked to the audited page."""
import gzip
import hashlib
import json
import re
from urllib.parse import urlencode, unquote, urlsplit, urlunsplit

from bs4 import BeautifulSoup

from .html import CHALLENGE, GAMBLING, _declared_ad, _hidden_reason, _style_rules, compact
from .net import Fetcher, site_host, url_for_fetch

PAGE_LIMIT = 512_000
LEGACY_REQUEST_LIMIT = 40
LEGACY_BYTE_LIMIT = 8_000_000
WORDS = re.compile(r"[^\W\d_]{4,}", re.U)
STOP = set("read more visit official website source article about with from there their they which this those that here have data information blockchain crypto bitcoin research according says reports report will been such site links latest download html index technology recording case studies study".split())
ACCOUNT = re.compile(r"/(?:login|logout|sign[-_]?in|register|sign[-_]?up|account|checkout|buy|cart|wallet|connect|claim|subscribe|download)(?:/|$)", re.I)
COLLECTION = re.compile(r"\b(?:archives?|newsroom|case studies|resource (?:library|cent(?:er|re)))\b", re.I)
CHANNEL = re.compile(r"/(?:s/)?([a-zA-Z][a-zA-Z0-9_]{3,31})/?")
CHANNEL_RESERVED = {"login", "share", "proxy", "socks", "addstickers", "setlanguage", "invoice"}


def citation_search_terms(item):
    original = urlsplit(item["href"])
    source = f"{item['anchor']} {item['article_context']} {original.hostname or ''} {unquote(original.path)}"
    return set(WORDS.findall(source.casefold())) - STOP


def citation_terms(item, terms):
    original = urlsplit(item["href"])
    slug = unquote(original.path).rstrip("/").rsplit("/", 1)[-1].casefold()
    hostname = (original.hostname or "").removeprefix("www.").partition(".")[0]
    focus = (set(WORDS.findall(item["anchor"].casefold() + " " + slug))
             | {word for word in terms if len(word) >= 6 and word in hostname}) - STOP
    return focus, hostname if not slug else ""


def telegram_channel(url):
    target = urlsplit(url)
    match = CHANNEL.fullmatch(target.path) if target.netloc == "t.me" and not target.query else None
    if match and match[1].casefold() not in CHANNEL_RESERVED:
        return match[1].casefold()
    return ""


def collection_redirect(item):
    """A route worth checking for the material within a larger collection."""
    browser = item.get("browser_status") == 200 and not item.get("browser_runtime_error")
    final = item["browser_final_url"] if browser else item["http_final_url"]
    final = final or item["http_final_url"]
    original, target = urlsplit(item["href"]), urlsplit(final)
    route = lambda parts: (parts.hostname, parts.path.rstrip("/"), parts.query)
    title = (item["browser_title"] if browser else "") or item["target_title"]
    return bool(target.hostname and route(original) != route(target) and (
        telegram_channel(final) or "specific_to_generic_redirect" in item["signal_types"]
        or not target.path.rstrip("/") or COLLECTION.search(title)))


def channel_query(item, base):
    handle = telegram_channel(base)
    if not handle or site_host(item["href"]) == "t.me":
        return ""
    slug = set(WORDS.findall(unquote(urlsplit(item["href"]).path).casefold())) - STOP
    # Send only words from the old public URL, favoring names used in the citation.
    names = re.findall(r"\b[A-Z][a-z]{4,}\b", item["anchor"] + " " + item["article_context"])
    query = next((name for name in names if name.casefold() in slug), "")
    if not query and slug:
        query = max(slug, key=lambda word: (len(word), word))
    return f"https://t.me/s/{handle}?" + urlencode({"q": query[:50]}) if query else ""


def channel_evidence(page, base, original):
    channel = telegram_channel(base)
    original = urlsplit(url_for_fetch(original))
    for post in page.select("[data-post]"):
        identifier = post["data-post"]
        if not re.fullmatch(re.escape(channel) + r"/[1-9][0-9]*", identifier, re.I):
            continue
        for link in post.select("a[href]"):
            try:
                referred = urlsplit(url_for_fetch(link["href"], base))
            except ValueError:
                continue
            if (referred.netloc, referred.path, referred.query) != (original.netloc, original.path, original.query):
                continue
            body = post.select_one(".tgme_widget_message_text") or post
            excerpt = compact(body.get_text(" ", strip=True))[:250]
            if excerpt:
                yield (f"A post in this channel at https://t.me/{identifier} links directly to the original URL. {excerpt}",
                       "text", "channel_post")
                break


def url_label(url):
    p = urlsplit(url)
    return urlunsplit((p.scheme, p.netloc, p.path, "", ""))[:240]


def confirmed_pages(observation):
    browser = observation.get("browser") or {}
    browser_url = browser.get("final_url", "")
    final = observation.get("final_url")
    if (browser.get("dom_evidence") and browser.get("main_status") == 200
            and browser.get("state") in {"rendered", "partial"} and not browser.get("runtime_error")
            and urlsplit(browser_url).scheme in {"https", "http"}
            and not CHALLENGE.search(browser.get("title", ""))):
        yield browser["dom_evidence"], browser_url
    if (browser.get("main_status") and browser_url and browser_url != final
            and not browser.get("internal_error")):
        return
    if (observation.get("raw_evidence") and observation.get("http_status") == 200
            and observation.get("transport_verified") is not False):
        yield observation["raw_evidence"], final


def compact_hops(observation):
    browser = observation.get("browser") or {}
    routes = []
    for hop in observation.get("history", []):
        routes.append(f"HTTP {hop['status']}: {url_label(hop['url'])} → {url_label(hop['to'])}")
    for step in browser.get("navigation", [])[1:]:
        here = url_label(step.get("url", ""))
        final = url_label(step.get("final_url", ""))
        if here:
            routes.append(f"Browser navigation: {here} → {final}, HTTP {step.get('status') or '—'}")
    return list(dict.fromkeys(routes))[-4:]


def blocks(page):
    for node in page.select("h1, h2, h3, h4, p, figcaption, li, address"):
        if not node.find_parent(("nav", "footer", "aside", "header")):
            yield compact(node.get_text(" ", strip=True))[:450], (
                "heading" if node.name in {"h1", "h2", "h3", "h4"} else "text")


def candidate_links(page, base, terms, focus, original_site):
    styles = _style_rules(page)
    for a in page.select("a[href]"):
        rel = a.get("rel") or []
        if "sponsored" in rel or a.find_parent("aside") or _declared_ad(a) or _hidden_reason(a, styles):
            continue
        href = a.get("href", "")
        try:
            target = url_for_fetch(href, base)
        except ValueError:
            continue
        p = urlsplit(target)
        path = unquote(p.path).casefold()
        if (target == base or p.scheme != "https" or p.query or path == "/"
                or not re.fullmatch(r"/[\w./~-]+", path) or ACCOUNT.search(path)
                or site_host(target) != site_host(base)):
            continue
        label = compact(a.get_text(" ", strip=True))[:140]
        words = set(WORDS.findall((label + " " + path).casefold()))
        matches = terms & words
        direct = focus & words
        slug = path.rstrip("/").rsplit("/", 1)[-1]
        same_name = len(original_site) >= 8 and slug.replace("-", "") == original_site
        # A directory named in the citation may be linked by a short menu label.
        if same_name or (direct and (len(matches) >= 2
                                    or (not a.find_parent("footer") and any(len(word) >= 6 for word in direct)))):
            yield (same_name, len(direct), len(matches)), target, label, base


def directory_evidence(page):
    """Describe a primary body dominated by betting links and lacking substantial prose."""
    primary = page.find("main") or page.body or page
    styles = _style_rules(page)
    links = {}
    for node in primary.select("a[href]"):
        if (not node.find_parent(("nav", "footer", "aside", "header"))
                and not _declared_ad(node) and not _hidden_reason(node, styles)):
            label = compact(node.get_text(" ", strip=True))
            if label:
                links.setdefault(label, bool(GAMBLING.search(label)))
    gambling = [label for label, match in links.items() if match]
    if len(gambling) < 8 or len(gambling) * 3 < len(links) * 2:
        return ""
    # A genuine article or service description can coexist with a long block of links.
    other_text = [text for text, kind in blocks(primary)
                  if kind == "text" and len(text) >= 100 and not GAMBLING.search(text)]
    if other_text:
        return ""
    return (f"Main content of the saved HTML: {len(gambling)} of {len(links)} "
            f"distinct link labels refer to gambling. Examples: "
            + "; ".join(label[:65] for label in gambling[:4]))


def prepare_packet(item, observation, read_body, get_related, known_urls, *, saved_first=False, follow_link=False):
    from .semantic import INSERTION_KINDS

    terms = citation_search_terms(item)
    focus, original_site = citation_terms(item, terms)
    existing = list(item["destination_evidence"].values())
    candidates = []
    discovered = []
    directory = ""
    lookup = lookup_base = ""
    for name, base in dict.fromkeys(confirmed_pages(observation)):
        body = read_body(name)
        if not body:
            continue
        from .destination_evidence import _access_page
        if _access_page(body):
            continue
        page = BeautifulSoup(body, "html.parser")
        if page.title and CHALLENGE.search(page.title.get_text(" ", strip=True)):
            continue
        for node in page.select("script, noscript, template"):
            node.decompose()
        if (name == observation.get("raw_evidence") and observation.get("transport_verified") is True
                and not observation.get("truncated") and not observation.get("fetch_problem")
                and INSERTION_KINDS.intersection(item["signal_types"])):
            directory = directory_evidence(page)
        if not lookup and (lookup := channel_query(item, base)):
            lookup_base = base
        discovered.extend(candidate_links(page, base, terms, focus, original_site))
        for node in page.select("style"):
            node.decompose()
        candidates.extend(blocks(page))
    def relevant(values, limit):
        distinct = dict.fromkeys(values)
        return sorted(distinct, key=lambda pair: -len(terms & set(WORDS.findall(pair[0].casefold()))))[:limit]

    snippets = [(text, kind) for text, kind in candidates
                if len(text) >= 15 and not any(text in old or old in text for old in existing if len(old) >= 15)]
    results = [(text, kind, "") for text, kind in relevant(snippets, 3)]
    if directory:
        results.insert(0, (directory, "page_role", ""))
    results.extend((text, "navigation", "route") for text in compact_hops(observation)[-2:])
    link = None
    if lookup:
        discovered.append(((True, len(focus) + 1, 0), lookup, "Public channel archive search", lookup_base))
    if discovered:
        for _, url, label, base in sorted(set(discovered), key=lambda candidate: (
                tuple(-rank for rank in candidate[0]), candidate[1:])):
            if url not in known_urls:
                link = (get_related(url, label, base) if follow_link or not (saved_first or results)
                        else {"url": url, "label": label, "linked_from": base, "deferred": True})
                break
    if link and link.get("body"):
        related = BeautifulSoup(link["body"], "html.parser")
        for node in related.select("script, style, noscript, template"):
            node.decompose()
        if link["url"] == lookup:
            results.extend(list(channel_evidence(related, link["linked_from"], item["href"]))[:2])
        else:
            title = compact(related.title.get_text(" ", strip=True))[:200] if related.title else ""
            edited = list(blocks(related))
            if title and CHALLENGE.search(title):
                edited = []
            elif title:
                edited.insert(0, (title, "heading"))
            results.extend((text, kind, "linked_page") for text, kind in relevant(
                [(text, kind) for text, kind in edited if len(text) >= 15], 3))
    snippets = {}
    for text, kind, scope in results:
        key = "d_p_" + hashlib.sha256((scope + "\n" + text).encode()).hexdigest()[:16]
        snippets[key] = {"text": text[:450], "kind": kind, "scope": scope}
    return snippets, {key: value for key, value in (link or {}).items() if key != "body"}


def related_response(url, label, base, max_bytes):
    fetcher = Fetcher(timeout=4, max_attempts=1, request_limit=1, byte_limit=max_bytes)
    response = fetcher.fetch_related(url, limit=min(PAGE_LIMIT, max_bytes))
    return related_record(response, url, label, base, fetcher.requests, fetcher.received_bytes)


def related_record(response, url, label, base, requests, received_bytes):
    from .destination_evidence import _access_page
    blocked = response.status in {401, 403, 429} or response.problem == "access_challenge" or _access_page(response.body)
    record = {"url": url, "label": label, "linked_from": base, "status": response.status, "blocked": blocked,
              "at": response.at, "reason": response.error or response.problem,
              "requests": requests, "bytes": received_bytes}
    if (response.status == 200 and response.final_url == url and response.transport_verified is not False
            and not response.error and not response.truncated
            and response.media_type in {"text/html", "application/xhtml+xml", ""}
            and not blocked):
        record["body"] = response.body
    elif not record["reason"]:
        record["reason"] = "The related page did not return complete HTML"
    return record


def attach_second_pass(item, second_pass):
    snippets = second_pass.get("snippets", {})
    item.setdefault("extra_destination_evidence", {}).update({k: v["text"] for k, v in snippets.items()})
    item.setdefault("extra_destination_kinds", {}).update({k: v["kind"] for k, v in snippets.items()})
    item["destination_evidence_scopes"].update({k: v["scope"] for k, v in snippets.items() if v["scope"]})
    if snippets:
        item.setdefault("followup_evidence_ids", {}).update(dict.fromkeys(snippets))


def prepare_collection_evidence(out, references, destinations, recovery):
    """Use the live API audit's recovery budget for targeted evidence before model review."""
    from .artifacts import decode_gzip, save_gzip
    from .semantic import _build_review_item, review_candidates

    out = out.resolve()
    candidates, _ = review_candidates(references, destinations)
    known_urls = destinations.keys() | {observation.get("final_url") for observation in destinations.values()}
    attempted = {}
    paused_hosts = set()

    def read_body(name):
        path = out / name
        if (re.fullmatch(r"evidence/[a-f0-9]{64}\.(?:response|dom)\.gz", name)
                and path.resolve() == path and path.is_file()):
            return decode_gzip(path.read_bytes())
        return b""

    def get_related(url, label, base):
        if url in attempted:
            return attempted[url] | {"linked_from": base, "label": label}
        host = urlsplit(url).hostname
        if host in paused_hosts:
            return {}
        budget = recovery.summary()
        remaining = recovery.byte_limit - budget["bytes"]
        if (remaining <= 0 or max(budget["fetch_calls"], budget["requests"]) >= recovery.max_requests
                or recovery.stop_reason in {"byte_limit", "request_limit"}):
            return {}
        response = recovery.fetch(url, limit=min(PAGE_LIMIT, remaining), related=True)
        record = related_record(response, url, label, base, 1, len(response.body))
        if record["blocked"]:
            paused_hosts.add(host)
        if body := record.get("body"):
            name = f"evidence/{hashlib.sha256(body).hexdigest()}.response.gz"
            save_gzip(out / name, body)
            record["evidence_file"] = name
        attempted[url] = record
        return record

    for index, (reference, observation) in candidates.items():
        if reference.get("second_pass") or not any(confirmed_pages(observation)):
            continue
        item = _build_review_item(index, reference, observation)
        if collection_redirect(item):
            snippets, page = prepare_packet(item, observation, read_body, get_related, known_urls, follow_link=True)
            if snippets:
                reference["second_pass"] = {"snippets": snippets, "page": page}


def write_record(path, record):
    from uuid import uuid4
    tmp = path.with_name(f".{uuid4().hex[:12]}.tmp")
    try:
        tmp.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def cached_body(path, digest):
    if path.resolve() != path:
        raise ValueError("Unexpected follow-up response path")
    with gzip.open(path, "rb") as stream:
        data = stream.read(PAGE_LIMIT + 1)
    if len(data) > PAGE_LIMIT or hashlib.sha256(data).hexdigest() != digest:
        raise ValueError("The related page does not match its recorded SHA-256")
    return data


def body_path(folder, digest):
    return folder / f"{digest[:32]}.gz"
