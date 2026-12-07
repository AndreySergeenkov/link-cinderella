"""Re-extract a named capture without downloading successful pages again."""
from __future__ import annotations

from collections import OrderedDict
from copy import deepcopy
from dataclasses import fields
import hashlib
import json
import re
from pathlib import Path
from tempfile import TemporaryDirectory
import zlib

from .artifacts import completed_run, decode_gzip, read_verified_gzip, verified_report
from .browser import BrowserResult
from .checkpoint import Checkpoint
from .net import Fetcher, Response, failed_attempt_fresh, url_for_fetch


_SAVED_EVIDENCE = re.compile(r'evidence/(?:[a-f0-9]{64}\.(?:response|dom)\.gz|history-[a-f0-9]{64}\.json)')
RESPONSE_CACHE_BYTES = 16 * 1024 * 1024
RESPONSE_CACHE_ENTRIES = 256
BROWSER_TLS_CACHE = "browser-tls-v1"
RESPONSE_CACHE_ID = "link-audit-reuse/1"


def _evidence_references(value):
    if isinstance(value, str) and _SAVED_EVIDENCE.fullmatch(value):
        yield value
    elif isinstance(value, dict):
        for child in value.values():
            yield from _evidence_references(child)
    elif isinstance(value, (list, tuple)):
        for child in value:
            yield from _evidence_references(child)


class SavedCapture:
    def __init__(self, source: Path):
        from .continuation import reviewed_path
        self.source = source.resolve()
        self.manifest = completed_run(self.source)
        self.capture = verified_report(self.source, self.manifest)
        proof = reviewed_path(self.source, revision=self.manifest.get("revision", 0))
        self.proof = proof if (proof / 'run.json').is_file() else self.source
        if self.proof == self.source:
            self.proof_manifest, self.report = self.manifest, self.capture
        else:
            self.proof_manifest = completed_run(self.proof)
            self.report = verified_report(self.proof, self.proof_manifest)
        self.articles = {a['url']: a for a in self.capture['articles']}
        self.destinations = {d['requested_url']: d for d in self.report['destinations']}
        self.metadata = {entry['url']: entry for d in self.report['destinations'] for entry in d.get('metadata_sources', [])}
        self.reused_metadata = set()
        self.verdicts = {(r['article_url'], r['fetch_url'], r['anchor'], r['context']): r
                         for r in self.report['occurrences']}
        self.reused_articles, self.reused_destinations, self.reused_browser = set(), set(), set()
        self.reused_verdicts = 0
        self.network_events = []

    def body(self, root: Path, name: str, expected: dict | None) -> bytes:
        if not expected:
            raise ValueError('Invalid saved response path')
        return read_verified_gzip(root / name, expected, error='The saved response does not match the manifest')

    def article_response(self, url: str) -> Response | None:
        a = self.articles.get(url)
        if not a or a['state'] == 'unread' or not a.get('archive_file'):
            return None
        self.reused_articles.add(url)
        body = b''
        live_response = a["state"] == "live" or a.get("source_scope") == "partial_live"
        if live_response:
            name = a['archive_file']
            body = self.body(self.source, 'articles/' + name, self.manifest['archive_files'].get(name))
        response = Response(url, a['live_url'], a['http_status'], 'text/html', body,
                            error=a.get('note', '') if not live_response else '', at=a['source_date'])
        for key in ('attempts', 'response_headers', 'retry_after', 'access_provider', 'pause_reason', 'paused_host', 'pause_until'):
            if key in a:
                setattr(response, key, a[key])
        response.problem = a.get('fetch_problem', '')
        return response

    def editor_copy(self, url: str) -> tuple[str, str]:
        article = self.articles.get(url) or {}
        name = article.get("archive_file")
        if not name or article.get("source_kind") not in {"export", "выгрузка"}:
            return "", ""
        if not (self.source / "articles" / name).is_file():
            return "", ""
        body = self.body(self.source, "articles/" + name, self.manifest["archive_files"].get(name))
        self.reused_articles.add(url)
        return body.decode("utf-8"), article.get("source_date", "")

    def destination_response(self, url: str) -> Response | None:
        if url in self.metadata:
            entry = self.metadata[url]
            name = entry['evidence']
            body = self.body(self.proof, name, self.proof_manifest['protected_files'].get(name))
            self.reused_metadata.add(url)
            return Response(url, url, 200, 'application/json', body, at=entry['at'])
        d = self.destinations.get(url)
        if not d or d.get('http_status') not in {200, 201, 202, 204, 404, 410}:
            return None
        if d.get('fetch_problem') in {'access_challenge', 'rate_limited', 'budget_exhausted'}:
            return None
        name = d.get('raw_evidence')
        if not name:
            return None
        body = self.body(self.proof, name, self.proof_manifest['protected_files'].get(name))
        self.reused_destinations.add(url)
        response = Response(url, d['final_url'], d['http_status'], d.get('media_type', 'text/html'),
                            body, history=d.get('history', []), at=d['at'], truncated=d.get('truncated',False))
        response.attempts = d.get('attempts', [])
        response.response_headers = d.get('response_headers', {})
        return response

    def imported_destination(self, url: str) -> dict | None:
        observation = self.destinations.get(url, {})
        if not observation.get("destination_provenance"):
            return None
        self.reused_destinations.add(url)
        result = deepcopy(observation)
        result["findings"] = [f for f in result["findings"] if f.get("surface") != "assistant"]
        return result

    def archived_route(self, url: str, evidence_dir: Path) -> dict | None:
        from .destination_recovery import observed_http_route

        previous = self.destinations.get(url, {}).get("archived_route") or {}
        record = previous.get("record") or {}
        if (previous.get("state") != "recorded" or record.get("requested_url") != url
                or not record.get("at") or not observed_http_route(record)):
            return None
        raw = record.get("raw_evidence")
        if raw and (not _SAVED_EVIDENCE.fullmatch(raw) or raw not in self.proof_manifest["protected_files"]):
            return None
        self.stage_evidence(evidence_dir, observations=record)
        return deepcopy(previous)

    def adopt(self, reference: dict, destination: dict) -> None:
        if reference['fetch_url'] not in self.reused_destinations:
            return
        previous = self.verdicts.get((reference['article_url'], reference['fetch_url'], reference['anchor'], reference['context']))
        if not previous or not (previous.get('semantic', {}).get('state') in {'preserved', 'replaced', 'citation_lost'}
                                or (previous.get('semantic', {}).get('state') == 'not_established'
                                    and any(previous['semantic'].get(field) for field in ('alerts', 'dated_review')))):
            return
        if previous.get('article_body_sha256') != reference.get('article_body_sha256'):
            return
        if previous.get('historical_baseline'):
            reference['historical_baseline'] = previous['historical_baseline']
        from .semantic import _build_review_item, validate_saved_verdict
        semantic = previous['semantic']
        item = _build_review_item(0, reference, destination)
        checked = validate_saved_verdict(item, semantic)
        if not (checked.get('evidence_error') or checked.get('review_pending')) and checked['state'] == semantic['state']:
            reference.update(semantic=checked, review_complete=True)
            self.reused_verdicts += 1

    def summary(self):
        return {'source_run': str(self.source), 'articles': len(self.reused_articles),
                'destinations': len(self.reused_destinations), 'browser_pages': len(self.reused_browser),
                'verdicts': self.reused_verdicts, 'metadata': len(self.reused_metadata), 'new_fetches': self.network_events}

    def stage_evidence(self, destination: Path, *, observations=None):
        from .continuation import _copy_checked
        protected = self.proof_manifest['protected_files']
        if observations is None:
            names = (name for name in protected if _SAVED_EVIDENCE.fullmatch(name))
        else:
            # Imported observations, dated copies and related pages can refer to files several levels deep.
            names = dict.fromkeys(_evidence_references(observations))
        for name in names:
            target = destination / Path(name).name
            if name in protected and not target.exists():
                _copy_checked(self.proof / name, target, protected[name])


class ReusingFetcher(Fetcher):
    def __init__(self, saved: SavedCapture, store: Path | None = None):
        super().__init__(timeout=6)
        self.saved, self.store = saved, store.resolve() if store else None
        self._responses: OrderedDict[str, Response] = OrderedDict()
        self._response_bytes = 0
        self._session_responses: dict[str, str] = {}
        self._scratch = None
        self.response_cache = Checkpoint(self.store / "cache", RESPONSE_CACHE_ID) if self.store else None

    def _checkpoint(self, url: str, response: Response | None = None, *, namespace: str = "") -> Response | None:
        if self.response_cache is None:
            if response is None:
                return None
            self._scratch = TemporaryDirectory(prefix="link-cinderella-responses-")
            self.response_cache = Checkpoint(Path(self._scratch.name), RESPONSE_CACHE_ID)
        space = namespace or "http"
        if response is not None:
            self.response_cache.put_response(space, url, response)
            return response
        cached = self.response_cache.get_response(space, url)
        return cached if cached is not None or self.store is None else self._legacy_response(url, namespace)

    def _legacy_response(self, url: str, namespace: str) -> Response | None:
        name = hashlib.sha256((f"{namespace}\n{url}" if namespace else url).encode()).hexdigest()
        meta = self.store / (name + '.json')
        body_file = self.store / (name + '.gz')
        try:
            if not meta.is_file() or meta.resolve() != meta or body_file.resolve() != body_file:
                return None
            data = json.loads(meta.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or data.get("requested_url") != url:
                return None
            packed = body_file.read_bytes()
            if hashlib.sha256(packed).hexdigest() != data.get("body_hash"):
                return None
            valid = {field.name for field in fields(Response)} - {"body"}
            return Response(**{key: value for key, value in data.items() if key in valid}, body=decode_gzip(packed))
        except (OSError, ValueError, TypeError, EOFError, zlib.error):
            # The legacy cache is scratch data. An interrupted pair is a miss, not an audit failure.
            return None

    def _remember(self, url: str, response: Response, namespace: str | None) -> None:
        if namespace is None:
            self._session_responses.pop(url, None)
        else:
            self._session_responses[url] = namespace
        if previous := self._responses.pop(url, None):
            self._response_bytes -= len(previous.body)
        size = len(response.body)
        if size > RESPONSE_CACHE_BYTES:
            return
        while self._response_bytes + size > RESPONSE_CACHE_BYTES or len(self._responses) >= RESPONSE_CACHE_ENTRIES:
            _, evicted = self._responses.popitem(last=False)
            self._response_bytes -= len(evicted.body)
        self._responses[url] = response
        self._response_bytes += size

    def remember_transport(self, url: str, response: Response, *, browser_tls: bool = False) -> None:
        # The TLS attempt already has its own checkpoint and must stay in that namespace.
        if not browser_tls:
            self._checkpoint(url, response)
            self.saved.network_events.append({'requested_url': url, 'started_at_url': response.final_url,
                'status': response.status, 'bytes': len(response.body), 'problem': response.problem,
                'transport': 'native_browser'})
        self._remember(url, response, BROWSER_TLS_CACHE if browser_tls else "")

    def fetch(self, url, limit=2_000_000):
        url = url_for_fetch(url)
        def sufficient(response):
            return response is not None and not (response.truncated and limit>len(response.body))
        response = self._responses.get(url)
        if sufficient(response):
            self._responses.move_to_end(url)
            return response
        namespace = self._session_responses.get(url)
        response = self._checkpoint(url, namespace=namespace) if namespace is not None else None
        if not sufficient(response):
            response = self.saved.article_response(url) or self.saved.destination_response(url)
            namespace = None
        if not sufficient(response):
            response = self._checkpoint(url)
            namespace = ""
        if not sufficient(response):
            previous = self.saved.destinations.get(url, {})
            start = previous.get('final_url') or url
            response = super().fetch(start, limit)
            response.requested_url = url
            if start != url:
                response.history = [*previous.get('history', []), *response.history]
            self.saved.network_events.append({'requested_url': url, 'started_at_url': start,
                                             'status': response.status, 'bytes': len(response.body), 'problem': response.problem})
            self._checkpoint(url, response)
        self._remember(url, response, namespace)
        return response

    def adopt_verdict(self, reference, destination):
        self.saved.adopt(reference, destination)

    def fetch_tls_diagnostic(self,url,limit=250_000):
        url=url_for_fetch(url)
        response=self._checkpoint(url,namespace='tls-diagnostic')
        if response is None:
            response=super().fetch_tls_diagnostic(url,limit)
            self._checkpoint(url,response,namespace='tls-diagnostic')
            self.saved.network_events.append({'requested_url':url,'started_at_url':url,'status':response.status,
                'bytes':len(response.body),'problem':response.problem,'transport':'tls-diagnostic'})
        return response

    def fetch_browser_tls(self,seed,limit=2_000_000):
        from .net import access_mode
        if access_mode(seed)!='javascript_challenge':return None
        namespace = BROWSER_TLS_CACHE
        cached=self._checkpoint(seed.requested_url,namespace=namespace)
        if cached is not None and (cached.status in range(200,300) or failed_attempt_fresh(cached.at)):
            return cached
        result=super().fetch_browser_tls(seed,limit)
        if result is not None:
            self._checkpoint(seed.requested_url,result,namespace=namespace)
            self.saved.network_events.append({'requested_url':seed.requested_url,'started_at_url':seed.final_url,
                'status':result.status,'bytes':len(result.body),'problem':result.problem,'transport':'browser_tls'})
        return result


class ReusingRenderer:
    def __init__(self, saved: SavedCapture, renderer):
        self.saved, self.renderer = saved, renderer

    def render(self, seed):
        d = self.saved.destinations.get(seed.requested_url, {})
        browser = d.get('browser', {})
        if seed.requested_url in self.saved.reused_destinations and browser.get('dom_evidence'):
            name = browser['dom_evidence']
            dom = self.saved.body(self.saved.proof, name, self.saved.proof_manifest['protected_files'].get(name))
            valid = {field.name for field in fields(BrowserResult)}
            result = BrowserResult(**{key: value for key, value in browser.items() if key in valid}, dom=dom)
            result.hidden_anchors = [anchor for finding in d.get('findings', []) if finding['kind'] == 'browser_hidden_gambling'
                                     for anchor in finding['evidence']]
            self.saved.reused_browser.add(seed.requested_url)
            return result
        return self.renderer.render(seed)

    def fetch_native(self, seed):
        method = getattr(type(self.renderer),'fetch_native',None)
        return self.renderer.fetch_native(seed) if callable(method) else None

    def render_challenge(self,seed):
        from .net import access_mode
        if access_mode(seed)!='javascript_challenge':
            return None
        previous=self.saved.destinations.get(seed.requested_url,{})
        browser=previous.get('browser',{})
        complete=browser.get('main_status') in range(200,300)
        if (browser.get('transport_profile')=='native_js' and browser.get('transport_version')==2
                and (complete or failed_attempt_fresh(previous.get('at')))):
            name=browser.get('dom_evidence')
            dom=self.saved.body(self.saved.proof,name,self.saved.proof_manifest['protected_files'].get(name)) if name else b''
            self.saved.reused_browser.add(seed.requested_url)
            valid={field.name for field in fields(BrowserResult)}
            return BrowserResult(**{key:value for key,value in browser.items() if key in valid},dom=dom)
        method=getattr(type(self.renderer),'render_challenge',None)
        return self.renderer.render_challenge(seed) if callable(method) else None
