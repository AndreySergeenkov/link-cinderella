from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from time import perf_counter
from uuid import uuid4

from .agent_review import AssistantReview, ReviewBatchError
from .artifacts import existing_archive
from .audit_journal import record
from .report_output import format_size
from .run import (DEFAULT_BROWSER_WORKERS, DEFAULT_HTTP_WORKERS, MAX_BROWSER_WORKERS, MAX_HTTP_WORKERS,
                  Options, cleanup, review_saved, run)
from .semantic import DEFAULT_MODEL
from .continuation import AuditBusy, audit_lock, resume
from .recovery import megabytes
from .settings import BROWSER_ENV, PROJECT_SUPPORT_EMAIL, get_setting
from .workflow import (AUDIT_PURPOSE, STAGED_INTRO, advance_audit, after_review_submission, busy_status, finish_review,
                       installation_confirmation, offer_review_batch, review_batch_or_report,
                       review_submission_recovery, saved_status, status_before_submission)


def new_run_path(parent: Path) -> Path:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    return parent / f"audit-{stamp}-{uuid4().hex[:8]}"


def describe_run(path: Path, *, status: dict | None = None) -> str:
    status = status or saved_status(path)
    summary = status["summary"]
    coverage = summary.get("inventory_coverage") or {}
    queue = status.get("pending_work") or {}
    recovery = status["recovery_status"]
    groups = summary.get("access_groups", [])
    article_deferred = sum(g["articles_deferred"] for g in groups)
    access = (f"Article URLs deferred: {article_deferred}. The access details are in the audit data."
              if article_deferred else "")
    notice = summary.get("stop_notice")
    next_steps = ([notice["message"], *[f"- {action}" for action in notice["actions"]],
                   f"Remaining articles: {path / notice['remaining_urls_file']}"] if notice else [])
    if notice and notice.get("suggested_recovery_mb"):
        next_steps.append(f'To continue: link-cinderella resume "{path}" --max-recovery-mb {notice["suggested_recovery_mb"]}')
    if any(queue.values()):
        next_steps.append(f"Pending: {queue['articles']} articles, {queue['links']} URLs, and {queue['browser']} JavaScript checks.")
    deferred_queue = status.get("deferred") or {}
    if any((summary.get("waiting") or {}).values()):
        waiting_folder = (status.get("waiting") or {}).get("path") or path / "waiting"
        next_steps.append(f'Waiting articles and sources: {waiting_folder}. On request: '
                          f'link-cinderella resume "{path}" --retry-waiting')
    if deferred_queue.get("total"):
        if not status.get("report_markdown"):
            next_steps.append(status["deferred_retry_note"])
        next_steps.append(f'To retry just these URLs: link-cinderella resume "{path}" --deferred-only')
        if deferred_queue.get("retry_after"):
            next_steps.append(f'The next host pause ends at {deferred_queue["retry_after"]}.')
    if status.get("next_action") == "resume":
        next_steps.append(f'To resume from the saved state: link-cinderella resume "{path}" --automatic')
    if coverage.get("date_unknown"):
        next_steps.append(f"Articles excluded because their publication date could not be verified: {coverage['date_unknown']}.")
    if coverage.get("public_discovery"):
        next_steps.append("Site coverage reflects the available public sources.")
    if status.get("next_action") == "review-next" and (searching := status.get("search_remaining")):
        next_steps.append(f'Assistant web search is pending for {searching} URLs. '
                          f'Next command: link-cinderella review-next "{path}".')
    elif status.get("next_action") == "review-next" and (pending_review := status["review_remaining"]):
        next_steps.append(f'{pending_review} link occurrences need semantic review. '
                          f'Next command: link-cinderella review-next "{path}".')
    elif status["state"] == "ready_to_publish":
        next_steps.append(f'The audit data is ready to publish. Next command: link-cinderella review-finish "{path}".')
    if recovery["pending"]:
        next_steps.append(f"Supplementary checks pending: {recovery['pending']}. {recovery['message']}")
    if coverage.get("preview"):
        if not coverage["eligible"]:
            return "No eligible articles found. Provide an article list or a CMS export."
        if coverage.get("planned_sample"):
            next_steps.extend(["First articles in the inventory.", *coverage["planned_sample"]])
        return "\n".join([f"Found {coverage['eligible']} articles. Link checks are pending.",
                          *next_steps, *([f"Article inventory: {status['collection_path']}"] if status.get("collection_path") else [])])
    if final := status.get("report_markdown"):
        highlights = summary.get("report_highlights", [])
        details = (block for block in final.split("\n\n") if block not in highlights)
        output = "\n\n".join([*highlights, *details])
        if status["state"] in {"resume_required", "incomplete"}:
            output = "This report covers the work completed so far.\n\n" + output
    elif collection := status.get("collection_path"):
        output = f"Collected evidence: {collection}"
    else:
        output = f"The collected evidence is in {path}."
    cleanup_hint = ("To check what can be removed from the working archive, run "
                    f'`link-cinderella cleanup "{path}"`. Add `--yes` to remove it. '
                    "Cleanup keeps the report and evidence.")
    archive = summary.get("external_archive") or {"files": summary["archive_files"], "bytes": summary["archive_bytes"]}
    files = status.get("archive_files", archive["files"])
    size = status.get("archive_bytes", archive["bytes"])
    return "\n".join((
        *(("Audit in progress. Follow the next command to continue the same audit.",)
          if status.get("next_action") and status["report_state"] != "final" else ()),
        f"Articles discovered: {coverage.get('eligible', summary['articles_discovered'])}. "
        f"Queued for this run: {summary['articles_discovered']}. Link occurrences: {summary['occurrences']}.",
        f"Checked access to {summary['checked_destinations']} of {summary['unique_destinations']} URLs. "
        f"URLs with technical findings: {summary['destinations_with_findings']}.",
        output,
        *((access,) if access else ()),
        *next_steps,
        f"The working archive contains {files} files ({format_size(size)}) in {path / 'articles'}.",
        *([cleanup_hint] if final else []),
    ))


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(prog="link-cinderella", description=AUDIT_PURPOSE)
    commands = root.add_subparsers(dest="action", required=True)
    scan = commands.add_parser("scan", help="collect articles and link evidence for semantic review")
    scan.add_argument("--site", default="", metavar="DOMAIN", help="site to discover sitemaps, feeds, or a public API")
    scan.add_argument("--url", action="append", default=[], help="exact article URL. Repeat for multiple URLs")
    scan.add_argument("--input", action="append", default=[], type=Path,
                      help="input file or folder in TXT, CSV, XML/WXR, HTML, ZIP of HTML, XLSX, JSON, or JSONL format")
    scan.add_argument("--archive-base", default="", metavar="URL", help="site or section URL for resolving relative links in the export")
    scan.add_argument("--sitemap", action="append", default=[], help="XML sitemap or RSS/Atom feed URL")
    scan.add_argument("--section", action="append", default=[], help="limit articles to a section or archive page")
    scan.add_argument("--date-from", default="", metavar="YYYY-MM-DD", help="first publication date to include")
    scan.add_argument("--date-to", default="", metavar="YYYY-MM-DD", help="last publication date to include")
    scan.add_argument("--preview", action="store_true", help="save the article list. Start link checks with resume")
    scan.add_argument("--wp-api", default="", help="public WordPress REST API, wp-json root, or posts endpoint")
    scan.add_argument("--source-run", action="append", default=[], type=Path, help="completed run with saved article copies")
    scan.add_argument("--reuse-run", type=Path, help="reparse links using saved HTML, DOM, and verdicts. Fetch missing content only")
    scan.add_argument("--max-recovery-requests", type=int, help="recovery request cap. The default depends on the queue size. Use 0 to turn off network recovery")
    scan.add_argument("--max-recovery-mb", type=float, help="total recovery data limit in MB")
    scan.add_argument("--recovery-cache", type=Path, help="shared cache of snapshot locations")
    scan.add_argument("--article-scope", type=int, help="check the first N eligible articles only")
    scan.add_argument("--max-articles", type=int, default=Options.max_articles, help="article processing limit for the first pass, defaults to %(default)s")
    scan.add_argument("--max-links", type=int, default=Options.max_links, help="maximum unique destinations, defaults to %(default)s")
    scan.add_argument("--http-workers", type=int, default=DEFAULT_HTTP_WORKERS, metavar=f"1-{MAX_HTTP_WORKERS}",
                      help="HTTP workers for independent hosts. Use 1 for sequential checks")
    scan.add_argument("--output", type=Path, help="new folder for results, evidence, and the working archive")
    scan.add_argument("--json", action="store_true", help="return the audit state and its next action as JSON")
    scan.add_argument("--render-js", action=argparse.BooleanOptionalAction, default=None,
                      help="check HTML destinations after JavaScript runs (enabled by default with --for-assistant)")
    scan.add_argument("--max-browser", type=int, default=Options.max_browser, help="maximum URLs for browser checks")
    scan.add_argument("--browser-workers", type=int, default=DEFAULT_BROWSER_WORKERS, metavar=f"1-{MAX_BROWSER_WORKERS}",
                      help="concurrent browser checks. Use 1 to wait for each check before continuing")
    scan.add_argument("--browser-executable", help="path to an installed Chromium, Chrome, or Edge browser")
    scan.add_argument("--adaptive-js", action="store_true", help="enable browser rendering selectively based on the HTML response")
    scan.add_argument("--find-recent-destinations", action=argparse.BooleanOptionalAction, default=False,
                      help="look for recent archived copies of unresolved destinations")
    scan.add_argument("--find-citation-alternatives", dest="find_destination_search",
                      action=argparse.BooleanOptionalAction, default=Options.find_destination_search,
                      help="look up publication identifiers in Crossref and verify full texts in PubMed Central")
    scan.add_argument("--find-destination-search", dest="find_destination_search",
                      action=argparse.BooleanOptionalAction, default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    scan.add_argument("--assistant-search", action=argparse.BooleanOptionalAction, default=Options.assistant_search,
                      help="queue unresolved public source URLs for the assistant's web search (default: enabled)")
    scan.add_argument("--find-public-redirects", action="store_true",
                      help="find existing redirect records in the public urlscan index")
    scan.add_argument("--find-archived-redirects", action=argparse.BooleanOptionalAction, default=False,
                      help="find archived HTTP redirects for unresolved public URLs")
    scan.add_argument("--find-destination-history", action="store_true",
                      help="look for snapshots of unresolved destinations near article publication dates")
    scan.add_argument("--checkpoint-dir", type=Path, help="HTTP and DOM checkpoint folder for rerunning the same job")
    review_mode = scan.add_mutually_exclusive_group()
    review_mode.add_argument("--semantic", action="store_true", help="review citations against their destinations using OpenRouter")
    review_mode.add_argument("--for-assistant", action="store_true", help="return the next review packet as JSON for the assistant")
    scan.add_argument("--model", default=DEFAULT_MODEL, help="OpenRouter model ID")
    scan.add_argument("--model-budget", type=float, default=Options.model_budget, help="semantic review budget in USD")
    continuation = commands.add_parser("resume", help="resume a saved audit with higher limits")
    continuation.add_argument("run", type=Path)
    continuation.add_argument("--automatic", action="store_true",
                              help="return the published report for a staged audit, or continue an older audit within its limits")
    continuation.add_argument("--deferred-only", action="store_true", help="retry only deferred destination URLs whose host pause has ended")
    continuation.add_argument("--retry-waiting", action="store_true", help="retry the operator's saved article and source queues")
    continuation.add_argument("--article-wait-seconds", type=int, help="per-article time for this waiting-list retry")
    continuation.add_argument("--max-recovery-mb", type=float, help="new total data limit in MB, including data already retrieved")
    continuation.add_argument("--max-recovery-requests", type=int, help="new total request limit")
    continuation.add_argument("--max-articles", type=int, help="new total article limit")
    continuation.add_argument("--max-links", type=int, help="new total unique destination limit")
    continuation.add_argument("--max-browser", type=int, help="new total browser check limit")
    continuation.add_argument("--json", action="store_true", help="return the next action and any ready packet")
    review = commands.add_parser("review-saved", help="review previously collected pages")
    review.add_argument("run", type=Path)
    review.add_argument("--output", type=Path)
    review.add_argument("--model", default=DEFAULT_MODEL)
    review.add_argument("--model-budget", type=float, default=0.2)
    review.add_argument("--destination-evidence", action="append", type=Path, default=[],
                        help="destination evidence bundle from a source you trust")
    review.add_argument("--previous-destination-evidence", action="append", type=Path, default=[],
                        help="dated response bundle for historical comparison")
    review.add_argument("--source-run", action="append", type=Path, default=[],
                        help="saved run to look up previous responses for the same links")
    review.add_argument("--find-destination-history", action="store_true",
                        help="find historical snapshots of unresolved destinations within the shared budget")
    review.add_argument("--find-recent-destinations", action="store_true",
                        help="add recent archived destination copies within the shared budget")
    review.add_argument("--find-citation-alternatives", dest="find_destination_search", action="store_true",
                        help="use saved citations to look up publication identifiers and verify public full texts in PMC")
    review.add_argument("--find-destination-search", dest="find_destination_search", action="store_true",
                        default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    review.add_argument("--assistant-search", action="store_true", help="prepare exact URLs for assistant web search")
    review.add_argument("--find-public-redirects", action="store_true",
                        help="check existing public urlscan records for unresolved destinations")
    review.add_argument("--find-archived-redirects", action="store_true",
                        help="find archived HTTP redirects in Wayback Machine and Common Crawl")
    review.add_argument("--reparse-articles", action="store_true",
                        help="extract links again from saved articles for later collection")
    saved_mode = review.add_mutually_exclusive_group()
    saved_mode.add_argument("--validate-only", action="store_true", help="revalidate existing verdicts locally")
    saved_mode.add_argument("--for-assistant", action="store_true", help="prepare saved pages for chat review")
    saved_mode.add_argument("--semantic", action="store_true", help="run the saved review using OpenRouter")
    collect = commands.add_parser("collect-destinations", help="save responses and rendered DOM for individual public URLs")
    collect.add_argument("--url", action="append", default=[])
    collect.add_argument("--input", type=Path, help="list of URLs, one per line")
    collect.add_argument("--output", type=Path, required=True)
    collect.add_argument("--render-js", action="store_true")
    collect.add_argument("--browser-executable")
    collect.add_argument("--max-requests", type=int, default=80)
    collect.add_argument("--max-recovery-mb", type=float, default=20)
    batch = commands.add_parser("review-next", help="get the next batch for semantic review")
    batch.add_argument("run", type=Path)
    batch.add_argument("--limit", type=int, default=6)
    batch.add_argument("--compact", action="store_true", help="show shared destination excerpts once per batch")
    evidence = commands.add_parser('review-evidence', help='read additional saved excerpts or HTML locally')
    evidence.add_argument('run', type=Path)
    evidence.add_argument('id', type=int)
    evidence.add_argument('--surface', default='destination', choices=['article','destination','article_html','destination_html'])
    evidence.add_argument('--query', default='')
    evidence.add_argument('--offset', type=int, default=0)
    evidence.add_argument('--limit', type=int, default=6)
    history = commands.add_parser('review-history', help='get historical destination context close to the publication date')
    history.add_argument('run', type=Path)
    history.add_argument('id', type=int)
    submit = commands.add_parser("review-submit", help="save assistant verdicts from JSON")
    submit.add_argument("run", type=Path)
    submit.add_argument("file", nargs="?", type=Path, help="JSON file. Omit to read from stdin")
    finish = commands.add_parser("review-finish", help="publish the final report after semantic review")
    finish.add_argument("run", type=Path)
    finish.add_argument("--partial", action="store_true", help=argparse.SUPPRESS)
    interim = commands.add_parser("review-interim", help="export interim results when the operator requests them")
    interim.add_argument("run", type=Path)
    status = commands.add_parser("status", help="show the audit stage, next step, and archive size")
    status.add_argument("run", type=Path)
    status.add_argument("--json", action="store_true", help="return the current audit state and next action as JSON")
    commands.add_parser("installation-info", help="show the installation confirmation and optional support link")
    clean = commands.add_parser("cleanup", help="inspect or remove working article copies")
    clean.add_argument("run", type=Path)
    clean.add_argument("--yes", action="store_true", help="confirm removal of working copies")
    return root


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    started = perf_counter()
    record("cli", "call", command=args.action, arguments=sys.argv[1:] if argv is None else argv)

    def emit(text, *, file=None, flush=False):
        record("cli", "output", command=args.action, stream="stderr" if file is sys.stderr else "stdout", text=text)
        print(text, file=file, flush=flush)

    def progress(text):
        emit(text, file=sys.stderr, flush=True)

    def emit_json(result):
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8")
        emit(json.dumps(result, ensure_ascii=False))

    try:
        if args.action == "installation-info":
            emit(installation_confirmation()["installation_markdown"])
            return 0
        if args.action == "scan":
            path = (args.output or new_run_path(Path.cwd() / "runs")).resolve()
            options = Options.from_interface(vars(args), urls=args.url, inputs=args.input, maps=args.sitemap,
                                             sections=args.section, source_runs=args.source_run,
                                             render_js=args.for_assistant if args.render_js is None else args.render_js,
                                             managed_workflow=True, guided_review=True, require_review_receipts=True,
                                             staged_workflow=not args.semantic)
            if options.staged_workflow and not args.preview:
                progress(STAGED_INTRO)
            summary = run(path, options, progress=progress)
            status = advance_audit(path, progress=progress)
            if args.for_assistant or args.json:
                emit_json({"run_path": str(path), **offer_review_batch(path, status)})
            else:
                emit(describe_run(path, status=status))
            found = (summary.get("inventory_coverage") or {}).get("eligible", 0)
            return 0 if args.preview or status["report_state"] == "final" or summary["archive_articles"] or (
                status.get("pass_report") and found) else 2
        if args.action == "collect-destinations":
            from .destination_evidence import collect_bundle
            from .setup_client import installed_browser
            urls = args.url
            if args.input:
                urls += [line.strip() for line in args.input.read_text(encoding="utf-8-sig").splitlines() if line.strip()]
            executable = args.browser_executable or get_setting(BROWSER_ENV)
            if args.render_js and not executable:
                browser = installed_browser()
                executable = str(browser) if browser else None
            bundle = collect_bundle(args.output, urls, render_js=args.render_js,
                                    browser_executable=executable, max_requests=args.max_requests,
                                    max_bytes=megabytes(args.max_recovery_mb),
                                    progress=progress)
            emit(f"Bundle: {args.output.resolve() / 'destinations.json'}\n"
                  f"URLs: {len(bundle['observations'])}. HTTP requests: {bundle['requests']}. "
                  f"Downloaded: {format_size(bundle['received_bytes'])}.")
            return 0
        path = args.run.resolve()
        if args.action == 'review-history':
            from .history import collect_history
            emit(json.dumps(collect_history(path, args.id), ensure_ascii=False))
            return 0
        if args.action == "resume":
            resume(path, max_recovery_bytes=megabytes(args.max_recovery_mb),
                             max_recovery_requests=args.max_recovery_requests,
                             max_articles=args.max_articles, max_links=args.max_links, max_browser=args.max_browser,
                             automatic=args.automatic, deferred_only=args.deferred_only, retry_waiting=args.retry_waiting,
                             article_wait_seconds=args.article_wait_seconds,
                             progress=progress)
            status = advance_audit(path, progress=progress, collect=not (args.deferred_only or args.retry_waiting))
            if args.json:
                emit_json({"run_path": str(path), **offer_review_batch(path, status)})
            else:
                emit(describe_run(path, status=status))
            return 0
        if args.action in {"review-next", "review-submit", "review-finish", "review-interim", 'review-evidence'}:
            if hasattr(sys.stdout, "reconfigure"):
                sys.stdout.reconfigure(encoding="utf-8")
            if args.action == "review-interim":
                result, _ = finish_review(path, partial=True)
            elif args.action == "review-finish":
                if args.partial and saved_status(path)["audit_settings"].get("guided_review"):
                    raise ValueError("Use review-interim when the operator requests an interim export.")
                status = None if args.partial else advance_audit(path, progress=progress)
                if status and (status.get("pass_report") or status["report_state"] == "final"):
                    result, published = status, True
                else:
                    result, published = finish_review(path, partial=args.partial)
                files, size = existing_archive(path)
                result.update(archive_files=len(files), archive_bytes=size, archive_size=format_size(size), archive_run=str(path))
            elif args.action == "review-next":
                status = advance_audit(path, progress=progress)
                if status.get("pass_report") or status["report_available"] and status["report_state"] == "final":
                    result = {"items": [], "remaining": 0} | status
                elif status.get("next_action") != "review-next" and status["audit_settings"].get("guided_review"):
                    result = status
                else:
                    result = review_batch_or_report(path, AssistantReview(path), args.limit, compact=args.compact)
                    if result.get("items") or result.get("search_items"):
                        result.update(next_action="review-submit", report_state="interim")
            elif args.action == 'review-evidence':
                result = AssistantReview(path).evidence(args.id, args.surface, args.query, args.offset, args.limit)
            else:
                status = status_before_submission(path)
                if status.get("pass_report") or status["report_state"] == "final" and status["audit_settings"].get("guided_review"):
                    result = status | {"remaining": status["review_remaining"]}
                else:
                    review = AssistantReview(path)
                    data = (args.file.read_text(encoding="utf-8-sig") if args.file
                            else sys.stdin.buffer.read().decode("utf-8-sig"))
                    try:
                        payload = json.loads(data)
                        record("cli", "submission", command=args.action, run=str(path), payload=payload)
                        batch_id = payload.get("batch_id") if isinstance(payload, dict) else None
                        if isinstance(payload, dict) and "search_results" in payload:
                            result = review.submit_search(payload["search_results"], batch_id=batch_id)
                        else:
                            verdicts = payload.get("verdicts") if isinstance(payload, dict) else payload
                            result = review.submit(verdicts, batch_id=batch_id)
                        result = after_review_submission(path, result, review=review, compact=True, progress=progress)
                    except (AuditBusy, ReviewBatchError) as exc:
                        result = review_submission_recovery(path, exc)
            emit_json({"run_path": str(path), **result})
            if args.action == "review-finish" and not published:
                return 2
            return 0
        if args.action == "review-saved":
            out = (args.output or new_run_path(path.parent)).resolve()
            review_saved(path, out, model=args.model, budget=args.model_budget, validation_only=args.validate_only,
                                   capture_for_review=not (args.semantic or args.validate_only),
                                   destination_bundles=tuple(args.destination_evidence),
                                   previous_bundles=tuple(args.previous_destination_evidence),
                                   source_runs=tuple(args.source_run),
                                   find_destination_history=args.find_destination_history,
                                   reparse_articles=args.reparse_articles, find_recent_destinations=args.find_recent_destinations,
                                   find_destination_search=args.find_destination_search, assistant_search=args.assistant_search,
                                   find_public_redirects=args.find_public_redirects,
                                   find_archived_redirects=args.find_archived_redirects,
                                   progress=progress)
            emit(describe_run(out))
            return 0
        if args.action == "status":
            marker = json.loads((path / "run.json").read_text(encoding="utf-8"))
            if marker.get("state") == "updating":
                with audit_lock(path):
                    marker = json.loads((path / "run.json").read_text(encoding="utf-8"))
                if marker.get("state") == "updating":
                    emit_json(busy_status(path) | {"state": "interrupted", "next_action": "resume"})
                    return 0
            if marker.get("state") == "running":
                emit_json({"state": "collecting", "report_state": "interim", "report_available": False,
                           "run_path": str(path),
                           "message": "Wait for the scan command to return. Restart an interrupted initial scan "
                                      "with the same inputs and checkpoint."})
                return 0
            status = saved_status(path)
            paths, size = existing_archive(path)
            status.update(archive_files=len(paths), archive_bytes=size, archive_run=str(path))
            if args.json:
                emit_json({"run_path": str(path), **offer_review_batch(path, status)})
            else:
                emit(describe_run(path, status=status))
            return 0
        result = cleanup(path, confirmed=args.yes)
        if args.yes:
            emit(f"Working files removed: {result['deleted_files']}. "
                  f"Space freed: {format_size(result['released_bytes'])}. "
                  "Reports and evidence are still available.")
        else:
            emit(f"Working archive: {result['archive_files']} files, {format_size(result['archive_bytes'])}. "
                  f"To remove it, run `link-cinderella cleanup \"{path}\" --yes`.")
        return 0
    except AuditBusy as exc:
        emit_json(review_submission_recovery(path, exc))
        return 0
    except (ValueError, OSError) as exc:
        emit(f"Error: {exc}", file=sys.stderr)
        emit(f"Link Cinderella support — {PROJECT_SUPPORT_EMAIL}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        emit("The audit was interrupted. Its run folder is marked incomplete.", file=sys.stderr)
        return 130
    finally:
        record("cli", "elapsed", command=args.action, elapsed_seconds=round(perf_counter() - started, 3))
