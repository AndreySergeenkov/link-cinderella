from __future__ import annotations

import re
import json
from dataclasses import asdict, dataclass, field
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup, NavigableString, SoupStrainer, Tag
from soupsieve.util import SelectorSyntaxError

from .net import Response, akamai_interstitial, same_site, site_host, url_for_fetch


ARTICLE_SELECTORS = (
    ".article-content-wrapper .document-body",
    "main .gem-c-govspeak .govspeak",
    ".articleBody .article-content, .article__body",
    ".ct-prose:not(.ct-prose-disclaimer)",
    "#post-content, .post-content, .entry-content",
    '[itemprop="articleBody"], [data-testid="article-content"]',
)
ARTICLE_FALLBACK = "main article, [role=main] article"
ARTICLE_NOISE = (
    "nav, footer, aside, header:not(article > header), script, style, template, noscript, form,"
    "[role=navigation], [role=complementary], [role=banner],"
    ".banner-content, .related-posts, .related-articles, .recommended-posts, .ct-prose-disclaimer"
)
ARTICLE_CARD_REGIONS = ".template-content .cards-module .cards-grid, main .cards-module .cards-grid"
ARTICLE_MODULE_REGIONS = (
    f"{ARTICLE_CARD_REGIONS}, "
    ".template-content > :is(.hero-module, .text-media-module, .text-module) .rich-text, "
    ".template-content > .cta-module .buttons, "
    ".template-content > .faq-module .faq-module__item--content"
)
ARTICLE_INTRO = "article > header, article .article__hero, article .article-hero"
ATTACHMENT_SUFFIX = re.compile(r"\.(?:pdf|csv|xlsx?|docx?|pptx?)$", re.I)
ARTICLE_AD_ATTRIBUTES = ("data-ad-slot", "data-ad-unit", "data-ad-client", "data-native-ad")
ARTICLE_AD_REGION = re.compile(
    r"(?:(?:in[-_]?article|inline|native|display|sticky)[-_])?"
    r"(?:ads?|adsbygoogle|adslot|adunit|adbanner|advert|advertisement|advertising)"
    r"(?:[-_](?:banner|block|card|container|label|placement|placeholder|slot|unit|widget|wrapper))?"
    r"|(?:banner[-_]ads?|(?:promo|promoted|sponsored)[-_](?:banner|block|card|slot|widget))", re.I,
)
ARTICLE_AD_LABEL = re.compile(
    r"ad|ads|advertisement|advertising|sponsored(?: content)?|paid promotion|реклама|publicidad|publicidade", re.I,
)
EXTERNAL_AD_LABEL = re.compile(r"(?:links? to (?:an? )?)?external (?:ad|advertisement|advertiser(?: site)?)", re.I)
GAMBLING = re.compile(
    r"\b(?:casino(?:s)?|kazino|sportsbook|togel|online gambling|slot\s+(?:gacor|online)|non[ -]gamstop)\b"
    r"|\b(?:cá cược|lô đề|nổ hũ)\b|казино|カジノ|카지노", re.I
)
SLOT = re.compile(r"\bslots?\b", re.I)
BOOKMAKER_CTA = re.compile(
    r"(?:cược(?: tại)?|bet (?:now (?:at|with)|with)|place a bet (?:at|with)|сделать ставку в)"
    r"\s+(?:[a-z0-9]+bet[0-9]*|bet[0-9]+)[!]?", re.I)
WAGER = re.compile(r"\b(?:jackpot|deposit|withdraw|slots?|taruhan|judi)\b", re.I)
GAMBLING_OPERATION = re.compile(
    r"\b(?:jackpots?|free spins?|slot machines?|slots?|sportsbooks?|live casino|sòng bài|"
    r"taruhan|judi|togel|bắn cá|đá gà|tragamonedas|apuestas|dinero real|фриспин\w*|ставки)\b", re.I)
GAMBLING_CATEGORIES = tuple(re.compile(pattern, re.I) for pattern in (
    r"\b(?:slots?|tragamonedas|nổ hũ)\b",
    r"\b(?:live casino|casino live|sòng bài)\b",
    r"\b(?:sportsbooks?|sports betting|cá cược|apuestas)\b",
    r"\b(?:togel|lô đề|lottery)\b",
    r"\b(?:poker|póker)\b",
    r"\b(?:đá gà|cockfight|bắn cá)\b",
))
CLOSED_SERVICE = re.compile(
    r"\b(?:service (?:has been )?permanently terminated|(?:this|our) service (?:has )?permanently shut down)\b", re.I
)
RECOVERY = re.compile(r"seed[ _-]*phrase|recovery[ _-]*phrase|mnemonic|фраз[ауые] восстановлен", re.I)
HIDE_STYLE = re.compile(
    r"(?:^|;)\s*(?:display\s*:\s*none|visibility\s*:\s*hidden|opacity\s*:\s*0(?:\.0+)?)\s*(?:!important\s*)?(?:;|$)",
    re.I,
)
OFFSCREEN = re.compile(r"(?:left|top)\s*:\s*-\d{4,}(?:px|rem|em)\b", re.I)
ABSOLUTE = re.compile(r"position\s*:\s*(?:absolute|fixed)\b", re.I)
CHALLENGE = re.compile(r"just a moment|attention required|verify you are human|access denied|captcha", re.I)
SUBSCRIPTION_GATE = re.compile(
    r"(?:subscribe|sign in|log in|register|подпишитесь|войдите|оформите подписку)"
    r".{0,70}(?:continue reading|read (?:the|this) (?:full )?(?:article|story)|читать дальше|прочитать статью)"
    r"|(?:this (?:article|story) is (?:only )?for (?:paid )?subscribers|доступно только подписчикам)",
    re.I,
)
RESPONSIVE_REVEAL = re.compile(r"\b(?:sm|md|lg|xl|2xl):(?:flex|block|inline|grid|contents|table)\b")
AD_MARKER = re.compile(r"\b(?:ads?|advertisement|advertising|sponsored|реклама)\b", re.I)
PROMOTION = re.compile(r"cashback|no.deposit|non.?gamstop|non.?aams|(?:casino|casinos).{0,35}(?:bonus|best|top)|"
                       r"(?:best|top|bonus).{0,35}casino|キャッシュバック|ボーナス|稼ぐ|бонус|фриспин", re.I)
SALE_ACTION = re.compile(r"\b(?:buy now|make an? offer|contact the owner|request the price|inquire to discuss price|"
                         r"get price and details|view acquisition options)\b", re.I)
SALE_LABEL = re.compile(r"\b(?:domain for sale|this (?:premium )?domain (?:name )?is available for sale|listed with)\b", re.I)
SALE_TITLE = re.compile(r"\bfor sale\b|\bparked on park\.io\b|premium domain", re.I)
WIND_DOWN = re.compile(r"\bwe announce that [^.]{1,140} (?:has decided to wind down|is winding down) its operations\b", re.I)
SUNSET_APP = re.compile(r"\bwe(?:['’]ve| have) sunset (?:our|the) legacy (?:web )?(?:app|platform)\b", re.I)


def sale_page(url: str, title: str, body: str) -> dict | None:
    """Identify a sale lander from its primary heading and transaction copy."""
    host = site_host(url)
    title = compact(title)
    if not host or not SALE_TITLE.search(title):
        return None
    body = compact(body)
    domain = re.escape(host)
    named = re.match(rf"^(?:the premium domain name )?{domain}\s+(?:is\s+)?for sale\b", title, re.I)
    generic = title.casefold() == "this domain is for sale" and len(body) < 500
    explicit = (named and SALE_LABEL.search(body)) or generic or (
        re.match(r"^this domain is for sale\s*[-–—]", title, re.I)
        and re.match(rf"^this domain is for sale\s+{domain}\b", body, re.I)
    )
    parked = (re.match(rf"^{domain}\s*[-–—].{{0,80}}\bparked on park\.io\b", title, re.I)
              and re.search(r"\binterested in this domain\b.{0,30}\bget in touch\b", body, re.I))
    premium = (re.fullmatch(rf"{domain}\s*[-–—]\s*premium domain\s*[-–—]\s*topdomains", title, re.I)
               and re.search(domain.replace(r"\.", r"\s*\.\s*"), body, re.I))
    if parked or premium or (explicit and SALE_ACTION.search(title + " " + body)):
        return {"listed_domain": host, "url": url, "title": title, "excerpt": body[:950],
                "kind": "parking" if parked else "sale"}
    return None


def refresh_content_findings(observation: dict) -> None:
    """Apply page-identity rules to both new observations and saved evidence."""
    findings = observation["findings"]
    derived = {"domain_sale_page", "gambling_page_signals"}
    findings[:] = [f for f in findings if f["kind"] not in derived]
    kinds = {f["kind"] for f in findings}
    browser = observation.get("browser") or {}
    if browser.get("main_status") == 200 and not browser.get("runtime_error") and browser.get("visible_text"):
        page = browser
    elif observation.get("http_status") == 200 and not observation.get("truncated") and not observation.get("fetch_problem"):
        page = observation
    else:
        return
    title = page.get("title", "")
    text = page.get("visible_text") or page.get("excerpt", "")
    if "gambling_title" not in kinds and (GAMBLING.search(title) or (
        SLOT.search(title) and len(set(WAGER.findall(text.lower())) - {"slot", "slots"}) >= 2
    )):
        findings.append({"kind": "gambling_title", "severity": "signal",
                         "summary": "The destination title refers to gambling", "evidence": title})
    blocks = [block for block in page.get("context_blocks", []) if block.get("primary", True)]
    snippets = [b["text"] for b in page.get("blocks", []) if b["kind"] == "signal"]
    heading = next((b["text"] for b in blocks if b["kind"] == "heading" and GAMBLING.search(b["text"])), "")
    operation = next((b["text"] for b in blocks if b["kind"] == "text" and GAMBLING_OPERATION.search(b["text"])), "")
    primary_signals = [heading, operation] if heading and operation else []
    if not primary_signals and snippets:
        sample = " ".join([title, text[:1400], *snippets])
        if sum(bool(pattern.search(sample)) for pattern in GAMBLING_CATEGORIES) >= 3:
            primary_signals = snippets[:3]
    if primary_signals:
        findings.append({"kind": "gambling_page_signals", "severity": "signal",
                         "summary": "The destination headings and main text show signs of a gambling site",
                         "evidence": primary_signals})
    if sale := sale_page(page.get("final_url", ""), title, text):
        findings.append({"kind": "domain_sale_page", "severity": "warning",
                         "summary": f"The page offers the domain for sale: {sale['listed_domain']}",
                         "evidence": sale})
    metadata = page.get("page_metadata") or {}
    if page.get("final_url") == observation.get("final_url"):
        metadata = (observation.get("page_metadata") or {}) | metadata
    if ("service_closed" not in kinds and not urlsplit(observation["requested_url"]).path.rstrip("/")
            and metadata.get("og:type") != "article"):
        # Shutdown wording may follow a boilerplate risk notice.
        primary = [b["text"] for b in blocks if b["kind"] == "text"]
        primary.extend(metadata.get(key, "") for key in ("og:description", "description"))
        if closed := next((p for p in primary if WIND_DOWN.search(p) or SUNSET_APP.search(p)), ""):
            observation["source_state"] = "closed"
            observation["note"] = "The destination announces that the original service has ended"
            findings.append({"kind": "service_closed", "severity": "warning",
                             "summary": observation["note"], "evidence": closed})


@dataclass
class Occurrence:
    href: str
    url: str
    fetch_url: str
    anchor: str
    context: str
    rel: str
    anchor_html: str
    context_before: str = ""
    context_after: str = ""
    section_heading: str = ""
    images: list[dict] = field(default_factory=list)
    published_at: str = ""


def published_date(soup: BeautifulSoup) -> str:
    for node in soup.find_all(["meta", "time"]):
        attrs = node.attrs
        if node.name == "meta":
            if (attrs.get("property") != "article:published_time" and attrs.get("itemprop") != "datePublished"
                    and attrs.get("name") != "date"):
                continue
        elif attrs.get("itemprop") != "datePublished" or "datetime" not in attrs:
            continue
        value = node.get("content") or node.get("datetime", "")
        if re.fullmatch(r"\d{4}-\d\d-\d\d[0-9TtZz:+.\-]*", value):
            return value[:40]
    for node in soup.find_all("script", type="application/ld+json", limit=12):
        try:
            data = json.loads(node.string or node.get_text())
        except (ValueError, TypeError):
            continue
        pending = data if isinstance(data, list) else [data]
        for obj in pending:
            if not isinstance(obj, dict):
                continue
            if obj.get("datePublished"):
                return str(obj["datePublished"])[:40]
            graph = obj.get("@graph")
            if isinstance(graph, list):
                for item in graph:
                    if isinstance(item, dict) and item.get("datePublished"):
                        return str(item["datePublished"])[:40]
    return ""


def _nearby(context: Tag, root: Tag, url: str) -> dict:
    def contained(node):
        return node is root or root in node.parents
    before, after, images = [], [], []
    # Figure captions often consist only of a source credit. Keep nearby prose and
    # the image URL/alt as evidence; never infer the image's contents from its URL.
    for previous in context.find_all_previous(["p", "h2", "h3", "figcaption", "img"], limit=9):
        if not contained(previous):
            break
        if previous.name == "img":
            images.append(previous)
        elif (text := compact(previous.get_text(" ", strip=True))) and len(before) < 2:
            before.append(text[:650])
    for following in context.find_all_next(["p", "figcaption", "img"], limit=5):
        if not contained(following):
            break
        if following.name == "img":
            images.append(following)
        elif (text := compact(following.get_text(" ", strip=True))) and len(after) < 1:
            after.append(text[:650])
    images = [*context.select("img"), *images]
    media, seen = [], set()
    for image in images[:5]:
        src = image.get("src") or image.get("data-src", "")
        try:
            src = url_for_fetch(src, url)
        except ValueError:
            continue
        if src in seen:
            continue
        seen.add(src)
        media.append({"url": src, "alt": compact(image.get("alt", ""))[:300],
                      "title": compact(image.get("title", ""))[:200]})
    heading = context.find_previous(["h2", "h3"])
    return {"context_before": " ".join(reversed(before)), "context_after": " ".join(after),
            "section_heading": compact(heading.get_text(" ", strip=True))[:250] if heading and contained(heading) else "",
            "images": media[:3]}


def compact(value: str) -> str:
    return " ".join(value.split())


def destination_blocks(page: BeautifulSoup | bytes) -> list[dict[str, str]]:
    soup = page if isinstance(page, BeautifulSoup) else BeautifulSoup(page, "html.parser")
    blocks: list[dict[str, str]] = []
    seen = set()
    for node in soup.find_all(["h1", "h2", "h3", "h4", "p", "a"]):
        if node.name == "a" and not node.has_attr("href"):
            continue
        txt = compact(node.get_text(" ", strip=True))[:360]
        if len(txt) < 8 or txt in seen:
            continue
        risk = bool(GAMBLING.search(txt) or CLOSED_SERVICE.search(txt))
        if node.name == "a" and not risk:
            continue
        if _declared_ad(node):
            continue
        identity = "wp-block-site-tagline" in node.get("class", []) or "site-description" in node.get("class", [])
        if not risk and not identity and node.find_parent(["nav", "footer", "header", "aside"]):
            continue
        seen.add(txt)
        kind = "signal" if risk else "identity" if identity else ("heading" if node.name.startswith("h") else "text")
        blocks.append({"kind": kind, "text": txt})
    # Reserve space for different parts of the page, including non-risk context.
    return [b for kind, limit in (("signal", 4), ("identity", 1), ("heading", 4), ("text", 2))
            for b in [x for x in blocks if x["kind"] == kind][:limit]]


def page_details(soup: BeautifulSoup) -> dict:
    metadata = {}
    for node in soup.find_all("meta", content=True):
        key = node.get("property") or node.get("name", "")
        if key in {"description", "og:description", "og:type", "article:published_time", "article:modified_time"}:
            metadata[key] = compact(node["content"])[:650]
    if date := published_date(soup):
        metadata["datePublished"] = date
    blocks, seen = [], set()
    for node in soup.find_all(["h1", "h2", "h3", "p", "footer"]):
        if node.find_parent(["nav", "header", "script", "style"]) or _declared_ad(node):
            continue
        text = compact(node.get_text(" ", strip=True))[:900]
        if len(text) < 12 or text in seen:
            continue
        seen.add(text)
        block = {"kind": "heading" if node.name.startswith("h") else "text", "text": text}
        if node.name == "footer" or node.find_parent(["footer", "aside", "nav", "header"]):
            block["primary"] = False
        blocks.append(block)
        if len(blocks) >= 220:
            break
    return {"page_metadata": metadata, "context_blocks": blocks}


def _article_ad_region(node: Tag) -> bool:
    if any(node.has_attr(attr) for attr in ARTICLE_AD_ATTRIBUTES):
        return True
    if ARTICLE_AD_LABEL.fullmatch(compact(node.get("aria-label", ""))):
        return True
    tokens = [node.get("id", ""), *node.get("class", [])]
    if any(ARTICLE_AD_REGION.fullmatch(token) for token in tokens):
        return True
    if (node.name not in {"a", "div", "section", "figure", "li"}
            and not (node.name == "article" and node.find_parent(class_="cards-grid"))):
        return False
    return any(ARTICLE_AD_LABEL.fullmatch(compact(label.get_text(" ", strip=True)))
               for label in node.find_all(["span", "small"], recursive=False, limit=4))


def _article_regions(soup: BeautifulSoup) -> tuple[list[Tag], str]:
    for selector in ARTICLE_SELECTORS:
        if nodes := soup.select(selector):
            return nodes, selector
    cards = soup.select(ARTICLE_CARD_REGIONS)
    card_ids = {id(node) for node in cards}
    selector = ARTICLE_FALLBACK if soup.select_one(ARTICLE_FALLBACK) else "article"
    articles = [node for node in soup.select(selector)
                if not any(id(parent) in card_ids for parent in node.parents)]
    if articles:
        return articles, selector
    modules = soup.select(ARTICLE_MODULE_REGIONS)
    return (modules, ARTICLE_MODULE_REGIONS) if modules else ([], "")


def _flattened_article(soup: BeautifulSoup, chosen: list[Tag], url: str) -> tuple[list[Tag], set[str]]:
    """Find article paragraphs exported as siblings of unrelated article cards."""
    chosen_size = sum(len(compact(node.get_text(" ", strip=True))) for node in chosen)
    root = None
    minimum = max(650, chosen_size * 2)
    for region in (soup.select_one("main, [role=main]"), soup.body):
        if region is None:
            continue
        lengths = [len(compact(p.get_text(" ", strip=True))) for p in region.find_all("p", recursive=False)]
        substantive = [length for length in lengths if length >= 100]
        if len(substantive) >= 3 and sum(substantive) > minimum:
            root, minimum = region, sum(substantive)
    if root is None:
        return [], set()
    from defusedxml.ElementTree import fromstring
    from trafilatura import extract

    extracted = extract(str(soup), url=url, include_links=True, include_comments=False,
                        output_format="xml", favor_precision=True)
    if not extracted:
        return [], set()
    links = set()
    for node in fromstring(extracted).iter("ref"):
        if href := node.get("target"):
            try:
                links.add(url_for_fetch(href, url))
            except ValueError:
                continue
    article_blocks = root.find_all(["p", "blockquote", "figure", "ul", "ol", "table"], recursive=False)
    return article_blocks, links


def _paywall_marker(node: Tag) -> bool:
    return (
        node.has_attr("data-paywall")
        or "paywall" in node.get("id", "").lower()
        or "paywall" in node.get("data-testid", "").lower()
        or any("paywall" in value.lower() for value in node.get("class", []))
    )


def article_access(soup: BeautifulSoup, *, exported: bool = False) -> str:
    title = soup.title.get_text(" ", strip=True) if soup.title else ""
    heading = soup.find("h1")
    title_prefix = re.split(r"\s+[|—–-]\s+|\.{3}$", title, maxsplit=1)[0].strip().rstrip(".!")
    if (CHALLENGE.fullmatch(title_prefix)
            or (heading and CHALLENGE.fullmatch(heading.get_text(" ", strip=True).rstrip(".!")))
            or (soup.select_one('form#challenge-form, #cf-challenge-running, [id^="cf-chl-"]') and CHALLENGE.search(title))):
        return "challenge"
    for gate in soup.find_all(_paywall_marker):
        if SUBSCRIPTION_GATE.search(compact(gate.get_text(" ", strip=True))[:1000]):
            return "preview"
    regions, _ = _article_regions(soup)
    if not regions and exported:
        regions = [soup.body or soup]
    for region in regions:
        paragraphs = region.select("p, [role=alert]")
        if any(SUBSCRIPTION_GATE.fullmatch(compact(p.get_text(" ", strip=True)).rstrip(".!")) for p in paragraphs):
            return "preview"
        snippet = compact(region.get_text(" ", strip=True))
        if len(snippet) <= 650 and SUBSCRIPTION_GATE.search(snippet):
            return "preview"
    return ""


def parse_article(body: bytes | str, url: str, *, exported: bool = False,
                  publisher_host: str = "", document: BeautifulSoup | None = None, access: str | None = None,
                  allow_preview: bool = False, publication: str | None = None) -> tuple[str, str, list[Occurrence]]:
    soup = document if document is not None else BeautifulSoup(body, "html.parser")
    heading = soup.select_one("h1") or soup.title
    title = compact(heading.get_text(" ", strip=True)) if heading else ""
    date = published_date(soup) if publication is None else publication
    base_url = url
    if base := soup.select_one("head base[href]"):
        try:
            base_url = url_for_fetch(base["href"], url)
        except ValueError:
            pass
    access = article_access(soup, exported=exported) if access is None else access
    if access == "challenge" or (access == "preview" and not allow_preview):
        return title, "", []
    for node in soup.select(ARTICLE_NOISE):
        node.decompose()
    for node in soup.find_all(["a", "article", "div", "figure", "ins", "li", "p", "section"]):
        if node.name and _article_ad_region(node):
            node.decompose()
    nodes, used = _article_regions(soup)
    in_module_layout = used == ARTICLE_MODULE_REGIONS
    flattened_targets = set()
    if not in_module_layout and access != "preview" and used not in ARTICLE_SELECTORS and (nodes or not exported):
        flattened, flattened_targets = _flattened_article(soup, nodes, base_url)
        if flattened_targets:
            nodes, used = flattened, "Trafilatura"
    if exported:
        nodes = nodes or [soup.body or soup]
        used = "CMS export"
    if not nodes:
        return title, "", []
    # Keep publication-local attachment controls, including those outside its text column.
    article_roots = {id(node if node.name == "article" else node.find_parent("article")) for node in nodes}
    intros = [node for node in soup.select(ARTICLE_INTRO)
              if id(node.find_parent("article")) in article_roots]
    intro_ids = {id(node) for node in intros}
    for node in soup.select("header"):
        if id(node) not in intro_ids:
            node.decompose()
    nodes = [node for node in nodes if node.name]
    intros = [node for node in intros if node.name]
    if not any(compact(n.get_text(" ", strip=True)) for n in nodes):
        return title, "", []
    occurrences: list[Occurrence] = []
    seen = set()
    own = publisher_host or site_host(url)
    for node in [*intros, *nodes]:
        for a in node.select("a[href]"):
            if id(a) in seen:
                continue
            seen.add(id(a))
            href = a["href"]
            try:
                target = url_for_fetch(href, base_url)
                absolute = urljoin(base_url, href.strip())
            except ValueError:
                continue
            if same_site(target, own):
                continue
            in_intro = id(node) in intro_ids or any(id(parent) in intro_ids for parent in a.parents)
            if (in_intro or in_module_layout or flattened_targets) and _declared_ad(a):
                continue
            if flattened_targets and target not in flattened_targets:
                continue
            label = compact(a.get_text(" ", strip=True))
            if (in_intro or in_module_layout) and not (label or a.get("aria-label") or a.get("title")):
                continue
            if in_intro and not (a.has_attr("download") or a.get("type", "") == "application/pdf"
                                 or ATTACHMENT_SUFFIX.search(urlsplit(target).path)):
                continue
            context_node = a.find_parent(["p", "li", "blockquote", "td", "figcaption", "h2", "h3"]) or a.parent
            if (context_node and context_node.parent and context_node.parent.name == "blockquote"
                    and "twitter-tweet" in context_node.parent.get("class", [])):
                context_node = context_node.parent
            context = compact(context_node.get_text(" ", strip=True)) if context_node else ""
            occurrences.append(Occurrence(href, absolute, target, label[:500],
                                          context[:2000], " ".join(a.get("rel", [])), str(a)[:1000],
                                          **_nearby(context_node or a, node, base_url), published_at=date))
    return title, used, occurrences


def _hidden_style(style: str) -> bool:
    return bool(HIDE_STYLE.search(style) or (ABSOLUTE.search(style) and OFFSCREEN.search(style)))


def _style_rules(soup: BeautifulSoup) -> dict[int, str]:
    matches = {}
    css = "\n".join(block.get_text() for block in soup.find_all("style"))[:150_000]
    for selector, style in re.findall(r"([^{}]+)\{([^{}]+)\}", css)[:500]:
        if not _hidden_style(style) or selector.lstrip().startswith("@"):
            continue
        try:
            for node in soup.select(selector.strip(), limit=500):
                matches[id(node)] = f"{selector.strip()} {{ {style.strip()} }}"[:350]
        except (SelectorSyntaxError, NotImplementedError):
            continue
    return matches


def _hidden_reason(anchor: Tag, rules: dict[int, str]) -> str:
    for node in [anchor, *anchor.parents]:
        if node.has_attr("hidden"):
            return "hidden attribute"
        if _hidden_style(node.get("style", "")):
            return f"inline style: {node['style']}"[:350]
        if id(node) in rules and not RESPONSIVE_REVEAL.search(" ".join(node.get("class", []))):
            return rules[id(node)]
    return ""


def _declared_ad(anchor: Tag) -> bool:
    if any(value.casefold() == "sponsored" for value in anchor.get("rel", [])):
        return True
    for attr in ("title", "aria-label"):
        label = compact(anchor.get(attr, ""))
        if ARTICLE_AD_LABEL.fullmatch(label) or EXTERNAL_AD_LABEL.fullmatch(label):
            return True
    for node in list(anchor.parents)[:5]:
        if any(node.has_attr(attr) for attr in ARTICLE_AD_ATTRIBUTES):
            return True
        attrs = " ".join([node.get("id", ""), node.get("aria-label", ""), *node.get("class", [])])
        if AD_MARKER.search(attrs):
            return True
        for child in node.find_all(["span", "small"], recursive=False, limit=4):
            if AD_MARKER.fullmatch(compact(child.get_text(" ", strip=True))):
                return True
    return False


def unlabelled_gambling_evidence(items: list[dict], body: bytes = b"", base_url: str = "") -> list[dict]:
    """Keep undeclared links, including duplicates of explicitly labelled ads."""
    def key(href, label):
        try:
            return url_for_fetch(href, base_url), compact(label)[:250]
        except ValueError:
            return None

    pending = []
    for item in items:
        markup = item.get("html", "")
        if markup and (anchor := BeautifulSoup(markup, "html.parser").find("a")):
            if _declared_ad(anchor):
                continue
        pending.append(item)
    if not body or not pending:
        return pending
    requested = {key(item.get("href", ""), item.get("anchor", "")) for item in pending}
    requested.discard(None)
    if not requested:
        return pending
    matches = {}
    for anchor in BeautifulSoup(body, "html.parser").select("a[href]"):
        identity = key(anchor["href"], anchor.get_text(" ", strip=True))
        if identity in requested:
            matches[identity] = matches.get(identity, True) and _declared_ad(anchor)
    return [item for item in pending if not matches.get(key(item.get("href", ""), item.get("anchor", "")), False)]


def gambling_error_page(body: bytes) -> dict | None:
    """Inspect an error document without treating it as the cited resource."""
    html = BeautifulSoup(body, "html.parser", parse_only=SoupStrainer(["title", "a"]))
    title = compact(html.title.get_text(" ", strip=True))[:300] if html.title else ""
    links = {}
    for anchor in html.find_all("a", href=True):
        text = compact(anchor.get_text(" ", strip=True))[:200]
        if GAMBLING.search(text):
            links[anchor["href"][:400]] = text
            if len(links) == 3:
                break
    if GAMBLING.search(title) or len(links) >= 2:
        return {"kind": "gambling_error_page", "severity": "signal",
                "summary": "The error page shows signs of gambling content",
                "evidence": {"title": title, "links": links}}
    return None


def analyze_destination(r: Response) -> dict:
    decision = {
        "requested_url": r.requested_url, "final_url": r.final_url, "at": r.at,
        "http_status": r.status, "media_type": r.media_type, "history": r.history,
        "technical_state": "unverified", "source_state": "not_established", "note": "",
        "title": "", "excerpt": "", "blocks": [], "findings": [], "truncated": r.truncated,
        **r.access_details(),
    }
    findings = decision["findings"]
    from .representation import observe_image
    observe_image(r, decision)
    if r.status in {404, 410} and not r.error:
        decision.update(technical_state="missing", source_state="unavailable", note=f"HTTP {r.status}")
    elif r.error or r.status is None or r.status >= 400:
        decision["note"] = r.error or f"HTTP {r.status}"
    elif r.truncated:
        decision["note"] = "The response was truncated. Only the available portion was checked"
    elif not r.body:
        decision["note"] = "Empty response"
    elif r.media_type not in {"text/html", "application/xhtml+xml", ""}:
        decision.update(technical_state="non_html", note="The destination returned a file or object. Its contents were not reviewed")
    elif r.status and 200 <= r.status < 300:
        decision.update(technical_state="loaded", note="The destination responded. The status of the cited material is undetermined")
    else:
        decision["note"] = f"The destination did not return a complete response (HTTP {r.status})"
    if r.status == 200 and akamai_interstitial(r.body, r.response_headers.get("Server", "")):
        decision.update(technical_state="unverified", fetch_problem="access_challenge", access_provider="Akamai",
                        access_mode="blocked", note="Akamai access challenge (HTTP 200)")
        return decision

    if r.history and not same_site(r.final_url, site_host(r.requested_url)):
        via_short_link = any(hop.get("kind") == "short_link_html" for hop in r.history)
        findings.append({"kind": "cross_site_redirect", "severity": "signal",
                         "summary": "The short link directed the browser to another host" if via_short_link else "HTTP redirect to another host",
                         "evidence": r.history})
    if r.problem == "redirect_loop":
        findings.append({"kind": "redirect_loop", "severity": "warning",
                         "summary": "The link loops through redirects", "evidence": r.history})
    if (r.status == 200 and not r.error and not r.truncated
            and r.body.lstrip()[:5] == b"%PDF-" and len(r.body) <= 5_000_000):
        from .pdf_text import extract_pdf
        document = extract_pdf(r.body)
        decision["document"] = {"media_type": "application/pdf", "pages_read": document.get("pages_read", 0),
                                "text_available": bool(document.get("excerpt"))}
        decision.update(technical_state="non_html", title=document.get("title", ""), excerpt=document.get("excerpt", ""),
                        note=document.get("reason") or "Retrieved text from the opening pages of the PDF")
        return decision
    if not r.body or r.media_type not in {"text/html", "application/xhtml+xml", ""}:
        return decision
    if decision["technical_state"] == "missing" and r.transport_verified and not r.problem:
        if finding := gambling_error_page(r.body):
            findings.append(finding)
    if r.status is None or r.status >= 400:
        return decision
    soup = BeautifulSoup(r.body, "html.parser")
    decision["title"] = compact(soup.title.get_text(" ", strip=True))[:300] if soup.title else ""
    if CHALLENGE.search(decision["title"]):
        decision.update(technical_state="unverified", note="The destination returned an access challenge")
        return decision
    main = soup.find(["main", "article"]) or soup.body
    text = (main.get_text(" ", strip=True) if main else
            " ".join(node.strip() for node in soup.find_all(string=True)
                     if type(node) is NavigableString
                     and not node.find_parent(["head", "title", "script", "style", "template"])))
    decision["excerpt"] = compact(text)[:2800]
    decision["blocks"] = destination_blocks(soup)
    decision.update(page_details(soup))
    if not re.search(r"\w", decision["excerpt"]) and soup.find("script", src=True):
        decision.update(technical_state="unverified", note="HTML shell with no readable content")

    for meta in soup.find_all("meta", attrs={"http-equiv": True, "content": True}):
        if meta.get("http-equiv", "").lower() == "refresh" and re.search(r"\burl\s*=", meta["content"], re.I):
            findings.append({"kind": "html_redirect", "severity": "signal", "summary": "The HTML specifies a redirect. Browser confirmation is unavailable",
                             "evidence": str(meta)[:700]})
            break

    closure = next((txt for txt in [decision["title"], *(compact(h.get_text(" ", strip=True))[:360]
                    for h in soup.find_all(["h1", "h2"]))] if CLOSED_SERVICE.search(txt)), "")
    if closure:
        decision.update(source_state="closed", note="The destination announces that the service has permanently closed")
        findings.append({"kind": "service_closed", "severity": "warning",
                         "summary": decision["note"], "evidence": closure})

    candidates = []
    promotional = []
    bookmaker_links = []
    editorial = {}
    for a in (soup.body or soup).find_all("a", href=True):
        anchor = compact(a.get_text(" ", strip=True))[:500]
        gambling = GAMBLING.search(anchor)
        explicit_offer = len(anchor) <= 64 and BOOKMAKER_CTA.fullmatch(anchor)
        if not gambling and not explicit_offer:
            continue
        try:
            target = url_for_fetch(a["href"], r.final_url)
        except ValueError:
            continue
        if _declared_ad(a):
            continue
        if explicit_offer and not same_site(target, site_host(r.final_url)) and r.status == 200 and r.transport_verified:
            bookmaker_links.append((a, target, anchor))
        if not gambling:
            continue
        if PROMOTION.search(anchor):
            promotional.append({"href": a.get("href", ""), "anchor": anchor, "html": str(a)[:800]})
        if not same_site(target, site_host(r.final_url)):
            candidates.append((a, target, anchor))
        elif (urlsplit(target).path.strip("/") and a.find_parent(["article", "h2", "h3", "h4"])
              and not a.find_parent(["nav", "footer", "header", "aside"])):
            editorial[target] = anchor
    if len(editorial) >= 3:
        findings.append({"kind": "gambling_editorial_cluster", "severity": "signal",
                         "summary": "The site contains a series of gambling articles",
                         "evidence": [{"href": url, "anchor": label} for url, label in list(editorial.items())[:8]]})
    if candidates or bookmaker_links:
        rules = _style_rules(soup)
    if candidates:
        inspected = [(a, target, anchor, _hidden_reason(a, rules)) for a, target, anchor in candidates]
        visible = {target for _, target, _, reason in inspected if not reason}
        hidden = []
        for a, target, _, reason in inspected:
            if reason and target not in visible:
                hidden.append({"href": a["href"], "html": str(a)[:800], "hidden_by": reason})
            if len(hidden) == 12:
                break
        if hidden:
            findings.append({"kind": "hidden_gambling_links", "severity": "warning",
                             "summary": "The HTML contains hidden links promoting gambling",
                             "evidence": hidden})
        elif not GAMBLING.search(decision["title"]) and len({site_host(u) for u in visible}) >= 3:
            examples = {}
            for a, target, anchor, reason in inspected:
                if not reason:
                    examples.setdefault(site_host(target), {"href": target, "anchor": anchor, "html": str(a)[:800]})
            findings.append({"kind": "gambling_link_cluster", "severity": "warning",
                             "summary": "The page contains a cluster of gambling links outside a clearly marked advertising block",
                             "evidence": list(examples.values())[:12]})
    for node, target, anchor in bookmaker_links:
        if not _hidden_reason(node, rules):
            findings.append({"kind": "sports_betting_promotion", "severity": "signal",
                             "summary": "An outbound link explicitly invites readers to bet with a named bookmaker.",
                             "evidence": {"href": target, "anchor": anchor, "page_url": r.final_url}})
            break
    refresh_content_findings(decision)
    for field in soup.select("form input, form textarea"):
        attrs = " ".join(str(field.get(k, "")) for k in ("name", "placeholder", "id", "aria-label"))
        label = field.find_parent("label")
        if not label and field.get("id"):
            label = soup.find("label", attrs={"for": field["id"]})
        if label:
            attrs += " " + label.get_text(" ", strip=True)
        if RECOVERY.search(attrs):
            findings.append({"kind": "possible_phishing", "severity": "high",
                             "summary": "Possible phishing: the form asks for a wallet recovery phrase",
                             "evidence": str(field)[:700] + (" " + label.get_text(" ", strip=True)[:250] if label else "")})
            break
    if promotional:
        findings.append({"kind": "gambling_promotional_links", "severity": "signal",
                         "summary": "Casino or bonus promotions appear outside a clearly marked advertising block. The cited material is assessed separately",
                         "evidence": promotional[:8]})
    return decision


def reference_data(occurrence: Occurrence) -> dict:
    return asdict(occurrence)
