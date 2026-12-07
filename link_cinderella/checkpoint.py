"""An explicit same-job cache with atomic, content-addressed HTTP and DOM records."""
from collections import Counter
from contextlib import closing
from dataclasses import asdict, fields
import gzip
import hashlib
import io
import json
import time
from pathlib import Path
import sqlite3
from threading import Lock
from urllib.parse import urlsplit

from .browser import BrowserResult
from . import article_time
from .net import Fetcher, HostPause, Response, failed_attempt_fresh, saved_pause_until, url_for_fetch


MAX_BODY = 5_000_000


class Checkpoint:
    def __init__(self, directory, identity):
        directory = Path(directory).resolve()
        directory.mkdir(parents=True, exist_ok=True)
        self.path = directory / "responses.sqlite3"
        if self.path.resolve() != self.path:
            raise ValueError("The checkpoint file points to a filesystem link")
        self.hits = Counter()
        self._write_lock = Lock()
        with self._db() as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS job (id INTEGER PRIMARY KEY CHECK(id=1), identity TEXT NOT NULL)")
            db.execute("INSERT OR IGNORE INTO job VALUES (1, ?)", (identity,))
            if db.execute("SELECT identity FROM job WHERE id=1").fetchone()[0] != identity:
                raise ValueError("This checkpoint belongs to a different set of inputs")
            db.execute("CREATE TABLE IF NOT EXISTS bodies (sha TEXT PRIMARY KEY, data BLOB NOT NULL)")
            db.execute("""CREATE TABLE IF NOT EXISTS records (
                         namespace TEXT, key TEXT, sha TEXT NOT NULL, meta TEXT NOT NULL,
                         PRIMARY KEY (namespace, key))""")

            db.execute("CREATE TABLE IF NOT EXISTS host_pauses (host TEXT PRIMARY KEY, until REAL, record TEXT)")

    def saved_pauses(self):
        with self._db() as db:
            return {host: HostPause(**json.loads(record)) for host, record in
                    db.execute("SELECT host, record FROM host_pauses WHERE until > ?", (time.time(),))}

    def _db(self):
        return closing(sqlite3.connect(self.path, timeout=5))

    def get(self, namespace, key):
        with self._db() as db:
            row = db.execute(
                """SELECT records.sha, records.meta, bodies.data
                   FROM records LEFT JOIN bodies ON records.sha = bodies.sha
                   WHERE records.namespace = ? AND records.key = ?""",
                (namespace, key),
            ).fetchone()
        if not row:
            return None
        digest, metadata, packed = row
        body = b""
        if digest:
            if packed is None:
                raise ValueError("The checkpoint is missing the saved response body")
            with gzip.GzipFile(fileobj=io.BytesIO(packed), mode="rb") as stream:
                body = stream.read(MAX_BODY + 1)
            if len(body) > MAX_BODY or hashlib.sha256(body).hexdigest() != digest:
                raise ValueError("The checkpoint response failed SHA-256 verification")
        return json.loads(metadata), body

    def put(self, namespace, key, metadata, body, *, paused_host=None, pause=None):
        if len(body) > MAX_BODY:
            return
        digest = hashlib.sha256(body).hexdigest() if body else ""
        encoded = json.dumps(metadata, ensure_ascii=False)
        with self._write_lock, self._db() as db, db:
            if digest and not db.execute("SELECT 1 FROM bodies WHERE sha=?", (digest,)).fetchone():
                db.execute("INSERT OR IGNORE INTO bodies VALUES (?, ?)", (digest, gzip.compress(body, mtime=0)))
            db.execute("INSERT OR REPLACE INTO records VALUES (?,?,?,?)", (namespace, key, digest, encoded))
            if pause is not None:
                db.execute("""INSERT INTO host_pauses VALUES (?, ?, ?) ON CONFLICT(host) DO UPDATE
                              SET until=excluded.until, record=excluded.record WHERE excluded.until > host_pauses.until""",
                           (paused_host, pause.until, json.dumps(asdict(pause))))

    def get_response(self, namespace: str, url: str) -> Response | None:
        cached = self.get(namespace, url)
        if cached:
            metadata, body = cached
            return Response(**metadata, body=body)
        return None

    def put_response(self, namespace: str, url: str, response: Response) -> None:
        metadata = asdict(response)
        body = metadata.pop("body")
        pause = None
        if response.paused_host and response.pause_until > time.time():
            pause = HostPause(response.status, response.pause_reason, response.retry_after,
                              response.access_provider, response.pause_until)
        self.put(namespace, url, metadata, body, paused_host=response.paused_host, pause=pause)

    def record_hit(self, namespace: str) -> None:
        with self._write_lock:
            self.hits[namespace] += 1

    def summary(self):
        with self._db() as db:
            records, body_references = db.execute("SELECT COUNT(*), SUM(sha != '') FROM records").fetchone()
            blobs = db.execute("SELECT COUNT(DISTINCT sha) FROM records WHERE sha != ''").fetchone()[0]
        return {"records": records, "distinct_bodies": blobs,
                "duplicate_bodies_avoided": (body_references or 0) - blobs,
                "hits": dict(self.hits), "path": str(self.path), "bytes": self.path.stat().st_size}


class CheckpointFetcher(Fetcher):
    def __init__(self, checkpoint, namespace, **kwargs):
        super().__init__(**kwargs)
        self.checkpoint, self.namespace = checkpoint, namespace
        self.deferred.update(checkpoint.saved_pauses())

    def fetch(self, url, limit=2_000_000, *, allow_retry=True):
        url = url_for_fetch(url)
        if response := self.checkpoint.get_response(self.namespace, url):
            complete = not response.error and response.status in {200, 201, 202, 204, 404, 410}
            paused = response.problem in {"access_challenge", "rate_limited", "deferred"} or response.status in {401, 403, 429}
            until = saved_pause_until(response.pause_until, response.at, response.pause_reason, response.retry_after)
            if not (response.truncated and limit > len(response.body)) and (complete or paused and (
                    until > time.time() if until else failed_attempt_fresh(response.at))):
                self.checkpoint.record_hit(self.namespace)
                if response.pause_reason and (host := response.paused_host or urlsplit(response.final_url).hostname):
                    with article_time.locked(self._host_lock(host)):
                        self.deferred.setdefault(host, HostPause(response.status, response.pause_reason,
                                                                 response.retry_after, response.access_provider,
                                                                 until))
                return response
        response = super().fetch(url, limit, allow_retry=allow_retry)
        self.checkpoint.put_response(self.namespace, url, response)
        return response


class CheckpointRenderer:
    def __init__(self, checkpoint, renderer):
        self.checkpoint, self.renderer = checkpoint, renderer
        self.fields = {field.name for field in fields(BrowserResult)} - {"dom"}

    def render(self, seed):
        digest = hashlib.sha256(seed.body).hexdigest()
        key = json.dumps((seed.requested_url, seed.final_url, seed.at, digest), ensure_ascii=False)
        if cached := self.checkpoint.get("dom", key):
            values, dom = cached
            self.checkpoint.record_hit("dom")
            return BrowserResult(**{k: v for k, v in values.items() if k in self.fields}, dom=dom)
        result = self.renderer.render(seed)
        if (result.dom and result.state == "rendered" and result.main_status == 200
                and result.visible_text.strip() and urlsplit(result.final_url).scheme in {"http", "https"}):
            values = {key: getattr(result, key) for key in self.fields}
            self.checkpoint.put("dom", key, values, result.dom)
        return result

    def fetch_native(self, seed):
        method = getattr(type(self.renderer), "fetch_native", None)
        return method(self.renderer, seed) if callable(method) else None

    def render_challenge(self, seed):
        method = getattr(type(self.renderer), "render_challenge", None)
        return method(self.renderer, seed) if callable(method) else None
