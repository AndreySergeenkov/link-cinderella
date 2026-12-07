"""Expose the editor's next step for a saved collection or a final report."""
from pathlib import Path
import re
from time import perf_counter

from .artifacts import (AUDITED_ARTICLES_TXT, COLLECTION_FILES, FIXES_REPORT_CSV, NEW_FIXES_CSV, REPORT_CARD_HTML,
                        accepted_verdicts_path, assistant_search_path, can_write_report, completed_run,
                        pass_report_path, published_report_files, published_short_report_file, verified_report)
from .audit_journal import record
from .continuation import reviewed_path
from .destination_search import assistant_search_targets, load_assistant_search
from .report_output import lost_source_highlight
from .recovery import (deferred_retry_note, deferred_status, operator_waiting, pending_collection, recovery_status,
                       resumable_collection, unattempted_collection)
from .settings import PROJECT_SUPPORT_EMAIL, PROJECT_SUPPORT_URL


AUDIT_GOAL = (
    "Link Cinderella helps editors clean up links by finding lost cited sources and links that now open replacements."
)
CONTINUE_ON_REQUEST = (
    "The initial request starts the first pass. After delivering a completed pass, wait for a new request from "
    "the operator before running resume, resume --automatic, or audit_resume. A ready queue indicates that work "
    "is available for that future request."
)
CONTINUATION_NOTE = (
    "You can start fixing confirmed links now. Checks can be deferred because they need more evidence, "
    "take longer, or hit a site limit. To continue, ask Link Cinderella to check the deferred work in this same "
    "audit now or later."
)
STAGED_INTRO = (
    f"{AUDIT_GOAL} The audit runs in passes. The first pass publishes a full set of report files with "
    f"confirmed findings. {CONTINUATION_NOTE}"
)
MIN_SECOND_PASS_REVIEW_ITEMS = 72

AUDIT_PURPOSE = (
    f"{STAGED_INTRO}\n\n"
    "Explain this workflow to the operator before starting. Start one audit for the requested "
    f"article scope and follow the program's next action within that pass. Deliver the complete report as soon "
    f"as the pass is published. {CONTINUE_ON_REQUEST} "
    "Export interim results when the operator asks for them. If a requested pass is interrupted, explain the "
    "remaining work and how to resume it. Keep the saved audit, article scope, and browser mode. Ask the operator "
    "before changing those choices, turning off source search, or changing recovery limits.\n\n"
    "For each link, compare what the article cites with what readers reach today. Use the same evidence standard "
    "for preservation, loss and replacement, including ordinary pages. A publisher's homepage in place of a "
    "cited document can be a lost citation. Explain source loss in editorial terms before listing HTTP statuses. "
    "Show confirmed casino, betting, spam and phishing findings first in the fixes table. Distinguish an ad "
    "added to a surviving page from a complete replacement. Editors choose replacement links."
)

REPORT_DELIVERY = (
    "Follow next_action while the audit is running. At pass_report=true or report_state=final, deliver the prepared "
    "report_markdown in the operator's language, including the complete file bundle, contact and optional support link. "
    "When sharing a published audit or an updated report, link every file in report_files from the same revision. "
    "Keep interim files in their own export when the operator requests one. "
    "In the user's language, recap the main findings from summary.report_highlights. "
    "Lead with the loss of cited sources when summary.lost_source_urls is positive. "
    "Explain that readers cannot reach the cited material through those links. "
    "For earlier reports without that field, use the opening findings and coverage in the text report. "
    "When you mention deferred URLs in chat, include the deferred_retry_note in the user's language so the "
    "operator knows the same audit can be continued and when to retry. Include any pending search or content review "
    f"counts in an interim report and explain how to continue. {CONTINUE_ON_REQUEST}"
)


def _support():
    return {"email": PROJECT_SUPPORT_EMAIL, "optional_donation_url": PROJECT_SUPPORT_URL}


def _support_footer():
    return (f"Contact — `{PROJECT_SUPPORT_EMAIL}`\n\n"
            f"♥ [Support the project]({PROJECT_SUPPORT_URL}) (optional)")


def installation_confirmation() -> dict:
    return {
        "installation_markdown": f"Link Cinderella is installed.\n\n{_support_footer()}",
        "project_support": _support(),
    }


def _local_report_files(path, names):
    base = path.resolve()
    files = []
    for role, label, name in names:
        file = base / name
        if not file.is_file() or file.resolve() != file:
            raise ValueError(f"The report file is missing or points outside the report: {name}")
        files.append({"role": role, "label": label, "path": file.as_posix()})
    return files


def _file_links(files):
    return "\n".join(f"- [{file['label']}](<{file['path']}>)" for file in files)


def _report_bundle(path: Path, manifest: dict, summary_name: str, csv_name: str, short: str | None,
                   retry_note: str, *, interim: bool, completion_note: str = "", remaining_notes: str = "") -> dict:
    protected = manifest["protected_files"]
    summary = ("summary", "Audit summary", summary_name)
    names = []
    if FIXES_REPORT_CSV in protected:
        names.append(("fixes", "Main (short CSV)", FIXES_REPORT_CSV))
    elif short:
        names.append(("short", "Main (short CSV)", short))
    if NEW_FIXES_CSV in protected:
        names.append(("new_fixes", "New fixes from this pass (CSV)", NEW_FIXES_CSV))
    names.append(("full", "Supplementary (extended CSV)", csv_name))
    if AUDITED_ARTICLES_TXT in protected:
        names.append(("articles", "Article list (TXT)", AUDITED_ARTICLES_TXT))
    if (manifest.get("options") or {}).get("guided_review"):
        names.insert(-1, summary)
    else:
        names.insert(0, summary)
    files = _local_report_files(path, names)
    report_summary = manifest["summary"]
    pass_number = report_summary.get("pass_number")
    heading = (f"Pass {pass_number} complete." if pass_number else
               "Interim audit report. The audit has work remaining." if interim else completion_note)
    card = _local_report_files(path, [("card", "Open report card (HTML)", REPORT_CARD_HTML)]) if REPORT_CARD_HTML in protected else []
    headline = lost_source_highlight(report_summary.get("lost_source_urls", 0))
    continuation = CONTINUATION_NOTE if pass_number and report_summary.get("continuation_available") else ""
    markdown = "\n\n".join(block for block in (heading, headline, continuation, retry_note, remaining_notes,
                                              _file_links(card + files), _support_footer()) if block)
    bundle = {"report_markdown": markdown, "report_files": files, "project_support": _support()}
    if card:
        bundle["report_card_path"] = card[0]["path"]
    main = next((file for file in files if file["role"] in {"fixes", "short"}), None)
    if main:
        bundle.update(primary_report_path=main["path"], primary_report_title=main["label"])
    return bundle


def _work_note(result):
    steps = {
        "resume": "Resume the same audit to continue collecting evidence.",
        "review-next": "Request the next batch in this audit.",
        "review-finish": "Finish the review to publish the report.",
    }
    remaining = []
    if count := result["review_remaining"]:
        remaining.append(f"{count:,} link occurrences still need content review.")
    if count := result["search_remaining"]:
        remaining.append(f"{count:,} URLs still need a search result.")
    if text := steps.get(result.get("next_action")):
        remaining.append(text)
    return " ".join(remaining)


def finish_review(root: Path, *, partial: bool):
    from .agent_review import AssistantReview, ReviewBatchError

    status = saved_status(root)
    if status.get("pass_report"):
        return status, True
    if status["report_state"] == "final" or (partial and status["report_available"]):
        return status, True
    if not partial:
        if status.get("next_action") in {"resume", "review-next"}:
            return status | {"finish_blocked": _work_note(status)}, False
    review = AssistantReview(root)
    try:
        review.finish(partial=partial)
    except ReviewBatchError as exc:
        status = saved_status(root)
        return status | {"finish_blocked": str(exc)}, False
    result = saved_status(root, output=review.published, include_interim=partial)
    if review.published:
        record("workflow", "publication", run=str(root), revision=result["audit_revision"],
               report_state=result["report_state"], path=str(review.published),
               files=result.get("report_files", result.get("interim_files", [])))
    return result, bool(review.published)


def _publish_pass(root, review=None):
    if review is None:
        from .agent_review import AssistantReview

        review = AssistantReview(root)
    review.finish(partial=True, pass_report=True)
    result = saved_status(root, output=review.published)
    record("workflow", "pass_publication", run=str(root), revision=review.revision, state=result["state"],
           files=result["report_files"], continuation_available=result["continuation_available"])
    return result


def advance_audit(root: Path, *, progress=None, status: dict | None = None, collect: bool = True) -> dict:
    """Run eligible collection and publish a reviewed audit without another agent command."""
    from .continuation import resume

    status = status or saved_status(root)
    if not status["audit_settings"].get("managed_workflow"):
        return status
    if status["audit_settings"].get("staged_workflow") and status["state"] not in {"preview_ready", "busy"}:
        if status.get("pass_report") or (status["summary"].get("inventory_coverage") or {}).get("preview"):
            return status
        revision = status["audit_revision"]
        processed = (status["summary"].get("semantic_queue", 0) - status["review_remaining"]
                     + status["summary"].get("destination_search", {}).get("awaiting_assistant", 0)
                     - status["search_remaining"])
        outstanding = status["search_remaining"] + status["review_remaining"]
        second_pass_limit = max(MIN_SECOND_PASS_REVIEW_ITEMS, (outstanding + processed + 1) // 2)
        if (outstanding and not status["summary"].get("targeted_retry")
                and (revision > 1 or revision == 1 and processed < second_pass_limit)):
            return status | {"next_action": "review-next"}
        return _publish_pass(root)
    states = set()
    while True:
        action = status.get("next_action")
        record("workflow", "decision", run=str(root), revision=status["audit_revision"], state=status["state"],
               action=action, pending_work=status["pending_work"], deferred=status["deferred"],
               waiting=status.get("waiting"), search_remaining=status["search_remaining"],
               review_remaining=status["review_remaining"])
        if collect and status["state"] == "resume_required":
            fingerprint = (tuple(status["pending_work"].items()), status["deferred"]["ready_automatic"],
                           status["recovery_status"]["pending"], status["review_remaining"], status["search_remaining"],
                           status["summary"]["checked_destinations"])
            if fingerprint in states:
                return status
            states.add(fingerprint)
            before = status
            start = perf_counter()
            resume(root, automatic=True, progress=progress)
            status = saved_status(root)
            record("workflow", "collection_pass", run=str(root), revision=status["audit_revision"],
                   elapsed_seconds=round(perf_counter() - start, 3), deferred=status["deferred"])
            if status["audit_revision"] == before["audit_revision"]:
                return status
            continue
        if action != "review-finish":
            return status
        status, published = finish_review(root, partial=False)
        if published or status.get("next_action") != "resume":
            return status


def after_review_submission(root: Path, result: dict, *, review=None, compact=False, progress=None) -> dict:
    status = saved_status(root)
    if not status["audit_settings"].get("managed_workflow"):
        return result
    status = advance_audit(root, progress=progress, status=status)
    status = offer_review_batch(root, status, review=review, compact=compact,
                                limit=result.get("batch_limit", 6))
    if status.get("pass_report") or status["report_state"] == "final":
        return result | status | {"remaining": status["review_remaining"]}
    response = result | {
        "state": status["state"], "report_state": status["report_state"], "next_action": status.get("next_action"),
        "audit_revision": status["audit_revision"], "remaining": status["review_remaining"],
        "search_remaining": status["search_remaining"],
    }
    if packet := status.get("next_batch"):
        response["next_batch"] = packet
    return response


def offer_review_batch(root: Path, status: dict, *, review=None, compact=True, limit=6) -> dict:
    if status.get("next_action") != "review-next" or not status["audit_settings"].get("guided_review"):
        return status
    if review is None or review.revision != status["audit_revision"]:
        from .agent_review import AssistantReview
        review = AssistantReview(root)
    packet = review_batch_or_report(root, review, limit, compact=compact)
    if packet.get("pass_report") or packet.get("report_state") == "final":
        return packet
    if packet.get("items") or packet.get("search_items"):
        return status | {"next_action": "review-submit", "next_batch": packet}
    return saved_status(root)


def busy_status(root: Path) -> dict:
    return {"state": "busy", "report_state": "interim", "report_available": False,
            "next_action": "status", "poll_after_seconds": 2, "run_path": str(root)}


def status_before_submission(root: Path) -> dict:
    from .continuation import audit_lock

    with audit_lock(root):
        return saved_status(root)


def review_submission_recovery(root: Path, error: ValueError) -> dict:
    from .continuation import AuditBusy

    busy = isinstance(error, AuditBusy)
    try:
        status = busy_status(root) if busy else offer_review_batch(root, saved_status(root))
    except AuditBusy:
        status = busy_status(root)
    kind = "audit_busy" if busy else "stale_packet"
    rejected = {"kind": kind, "message": str(error)}
    record("workflow", "submission_recovery", run=str(root), kind=kind, error=str(error),
           action=status.get("next_action"), revision=status.get("audit_revision"),
           review_remaining=status.get("review_remaining"), search_remaining=status.get("search_remaining"))
    return status | {"submission_error": rejected}


def review_batch_or_report(root: Path, review, limit: int, *, compact=False) -> dict:
    packet = review.batch(limit, compact=compact)
    if review.guided and not (packet["remaining"] or packet.get("search_remaining")):
        staged = (review.manifest.get("options") or {}).get("staged_workflow")
        status = _publish_pass(root, review) if staged else advance_audit(root)
        if status.get("pass_report") or status["report_state"] == "final":
            return {"items": [], "remaining": 0} | status
    return packet


def saved_status(root: Path, *, output: Path | None = None, include_interim: bool = False) -> dict:
    root = root.resolve()
    output = output.resolve() if output is not None else None
    capture = completed_run(root)
    revision = capture.get("revision", 0)
    options = capture.get("options") or {}
    if output is None:
        pass_dir = pass_report_path(root, revision)
        if options.get("staged_workflow") and (pass_dir / "run.json").is_file():
            output = pass_dir
        reviewed = reviewed_path(root, revision=revision)
        if output is None and (reviewed / "run.json").is_file():
            published = completed_run(reviewed)
            published_summary = published["summary"]
            if can_write_report(published_summary) and published_summary.get("managed_report_state") != "interim":
                output = reviewed
    path = output or root
    manifest = capture if path == root else completed_run(path)
    summary = manifest["summary"]
    remaining = summary.get("semantic_queue", 0)
    search_remaining = summary.get("destination_search", {}).get("awaiting_assistant", 0)
    coverage = summary.get("inventory_coverage") or {}
    pending_work = summary.get("pending_work")
    hosts = summary.get("deferred_hosts")
    # Rebuild the outstanding queues when continuing a capture produced under the former citation rules.
    legacy_citations = (path == root and not can_write_report(summary)
                        and summary.get("classification_version", 0) < 8
                        and (summary.get("citation_alternatives") or summary.get("verified_copy_destinations")))
    if (legacy_citations or "deferred_timeout_destinations" not in summary
            or hosts is None or not {"articles", "links", "browser"}.issubset(pending_work or {})
            or pending_work["links"] < sum(group["count"] for group in hosts.values())):
        report = verified_report(path.resolve(), manifest)
        pending_work, hosts = pending_collection(report.get("article_queue") or [], report["destinations"],
                                                 summary.get("recovery", {}))
        summary = summary | {"checked_destinations": len(report["destinations"]) - pending_work["links"],
                             "pending_work": pending_work, "deferred_hosts": hosts,
                             "deferred_timeout_destinations": sum(group.get("timeouts", 0) for group in hosts.values())}
        summary.setdefault("browser_budget_used", sum(bool(d.get("browser")) for d in report["destinations"]))
        if legacy_citations:
            articles, sources = operator_waiting(report["articles"], report["destinations"], report["occurrences"])
            summary.update(waiting={"articles": len(articles), "sources": len(sources)})
            targets = assistant_search_targets(report["destinations"])
            search_remaining = len(targets) - len(load_assistant_search(root, revision, targets))
    deferred = deferred_status(hosts)
    retry_note = deferred_retry_note(deferred)
    recovery = recovery_status(summary)
    can_resume = any(resumable_collection(summary, pending_work, deferred).values()) or recovery["state"] == "ready"
    pass_report = bool(summary.get("pass_number"))
    report_available = pass_report or can_write_report(summary)
    incomplete = bool(summary.get("managed_report_state") == "interim" or any(pending_work.values())
                      or coverage.get("discovery_capped") or recovery["pending"])
    managed_final = report_available and summary.get("managed_report_state") == "final"
    if managed_final:
        can_resume = incomplete = False
    result = {"summary": summary, "report_available": report_available,
              "pending_work": dict.fromkeys(pending_work, 0) if managed_final else pending_work,
              "audit_revision": revision, "report_state": "final" if report_available and not incomplete else "interim",
              "audit_settings": {key: options[key] for key in (
                  "article_scope", "date_from", "date_to", "sections", "render_js", "adaptive_js",
                  "max_articles", "max_links", "max_browser", "max_recovery_requests", "max_recovery_bytes",
                  "managed_workflow", "guided_review", "staged_workflow",
              ) if key in options},
              "recovery_status": recovery,
              "deferred": deferred, "review_remaining": remaining, "search_remaining": search_remaining, "stop_notice": summary.get("stop_notice")}
    if retry_note:
        result["deferred_retry_note"] = retry_note
    if managed_final and deferred["total"]:
        result["follow_up_destinations"] = deferred["total"]
    if any((summary.get("waiting") or {}).values()):
        result["waiting"] = {**summary["waiting"], "path": str(path / "waiting"),
                             "retry": "On operator request, call audit_resume with retry_waiting=true."}
    if report_available:
        _, csv_name, summary_name = published_report_files(manifest)
        csv_path = str(path / csv_name)
        short = published_short_report_file(manifest)
        if short:
            result.update(short_report_path=str(path / short),
                          short_report_title=summary.get("short_report_title", "Link Cinderella audit results (short)"))
        result.update(report_path=csv_path, csv_path=csv_path,
                      report_title=summary.get("report_title", "Link Cinderella audit results"),
                      summary_path=str(path / summary_name),
                      summary_title=summary.get("summary_title", "Link Cinderella audit summary"),
                      report_delivery=REPORT_DELIVERY)
        continuation = pass_report and summary["continuation_available"]
        details = []
        if continuation:
            if remaining:
                details.append(f"{remaining:,} link occurrences need content comparison")
            if search_remaining:
                details.append(f"{search_remaining:,} URLs need public search")
            if count := pending_work["articles"]:
                details.append(f"{count:,} articles are queued")
            if count := pending_work["links"] - deferred["total"]:
                details.append(f"{count:,} URLs need an HTTP check")
            if count := pending_work["browser"]:
                details.append(f"{count:,} URLs need a browser check")
            if recovery["pending"]:
                details.append(f"{recovery['pending']:,} supplementary checks remain")
            waiting = summary.get("waiting") or {}
            if waiting.get("articles") or waiting.get("sources"):
                details.append("some pages timed out or had site restrictions")
            result.update(continuation_requires_operator_request=True, continuation_note=CONTINUATION_NOTE,
                          deferred=deferred | {"ready_automatic": 0, "automatic_retry_at": None})
        result = _report_bundle(
            path, manifest, summary_name, csv_name, short, retry_note, interim=incomplete,
            completion_note=summary.get("completion_note", "Audit completed.") if managed_final else "",
            remaining_notes="Remaining work includes " + ", ".join(details) + "." if details else "",
        ) | result
        if pass_report:
            return result | {"state": "pass_complete", "report_state": "pass_complete" if continuation else "final",
                             "pass_report": True, "pass_number": summary["pass_number"],
                             "continuation_available": continuation}
        if can_resume:
            return result | {"state": "resume_required", "next_action": "resume"}
        if incomplete:
            return result | {"state": "incomplete"}
        return result | {"state": "complete"}

    pending = accepted_verdicts_path(root, revision, options)
    saved = 0
    if path == root and remaining and pending.resolve() == pending:
        saved = sum(bool(re.fullmatch(r"(0|[1-9][0-9]*)\.json", file.name))
                    for file in pending.glob("*.json") if file.is_file() and not file.is_symlink())
    result["review_remaining"] = max(0, remaining - saved)
    search_folder = assistant_search_path(root, revision)
    if path == root and search_remaining and not legacy_citations and search_folder.resolve() == search_folder:
        searched = sum(bool(re.fullmatch(r"[0-9a-f]{64}\.json", file.name))
                       for file in search_folder.glob("*.json") if file.is_file() and not file.is_symlink())
        result["search_remaining"] = max(0, search_remaining - searched)
    if coverage.get("preview"):
        if pending_work["articles"]:
            result.update(state="preview_ready", next_action="resume")
        else:
            result.update(state="incomplete")
    elif options.get("staged_workflow"):
        needs_review = bool(revision and not summary.get("targeted_retry")
                            and (result["search_remaining"] or result["review_remaining"]))
        result.update(state="reviewing_pass" if needs_review else "ready_to_publish",
                      next_action="review-next" if needs_review else "review-finish")
        if revision and not include_interim:
            previous = pass_report_path(root, revision - 1)
            if (previous / "run.json").is_file():
                published = completed_run(previous)
                _, full, summary_file = published_report_files(published)
                result["previous_pass"] = _report_bundle(
                    previous, published, summary_file, full, published_short_report_file(published),
                    "", interim=True)
    elif can_resume and (not options.get("guided_review")
                         or unattempted_collection(summary, pending_work, deferred)
                         or not (result["search_remaining"] or result["review_remaining"])):
        result.update(state="resume_required", next_action="resume")
    elif result["search_remaining"]:
        result.update(state="awaiting_search", next_action="review-next")
    elif result["review_remaining"]:
        in_progress = saved or summary.get("semantic_usage", {}).get("reviewed")
        result.update(state="reviewing" if in_progress else "awaiting_review", next_action="review-next")
    else:
        result.update(state="ready_to_publish", next_action="review-finish")
    if COLLECTION_FILES[2] in manifest["protected_files"] and (
        include_interim or coverage.get("preview") or not options.get("staged_workflow")
    ):
        files = _local_report_files(path, (("coverage", "Interim coverage", COLLECTION_FILES[2]),
                                          ("collected_links", "Collected links (CSV)", COLLECTION_FILES[1])))
        if include_interim or not options.get("managed_workflow"):
            heading = (f"Interim export for pass {revision + 1}." if options.get("staged_workflow")
                       else "Interim audit results.")
            markdown = "\n\n".join(block for block in (heading, _work_note(result), retry_note,
                                                        _file_links(files), _support_footer()) if block)
            result = {"interim_markdown": markdown, "interim_files": files,
                      "project_support": _support(), "report_delivery": REPORT_DELIVERY} | result
        result.update(collection_path=str(path / COLLECTION_FILES[2]),
                      collection_csv_path=str(path / COLLECTION_FILES[1]))
    return result
