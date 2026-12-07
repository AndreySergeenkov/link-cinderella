"""Read, verify and write the files that make up a saved audit."""
from __future__ import annotations

import gzip
import hashlib
import json
import re
import stat
from io import BytesIO
from pathlib import Path

from .net import checked_at


RUN_FORMAT = "link-cinderella/1"
RUN_FORMATS = (RUN_FORMAT, "news-link-audit/1")
COLLECTION_FILES = ("capture.json", "collected-links.csv", "COLLECTION.md")
REPORT_FILES = ("report.json", "link-cinderella-results-full.csv", "REPORT.md")
SHORT_REPORT_CSV = "link-cinderella-results-short.csv"
FIXES_REPORT_CSV = "link-cinderella-fixes.csv"
NEW_FIXES_CSV = "link-cinderella-new-fixes.csv"
AUDITED_ARTICLES_TXT = "articles.txt"
REPORT_CARD_HTML = "REPORT.html"
ADDITIONAL_REPORT_FILES = (FIXES_REPORT_CSV, AUDITED_ARTICLES_TXT, REPORT_CARD_HTML, NEW_FIXES_CSV)
WAITING_FILES = ("waiting/articles.txt", "waiting/sources.txt")
PREVIOUS_FULL_REPORT_FILES = ("report.json", "link-audit-results-full.csv", "REPORT.md")
PREVIOUS_REPORT_FILES = ("report.json", "link-audit-results.csv", "REPORT.md")
LEGACY_REPORT_FILES = ("report.json", "links.csv", "REPORT.md")
REPORT_LAYOUTS = (REPORT_FILES, PREVIOUS_FULL_REPORT_FILES, PREVIOUS_REPORT_FILES, LEGACY_REPORT_FILES)
SHORT_REPORT_NAMES = {REPORT_FILES[1]: SHORT_REPORT_CSV, PREVIOUS_FULL_REPORT_FILES[1]: "link-audit-results-short.csv"}
OUTPUT_FILES = frozenset(
    (*COLLECTION_FILES, *(name for layout in REPORT_LAYOUTS for name in layout),
     *SHORT_REPORT_NAMES.values(), *ADDITIONAL_REPORT_FILES)
)


def can_write_report(summary: dict) -> bool:
    return (not (summary.get("inventory_coverage") or {}).get("preview")
            and bool(summary.get("semantic_enabled")) and not summary.get("semantic_queue")
            and not summary.get("destination_search", {}).get("awaiting_assistant"))


def pass_report_path(root: Path, revision: int) -> Path:
    return root / f"pass-{revision + 1}"


# Kept for saved-run replay scripts.
report_ready = can_write_report


def capture_data_name(manifest: dict) -> str:
    return COLLECTION_FILES[0] if COLLECTION_FILES[0] in manifest["protected_files"] else REPORT_FILES[0]


def published_report_files(manifest: dict) -> tuple[str, str, str]:
    protected = manifest["protected_files"]
    return next((names for names in REPORT_LAYOUTS if names[1] in protected), REPORT_FILES)


def published_short_report_file(manifest: dict) -> str | None:
    short = SHORT_REPORT_NAMES.get(published_report_files(manifest)[1])
    return short if short and short in manifest["protected_files"] else None


def verdicts_path(root: Path, revision: int) -> Path:
    return root / (f"assistant-verdicts-{revision}" if revision else "assistant-verdicts")


def accepted_verdicts_path(root: Path, revision: int, options: dict) -> Path:
    directory = verdicts_path(root, revision)
    return directory / "accepted" if options.get("require_review_receipts") else directory


def assistant_search_path(root: Path, revision: int) -> Path:
    return verdicts_path(root, revision) / "web-search"


def write_json(path: Path, obj: object) -> None:
    temp = path.with_name(path.name + ".writing")
    temp.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temp.replace(path)


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def queue_source_digest(protected, collection, evidence):
    records = [protected.get(name) for name in (collection, *evidence)]
    return digest(json.dumps(records, sort_keys=True).encode())


def file_digest(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def file_record(path: Path) -> dict:
    return {"bytes": path.stat().st_size, "sha256": file_digest(path)}


def copy_verified(source: Path, destination: Path, expected: dict) -> None:
    if source.resolve() != source or is_reparse(source):
        raise ValueError(f"Invalid saved file path: {source.name}")
    digest = hashlib.sha256()
    size = 0
    created = False
    try:
        with source.open("rb") as reader, destination.open("xb") as writer:
            created = True
            while block := reader.read(1024 * 1024):
                writer.write(block)
                digest.update(block)
                size += len(block)
        if {"bytes": size, "sha256": digest.hexdigest()} != expected:
            raise ValueError(f"The saved file does not match the manifest: {source.name}")
    except BaseException:
        if created:
            destination.unlink(missing_ok=True)
        raise


def save_gzip(path: Path, data: bytes) -> None:
    if not path.exists():
        path.write_bytes(gzip.compress(data, mtime=0))


def decode_gzip(packed: bytes) -> bytes:
    with gzip.GzipFile(fileobj=BytesIO(packed), mode="rb") as handle:
        body = handle.read(5_000_001)
    if len(body) > 5_000_000:
        raise ValueError("The saved response is too large")
    return body


def read_verified_gzip(path: Path, expected: dict, *, error: str) -> bytes:
    if path.resolve() != path or is_reparse(path):
        raise ValueError(error)
    with path.open("rb") as handle:
        packed = handle.read(expected["bytes"] + 1)
    if len(packed) != expected["bytes"] or digest(packed) != expected["sha256"]:
        raise ValueError(error)
    return decode_gzip(packed)


def verified_report(source: Path, manifest: dict, *, history_records: dict | None = None) -> dict:
    source = source.resolve()
    report_path = source / capture_data_name(manifest)
    if report_path.resolve() != report_path:
        raise ValueError("The saved audit data does not match the manifest")
    raw = report_path.read_bytes()
    if {"bytes": len(raw), "sha256": digest(raw)} != manifest["protected_files"].get(report_path.name):
        raise ValueError("The saved audit data does not match the manifest")
    report = json.loads(raw.decode("utf-8"))
    if manifest.get('history_index'):
        from .history import history_data, reference_key
        if history_records is None:
            history_records = history_data(source, manifest)['records']
        for ref in report['occurrences']:
            if baseline := history_records.get(reference_key(ref)):
                ref['historical_baseline'] = baseline
    return report


def is_reparse(path: Path) -> bool:
    info = path.lstat()
    return path.is_symlink() or bool(getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def completed_run(root: Path) -> dict:
    """Open a saved collection or a published report."""
    manifest = json.loads((root / "run.json").read_text(encoding="utf-8"))
    if manifest.get("format") not in RUN_FORMATS or manifest.get("state") not in {"saved", "complete"}:
        raise ValueError("Provide a saved audit directory")
    return manifest


def existing_archive(root: Path) -> tuple[list[Path], int]:
    root = root.resolve()
    manifest = completed_run(root)
    archive = root / "articles"
    if not archive.exists() and not archive.is_symlink():
        return [], 0
    if is_reparse(archive) or not archive.is_dir() or archive.resolve() != root / "articles":
        raise ValueError("The archive directory is unavailable or points to a filesystem link")
    paths = []
    for name in manifest["archive_files"]:
        if not re.fullmatch(r"[0-9a-f]{64}\.html\.gz", name):
            raise ValueError("Unexpected file name in the manifest")
        path = archive / name
        if path.exists() or path.is_symlink():
            if is_reparse(path) or not path.is_file() or path.resolve().parent != archive:
                raise ValueError("The archive contains a filesystem link or unexpected object")
            paths.append(path)
    return paths, sum(p.stat().st_size for p in paths)


def cleanup_archive(root: Path, *, confirmed: bool) -> dict:
    root = root.resolve()
    manifest = completed_run(root)
    paths, size = existing_archive(root)
    if not confirmed:
        return {"deleted_files": 0, "archive_files": len(paths), "archive_bytes": size, "released_bytes": 0}
    if capture_data_name(manifest) == COLLECTION_FILES[0]:
        expected_outputs = set(COLLECTION_FILES)
    else:
        report_files = published_report_files(manifest)
        expected_outputs = set(report_files)
        if short := SHORT_REPORT_NAMES.get(report_files[1]):
            expected_outputs.add(short)
        expected_outputs.update(set(ADDITIONAL_REPORT_FILES) & manifest["protected_files"].keys())
    if not expected_outputs <= manifest["protected_files"].keys():
        raise ValueError("The manifest lacks some required result files")
    for name, expected in manifest["protected_files"].items():
        if name not in expected_outputs | {"unread-articles.txt", *WAITING_FILES} and not re.fullmatch(r"evidence/(?:[0-9a-f]{64}\.(?:json|(?:response|dom)\.gz)|history-[0-9a-f]{64}\.json|article-recovery\.json)", name):
            raise ValueError("Unexpected evidence path in the manifest")
        p = root / name
        if not p.is_file() or is_reparse(p) or p.resolve() != p or file_record(p) != expected:
            raise ValueError(f"The report or evidence changed or is missing: {name}")
    for p in paths:
        if file_record(p) != manifest["archive_files"][p.name]:
            raise ValueError(f"The archived file has changed: {p.name}")
    for p in paths:
        p.unlink()
    archive = root / "articles"
    if archive.is_dir() and not any(archive.iterdir()):
        archive.rmdir()
    result = {"deleted_files": len(paths), "released_bytes": size, "at": checked_at()}
    if paths:
        write_json(root / "cleanup.json", result)
    return result
