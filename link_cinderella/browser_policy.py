"""Decide when the optional HTTP-first mode can use the saved HTML."""
import re


MIN_TEXT = 600
SCRIPT_NAVIGATION = re.compile(
    r"\b(?:window\s*\.\s*|document\s*\.\s*)?location\s*"
    r"(?:\.\s*(?:href\s*=|assign\s*\(|replace\s*\()|=)", re.I,
)


def browser_reason(body: bytes, observation: dict) -> str:
    """Return a reason for running the browser, or an empty string for an HTTP capture."""
    if observation["technical_state"] != "loaded":
        return "The HTTP response did not provide a complete page"
    if observation.get("findings"):
        return "The initial response contains signals that require browser checks"

    from selectolax.lexbor import LexborHTMLParser

    tree = LexborHTMLParser(body)
    if tree.css_first('meta[http-equiv="refresh" i]'):
        return "The HTML specifies a redirect"
    for script in tree.css("script:not([src])"):
        if SCRIPT_NAVIGATION.search(script.text()):
            return "Navigation was found in the page source"
    tree.strip_tags(["script", "style", "template", "noscript", "nav", "header", "footer", "aside"])
    main = tree.css_first("main, article") or tree.body
    if not main or len(main.text(separator=" ", strip=True)) < MIN_TEXT:
        return "The initial HTML contains little readable text"
    return ""
