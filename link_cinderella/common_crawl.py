"""Read one bounded, exact-URL response record from a public Common Crawl index."""

import gzip
import io
import json
import re
from datetime import datetime, timezone
from urllib.parse import urlencode

from warcio.archiveiterator import ArchiveIterator
from warcio.exceptions import ArchiveLoadFailed

from .net import url_for_fetch


INDEX = "https://index.commoncrawl.org"
DATA = "https://data.commoncrawl.org"
COLLECTION = re.compile(r"CC-MAIN-\d{4}-\d{2}")
WARC_PATH = re.compile(r"crawl-data/CC-MAIN-\d{4}-\d{2}/segments/[\d.]+/warc/[A-Za-z0-9.-]+\.warc\.gz")
MAX_BODY = 2_000_000
MAX_RECORD = MAX_BODY + 128_000
REDIRECT_RECORD = 96_000
REDIRECT_CODES = {"301", "302", "303", "307", "308"}


class CommonCrawl:
    def __init__(self, recovery):
        self.recovery = recovery
        self.failures = 0
        self.paused = False

    def _request(self, url, limit, span=None):
        response = self.recovery.fetch(url, limit=limit, common_crawl=True, span=span)
        if response.problem == "budget_exhausted":
            return response
        transient = response.status in {403, 429, 500, 502, 503, 504} or response.error
        self.failures = self.failures + 1 if transient else 0
        self.paused = (self.failures >= 2 or response.status in {403, 429}
                       or response.problem == "deferred")
        return response

    def _collection(self):
        key = "@common-crawl-collection"
        if cached := self.recovery._cached(key):
            return cached["id"]
        response = self._request(INDEX + "/collinfo.json", 256_000)
        if response.status != 200 or response.error or response.truncated:
            raise ValueError(response.error or "The Common Crawl index catalog is unavailable")
        collections = [row["id"] for row in json.loads(response.body) if COLLECTION.fullmatch(row.get("id", ""))]
        if not collections:
            raise ValueError("The Common Crawl catalog has no available index")
        latest = max(collections)
        self.recovery._remember(key, {"id": latest}, 24 * 3600)
        return latest

    def find(self, target: str, newer_than: datetime, *, redirect=False, before=None):
        if self.paused or self.recovery.stop_reason in {"byte_limit", "request_limit"}:
            return {"state": "pending", "reason": "The Common Crawl lookup was deferred"}
        try:
            collection = self._collection()
            query = urlencode({"url": target, "output": "json", "matchType": "exact",
                               "filter": "~status:30[12378]" if redirect else "status:200", "limit": 8})
            key = f"@common-crawl:{collection}:{'redirect:' if redirect else ''}{target}"
            cached = self.recovery._cached(key)
            if cached is None:
                response = self._request(f"{INDEX}/{collection}-index?{query}", 96_000)
                if response.status not in {200, 404} or response.error or response.truncated:
                    return {"state": "pending", "reason": response.error or f"Common Crawl index returned HTTP {response.status}"}
                records = [json.loads(line) for line in response.body.splitlines()] if response.status == 200 else []
                cached = {"records": records}
                self.recovery._remember(key, cached, 24 * 3600)
            valid = []
            statuses = REDIRECT_CODES if redirect else {"200"}
            for row in cached["records"]:
                if row.get("url") != target or str(row.get("status", "")) not in statuses:
                    continue
                captured = datetime.strptime(row["timestamp"], "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)
                if captured > newer_than and (before is None or captured <= before):
                    valid.append((captured, row))
            if not valid:
                return {"state": "no_snapshot", "reason": "Common Crawl returned no recent snapshot for the exact URL"}
            captured, row = max(valid, key=lambda item: item[0])
            filename = row["filename"]
            offset, length = int(row["offset"]), int(row["length"])
            if not WARC_PATH.fullmatch(filename) or not filename.startswith(f"crawl-data/{collection}/"):
                raise ValueError("Invalid Common Crawl record path")
            record_limit = REDIRECT_RECORD if redirect else MAX_RECORD
            if offset < 0 or not 0 < length <= record_limit:
                return {"state": "snapshot_limit", "reason": "The Common Crawl record exceeds the snapshot size limit"}
            span = offset, offset + length - 1
            response = self._request(f"{DATA}/{filename}", length, span)
            expected_range = rf"bytes {span[0]}-{span[1]}/\d+"
            if response.status != 206 or response.error or response.truncated:
                return {"state": "pending", "reason": response.error or f"Common Crawl archive returned HTTP {response.status}"}
            if len(response.body) != length or not re.fullmatch(expected_range, response.response_headers.get("Content-Range", "")):
                raise ValueError("Common Crawl returned a different data range")
            with gzip.GzipFile(fileobj=io.BytesIO(response.body)) as packed:
                data = packed.read(record_limit + 1)
            if len(data) > record_limit:
                return {"state": "snapshot_limit", "reason": "The decompressed Common Crawl record exceeds the snapshot size limit"}
            record = next(ArchiveIterator(io.BytesIO(data)), None)
            if not record or record.rec_type != "response" or not record.http_headers:
                raise ValueError("The Common Crawl range contains no saved HTTP response")
            original = record.rec_headers.get_header("WARC-Target-URI") or ""
            recorded_at = datetime.fromisoformat(record.rec_headers.get_header("WARC-Date").replace("Z", "+00:00"))
            if (url_for_fetch(original) != target or recorded_at.replace(microsecond=0) != captured
                    or record.http_headers.get_statuscode() != str(row["status"])):
                raise ValueError("The Common Crawl record URL, status, or date does not match the index")
            proof = {"state": "available", "at": captured, "url": response.final_url,
                     "range": list(span), "collection": collection}
            if redirect:
                locations = [value for name, value in record.http_headers.headers if name.lower() == "location"]
                if len(locations) != 1:
                    raise ValueError("The archived HTTP response has no unambiguous Location header")
                return proof | {"status": int(row["status"]), "location": locations[0],
                                "target": url_for_fetch(locations[0], target)}
            body = record.content_stream().read(MAX_BODY + 1)
            if len(body) > MAX_BODY:
                return {"state": "snapshot_limit", "reason": "The Common Crawl snapshot content exceeds 2 MB"}
            media = (record.http_headers.get_header("Content-Type") or "").partition(";")[0].lower()
            return proof | {"body": body, "media_type": media}
        except (ValueError, KeyError, OSError, EOFError, TypeError, AttributeError, ArchiveLoadFailed) as exc:
            return {"state": "pending" if self.paused or self.failures else "unreadable", "reason": str(exc)}
