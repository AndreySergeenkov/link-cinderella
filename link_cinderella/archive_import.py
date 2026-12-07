"""Import locally supplied article bodies and their original publication URLs."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import re
import stat
from datetime import date
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING
from urllib.parse import urlsplit, urlunsplit
from zipfile import BadZipFile, ZipFile

from bs4 import BeautifulSoup, UnicodeDammit

from .html import published_date
from .net import url_for_fetch

if TYPE_CHECKING:
    from .discovery import Inventory


FORMATS = {".htm", ".html", ".zip", ".xlsx", ".json", ".jsonl"}
HTML_FORMATS = {".htm", ".html"}
EXPORT_LIMIT = 100_000_000
HTML_LIMIT = 5_000_000
URL_FIELDS = ("url", "article_url", "canonical_url", "link", "адрес", "ссылка")


def _value(row: dict, fields: tuple[str, ...]) -> str:
    for field in fields:
        value = row.get(field)
        if isinstance(value, str) and value.strip():
            return value
        if isinstance(value, date):
            return value.isoformat()
    return ""


def archive_base_url(value: str) -> str:
    if not value:
        return ""
    parts = urlsplit(url_for_fetch(value))
    if parts.query:
        raise ValueError("The archive base must be a site or section URL without query parameters")
    return urlunsplit(parts._replace(path=parts.path.rstrip("/") + "/"))


def _record(row: dict, source: str, inventory: Inventory, base: str, *, ghost: bool = False) -> None:
    if _value(row, ("status",)).lower().strip() in {"draft", "future", "scheduled", "pending", "trash", "auto-draft"}:
        return
    location = _value(row, URL_FIELDS)
    if not location and ghost and base:
        slug = _value(row, ("slug",)).strip()
        if re.fullmatch(r"[^/?#\\\s]+", slug) and slug not in {".", ".."}:
            location = slug + "/"
    if not location:
        inventory.notes.append(f"{source}: skipped an entry with no original URL")
        return
    try:
        url = url_for_fetch(location, base)
    except ValueError:
        inventory.notes.append(f"{source}: skipped an entry with an invalid original URL")
        return
    html = _value(row, ("html", "content_html", "body_html", "content", "html статьи"))
    if not html and isinstance(row.get("content"), dict):
        html = _value(row["content"], ("rendered", "raw"))
    if len(html.encode("utf-8")) > HTML_LIMIT:
        inventory.notes.append(f"{source}: the article HTML exceeds 5 MB. The original URL was kept")
        html = ""
    title = _value(row, ("title", "заголовок"))
    if not title and isinstance(row.get("title"), dict):
        title = _value(row["title"], ("rendered", "raw"))
    if not html and ghost and (row.get("lexical") or row.get("mobiledoc")):
        inventory.notes.append(f"{source}: the Ghost content uses blocks. Supply an export with an html field")
    inventory.add(url, source, title=title, date=_value(row, ("date", "published_at", "published", "дата")),
                  html=html, prefer_export=bool(html), captured_at=_value(row, ("captured_at", "exported_at")))


def _json_records(document):
    if isinstance(document, list):
        return document, False
    if isinstance(document, dict):
        if isinstance(document.get("db"), list):
            posts = []
            for item in document["db"]:
                block = item.get("data") if isinstance(item, dict) else None
                if isinstance(block, dict) and isinstance(block.get("posts"), list):
                    posts.extend(block["posts"])
            return posts, True
        for key in ("articles", "posts", "items", "results"):
            if isinstance(document.get(key), list):
                return document[key], False
        if any(key in document for key in URL_FIELDS):
            return [document], False
    raise ValueError("Expected an article, an article list, or an articles, posts, items, or results collection")


def _read_json(path: Path, inventory: Inventory, base: str) -> None:
    with path.open(encoding="utf-8-sig") as stream:
        if path.suffix.lower() == ".jsonl":
            for i, line in enumerate(stream, 1):
                if line.strip():
                    try:
                        row = json.loads(line)
                    except json.JSONDecodeError as error:
                        raise ValueError(f"{path.name}, line {i}: invalid JSON") from error
                    if not isinstance(row, dict):
                        raise ValueError(f"{path.name}, line {i}: expected an article object")
                    _record(row, f"{path.name}, line {i}", inventory, base)
            return
        rows, ghost = _json_records(json.load(stream))
    for i, row in enumerate(rows, 1):
        if isinstance(row, dict):
            _record(row, f"{path.name}, entry {i}", inventory, base, ghost=ghost)


def _read_xlsx(path: Path, inventory: Inventory, base: str) -> None:
    from openpyxl import load_workbook
    from openpyxl.utils.exceptions import InvalidFileException
    from xml.etree.ElementTree import ParseError

    try:
        with ZipFile(path) as container:
            if sum(item.file_size for item in container.infolist()) > EXPORT_LIMIT:
                raise ValueError("The expanded XLSX workbook exceeds 100 MB")
        book = load_workbook(path, read_only=True, data_only=True, keep_links=False)
        try:
            found = False
            for sheet in book.worksheets:
                rows = sheet.iter_rows(values_only=True)
                header = next((row for row in rows if any(value not in (None, "") for value in row)), ())
                names = [value.strip().lower() if isinstance(value, str) else "" for value in header]
                if not any(name in URL_FIELDS for name in names):
                    continue
                found = True
                for i, row in enumerate(rows, 2):
                    data = {name: value for name, value in zip(names, row) if name and value is not None}
                    if data:
                        _record(data, f"{path.name}, sheet {sheet.title}, entry {i}", inventory, base)
            if not found:
                raise ValueError("A worksheet must have a url, article_url, canonical_url, or link header")
        finally:
            book.close()
    except (BadZipFile, InvalidFileException, ParseError, KeyError) as error:
        raise ValueError("Invalid XLSX workbook") from error


def _safe_name(value: str) -> PurePosixPath:
    path = PurePosixPath(value.replace("\\", "/"))
    if not path.name or path.is_absolute() or ".." in path.parts or any(":" in part for part in path.parts):
        raise ValueError("A relative path to a file within the archive is required")
    return path


def _is_reparse(path: Path) -> bool:
    info = path.lstat()
    return path.is_symlink() or bool(getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _archive_file(name: PurePosixPath) -> bool:
    return name.suffix.lower() in HTML_FORMATS or name.name.lower() == "manifest.csv"


def _folder_files(root: Path):
    # Explicitly prune reparse points as Windows junctions are not always symlinks.
    for directory, dirs, files in os.walk(root, followlinks=False):
        parent = Path(directory)
        dirs[:] = sorted(name for name in dirs if not _is_reparse(parent / name))
        for name in sorted(files):
            path = parent / name
            relative = PurePosixPath(path.relative_to(root).as_posix())
            if _archive_file(relative) and not _is_reparse(path) and path.is_file():
                yield relative, path


def folder_fingerprint(root: Path) -> str:
    digest = hashlib.sha256()
    for name, path in _folder_files(root):
        info = path.stat()
        digest.update(json.dumps([name.as_posix(), info.st_size, info.st_mtime_ns]).encode())
    return digest.hexdigest()


def _read_bytes(stream, limit: int) -> bytes:
    data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"The file exceeds {limit // 1_000_000} MB")
    return data


def _manifest(data: bytes, directory: PurePosixPath) -> dict:
    rows = csv.DictReader(io.StringIO(data.decode("utf-8-sig"), newline=""))
    index = {}
    for row in rows:
        fields = {str(k).strip().lower(): v for k, v in row.items() if k is not None}
        file = _value(fields, ("file", "path", "filename", "файл"))
        location = _value(fields, URL_FIELDS)
        if file and location:
            index[directory / _safe_name(file.strip())] = fields
    return index


def _html_article(data: bytes, source: str, inventory: Inventory, base: str, manifest: dict,
                  fallback_url: str = "") -> None:
    html = UnicodeDammit(data, is_html=True).unicode_markup or data.decode("utf-8", "replace")
    if len(html.encode("utf-8")) > HTML_LIMIT:
        raise ValueError("The decoded HTML exceeds 5 MB")
    soup = BeautifulSoup(html, "html.parser")
    canonical = soup.select_one("link[rel~=canonical][href]")
    og_url = soup.select_one('meta[property="og:url"][content]')
    try:
        page_base = url_for_fetch(og_url["content"], base) if og_url else base
    except ValueError:
        page_base = base
    candidates = (_value(manifest, URL_FIELDS), fallback_url, canonical["href"] if canonical else "",
                  og_url["content"] if og_url else "")
    for location in candidates:
        if not location:
            continue
        try:
            url = url_for_fetch(location, page_base)
        except ValueError:
            continue
        heading = soup.select_one("h1") or soup.title
        inventory.add(url, source, title=_value(manifest, ("title", "заголовок")) or (
            heading.get_text(" ", strip=True) if heading else ""),
            date=_value(manifest, ("date", "published_at", "дата")) or published_date(soup),
            html=html, prefer_export=True, captured_at=_value(manifest, ("captured_at", "exported_at")))
        return
    inventory.notes.append(f"{source}: original URL unavailable. Specify it in manifest.csv (file,url)")


def _read_collection(path: Path, inventory: Inventory, base: str, entries, open_file) -> None:
    index = {}
    for name, item in entries.items():
        if name.name.lower() == "manifest.csv":
            with open_file(item) as stream:
                index.update(_manifest(_read_bytes(stream, EXPORT_LIMIT), name.parent))
    remaining = EXPORT_LIMIT
    for name, item in entries.items():
        if name.suffix.lower() not in HTML_FORMATS:
            continue
        source = f"{path.name}/{name.as_posix()}"
        size = item.stat().st_size if isinstance(item, Path) else item.file_size
        if size > HTML_LIMIT:
            inventory.notes.append(f"{source}: file exceeds 5 MB")
            continue
        if size > remaining:
            inventory.notes.append(f"{path.name}: the HTML read limit of 100 MB was reached. Split the archive into smaller files")
            inventory.truncated = True
            break
        try:
            with open_file(item) as stream:
                data = _read_bytes(stream, min(remaining, HTML_LIMIT))
            remaining -= len(data)
            _html_article(data, source, inventory, base, index.get(name, {}))
        except ValueError as error:
            inventory.notes.append(f"{source}: {error}")


def read_archive_input(path: Path, inventory: Inventory, base: str = "", article_url: str = "") -> None:
    if path.is_dir():
        _read_collection(path, inventory, base, dict(_folder_files(path)), lambda file: file.open("rb"))
        return
    suffix = path.suffix.lower()
    try:
        if suffix == ".zip":
            with ZipFile(path) as archive:
                files = {}
                for item in archive.infolist():
                    name = PurePosixPath(item.filename)
                    if item.is_dir() or not _archive_file(name) or stat.S_ISLNK(item.external_attr >> 16):
                        continue
                    safe = _safe_name(item.filename)
                    if safe in files:
                        raise ValueError(f"Duplicate ZIP entry {safe.as_posix()}")
                    files[safe] = item
                _read_collection(path, inventory, base, dict(sorted(files.items())), archive.open)
        elif suffix in HTML_FORMATS:
            with path.open("rb") as stream:
                _html_article(_read_bytes(stream, HTML_LIMIT), path.name, inventory, base, {}, article_url)
        elif suffix == ".xlsx":
            _read_xlsx(path, inventory, base)
        else:
            _read_json(path, inventory, base)
    except (BadZipFile, UnicodeError, ValueError, RuntimeError) as error:
        raise ValueError(f"{path.name}: {error}") from error
