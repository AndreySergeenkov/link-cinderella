from __future__ import annotations

import json
import os
import re
import shutil
import time
from contextlib import contextmanager
from dataclasses import fields
from pathlib import Path
from threading import TIMEOUT_MAX
from urllib.parse import urlsplit
from uuid import uuid4

from .artifacts import (OUTPUT_FILES, RUN_FORMAT, WAITING_FILES, can_write_report, completed_run, existing_archive, file_record as _record, pass_report_path,
                        is_reparse as _is_reparse, verified_report, write_json as _json)
from .destination_search import apply_assistant_search, assistant_search_targets, load_assistant_search
from .discovery import INVENTORY_LIMIT
from .net import checked_at
from .recovery import (default_recovery_bytes, default_recovery_requests, deferred_status, destination_pending, operator_waiting,
                       pending_collection, ready_deferred_urls, recovery_queue, recovery_status, resumable_collection)
from .run import MAX_BROWSER_CHECKS, MAX_DESTINATIONS, Options, run
from .settings import BROWSER_ENV, get_setting


class AuditBusy(ValueError):
    """A concurrent operation holds the audit lock."""


@contextmanager
def audit_lock(root: Path):
    path = root.resolve() / ".continuation.lock"
    if path.exists() and (path.resolve() != path or _is_reparse(path)):
        raise ValueError("Invalid audit lock file")
    with path.open("a+b") as handle:
        if path.stat().st_size == 0:
            handle.write(b"0")
            handle.flush()
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise AuditBusy("Another operation is updating this audit.") from exc
        try:
            yield
        finally:
            handle.seek(0)
            if os.name == "nt":
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def reviewed_path(root: Path, *, revision: int | None = None) -> Path:
    if revision is None:
        revision = completed_run(root).get("revision", 0)
    return root / (f"reviewed-{revision}" if revision else "reviewed")


def _copy_checked(source: Path, destination: Path, expected: dict) -> None:
    if source.resolve() != source or _is_reparse(source) or _record(source) != expected:
        raise ValueError(f"The saved file changed or is unavailable: {source.name}")
    # Publishing replaces report paths atomically, so hard links preserve the prior revision.
    try:
        os.link(source, destination)
    except OSError:
        shutil.copyfile(source, destination)
    if _record(destination) != expected:
        raise ValueError(f"The saved file changed during copying: {source.name}")


def stage_saved(out: Path, seed: dict) -> dict:
    source, proof = seed["source"], seed["proof"]
    archive_files = {}
    for file in existing_archive(source)[0]:
        expected = seed["manifest"]["archive_files"][file.name]
        _copy_checked(file, out / "articles" / file.name, expected)
        archive_files[file.name] = expected
    original = {a["url"]: a for a in verified_report(source, seed["manifest"])["articles"]}
    for article in seed["report"]["articles"]:
        filename = original[article["url"]].get("archive_file", "")
        article["archive_file"] = filename if filename in archive_files else ""
    for name, expected in seed["proof_manifest"]["protected_files"].items():
        if re.fullmatch(r"evidence/(?:[a-f0-9]{64}\.(?:response|dom)\.gz|history-[a-f0-9]{64}\.json)", name):
            _copy_checked(proof / name, out / name, expected)
    return archive_files


def _preserve_reviews(source: Path, report: dict) -> None:
    from .semantic import completed_semantic_verdict, validate_verdict

    if (report["summary"].get("inventory_coverage") or {}).get("preview"):
        return
    if report["summary"].get("semantic_enabled"):
        for reference in report["occurrences"]:
            if completed_semantic_verdict(reference.get("semantic", {})):
                reference["review_complete"] = True
                reference.pop("review_pending", None)
            else:
                reference.pop("review_complete", None)
        if can_write_report(report["summary"]):
            return
    from .agent_review import AssistantReview

    review = AssistantReview(source)
    for index in review.items:
        raw = review.accepted_verdict(index)
        if raw is None:
            continue
        item = review.items[index]
        from .review_pass import attach_second_pass
        attach_second_pass(item, review._second_record(index))
        review._ensure_extra(index, raw)
        verdict = validate_verdict(item, raw, "chat-assistant")
        if not verdict.get("evidence_error"):
            report["occurrences"][index].update(semantic=verdict, review_complete=True)


def _save_previous_output(root: Path, previous: dict, current: dict) -> dict:
    history = root / f"previous-output-{previous.get('revision', 0)}"
    obsolete = {name: previous["protected_files"][name] for name in OUTPUT_FILES
                if name in previous["protected_files"] and name not in current["protected_files"]}
    if not obsolete:
        return {}
    if history.resolve() != history:
        raise ValueError("Invalid directory for prior results")
    for name, expected in previous["protected_files"].items():
        target = history / name
        if target.resolve() != target or not target.is_relative_to(history):
            raise ValueError("Invalid path for prior results")
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            if _record(target) != expected:
                raise ValueError("Prior results have changed")
        else:
            _copy_checked(root / name, target, expected)
    return obsolete


def _publish(root: Path, stage: Path) -> dict:
    if (stage.resolve().parent != root or _is_reparse(stage)
            or not re.fullmatch(r"\.(?:resume-[0-9a-f]{12}|continuation-[0-9a-f]{32})", stage.name)):
        raise ValueError("Invalid saved continuation path")
    manifest = completed_run(stage)
    transition = json.loads((root / "run.json").read_text(encoding="utf-8"))
    history = root / f"previous-output-{manifest['revision'] - 1}"
    for name, expected in transition.get("obsolete_outputs", {}).items():
        backup = history / name
        if (name not in OUTPUT_FILES or name in manifest["protected_files"] or backup.resolve() != backup
                or not backup.is_file() or _record(backup) != expected):
            raise ValueError("Could not verify the saved prior results")
        old = root / name
        if old.exists():
            if old.resolve() != old or _record(old) != expected:
                raise ValueError("Prior results have changed")
            old.unlink()
    names = {**manifest["protected_files"],
             **{f"articles/{name}": record for name, record in manifest["archive_files"].items()}}
    for name, expected in names.items():
        if not (name in OUTPUT_FILES | {"unread-articles.txt", *WAITING_FILES}
                or re.fullmatch(r"articles/[a-f0-9]{64}\.html\.gz", name)
                or re.fullmatch(r"evidence/(?:[a-f0-9]{64}\.(?:json|(?:response|dom)\.gz)|history-[a-f0-9]{64}\.json|article-recovery\.json)", name)):
            raise ValueError("Invalid continuation file")
        source, target = stage / name, root / name
        if source.resolve() != source or _is_reparse(source) or _record(source) != expected:
            raise ValueError(f"Damaged continuation file: {name}")
        target.parent.mkdir(exist_ok=True)
        if target.resolve() != target:
            raise ValueError("The result path points to a filesystem link")
        if target.exists() and _record(target) == expected:
            continue
        if target.exists() and name.endswith(".gz"):
            raise ValueError(f"Saved evidence has changed: {name}")
        temporary = target.with_name(f".{uuid4().hex}.writing")
        try:
            shutil.copyfile(source, temporary)
            temporary.replace(target)
        finally:
            temporary.unlink(missing_ok=True)
    _json(root / "run.json", manifest)
    # Only the generated staging directory inside this audit is removed.
    assert stage.resolve().parent == root
    shutil.rmtree(stage)
    return manifest["summary"]


def resume(source: Path, *, max_recovery_bytes: int | None = None,
           max_recovery_requests: int | None = None, max_articles: int | None = None,
           max_links: int | None = None, max_browser: int | None = None, fetcher=None, recovery_fetcher=None,
           renderer=None, progress=None, automatic: bool | None = False, deferred_only: bool = False, retry_waiting: bool = False,
           article_wait_seconds: int | None = None) -> dict:
    if article_wait_seconds is not None and (not retry_waiting or type(article_wait_seconds) is not int
                                              or not 1 <= article_wait_seconds <= TIMEOUT_MAX):
        raise ValueError("Provide positive whole seconds for an operator-requested waiting-list retry")
    explicit_recovery_limits = max_recovery_bytes is not None or max_recovery_requests is not None
    source = source.resolve()
    with audit_lock(source):
        current = json.loads((source / "run.json").read_text(encoding="utf-8"))
        if current.get("state") == "updating":
            return _publish(source, source / current["continuation_stage"])
        manifest = completed_run(source)
        settings = manifest.get("options") or {}
        revision = manifest.get("revision", 0)
        staged = settings.get("staged_workflow")
        preview = (manifest["summary"].get("inventory_coverage") or {}).get("preview")
        if staged and not preview:
            published = (pass_report_path(source, revision) / "run.json").is_file()
            # A staged audit stops at publication. An automatic request serves the saved state.
            if automatic or not published:
                return manifest["summary"]
        if automatic is None:
            automatic = not staged
        automatic = automatic and not (staged or explicit_recovery_limits)
        expand_recovery = (not automatic and not deferred_only and not retry_waiting and not explicit_recovery_limits
                           and (not staged or settings.get("max_recovery_requests") is None))
        if manifest["summary"].get("review_workflow_verified") is False:
            raise ValueError("This report contains an external review. Resume the original saved audit.")
        proof = pass_report_path(source, revision) if staged else reviewed_path(source, revision=revision)
        manifests = {source: manifest}
        if (proof / "run.json").is_file():
            candidate = completed_run(proof)
            if candidate["summary"].get("review_workflow_verified") is not False:
                manifests[proof] = candidate
            else:
                proof = source
        else:
            proof = source
        proof_manifest = manifests[proof]
        for folder, checked_manifest in manifests.items():
            for name, expected in checked_manifest["protected_files"].items():
                file = folder / name
                if file.resolve() != file or _is_reparse(file) or _record(file) != expected:
                    raise ValueError(f"The report or evidence has changed: {name}")
        report = verified_report(proof, proof_manifest)
        targets = assistant_search_targets(report["destinations"])
        apply_assistant_search(report["destinations"], load_assistant_search(source, manifest.get("revision", 0), targets))
        prior = report["summary"].get("recovery", {})
        old_notice = report["summary"].get("stop_notice") or {}
        reason = old_notice.get("reason") or prior.get("stop_reason")
        pending, pending_review, recovery_counts = recovery_queue(
            report["articles"], report["destinations"], report["occurrences"], prior)
        recovery_work = recovery_status(report["summary"] | {"pending_recovery": recovery_counts})
        work, hosts = pending_collection(report.get("article_queue") or [], report["destinations"], prior)
        counts = report["summary"]
        counts["checked_destinations"] = len(report["destinations"]) - work["links"]
        counts.setdefault("browser_budget_used", sum(bool(d.get("browser")) for d in report["destinations"]))
        now = time.time()
        ready_deferred = ready_deferred_urls(report["destinations"], hosts, now, operator_requested=deferred_only)
        queued = resumable_collection(counts, work, deferred_status(hosts, now=now), deferred_only=deferred_only)
        recovery_pending = bool(recovery_counts)
        if retry_waiting or staged and not deferred_only:
            article_urls, source_urls = operator_waiting(report["articles"], report["destinations"], report["occurrences"])
            article_urls = set(article_urls)

            def available(record, url):
                host = record.get("paused_host") or urlsplit(record.get("final_url") or record.get("live_url") or url).hostname
                until = max(record.get("pause_until") or 0, (prior.get("rate_limits", {}).get(host) or {}).get("until") or 0)
                return until <= now and (host not in hosts or hosts[host]["until"] <= now)

            waiting_articles = [a for a in report["articles"] if a["url"] in article_urls and available(a, a["url"])]
            requested = set(source_urls)
            waiting_urls = {d["requested_url"] for d in report["destinations"]
                            if d["requested_url"] in requested and available(d, d["requested_url"])}
            pending = waiting_articles if retry_waiting else pending + waiting_articles
            ready_deferred = waiting_urls if retry_waiting else ready_deferred | waiting_urls
        if retry_waiting:
            if not (pending or ready_deferred):
                return counts
            pending_review, recovery_pending = [], False
            queued = {"articles": 0, "links": sum(d["requested_url"] in ready_deferred and destination_pending(d)
                                                   for d in report["destinations"]), "browser": 0}
        elif deferred_only:
            pending, pending_review, recovery_pending = [], [], False
        collection_pending = any(queued.values()) or bool(staged and (ready_deferred or pending))
        review_pending = staged and not (deferred_only or retry_waiting) and bool(
            counts.get("semantic_queue") or assistant_search_targets(report["destinations"]))
        deferred_lookups = staged and not (deferred_only or retry_waiting) and counts.get("pass_lookups_pending")
        if staged and recovery_work["state"] in {"disabled", "paused"} and not pending:
            recovery_pending = False
        if automatic and not retry_waiting and recovery_work["state"] != "ready":
            recovery_pending = False
            pending = []
            pending_review = []
        if deferred_only and not retry_waiting and not collection_pending:
            return report["summary"]
        if not (retry_waiting or recovery_pending or collection_pending or review_pending or deferred_lookups):
            files, size = existing_archive(source)
            filenames = {file.name for file in files}
            capture = report if proof == source else verified_report(source, manifest)
            return manifest["summary"] | {"archive_files": len(files), "archive_bytes": size,
                                          "archive_articles": sum(a.get("archive_file") in filenames for a in capture["articles"])}
        if recovery_counts.keys() & {"archives", "redirects", "destinations"} and not pending:
            reason = prior.get("stop_reason")
        article_count = len(report["articles"])
        old_bytes = prior.get("byte_limit", default_recovery_bytes(article_count))
        old_requests = prior.get("request_limit", default_recovery_requests(article_count))
        used_bytes = prior.get("bytes", 0)
        used_requests = max(prior.get("requests", 0), prior.get("fetch_calls", 0))
        previously_automatic_bytes = "max_recovery_bytes" in settings and settings["max_recovery_bytes"] is None
        default_bytes = prior.get("automatic_byte_budget", previously_automatic_bytes)
        keep_automatic_bytes = max_recovery_bytes is None and default_bytes
        keep_automatic_requests = max_recovery_requests is None and prior.get("automatic_budget", False)
        validate_bytes = not automatic or max_recovery_bytes is not None
        validate_requests = not automatic or max_recovery_requests is not None
        if max_recovery_bytes is None:
            exhausted = expand_recovery and recovery_pending and (reason == "byte_limit" or used_bytes >= old_bytes)
            max_recovery_bytes = old_bytes if automatic else max(old_bytes * 2 if exhausted else old_bytes, used_bytes)
            keep_automatic_bytes = keep_automatic_bytes and not exhausted
        if max_recovery_requests is None:
            exhausted = expand_recovery and recovery_pending and (
                reason == "request_limit" or used_requests >= old_requests)
            max_recovery_requests = old_requests
            if exhausted:
                # Allow for a lookup and an evidence fetch per queued check in the next pass.
                queued_requests = 2 * sum(recovery_counts.values())
                max_recovery_requests = min(100_000, max(old_requests * 2, used_requests + queued_requests))
                keep_automatic_requests = False
        if validate_bytes and (max_recovery_bytes < used_bytes
                or not retry_waiting and reason == "byte_limit" and pending and max_recovery_bytes == used_bytes):
            raise ValueError("The new data limit must cover the data already retrieved")
        if validate_requests and (max_recovery_requests < used_requests
                or not retry_waiting and reason == "request_limit" and pending and max_recovery_requests == used_requests):
            raise ValueError("The new request limit must cover requests already made")
        valid = {field.name for field in fields(Options)}
        options = Options(**{key: value for key, value in settings.items() if key in valid})
        if "assistant_search" not in settings:
            options.assistant_search = bool(report["summary"].get("destination_search", {}).get("awaiting_assistant"))
        if "find_destination_history" not in settings:
            options.find_destination_history = bool(report["summary"].get("destination_history", {}).get("pending"))
        options.inputs = [Path(p) for p in options.inputs]
        options.source_runs = [Path(p) for p in options.source_runs]
        options.recovery_cache = Path(options.recovery_cache).resolve() if options.recovery_cache else source.parent / ".recovery-cache.sqlite3"
        if not settings:
            options.max_links = max(options.max_links, report["summary"]["unique_destinations"])
            options.render_js = report["summary"].get("browser_enabled", False)
            if options.render_js:
                from .setup_client import installed_browser
                browser = get_setting(BROWSER_ENV) or installed_browser()
                options.browser_executable = str(browser) if browser else None
        used_browser = counts["browser_budget_used"]
        def limit(provided, old, used, queued, ceiling, label):
            if provided is not None:
                if provided < used:
                    raise ValueError(f"The {label} limit must cover work already completed ({used})")
                return provided
            if queued and old <= used:
                return min(ceiling, max(used + 1, used * 2))
            return max(old, used)

        options.max_articles = limit(max_articles, options.max_articles, len(report["articles"]), queued["articles"],
                                     INVENTORY_LIMIT, "article")
        options.max_links = limit(max_links, options.max_links, counts["checked_destinations"], queued["links"],
                                  MAX_DESTINATIONS, "link")
        options.max_browser = limit(max_browser, options.max_browser, used_browser, queued["browser"],
                                    MAX_BROWSER_CHECKS, "browser")
        start_semantic = options.preview and options.semantic
        first_pass = bool(staged and options.preview)
        options.preview = False
        options.max_recovery_bytes = None if keep_automatic_bytes else max_recovery_bytes
        options.max_recovery_requests = None if keep_automatic_requests else max_recovery_requests
        options.semantic, options.capture_for_review = start_semantic, True
        _preserve_reviews(source, report)
        for reference in pending_review:
            reference.pop("review_complete", None)
            reference["second_pass"]["retry_budget"] = True
        events = proof / "evidence/article-recovery.json"
        recovery_events = []
        if events.is_file():
            if _record(events) != proof_manifest["protected_files"].get("evidence/article-recovery.json"):
                raise ValueError("The article recovery history has changed")
            recovery_events = json.loads(events.read_text(encoding="utf-8"))
        seed = {"source": source, "proof": proof, "manifest": manifest, "proof_manifest": proof_manifest,
                "report": report, "pending": pending, "ready_deferred": ready_deferred, "deferred_only": deferred_only or retry_waiting,
                "retry_waiting": retry_waiting, "retry_unresolved": bool(staged and not deferred_only),
                "article_wait_seconds": article_wait_seconds,
                "deferred_hosts": hosts,
                "publisher": manifest.get("publisher", ""), "first_pass": first_pass,
                "revision": revision + int(not first_pass), "recovery_events": recovery_events}
        if automatic and recovery_pending and not collection_pending:
            seed["automatic_recovery_count"] = recovery_work["pending"]
        stage = source / f".resume-{uuid4().hex[:12]}"
        run(stage, options, fetcher=fetcher, recovery_fetcher=recovery_fetcher, renderer=renderer,
            progress=progress, _seed=seed)
        obsolete = _save_previous_output(source, manifest, completed_run(stage))
        _json(source / "run.json", {"format": RUN_FORMAT, "state": "updating",
                                   "continuation_stage": stage.name, "obsolete_outputs": obsolete,
                                   "started_at": checked_at()})
        return _publish(source, stage)
