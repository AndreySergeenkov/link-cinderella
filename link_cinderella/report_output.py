"""Write the working CSV and the separate textual audit summary."""
from __future__ import annotations

import csv
from collections import Counter
from contextlib import contextmanager, nullcontext
from html import escape
from pathlib import Path

from .artifacts import AUDITED_ARTICLES_TXT, FIXES_REPORT_CSV, NEW_FIXES_CSV, REPORT_CARD_HTML, REPORT_FILES, SHORT_REPORT_CSV
from .classification import conclusion_label
from .destination_recovery import identified_source
from .editorial_report import ACCESS_FAILURE, JAVASCRIPT_LABELS, format_finding
from .recovery import deferred_retry_note, deferred_status, destination_deferred, recovery_status, resumable_collection
from .settings import PROJECT_SUPPORT_EMAIL, PROJECT_SUPPORT_URL


FIX_CONCLUSIONS = frozenset({"Replacement", "Cited material lost", "Address unavailable", "Service discontinued",
                             "X post no longer available", "Redirect to a domain sale listing", "Domain for sale", "Parked domain"})
PRIORITY_WARNINGS = frozenset({"gambling_content", "sports_betting_promotion", "possible_phishing", "suspicious_insertions"})


def format_size(n: int) -> str:
    if n < 1024:
        return f"{n} B"
    for unit in ("KiB", "MiB", "GiB", "TiB"):
        n /= 1024
        if n < 1024 or unit == "TiB":
            return f"{n:.2f} {unit}"
    raise AssertionError("Unknown size")


def _csv_safe(value: object) -> object:
    if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


@contextmanager
def _csv_writer(path, fields, *, extrasaction="raise"):
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, extrasaction=extrasaction)
        writer.writeheader()
        yield writer


def _link_row(fields, ref, destination, **derived):
    row = {key: ref.get(key, destination.get(key, "")) for key in fields}
    return {key: _csv_safe(value) for key, value in (row | derived).items()}


def write_collected_links(path: Path, references: list[dict], destinations: dict[str, dict]) -> None:
    fields = ["article_url", "url", "anchor", "final_url", "http_status", "technical_state",
              "availability", "javascript_coverage", "review_pending", "evidence_file", "x_post_status"]
    with _csv_writer(path, fields) as writer:
        for ref in references:
            d = destinations[ref["fetch_url"]]
            writer.writerow(_link_row(fields, ref, d, availability=d["availability"]["reason"],
                                      x_post_status=(d.get("x_post") or {}).get("state", ""),
                                      javascript_coverage=JAVASCRIPT_LABELS[d["javascript_state"]],
                                      review_pending=bool(ref.get("review_pending"))))


def waiting_lines(summary):
    waiting = summary.get("waiting") or {}
    if not any(waiting.values()):
        return []
    return [f"Waiting for an optional recheck: [articles ({waiting['articles']})](waiting/articles.txt) and "
            f"[source URLs ({waiting['sources']})](waiting/sources.txt). Ask your agent to recheck the waiting folder.", ""]


def write_collection(path: Path, summary: dict, articles: list[dict]) -> None:
    coverage = summary["inventory_coverage"]
    lines = ["# Collected evidence", "",
             f"{coverage['eligible']} articles in the inventory. {summary['articles_discovered']} queued for this run.",
             f"Found {summary['occurrences']} link occurrences. "
             f"Checked access to {summary['checked_destinations']} of {summary['unique_destinations']} unique URLs.", ""]
    lines.extend(waiting_lines(summary))
    remaining = summary["semantic_queue"]
    work = summary["pending_work"]
    deferred = deferred_status(summary["deferred_hosts"])
    if retry_note := deferred_retry_note(deferred):
        lines.extend([retry_note, ""])
    recovery = recovery_status(summary)
    can_collect = any(resumable_collection(summary, work, deferred).values()) or recovery["state"] == "ready"
    if coverage.get("preview"):
        lines.append("The article inventory is ready for link collection.")
    elif can_collect:
        lines.append("Collection is still in progress.")
    elif remaining:
        lines.append(f"{remaining} link occurrences still need semantic review. "
                     f"{summary['priority_semantic_queue']} are high priority.")
    else:
        lines.append("The evidence is ready. Finish the review to publish the results.")
    if any(work.values()):
        lines.append(f"Pending work includes {work['articles']} articles, {work['links']} URLs, and "
                     f"{work['browser']} JavaScript checks.")
        if can_collect:
            lines.append("Resume to continue from the saved state.")
        elif deferred["retry_after"]:
            lines.append(f"The next host pause ends at {deferred['retry_after']}.")
    if notice := summary.get("stop_notice"):
        lines.extend(["", notice["message"], *[f"- {action}" for action in notice["actions"]],
                      f"[List of articles still to collect]({notice['remaining_urls_file']})"])
    if recovery["pending"]:
        lines.append(f"Supplementary checks pending: {recovery['pending']}. {recovery['message']}")
    if coverage.get("public_discovery"):
        lines.append("The article inventory reflects the available public sources.")
    lines.extend(["", *[f"- {escape(note)}" for note in summary["inventory_notes"]], "",
                  "[Collected links](collected-links.csv)", "",
                  *access_lines(summary["access_groups"]), "## Articles", ""])
    labels = {"live": "Read", "partial": "Preview only", "export_only": "From export",
              "snapshot_only": "Archived copy", "unread": "Text unavailable"}
    for article in articles:
        label = labels.get(article.get("state"), "Queued")
        if date := article.get("source_date"):
            label += f", {date[:10]}"
        if note := article.get("note"):
            label += f". {escape(note)}"
        lines.append(f"- {escape(article['url'])} — {label}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def fix_key(ref):
    return (ref["article_url"], ref["url"], ref["anchor"], conclusion_label(ref["classification"]))


def pass_wait_reason(ref, destination):
    reasons = []
    if destination_deferred(destination):
        reasons.append(destination.get("pause_reason") or destination.get("fetch_problem") or "site pause")
    elif destination.get("technical_state") == "not_checked":
        reasons.append("HTTP check queued")
    elif destination.get("fetch_problem") or ref["classification"]["access"] in {"access_restricted", "server_error"}:
        reasons.append(destination.get("fetch_problem") or ref["classification"]["access"])
    if destination.get("browser_policy", {}).get("state") == "budget_pending":
        reasons.append("browser check queued")
    if destination.get("destination_recovery_stop"):
        reasons.append("alternate address check queued")
    if destination.get("citation_lookup") in {"pending", "retry"} and not identified_source(destination):
        reasons.append("publication identifier lookup queued")
    if (destination.get("destination_search") or {}).get("state") == "awaiting_assistant":
        reasons.append("public search queued")
    if ref.get("review_pending"):
        reasons.append("content comparison queued")
    return " | ".join(reason.replace("_", " ") for reason in reasons)


def write_csv(path: Path, short_path: Path, fixes_path: Path, references: list[dict], destinations: dict[str, dict],
              *, new_fixes: Path | None = None, prior_fixes: set | None = None, staged: bool = False) -> None:
    short_fields = ["article_url", "anchor", "url", "observed_destination_url", "what_we_found", "conclusion"]
    fields = [*short_fields,
              "href", "article_current_link_presence", "http_status", "access_outcome",
              "warning_types", "material_outcome", "route_outcome", "substitution_kind",
              "dated_material_outcome", "dated_material_at", "alternative_material_url", "search_candidate_urls",
              "archive_follow_up", "evidence_file", "verified_copy_url"]
    if staged:
        fields.append("deferred_reason")
    if any(d.get("verified_copy") for d in destinations.values()):
        short_fields.append("verified_copy_url")
    with (_csv_writer(path, fields) as writer,
          _csv_writer(short_path, short_fields, extrasaction="ignore") as short_writer,
          _csv_writer(fixes_path, short_fields) as fixes_writer,
          (_csv_writer(new_fixes, short_fields) if new_fixes else nullcontext()) as delta_writer):
        other_fixes = []
        other_new_fixes = []
        for ref in references:
            destination = destinations[ref["fetch_url"]]
            review = ref["editorial_review"]
            classification = ref["classification"]
            dated = classification.get("dated") or {}
            facts = [format_finding(finding) for finding in review["findings"]
                     if not (finding["kind"] == "access" and finding["statement"] == ACCESS_FAILURE["readable"])]
            row = _link_row(fields, ref, destination, observed_destination_url=review.get("destination_url", ""),
                       alternative_material_url=(destination.get("citation_alternative") or {}).get("url", ""),
                       verified_copy_url=(destination.get("verified_copy") or {}).get("url", ""),
                       search_candidate_urls=" | ".join(
                           hit["url"] for hit in (destination.get("destination_search") or {}).get("candidates", [])),
                       what_we_found=" ".join(" ".join(fact.split()) for fact in facts),
                       conclusion=conclusion_label(classification),
                       access_outcome=classification["access"],
                       warning_types=", ".join(classification["warnings"]),
                       material_outcome=classification["material"], route_outcome=classification["route"],
                       substitution_kind=review.get("substitution", {}).get("kind", ""),
                       dated_material_outcome=dated.get("material", ""), dated_material_at=dated.get("at", ""))
            if staged:
                row["deferred_reason"] = pass_wait_reason(ref, destination)
            writer.writerow(row)
            short_writer.writerow(row)
            if row["conclusion"] in FIX_CONCLUSIONS:
                fix = {key: row[key] for key in short_fields}
                new = delta_writer is not None and fix_key(ref) not in prior_fixes
                if PRIORITY_WARNINGS.intersection(classification["warnings"]):
                    fixes_writer.writerow(fix)
                    if new:
                        delta_writer.writerow(fix)
                else:
                    other_fixes.append(fix)
                    if new:
                        other_new_fixes.append(fix)
        fixes_writer.writerows(other_fixes)
        if delta_writer is not None:
            delta_writer.writerows(other_new_fixes)


def _count(count: int, singular: str, plural: str | None = None) -> str:
    return f"{count:,} {singular if count == 1 else plural or singular + 's'}"


def _join_phrases(items: list[str]) -> str:
    return ", ".join(items[:-1]) + " and " + items[-1] if len(items) > 1 else items[0]


def _destination_notes(summary: dict, destinations: dict[str, dict]) -> list[str]:
    limitations = []
    search = summary.get("destination_search", {})
    if unavailable := search.get("unavailable"):
        count = _count(unavailable, "external URL")
        limitations.append(f"The assistant's web search was unavailable for {count}. See the audit data for the recorded reasons.")
    if candidates := summary.get("search_candidate_destinations"):
        count = _count(candidates, "external URL")
        limitations.append(f"Web search found other pages for {count}. The full CSV lists unverified suggestions "
                           "in `search_candidate_urls`. Compare them with the cited material before updating links.")
    if copies := summary.get("verified_copy_destinations"):
        limitations.append(f"PubMed Central confirmed public copies for {_count(copies, 'source link')}. "
                           "Both CSVs give their addresses in `verified_copy_url`.")
    if alternatives := sum(bool(d.get("citation_alternative")) and not d.get("verified_copy") for d in destinations.values()):
        count = _count(alternatives, "URL")
        limitations.append(f"Crossref found an alternative address for {count} by matching the cited work. "
                           "See `alternative_material_url` in the full CSV. These are links to check for updates.")
    restricted = [item for item in destinations.values() if item["availability"]["state"] == "access_restricted"]
    if restricted:
        count = _count(len(restricted), "external URL")
        text = f"Link Cinderella could not read the pages at {count}."
        reasons = []
        if any(item.get("access_provider") == "Cloudflare" for item in restricted):
            reasons.append("required a Cloudflare challenge")
        elif any(item.get("fetch_problem") == "access_challenge" for item in restricted):
            reasons.append("required an access challenge")
        if any(item.get("http_status") in {401, 402, 403, 405} and not item.get("access_provider")
               for item in restricted):
            reasons.append("denied access")
        if any(item.get("fetch_problem") == "rate_limited" or item.get("http_status") == 429 for item in restricted):
            reasons.append("rate-limited requests")
        if reasons:
            text += f" The sites {_join_phrases(reasons)}."
        deferred = sum(destination_deferred(item) for item in restricted)
        if deferred:
            count = _count(deferred, "URL")
            text += f" Requests for {count} were deferred after these sites restricted access."
        if any(item.get("history") for item in restricted):
            text += " The audit includes redirects observed before access was denied."
        unresolved = sum(not identified_source(item) for item in restricted)
        if unresolved == len(restricted):
            text += " Ask your agent to recheck what these links open now."
        elif unresolved:
            text += " The waiting list contains the source links that still need a check."
        limitations.append(text)

    if (recovery := recovery_status(summary))["pending"]:
        limitations.append(f"Supplementary checks pending: {recovery['pending']}. {recovery['message']}")
    return limitations


def lost_source_count(references):
    unavailable = FIX_CONCLUSIONS - {"Replacement"}
    return len({ref["fetch_url"] for ref in references
                if conclusion_label(ref["classification"]) in unavailable})


def lost_source_highlight(count):
    if not count:
        return ""
    links = "that link" if count == 1 else "those links"
    return (f"**Lost sources on {_count(count, 'published link')}.** "
            f"Readers can no longer reach the cited material through {links}.")


def report_highlights(summary: dict, references: list[dict]) -> list[str]:
    coverage = summary["inventory_coverage"]
    states = summary["article_states"]
    conclusions = Counter(conclusion_label(ref["classification"]) for ref in references)
    domain_changes = sum(conclusions[label] for label in (
        "Redirect to a domain sale listing", "Domain for sale", "Parked domain",
    ))
    key_findings = [
        (conclusions["Replacement"], "replacement", "replacements"),
        (conclusions["Cited material lost"], "lost citation", "lost citations"),
        (conclusions["Address unavailable"], "link to an inaccessible page", "links to inaccessible pages"),
        (conclusions["X post no longer available"], "link to an unavailable X post", "links to unavailable X posts"),
        (domain_changes, "link to a parked or for-sale domain", "links to parked or for-sale domains"),
        (conclusions["Service discontinued"], "link to a discontinued service", "links to discontinued services"),
    ]
    findings = [_count(count, singular, plural) for count, singular, plural in key_findings if count]
    highlights = []
    if findings:
        highlights.append(f"The audit found **{_join_phrases(findings)}**.")
    elif references:
        highlights.append("The audit found no confirmed replacements, lost citations, or inaccessible external pages.")
    if headline := lost_source_highlight(summary.get("lost_source_urls", 0)):
        highlights.insert(0, headline)

    total_articles = coverage["eligible"]
    read_articles = sum(states.get(state, 0) for state in ("live", "export_only", "snapshot_only"))
    if read_articles == total_articles:
        scope = f"Read {_count(read_articles, 'article')}."
    else:
        scope = f"Read the full text of {read_articles:,} out of {_count(total_articles, 'article')}."
    if references:
        linked_articles = _count(len({ref["article_url"] for ref in references}), "article")
        occurrences = _count(len(references), "outgoing editorial link")
        scope += f" Found {occurrences} in {linked_articles}. Each link occurrence has one CSV row."
    else:
        scope += " The audit found no outgoing editorial links in the articles it read."
    highlights.append(scope)
    if posts := summary.get("x_posts"):
        highlights.append(f"Of {sum(posts.values())} distinct X post URLs, {posts.get('available', 0)} were confirmed "
                          f"available, {posts.get('missing', 0)} were confirmed gone and "
                          f"{posts.get('unverified', 0)} could not be verified.")
    return highlights


def completion_note(summary: dict) -> str:
    waiting = summary.get("waiting", {})
    counts = [_count(waiting[key], label) for key, label in (("articles", "article"), ("sources", "source URL"))
              if waiting.get(key)]
    return ("Audit completed. Access or content could not be verified for " + _join_phrases(counts) + "."
            if counts else "Audit completed.")


def write_summary(path: Path, summary: dict, destinations: dict[str, dict], *,
                  publication_dir: Path | None = None, references=()) -> None:
    coverage = summary["inventory_coverage"]
    lines = [f"# {summary['summary_title']}", ""]
    if path.with_name(REPORT_CARD_HTML).is_file():
        lines.extend([f"[Open report card (HTML)]({REPORT_CARD_HTML})", ""])
    complete = summary.get("managed_report_state") == "final"
    if number := summary.get("pass_number"):
        lines.extend([f"Pass {number} complete.", ""])
    elif complete:
        lines.extend([summary["completion_note"], ""])
    elif summary.get("review_workflow_verified") is False:
        lines.extend(["Interim report from externally supplied verdicts. Resume the original saved audit to complete "
                      "its required review.", ""])
    elif (summary.get("managed_report_state") == "interim" or any(summary["pending_work"].values())
          or coverage.get("discovery_capped") or recovery_status(summary)["pending"]):
        lines.extend(["This interim report covers the work completed so far.", ""])
    for highlight in summary["report_highlights"]:
        lines.extend([highlight, ""])
    if number and summary["continuation_available"]:
        lines.extend(["You can start fixing confirmed links now and ask Link Cinderella to check the deferred work "
                      "in this same audit now or later. The extended CSV gives the reasons for individual links.", ""])
    lines.extend(waiting_lines(summary))

    if retry_note := deferred_retry_note(deferred_status(summary.get("deferred_hosts", {}))):
        lines.extend([retry_note, ""])
        if complete:
            reasons = deferred_status(summary["deferred_hosts"])["reasons"]
            names = {"dns_error": "DNS", "access_challenge": "access checks", "rate_limited": "rate limits",
                     "timeout": "timeouts", "transient_error": "temporary network or server errors",
                     "site_pause": "site pauses"}
            breakdown = [f"{names.get(reason, reason.replace('_', ' '))} ({count:,})"
                         for reason, count in sorted(reasons.items(), key=lambda item: (-item[1], item[0]))]
            if breakdown:
                lines.extend([f"Reasons for possible follow-up were {_join_phrases(breakdown)}.", ""])
    warnings = summary["classification_counts"]["warnings"]
    warning_topics = {
        "possible_phishing": "signs of phishing",
        "suspicious_insertions": "suspicious insertions",
        "gambling_content": "signs of gambling content",
        "sports_betting_promotion": "bookmaker promotions",
        "adult_destination_address": "signs of adult content in destination URLs",
        "search_substitution_indicated": "signs of replacements in search results",
        "purpose_changed": "changes in page purpose",
        "environment_changed": "changes around the cited source",
    }
    topics = [f"{_count(warnings[code], 'warning')} for {topic}" for code, topic in warning_topics.items()
              if warnings.get(code)]
    if topics:
        warning_text = f"The table contains {_join_phrases(topics)}."
        if not warnings.get("adult_destination_address"):
            warning_text += " The audit found no signs of adult content in destination URLs."
        lines.extend([warning_text, ""])
    if count := warnings.get("sports_betting_promotion"):
        lines.extend([f"**Bookmaker promotions ({count})**", ""])
        lines.extend(f"- {escape(ref['anchor'])} — {escape(ref['url'])} ({escape(ref['article_url'])})"
                     for ref in references if "sports_betting_promotion" in ref["classification"]["warnings"])
        lines.append("")

    limitations = _destination_notes(summary, destinations)
    if summary.get("dated_substitution_addresses"):
        limitations.append("Some issues are confirmed as of the date of the saved observation.")
    if coverage.get("public_discovery") or summary["inventory_capped"]:
        limitations.append("Coverage is limited to the articles discovered and processed.")
    work = summary["pending_work"]
    pending = [_count(work[key], label) for key, label in (
        ("articles", "article"), ("links", "URL"), ("browser", "JavaScript check"),
    ) if work[key]]
    if pending and not complete:
        limitations.append(f"Work still pending: {_join_phrases(pending)}.")
    if summary.get("pass_number"):
        for count, item in ((summary.get("semantic_queue", 0), "content comparison"),
                            (summary.get("destination_search", {}).get("awaiting_assistant", 0), "public search"),
                            (recovery_status(summary)["pending"], "supplementary check")):
            if count:
                limitations.append(f"{_count(count, item)} queued for continuation.")
    for limitation in limitations:
        lines.extend([limitation, ""])
    copies = [(url, d) for url, d in destinations.items() if d.get("verified_copy")]
    if copies:
        lines.extend(["## Verified public copies", "", "| Original link | Original access | PubMed Central |",
                      "| --- | --- | --- |"])
        for source, destination in copies[:20]:
            status = destination.get("http_status")
            if destination.get("fetch_problem") == "deferred":
                access = "Final page not fetched"
            else:
                access = f"HTTP {status}" if status else destination["availability"]["state"].replace("_", " ")
            if provider := destination.get("access_provider"):
                access += f" ({provider})"
            original = source.replace("|", "%7C")
            copy = destination["verified_copy"]
            lines.append(f"| <{original}> | {access} | [{copy['pmcid']}](<{copy['url']}>) |")
        lines.append("")
        if len(copies) > 20:
            lines.extend([f"The CSVs list all {len(copies)} source links with verified copies.", ""])
    if notice := summary.get("stop_notice"):
        lines.extend([notice["message"], ""])
    if optional := summary.get("optional_archive_destinations"):
        count = _count(optional, "external URL")
        lines.extend(["## Optional archive follow-up", "",
                      f"The available evidence leaves the cited material undetermined for {count}. "
                      "Filter `archive_follow_up` for `optional` in the full CSV. "
                      "If any of these sources still matter, ask for an archive check of the selected URL or for a separate archive pass. "
                      "Archive findings apply to the snapshot date.", ""])

    report_dir = (publication_dir or path.parent).resolve()
    json_name, csv_name, _ = REPORT_FILES
    if path.with_name(NEW_FIXES_CSV).is_file():
        lines.extend([f"[New fixes from this pass (CSV)]({NEW_FIXES_CSV})", ""])
    lines.extend([f"[Main (short CSV)]({FIXES_REPORT_CSV})", "", f"`{report_dir / FIXES_REPORT_CSV}`", "",
                  "The list starts with priority findings and includes confirmed issues for editorial cleanup.", "",
                  f"[Supplementary (extended CSV)]({csv_name})", "", f"`{report_dir / csv_name}`", "",
                  "The extended report includes all links, filter fields and paths to evidence.", "",
                  f"[Article URLs in this audit (TXT)]({AUDITED_ARTICLES_TXT})", "", f"`{report_dir / AUDITED_ARTICLES_TXT}`", "",
                  f"[Compact export of all links (CSV)]({SHORT_REPORT_CSV})", "",
                  f"`{report_dir / SHORT_REPORT_CSV}`", "",
                  "The compact export includes all rows with the article URL, link text, destinations, findings, and conclusion.", "",
                  f"[Detailed audit data (JSON)]({json_name})", "", f"`{report_dir / json_name}`", "",
                  (f"Contact — `{PROJECT_SUPPORT_EMAIL}`" if summary.get("pass_number")
                   else f"Support email — `{PROJECT_SUPPORT_EMAIL}`"), "",
                  (f"♥ [Support the project]({PROJECT_SUPPORT_URL}) (optional)" if summary.get("pass_number")
                   else f"[Support Link Cinderella (optional donation)]({PROJECT_SUPPORT_URL})"), ""])
    path.write_text("\n".join(lines), encoding="utf-8")


def access_lines(groups: list[dict]) -> list[str]:
    lines = []
    if groups:
        lines.extend(["## Access and deferred requests", ""])
        for access in groups:
            cause = {
                "access_challenge": "access challenge",
                "rate_limited": "rate limit",
                "deferred": "requests deferred",
                "timeout": "timeout",
                "network_error": "network error",
                "dns_error": "DNS returned no host address",
                "server_error": "server error",
                "transient_error": "repeated network or server errors",
            }.get(access["reason"], "network requests limited")
            provider = f" ({access['provider']})" if access["provider"] else ""
            status = "Requests to this host are paused until the next run." if access["paused"] else "Requests remain active."
            lines.extend([
                f"- **{escape(access['host'])}** — {cause}{provider}. {status} "
                f"Articles: {access['article_responses']} responses, {access['articles_deferred']} deferred. "
                f"Destinations: {access['destination_responses']} responses, {access['destinations_deferred']} deferred.",
                f"  {access['http_requests']} HTTP requests including retries and redirects.",
                *([f"  Retry-After: {escape(access['retry_after'])}."] if access["retry_after"] else []),
                *([f"  Recovered article text separately for {access['articles_recovered']} articles."] if access["articles_recovered"] else []),
                f"  {' '.join(access['guidance'])}",
            ])
        lines.append("")
    return lines
