"""Verify public X posts by their immutable numeric ID."""
import json
import re
from urllib.parse import urlencode, urlsplit

from bs4 import BeautifulSoup

from .artifacts import digest, save_gzip


HOSTS = {prefix + domain for prefix in ("", "www.", "mobile.", "m.")
         for domain in ("twitter.com", "x.com")}
SHORT_HOSTS = {"t.co", "pic.twitter.com"}
SHORT_SCRIPT = re.compile(r'\s*(?:window\.opener\s*=\s*null\s*;\s*)?location\.replace\(\s*("(?:[^"\\]|\\.)*")\s*\)\s*;?\s*')
POST_PATH = re.compile(r"/(?:([a-zA-Z0-9_]{1,15})/status(?:es)?|i/(?:web/)?status)/([0-9]{1,20})(?:/(?:photo|video)/[0-9]+)?/?")
POST_TITLE = re.compile(r'^.{1,100}? (?:on (?:X|Twitter)|в [XХ])\s*:\s*["“«](\S.*)', re.I)
DELETED = re.compile(r"(?:This (?:Post|Tweet) (?:was|has been) deleted(?: by (?:the |its )?author)?|"
                     r"(?:The|This) (?:Post|Tweet) author deleted this (?:Post|Tweet))[.!]?", re.I)
LABELS = {"available": "X post available", "missing": "X post no longer available",
          "unverified": "X post could not be verified"}


def _host(url):
    try:
        parts = urlsplit(url or "")
        port = parts.port
        if (parts.scheme in {"https", "http"} and parts.username is None and parts.password is None
                and port in {None, 443 if parts.scheme == "https" else 80}):
            return parts.hostname or ""
    except ValueError:
        pass
    return ""


def _post(url):
    return POST_PATH.fullmatch(urlsplit(url).path) if _host(url) in HOSTS else None


def short_link_hop(response):
    """Recognize the two matching navigation instructions in X's short-link HTML."""
    from .net import url_for_fetch
    if (response.status != 200 or not response.transport_verified or response.truncated or response.problem or response.error
            or _host(response.final_url) not in SHORT_HOSTS or not response.final_url.startswith("https://")
            or response.media_type not in {"text/html", "application/xhtml+xml"}
            or not 0 < len(response.body) <= 16_384):
        return None
    soup = BeautifulSoup(response.body, "html.parser")
    scripts = soup.find_all("script")
    refresh = soup.select('meta[http-equiv="refresh" i]')
    if len(scripts) != 1 or scripts[0].get("src") or len(refresh) != 1:
        return None
    script = scripts[0].get_text()
    meta = re.fullmatch(r'\s*0\s*;\s*url\s*=\s*(\S+)\s*', refresh[0].get("content", ""), re.I)
    literal = SHORT_SCRIPT.fullmatch(script)
    if not meta or not literal:
        return None
    try:
        raw = json.loads(literal[1])
        if raw != meta[1] or not _host(raw):
            return None
        target = url_for_fetch(raw)
    except ValueError:
        return None
    hop = {"kind": "short_link_html", "url": response.final_url, "status": 200, "to": target,
           "meta_refresh": refresh[0]["content"], "script": script, "body_sha256": digest(response.body)}
    if "#" in raw:
        hop["fragment"] = urlsplit(raw).fragment
    return hop


def is_short_link_hop(hop):
    return hop.get("kind") == "short_link_html" and hop.get("status") == 200 and _host(hop.get("url")) in SHORT_HOSTS


def platform_redirect(original, final):
    source, target = _host(original), _host(final)
    return (source in HOSTS or source in SHORT_HOSTS) and target in HOSTS and source != target


def _id(url):
    match = _post(url)
    return match[2] if match else ""


def _page(observation):
    browser = observation.get("browser") or {}
    if (browser.get("main_status") and browser.get("final_url")
            and not (browser.get("runtime_error") or browser.get("internal_error"))):
        return browser["final_url"], browser["main_status"], browser.get("title", ""), "browser"
    return (observation.get("final_url", ""), observation.get("http_status"),
            observation.get("title", ""), "http")


def post_url(observation):
    original = observation.get("requested_url", "")
    if _post(original):
        return original
    if _host(original) not in SHORT_HOSTS or observation.get("transport_verified") is False:
        return ""
    # The shortened URL identifies a post only after an observed navigation.
    final, _, _, surface = _page(observation)
    current = original
    first_post = ""
    for hop in observation.get("history", []):
        if hop.get("url") != current or (hop.get("status") not in {301, 302, 303, 307, 308} and not is_short_link_hop(hop)):
            return ""
        current = hop.get("to", "")
        if not first_post and _post(current):
            first_post = current
    if surface == "browser" and _post(final):
        return first_post or final
    if current == observation.get("final_url") and (_post(final) or _login(final)):
        return first_post
    return ""


def _login(url):
    return _host(url) in HOSTS and urlsplit(url).path.rstrip("/") in {"/login", "/i/flow/login"}


def _can_query(url, final):
    return not final or _id(final) == _id(url) or _login(final)


def assess_post(observation):
    url = post_url(observation)
    if not url:
        return None
    post_id = _id(url)
    final, status, title, source = _page(observation)
    result = {"id": post_id, "state": "unverified", "source": source}
    reason = f"Public access to X post {post_id} could not be verified."
    if not _can_query(url, final):
        reason = f"The cited link did not open X post {post_id}."
    elif observation.get("transport_verified") is not False:
        same = _id(final) == post_id and final.startswith("https://")
        reliable = source == "browser" or not observation.get("fetch_problem")
        html_page = source == "browser" or observation.get("media_type", "") in {"", "text/html", "application/xhtml+xml"}
        loaded = source == "browser" or observation.get("technical_state", "loaded") == "loaded"
        if same and reliable and html_page and loaded and status == 200 and (match := POST_TITLE.match(title or "")):
            quote = re.sub(r'["”»]\s*/\s*(?:X|Twitter)$', '', match[1]).strip()
            if quote:
                return result | {"state": "available", "url": final, "quote": quote,
                                 "reason": f"X displayed text for the cited post ID {post_id}."}
        tombstone = observation.get("x_tombstone") or {}
        if same and reliable and (status == 410 or (
                tombstone.get("url") == final and tombstone.get("source") == source and status in {200, 404})):
            reason = tombstone.get("text") if status != 410 else "X returned HTTP 410 for the cited post."
            return result | {"state": "missing", "url": final, "reason": reason}
        if same and reliable and status == 200 and title in {"Post / X", "Tweet / Twitter"}:
            text = (observation.get("browser", {}).get("visible_text", "") if source == "browser"
                    else observation.get("excerpt", ""))
            notice = re.search(r"(?:^|\bConversation\s+)This post is from a (protected|suspended) account\.?\s*$", text, re.I)
            if notice:
                return result | {"restriction": notice[1].lower(), "url": final,
                                 "reason": f"X reports that this post is from a {notice[1].lower()} account."}
        if same and status == 404:
            reason = "X returned HTTP 404. Its public response does not distinguish a deleted post from a private one."
        elif _login(final):
            reason = "X redirected the cited link to sign-in."
    embed = observation.get("x_oembed") or {}
    if _can_query(url, final) and _id(embed.get("url", "")) == post_id and embed.get("quote"):
        return result | embed | {"state": "available", "source": "oembed",
                                 "reason": f"X's public embed returned the author and text for post ID {post_id}."}
    return result | {"reason": reason}


def observe_tombstone(observation, body, source):
    url, status, title, surface = _page(observation)
    if source != surface or status not in {200, 404} or not _post(url) or not body or POST_TITLE.match(title or ""):
        return
    if b"deleted" not in body.lower():
        return
    soup = BeautifulSoup(body, "html.parser")
    main = soup.find("main") or soup.select_one('[role="main"]')
    if not main or main.select_one('article, [data-testid="tweet"]'):
        return
    for node in main.select('[data-testid="tombstone"], [data-testid="emptyState"]'):
        message = node.get_text(" ", strip=True)
        if DELETED.fullmatch(message):
            observation["x_tombstone"] = {"url": url, "source": source, "text": message}
            return


def _embed_record(response, post_id):
    endpoint = urlsplit(response.final_url)
    if (response.status != 200 or response.error or response.truncated or not response.transport_verified
            or endpoint.scheme != "https" or endpoint.netloc != "publish.x.com" or endpoint.path != "/oembed"):
        return None
    try:
        data = json.loads(response.body)
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(data, dict) or data.get("type") != "rich" or not all(
            isinstance(data.get(key), str) and data[key].strip() for key in ("url", "author_url", "author_name", "html")):
        return None
    if _id(data["url"]) != post_id or _host(data["author_url"]) not in HOSTS:
        return None
    handle = urlsplit(data["author_url"]).path.strip("/").lower()
    soup = BeautifulSoup(data["html"], "html.parser")
    block = soup.select_one("blockquote.twitter-tweet")
    paragraph = block.find("p", recursive=False) if block else None
    if not paragraph or not (quote := paragraph.get_text(" ", strip=True)):
        return None
    for anchor in block.find_all("a", href=True, recursive=False):
        match = _post(anchor["href"])
        if match and match[2] == post_id and (match[1] or "").lower() == handle and handle:
            return {"url": data["url"], "author": data["author_name"], "quote": quote[:1200]}
    return None


def check_public_embed(observation, fetcher, evidence_dir):
    url = post_url(observation)
    final, status, _, _ = _page(observation)
    problem = observation.get("fetch_problem")
    if (not url or not _can_query(url, final) or status in {401, 402, 403, 429}
            or (problem == "deferred" and observation.get("pause_reason") not in {"transient_error", "dns_error"})
            or problem in {"access_challenge", "rate_limited", "budget_exhausted"}
            or observation.get("http_status") in {401, 402, 403, 429} or observation.get("retry_after")):
        return
    post_id = _id(url)
    canonical = f"https://x.com/i/status/{post_id}"
    endpoint = "https://publish.x.com/oembed?" + urlencode({"url": canonical, "omit_script": "true", "hide_thread": "true"})
    response = fetcher.fetch(endpoint, limit=150_000)
    observation["x_oembed_check"] = {"url": endpoint, "status": response.status, "at": response.at,
                                     "problem": response.problem}
    if record := _embed_record(response, post_id):
        checksum = digest(response.body)
        filename = checksum + ".response.gz"
        save_gzip(evidence_dir / filename, response.body)
        observation.setdefault("metadata_sources", []).append({
            "url": endpoint, "at": response.at, "evidence": "evidence/" + filename, "sha256": checksum})
        observation["x_oembed"] = record


def post_verdict(post):
    return {"state": {"available": "preserved", "missing": "unavailable", "unverified": "not_established"}[post["state"]],
            "reason": post["reason"]}


def verify_post(observation, fetcher, evidence_dir):
    post = assess_post(observation)
    if post and post["state"] == "unverified" and not post.get("restriction") and "x_oembed_check" not in observation:
        check_public_embed(observation, fetcher, evidence_dir)
        post = assess_post(observation)
    if post:
        observation["x_post"] = post
    return post
