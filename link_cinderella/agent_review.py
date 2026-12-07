from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from copy import deepcopy
import json
import re
import hashlib
import sys
from functools import cached_property, lru_cache
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from .artifacts import (accepted_verdicts_path, assistant_search_path, can_write_report, capture_data_name, completed_run, decode_gzip, file_record,
                        is_reparse, pass_report_path, queue_source_digest, read_verified_gzip, save_gzip,
                        verdicts_path, verified_report)
from .audit_journal import record
from .destination_search import (apply_assistant_search, assistant_search_record_path, assistant_search_targets,
                                 load_assistant_search, validate_assistant_search)
from .history import history_data
from .run import _refresh_observation, _upgrade_saved_observations, review_saved
from .review_pass import (LEGACY_BYTE_LIMIT, LEGACY_REQUEST_LIMIT, attach_second_pass, body_path, cached_body,
                          collection_redirect, confirmed_pages, prepare_packet, related_response, write_record)
from .semantic import (KNOWN, PUBLISHER_EVIDENCE_FIELDS, _build_review_item, completed_semantic_verdict,
                       needs_material_recheck, plan_review, requires_destination_identity, review_candidates,
                       review_packet, validate_saved_verdict, validate_verdict)


EVIDENCE_MISMATCH = "Additional evidence does not match the saved file"


class ReviewBatchError(ValueError):
    """The submission needs a fresh review packet."""


@lru_cache(maxsize=1)
def _review_build():
    # Persisted plans must also expire for local installations with edited rules.
    digest = hashlib.sha256()
    sources = sorted(Path(__file__).parent.glob("*.py"))
    if not sources:
        return None
    for path in sources:
        digest.update(path.name.encode())
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    digest.update(sys.version.encode())
    for package in ("beautifulsoup4", "soupsieve", "pypdf", "tldextract", "selectolax"):
        try:
            digest.update(version(package).encode() + b"\0")
        except PackageNotFoundError:
            return None
    return digest.hexdigest()


def _review_refs(references, enabled):
    if not enabled:
        return references
    return [ref | {"review_complete": True} if completed_semantic_verdict(ref.get("semantic", {})) else ref
            for ref in references]


def _queue(references, destinations, records):
    apply_assistant_search(destinations.values(), records)
    for observation in destinations.values():
        _refresh_observation(observation)
    candidates, _, priorities = plan_review(references, destinations)
    return candidates, priorities


def saved_queue(out, references, destinations, enabled, evidence_files):
    """Store the ordered queue inside the integrity-checked collection for CLI processes."""
    used = set()

    def read_body(name, limit):
        used.add(name)
        return decode_gzip((out / name).read_bytes())[:limit]

    overrides = {}
    for url, original in destinations.items():
        row = deepcopy(original)
        _upgrade_saved_observations((row,), evidence_files, read_body)
        _refresh_observation(row)
        if row != original:
            overrides[url] = row
    candidates, _, priorities = plan_review(_review_refs(references, enabled), destinations | overrides)
    changes = {}
    for url, row in overrides.items():
        original = destinations[url]
        changes[url] = {"set": {k: v for k, v in row.items() if k not in original or original[k] != v},
                        "remove": sorted(original.keys() - row.keys())}
    return {"build": _review_build(), "order": [(i, priorities[i]) for i in candidates],
            "changes": changes, "evidence": sorted(used)}


def _has_followup(second):
    return bool(second.get("snippets") or second.get("saved_recheck"))


def _share_snippets(items):
    counts = Counter(text for item in items for text in item.get("destination_evidence", {}).values() if len(text) >= 60)
    ids = {text: f"shared_{i}" for i, text in enumerate((t for t, n in counts.items() if n > 1), 1)}
    for item in items:
        evidence = item.get("destination_evidence", {})
        aliases = {key: ids[text] for key, text in evidence.items() if text in ids}
        if aliases:
            item["shared_evidence_ids"] = aliases
            item["destination_evidence"] = {key: text for key, text in evidence.items() if key not in aliases}
    return {key: text for text, key in ids.items()}


class _ReviewItems(Mapping[int, dict]):
    def __init__(self, candidates: dict[int, tuple[dict, dict]]):
        self.candidates = candidates
        self.packets: dict[int, dict] = {}

    def __getitem__(self, index: int) -> dict:
        if index not in self.packets:
            ref, observation = self.candidates[index]
            self.packets[index] = _build_review_item(index, ref, observation)
        return self.packets[index]

    def __iter__(self):
        return iter(self.candidates)

    def __len__(self) -> int:
        return len(self.candidates)

    def __contains__(self, index: object) -> bool:
        return index in self.candidates


class AssistantReview:
    """Persist the chat assistant's decisions and publish a checked report."""

    def __init__(self, capture: Path):
        self.capture = capture.resolve()
        manifest = completed_run(self.capture)
        self.history = history_data(self.capture, manifest)
        report = verified_report(self.capture, manifest, history_records=self.history["records"])
        summary = report["summary"]
        if (summary.get("inventory_coverage") or {}).get("preview"):
            raise ValueError("The article inventory is ready. Run resume to collect link evidence first.")
        if can_write_report(summary):
            raise ValueError("The source audit already has a final report")
        report["occurrences"] = _review_refs(report["occurrences"], summary["semantic_enabled"])
        self.manifest, self.report = manifest, report
        self.expansions = {}
        self.articles = {a["url"]: a for a in report["articles"]}
        self.destinations = {d["requested_url"]: d for d in report["destinations"]}
        self.revision = manifest.get("revision", 0)
        options = manifest.get("options") or {}
        self.guided = bool(options.get("guided_review"))
        self.staged = bool(options.get("staged_workflow"))
        self.search_targets = assistant_search_targets(self.destinations.values())
        self.search_records = load_assistant_search(self.capture, self.revision, self.search_targets)
        self.plan_files = {capture_data_name(manifest)}
        if manifest.get("history_index"):
            self.plan_files.add(manifest["history_index"])

        def read_body(name, limit):
            if not re.fullmatch(r"evidence/[0-9a-f]{64}\.(?:response|dom)\.gz", name):
                raise ValueError(EVIDENCE_MISMATCH)
            self.plan_files.add(name)
            return self._read_destination(name)[:limit]

        saved = report.pop("assistant_queue", None)
        if (saved and saved["build"] and saved["build"] == _review_build()
                and manifest.get("assistant_queue_source") == queue_source_digest(
                    manifest["protected_files"], capture_data_name(manifest), saved["evidence"])):
            self._verify_plan_files(saved["evidence"])
            self.plan_files.update(saved["evidence"])
            for url, change in saved["changes"].items():
                row = self.destinations[url]
                row.update(change["set"])
                for key in change["remove"]:
                    del row[key]
            if self.history["records"] or self.search_records:
                self._plan_review()
            else:
                refs = report["occurrences"]
                self.priorities = dict(saved["order"])
                self.items = _ReviewItems({i: (refs[i], self.destinations[refs[i]["fetch_url"]]) for i in self.priorities})
        else:
            _upgrade_saved_observations(self.destinations.values(), manifest["protected_files"], read_body)
            self._plan_review()
        self.pending = verdicts_path(self.capture, self.revision)
        self.accepted = accepted_verdicts_path(self.capture, self.revision, manifest.get("options") or {})
        self.require_receipts = self.accepted != self.pending
        self.followups = self.pending / "second-pass"
        self.final = self.capture / (f"reviewed-{self.revision}" if self.revision else "reviewed")
        self._check_paths()

    def _check_paths(self):
        if any(path.resolve() != path for path in (self.pending, self.accepted, self.followups, self.final)):
            raise ValueError("Unexpected review directory")

    def _verify_plan_files(self, names):
        for name in names:
            path = self.capture / name
            if (not path.is_relative_to(self.capture) or path.resolve() != path or is_reparse(path)
                    or file_record(path) != self.manifest["protected_files"].get(name)):
                raise ValueError(EVIDENCE_MISMATCH)

    def plan_is_current(self):
        if completed_run(self.capture) != self.manifest:
            return False
        self._check_paths()
        self._verify_plan_files(self.plan_files)
        return load_assistant_search(self.capture, self.revision, self.search_targets) == self.search_records

    def _plan_review(self):
        candidates, self.priorities = _queue(self.report["occurrences"], self.destinations, self.search_records)
        self.items = _ReviewItems(candidates)

    def _verdict_path(self, item_id: int) -> Path:
        path = self.accepted / f"{item_id}.json"
        if path.resolve() != path:
            raise ValueError("Unexpected verdict file path")
        return path

    def _missing(self) -> list[int]:
        saved = {path.stem for path in self.accepted.glob("*.json") if path.is_file() and not path.is_symlink()}
        return [index for index in self.items if str(index) not in saved]

    def accepted_verdict(self, index):
        path = self._verdict_path(index)
        if not path.is_file():
            return None
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return None
            if self.require_receipts:
                second = self._second_record(index)
                if raw.get("review_receipt") == "saved_evidence":
                    if not second or _has_followup(second):
                        return None
                else:
                    self._check_batch(raw.get("batch_id"), verdicts=[{"id": index, "pass": raw.get("pass", 1)}],
                                      current_plan=False)
                    if _has_followup(second) != (raw.get("pass", 1) == 2):
                        return None
            return raw
        except (OSError, ValueError):
            return None

    def _second_path(self, index):
        path = self.followups / f"{index}.json"
        if path.resolve() != path:
            raise ValueError("Unexpected follow-up review file path")
        return path

    def _second_record(self, index):
        path = self._second_path(index)
        return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}

    def _packet(self, index):
        item = self.items[index]
        packet = review_packet(item)
        packet["priority"] = self.priorities[index]
        second = self._second_record(index)
        packet["pass"] = 2 if _has_followup(second) else 1
        if packet["pass"] == 2:
            packet["first_pass_reason"] = second.get("first", {}).get("explanation", "")
            if not second.get("saved_recheck"):
                evidence = packet.get("destination_evidence", {})
                initial = dict(list(evidence.items())[:3])
                initial.update((key, evidence[key]) for key in packet.get("destination_context_ids", []))
                first_id = second.get("first", {}).get("destination_evidence_id")
                if first_id in self.items[index]["destination_evidence"]:
                    initial[first_id] = self.items[index]["destination_evidence"][first_id]
                packet["destination_evidence"] = initial
                packet["destination_evidence_kinds"] = {
                    key: (item["destination_evidence_kinds"] | item.get("extra_destination_kinds", {}))[key]
                    for key in initial
                }
            packet.setdefault("destination_evidence", {})
            packet.setdefault("destination_evidence_kinds", {})
            packet.setdefault("destination_evidence_scopes", {})
            packet["destination_evidence"].update({k: v["text"] for k, v in second["snippets"].items()})
            packet["destination_evidence_kinds"].update({k: v["kind"] for k, v in second["snippets"].items()})
            packet["destination_evidence_scopes"].update({k: v["scope"] for k, v in second["snippets"].items() if v["scope"]})
            if second.get("page") and not second["page"].get("deferred"):
                packet["linked_page"] = {k: v for k, v in second["page"].items()
                                         if k in {"url", "label", "linked_from", "status", "reason"}}
        return packet

    def _pending_followup(self, index):
        ref = self.report["occurrences"][index]
        observation = self.destinations[ref["fetch_url"]]
        prior = ref.get("material_recheck") or ref.get("semantic", {})
        if ref.get("second_pass", {}).get("retry_budget"):
            return ref["second_pass"]["first"], bool(ref["second_pass"].get("saved_recheck")), True
        if needs_material_recheck(prior, observation):
            return {"state": prior["state"], "explanation": prior["reason"]}, True, False
        return None

    def _batch_path(self, batch_id):
        if not isinstance(batch_id, str) or not re.fullmatch(r"[a-f0-9]{32}", batch_id):
            raise ReviewBatchError("Provide the batch_id from the latest review packet.")
        path = self.pending / "batches" / f"{batch_id}.json"
        if path.resolve() != path or (path.parent.exists() and is_reparse(path.parent)):
            raise ValueError("Unexpected review batch path")
        return path

    def _batch_plan(self):
        files = self.manifest["protected_files"]
        keys = (capture_data_name(self.manifest), self.manifest.get("history_index"))
        return [files.get(key) for key in keys]

    def _issue_batch(self, packet, limit):
        if not self.guided or not (packet["items"] or packet.get("search_items")):
            return packet
        items = {str(item["id"]): item["pass"] for item in packet["items"]}
        targets = [item["target"] for item in packet.get("search_items", ())]
        binding = {"run": self.capture.as_posix(), "revision": self.revision, "plan": self._batch_plan(),
                   "limit": limit, "items": items, "targets": targets}
        batch_id = hashlib.sha256(json.dumps(binding, sort_keys=True).encode()).hexdigest()[:32]
        path = self._batch_path(batch_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.is_file():
            write_record(path, binding)
        record("review", "batch_issued", run=str(self.capture), batch_id=batch_id, revision=self.revision,
               items=packet["items"], shared_evidence=packet.get("shared_destination_evidence"), targets=targets)
        return {"batch_id": batch_id, "audit_revision": self.revision, **packet}

    def _check_batch(self, batch_id, *, verdicts=None, results=None, current_plan=True):
        if not self.guided:
            return None
        path = self._batch_path(batch_id)
        if not path.is_file():
            raise ReviewBatchError("This review packet is no longer current.")
        binding = json.loads(path.read_text(encoding="utf-8"))
        if (binding["run"] != self.capture.as_posix() or binding["revision"] != self.revision
                or (current_plan and binding["plan"] != self._batch_plan())):
            raise ReviewBatchError("This review packet is no longer current.")
        if verdicts is not None:
            valid = all(isinstance(item, dict) and str(item.get("id")) in binding["items"]
                        and binding["items"][str(item["id"])] == item.get("pass", 1) for item in verdicts)
        else:
            valid = all(isinstance(item, dict) and item.get("target") in binding["targets"] for item in results)
        if not valid:
            raise ReviewBatchError("Use the links and pass numbers from the issued review packet.")
        return binding["limit"]

    def _comparison_items(self, missing, search_missing):
        if not search_missing:
            return missing
        # Open with saved evidence, then balance completed comparisons and searches.
        if not self.staged or len(self.items) - len(missing) > len(self.search_records):
            return []
        targets = set(search_missing)
        protected = self.manifest["protected_files"]
        ready = []
        for index in missing:
            ref, observation = self.items.candidates[index]
            search = observation.get("destination_search") or {}
            if (search.get("target") not in targets and observation["availability"]["state"] == "readable"
                    and any(ref.get(key) for key in ("anchor", "context", "section_heading"))
                    and any(name in protected for name, _ in confirmed_pages(observation))):
                ready.append(index)
        return ready

    def _search_batch(self, search_missing, remaining, limit):
        return self._issue_batch({"items": [], "remaining": remaining, "search_remaining": len(search_missing),
                                  "search_items": [{"target": url} for url in search_missing[:limit]]}, limit)

    def batch(self, limit: int = 6, *, compact: bool = False) -> dict:
        if not 1 <= limit <= 12:
            raise ValueError("Batch size must be between 1 and 12 links")
        missing = self._missing()
        search_missing = [target for target in self.search_targets if target not in self.search_records]
        comparison = self._comparison_items(missing, search_missing)
        if search_missing and not comparison:
            return self._search_batch(search_missing, len(missing), limit)
        continuing = [(i, pending) for i in comparison[:limit] if not self._second_record(i)
                      and (pending := self._pending_followup(i))]
        if continuing:
            from .continuation import audit_lock
            with audit_lock(self.capture):
                self.pending.mkdir(exist_ok=True)
                for i, (first, saved_recheck, follow_link) in continuing:
                    if not self._second_record(i):
                        second = self._prepare_second(i, first, saved_recheck=saved_recheck, follow_link=follow_link)
                        if not _has_followup(second):
                            self.accepted.mkdir(parents=True, exist_ok=True)
                            write_record(self._verdict_path(i), {**first, "review_receipt": "saved_evidence"})
            missing = self._missing()
            comparison = self._comparison_items(missing, search_missing)
            if search_missing and not comparison:
                return self._search_batch(search_missing, len(missing), limit)
        items = [self._packet(index) for index in comparison[:limit]]
        shared = _share_snippets(items) if compact else {}
        return self._issue_batch({"items": items, "shared_destination_evidence": shared, "remaining": len(missing),
                "search_remaining": len(search_missing),
                "material_check": ("Check for loss of the cited item even when the page looks ordinary. "
                                   "Compare the exact item or version with all available evidence, especially "
                                   "the excerpts in destination_context_ids. Use preserved when that item is verified. Use replaced "
                                   "when evidence identifies a different resource or purpose, such as a magazine "
                                   "in place of a conference site or a casino in place of the original site. A replacement can be "
                                   "a homepage. Use citation_lost when the exact item is unavailable and the link opens "
                                   "a general page, archive, or channel for the same publisher, project, or service, or "
                                   "a notice about a shutdown or move of the cited resource. The domain may change "
                                   "in either case. A separate linked_page requires another click. If the landing page is a "
                                   "fallback, cite its own evidence for citation_lost. If direct delivery is unclear, "
                                   "use not_established. The channel_post scope establishes a link between the channel "
                                   "and the original URL. A separate announcement of the same event differs from the original "
                                   "document. Check the verdict against its explanation and the section headings. Assess ads separately. Write explanations in English and quote evidence in its original language."),
                "total": len(self.items), "reviewed": len(self.items) - len(missing),
                "remaining_by_priority": dict(Counter(self.priorities[index] for index in missing)),
                "technically_resolved": len(self.report["occurrences"]) - len(self.items)}, limit)

    def _read_destination(self, name, *, allow_missing=False):
        expected = self.manifest["protected_files"].get(name)
        path = self.capture / name
        if not expected or (allow_missing and not path.is_file()):
            return b""
        return read_verified_gzip(path, expected, error=EVIDENCE_MISMATCH)

    def _network_records(self):
        return [json.loads(path.read_text(encoding="utf-8")) for path in self.followups.glob("page-*.json")
                if path.resolve() == path]

    def _related(self, url, label, base, original):
        from urllib.parse import urlsplit
        token = hashlib.sha256(url.encode()).hexdigest()[:32]
        path = self.followups / f"page-{token}.json"
        if path.resolve() != path:
            raise ValueError("Unexpected follow-up request path")
        if path.is_file():
            record = json.loads(path.read_text(encoding="utf-8"))
            if record.get("url") != url:
                raise ValueError("The cached follow-up URL does not match")
            if digest := record.get("sha256"):
                record["body"] = cached_body(body_path(self.followups, digest), digest)
            return record | {"linked_from": base, "label": label}
        records = self._network_records()
        metadata = {"url": url, "label": label, "linked_from": base}
        prior = next((row for row in records if row.get("original") == original), None)
        if prior:
            if digest := prior.get("sha256"):
                prior["body"] = cached_body(body_path(self.followups, digest), digest)
            return prior
        host = urlsplit(url).hostname
        paused = any(row["host"] == host and row["paused"] for row in self.report["summary"].get("access_groups", []))
        if paused or any(urlsplit(row["url"]).hostname == host and row.get("blocked") for row in records):
            return metadata | {"reason": "Further requests to this host were deferred after access was denied"}
        budget = self.report["summary"].get("recovery", {})
        history = self.history["usage"]
        used_requests = max(budget.get("requests", 0), budget.get("fetch_calls", 0))
        req_left = (budget.get("request_limit", LEGACY_REQUEST_LIMIT) - used_requests - history.get("requests", 0)
                    - sum(row["requests"] for row in records))
        byte_left = (budget.get("byte_limit", LEGACY_BYTE_LIMIT) - budget.get("bytes", 0) - history.get("bytes", 0)
                     - sum(row["bytes"] for row in records))
        if req_left <= 0 or byte_left <= 0:
            return metadata | {"reason": "The follow-up network budget was reached", "budget_exhausted": True}
        record = related_response(url, label, base, byte_left) | {"original": original}
        if body := record.pop("body", b""):
            digest = hashlib.sha256(body).hexdigest()
            record["sha256"] = digest
            save_gzip(body_path(self.followups, digest), body)
        write_record(path, record)
        return record | {"body": body}

    @cached_property
    def _known_destinations(self):
        return self.destinations.keys() | {d.get("final_url") for d in self.destinations.values()}

    def _prepare_second(self, index, first, *, saved_recheck=False, follow_link=False):
        self.followups.mkdir(exist_ok=True)
        observation = self.destinations[self.report["occurrences"][index]["fetch_url"]]
        related = lambda url, label, base: self._related(url, label, base, observation["requested_url"])
        snippets, page = prepare_packet(self.items[index], observation, self._read_destination, related,
                                        self._known_destinations, saved_first=saved_recheck, follow_link=follow_link)
        record = {"first": first, "snippets": snippets, "page": page}
        if saved_recheck:
            record["saved_recheck"] = True
        write_record(self._second_path(index), record)
        return record

    def _evidence_body(self, index: int, side: str) -> bytes:
        ref = self.report["occurrences"][index]
        if side == "article":
            name = self.articles[ref["article_url"]].get("archive_file", "")
            expected = self.manifest["archive_files"].get(name)
            path = self.capture / "articles" / name
            if not expected or not path.is_file():
                return b""
            return read_verified_gzip(path, expected, error=EVIDENCE_MISMATCH)
        decision = self.destinations[ref["fetch_url"]]
        browser = decision.get("browser", {})
        if (browser.get("dom_evidence") and browser.get("main_status") == 200
                and not self.items[index].get("browser_runtime_error")):
            return self._read_destination(browser["dom_evidence"], allow_missing=True)
        return self._read_destination(decision.get("raw_evidence", ""), allow_missing=True)

    def _expand(self, index, surface, *, body=None):
        key = (index, surface)
        if key in self.expansions:
            return self.expansions[key]
        from bs4 import BeautifulSoup
        from .html import ARTICLE_NOISE, ARTICLE_SELECTORS, compact
        side = surface.removesuffix("_html")
        is_article = side == "article"
        if body is None:
            body = self._evidence_body(index, side)
        texts = []
        if body:
            if surface.endswith('_html'):
                raw = body.decode('utf-8', errors='replace')
                texts = [(raw[start:start+900], 'code') for start in range(0, len(raw), 800)]
            else:
                soup = BeautifulSoup(body, 'html.parser')
                nodes = [soup]
                if is_article:
                    for node in soup.select(ARTICLE_NOISE):
                        node.decompose()
                    for selector in ARTICLE_SELECTORS:
                        if selected := soup.select(selector):
                            nodes = selected
                            break
                texts = [(compact(node.get_text(' ', strip=True))[:900], 'heading' if node.name.startswith('h') else 'text')
                         for root in nodes for node in root.select('h1, h2, h3, h4, p, figcaption, footer')]
        prefix = 'a_x_' if is_article else 'd_x_'
        values, kinds = {}, {}
        for text, kind in texts:
            if len(text) < 8:
                continue
            evidence_id = prefix + hashlib.sha256(text.encode()).hexdigest()[:16]
            values[evidence_id], kinds[evidence_id] = text, kind
        item = self.items[index]
        field = 'extra_article_evidence' if is_article else 'extra_destination_evidence'
        item[field] = item.get(field, {}) | values
        if not is_article:
            item['extra_destination_kinds'] = item.get('extra_destination_kinds', {}) | kinds
        self.expansions[key] = values, kinds
        return values, kinds

    def evidence(self, index: int, surface='destination', query='', offset=0, limit=6):
        if index not in self.items or surface not in {'article', 'destination', 'article_html', 'destination_html'}:
            raise ValueError('Provide the link ID and an article, destination, or *_html surface')
        if offset < 0 or not 1 <= limit <= 12 or len(query) > 200:
            raise ValueError('Invalid range for additional evidence')
        values, kinds = self._expand(index, surface)
        query = query.casefold()
        pairs = [(key, text) for key, text in values.items() if not query or query in text.casefold()]
        page = pairs[offset:offset+limit]
        return {'id': index, 'surface': surface, 'evidence': dict(page),
                'kinds': {key: kinds[key] for key, _ in page}, 'total': len(pairs),
                'next_offset': offset+limit if offset+limit < len(pairs) else None,
                'network_requests': 0}

    def _ensure_extra(self, index, raw):
        keys = ("article_evidence_id", "destination_evidence_id", "risk_evidence_id", *PUBLISHER_EVIDENCE_FIELDS)
        ids = tuple(str(raw.get(key, "")) for key in keys)
        if not any("_x_" in value for value in ids):
            return
        # Legacy quotes can use additional evidence without an ID on either side.
        uses_quotes = all(key not in raw for key in keys[:2]) and raw.get("state") != "not_established"
        flags = self.items[index]["signal_types"]
        needs_identity = raw.get("state") == "replaced" and requires_destination_identity(set(flags))
        for side, needed in (("article", uses_quotes or any(value.startswith("a_x_") for value in ids)),
                             ("destination", uses_quotes or needs_identity or any(value.startswith("d_x_") for value in ids))):
            if needed:
                missing = [surface for surface in (side, side + "_html") if (index, surface) not in self.expansions]
                if missing:
                    body = self._evidence_body(index, side)
                    for surface in missing:
                        self._expand(index, surface, body=body)

    def submit(self, verdicts: list[dict], *, batch_id=None) -> dict:
        from .continuation import audit_lock
        record("review", "submission", run=str(self.capture), revision=self.revision, batch_id=batch_id,
               verdicts=verdicts)
        try:
            with audit_lock(self.capture):
                result = self._submit(verdicts, batch_id=batch_id)
        except ValueError as exc:
            record("review", "submission_error", run=str(self.capture), revision=self.revision,
                   batch_id=batch_id, error=str(exc))
            raise
        record("review", "submission_result", run=str(self.capture), revision=self.revision,
               batch_id=batch_id, result=result)
        return result

    def submit_search(self, results: list[dict], *, batch_id=None) -> dict:
        from .continuation import audit_lock
        if not isinstance(results, list) or not 1 <= len(results) <= 12:
            raise ValueError("Submit between 1 and 12 web search results")
        targets = set(self.search_targets)
        outcomes = [validate_assistant_search(raw, targets) for raw in results]
        if len({item["target"] for item in outcomes}) != len(outcomes):
            raise ValueError("Web search results must use unique URLs")
        with audit_lock(self.capture):
            if pass_report_path(self.capture, self.revision).exists():
                raise ReviewBatchError("This pass has been published. Continue the audit to review remaining links.")
            if self.final.exists():
                raise ValueError("The final report has already been published")
            if completed_run(self.capture).get("revision", 0) != self.revision:
                raise ReviewBatchError("This audit has a newer evidence revision.")
            limit = self._check_batch(batch_id, results=results)
            folder = assistant_search_path(self.capture, self.revision)
            if folder.resolve() != folder:
                raise ValueError("Unexpected web search records directory")
            folder.mkdir(parents=True, exist_ok=True)
            for item in outcomes:
                path = assistant_search_record_path(folder, item["target"])
                if not path.is_file():
                    write_record(path, item)
            self.search_records = load_assistant_search(self.capture, self.revision, self.search_targets)
            self._plan_review()
        result = {"saved": [item["target"] for item in outcomes], "search_remaining": len(targets) - len(self.search_records),
                  "remaining": len(self._missing())}
        record("review", "search_submission", run=str(self.capture), revision=self.revision, batch_id=batch_id,
               outcomes=outcomes, result=result)
        if limit is not None:
            result["batch_limit"] = limit
        return result

    def _submit(self, verdicts: list[dict], *, batch_id=None) -> dict:
        if pass_report_path(self.capture, self.revision).exists():
            raise ReviewBatchError("This pass has been published. Continue the audit to review remaining links.")
        if self.final.exists():
            raise ValueError("The final report has already been published")
        if completed_run(self.capture).get("revision", 0) != self.revision:
            raise ReviewBatchError("This audit has a newer evidence revision.")
        if not isinstance(verdicts, list) or not 1 <= len(verdicts) <= 12:
            raise ValueError("Submit between 1 and 12 verdicts")
        limit = self._check_batch(batch_id, verdicts=verdicts)
        fields = ("state", "expected", "explanation", "article_quote", "destination_quote",
                  "article_evidence_id", "destination_evidence_id", "risk_kind", "risk_explanation", "risk_evidence_id",
                  "publisher_relation", "publisher_explanation", *PUBLISHER_EVIDENCE_FIELDS)
        payloads = {}
        for raw in verdicts:
            index = raw.get("id") if isinstance(raw, dict) else None
            if type(index) is not int or index not in self.items or index in payloads:
                raise ValueError("Verdicts must use unique IDs from the issued batch")
            if any(not isinstance(raw.get(key, ""), str) for key in fields) or raw.get("state") not in KNOWN:
                raise ValueError(f"Invalid verdict for link {index}")
            explained_risk = (raw.get("risk_kind") and raw.get("risk_evidence_id")
                              and raw.get("risk_explanation", "").strip())
            if raw["state"] == "not_established" and not (raw.get("explanation", "").strip() or explained_risk):
                raise ValueError(f"Explain what could not be established for link {index}")
            if type(raw.get("pass", 1)) is not int or raw.get("pass", 1) not in (1, 2):
                raise ValueError("Pass number must be 1 or 2")
            payloads[index] = {key: raw[key][:1000] for key in fields if key in raw} | {"pass": raw.get("pass", 1)}
        self.accepted.mkdir(parents=True, exist_ok=True)
        saved = []
        for index, payload in payloads.items():
            if self.guided and self._verdict_path(index).is_file():
                saved.append({"id": index, "state": "already_saved"})
                continue
            second = self._second_record(index)
            if _has_followup(second) and payload["pass"] != 2:
                saved.append({"id": index, "state": "second_pass", "reason": "Request the next evidence packet"})
                continue
            if payload["pass"] == 2 and not _has_followup(second):
                raise ReviewBatchError("A follow-up review is not ready for this link.")
            attach_second_pass(self.items[index], second)
            self._ensure_extra(index, payload)
            verdict = validate_verdict(self.items[index], payload, "chat-assistant")
            if verdict.get("evidence_error"):
                saved.append({"id": index, "state": verdict["state"], "reason": verdict["reason"], "retry": True})
                continue
            state = verdict["state"]
            check_collection = state in {"replaced", "citation_lost"} and collection_redirect(self.items[index])
            if not second and not verdict.get("dated_review") and (state == "not_established" or check_collection):
                second = self._prepare_second(index, payload, follow_link=check_collection)
                if second["snippets"]:
                    saved.append({"id": index, "state": "second_pass", "reason": "Additional evidence was found"})
                    continue
            elif second.get("page", {}).get("deferred") and verdict["state"] == "not_established" and not verdict.get("dated_review"):
                expanded = self._prepare_second(index, second["first"], saved_recheck=bool(second.get("saved_recheck")),
                                                follow_link=True)
                if expanded["snippets"].keys() - second["snippets"].keys():
                    saved.append({"id": index, "state": "second_pass", "reason": "A related page was retrieved"})
                    continue
            write_record(self._verdict_path(index), {**payload, "batch_id": batch_id} if self.guided else payload)
            saved.append({"id": index, "state": verdict["state"], "reason": verdict["reason"]})
            record("review", "verdict_saved", run=str(self.capture), revision=self.revision, batch_id=batch_id,
                   id=index, article=self.report["occurrences"][index]["article_url"],
                   url=self.report["occurrences"][index]["url"], verdict=verdict)
        result = {"saved": saved, "remaining": len(self._missing())}
        if limit is not None:
            result["batch_limit"] = limit
        return result

    def finish(self, *, partial: bool = False, pass_report: bool = False) -> dict:
        from .continuation import audit_lock
        with audit_lock(self.capture):
            return self._publish(partial, pass_report=pass_report)

    def _publish(self, partial: bool, *, pass_report: bool = False) -> dict:
        self.published = pass_report_path(self.capture, self.revision) if pass_report else self.final
        if self.published.resolve() != self.published:
            raise ValueError("Unexpected report directory")
        if self.published.is_dir():
            return completed_run(self.published)["summary"]
        if completed_run(self.capture).get("revision", 0) != self.revision:
            raise ValueError("The audit has been updated. Request a fresh batch of URLs.")
        results = load_assistant_search(self.capture, self.revision, self.search_targets)
        if results != self.search_records:
            self.search_records = results
            self._plan_review()
        waiting = len(self.search_targets) - len(results)
        if waiting and not partial:
            raise ValueError(f"{waiting} URLs are still waiting for web search. Request the next batch.")
        if self.require_receipts:
            for index in self.items:
                path = self._verdict_path(index)
                if path.is_file() and self.accepted_verdict(index) is None:
                    path.replace(self.pending / f"unverified-{index}-{uuid4().hex[:10]}.json")
                    record("review", "verdict_reopened", run=str(self.capture), revision=self.revision,
                           id=index, reason="Missing or invalid review packet receipt")
        missing = self._missing()
        if missing and not partial:
            raise ReviewBatchError(f"{len(missing)} links still need review.")
        prior_fixes = None
        if pass_report and self.revision:
            from .report_output import FIX_CONCLUSIONS, fix_key

            previous = pass_report_path(self.capture, self.revision - 1)
            previous_report = verified_report(previous, completed_run(previous))
            prior_fixes = {key for ref in previous_report["occurrences"]
                           if (key := fix_key(ref))[-1] in FIX_CONCLUSIONS}
        if partial and self.guided and not pass_report:
            self.published = self.capture / ("collection-" + uuid4().hex[:10])
        with TemporaryDirectory(dir=self.capture, prefix=".review-") as temp:
            staged = Path(temp) / "report"
            summary = review_saved(self.capture, staged, reviewer=self, keep_archive_at_source=True,
                                   publication_dir=self.published, prepared_destinations=self.destinations,
                                   interim_export=partial and self.guided and not pass_report,
                                   pass_report=pass_report, prior_fixes=prior_fixes)
            if not pass_report and not can_write_report(summary):
                if not partial:
                    raise ValueError(f"The final report still needs {summary['semantic_queue']} verdicts.")
                if self.published == self.final:
                    self.published = self.capture / ("collection-" + uuid4().hex[:10])
            elif not partial and summary.get("managed_report_state") == "interim":
                # A pause can expire while the report is being written. Keep the final destination free.
                self.published = None
                return summary
            try:
                staged.rename(self.published)
            except OSError:
                if not self.published.is_dir():
                    raise
                return completed_run(self.published)["summary"]
        return summary

    @property
    def totals(self) -> dict:
        missing = set(self._missing())
        reviewed = len(self.items) - len(missing)
        followups = [self._second_record(i) for i in self.items if i not in missing]
        second = sum(_has_followup(record) for record in followups)
        saved_rechecks = sum(bool(record.get("saved_recheck")) for record in followups)
        return {"reviewer": "chat-assistant", "candidates": len(self.items),
                "model_results": reviewed + second - saved_rechecks,
                "reviewed": reviewed, "pending": len(missing), "second_pass_items": second}

    def additional_recovery(self):
        return self.history["usage"]

    def second_pass_usage(self):
        records = self._network_records()
        return {key: sum(r[key] for r in records) for key in ("requests", "bytes")}

    def stage_review_evidence(self, folder):
        for row in self._network_records():
            if digest := row.get("sha256"):
                name = f"{digest}.response.gz"
                body = cached_body(body_path(self.followups, digest), digest)
                save_gzip(folder / name, body)

    def review(self, references: list[dict], destinations: dict[str, dict]) -> dict[int, dict]:
        for index, ref in enumerate(references):
            prior = self.report["occurrences"][index]
            if baseline := prior.get('historical_baseline'):
                ref['historical_baseline'] = baseline
            if prior.get("review_complete"):
                ref.update(semantic=prior["semantic"], review_complete=True)
        candidates, decisions = review_candidates(references, destinations)
        missing = set(self._missing())
        for index, (ref, observation) in candidates.items():
            if index in missing:
                ref["review_pending"] = True
                decisions[index] = {"state": "not_established", "reason": "Semantic review is pending"}
                continue
            ref.pop("review_pending", None)
            item = _build_review_item(index, ref, observation)
            raw = self.accepted_verdict(index)
            if raw is None:
                ref["review_pending"] = True
                decisions[index] = {"state": "not_established", "reason": "A verified review packet is pending"}
                continue
            second = self._second_record(index)
            self._ensure_extra(index, raw)
            item.update({key: value for key, value in self.items[index].items() if key.startswith("extra_")})
            attach_second_pass(item, second)
            result = decisions[index] = validate_verdict(item, raw, "chat-assistant")
            if second:
                page = second["page"]
                if page.get("sha256"):
                    page["evidence_file"] = f"evidence/{page['sha256']}.response.gz"
                references[index]["second_pass"] = second
                self._ensure_extra(index, second["first"])
                first = validate_verdict(self.items[index], second["first"], "chat-assistant")
                if second.get("saved_recheck") and not result.get("alerts"):
                    previous = ref.get("material_recheck") or ref.get("semantic", {})
                    if previous.get("alerts"):
                        first = validate_saved_verdict(item, previous)
                if first.get("alerts") and not result.get("alerts"):
                    result["alerts"] = first["alerts"]
                if result["state"] == "not_established" and page.get("reason"):
                    result["reason"] = f"{result['reason']} {page['reason'].rstrip('.')}.".strip()
        return decisions
