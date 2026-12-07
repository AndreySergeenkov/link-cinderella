"""Collect completed first-pass retries without waiting for background requests."""

from concurrent.futures import Future
from dataclasses import replace
from threading import Event, Thread
from time import monotonic, time
from urllib.parse import urlsplit

from . import article_time
from .audit_journal import record
from .net import Fetcher, _wait_for_host


QUICK_RETRY_SECONDS = 3.0


class QuickRetries:
    def __init__(self, primary: Fetcher, workers: int):
        self.primary = primary
        self.fetcher = Fetcher(timeout=QUICK_RETRY_SECONDS, interval=primary.interval, max_attempts=1)
        # Retain site pacing and pauses. Independent locks keep primary work from waiting for retry I/O.
        self.fetcher.last_request = primary.last_request
        self.workers = workers
        self.pending = {}
        self.closed = Event()

    def submit(self, seed, started: float) -> bool:
        if (seed.problem not in {"network_error", "server_error"} or seed.pause_reason or seed.retry_after
                or monotonic() - started > 1.0 or self.primary.host_paused(seed.final_url)):
            return False
        host = urlsplit(seed.final_url).hostname
        active = [other for other, future in self.pending.values() if not future.done()]
        if host in active or len(active) >= self.workers:
            return False
        deadline = monotonic() + QUICK_RETRY_SECONDS
        result = Future()
        self.pending[seed.requested_url] = host, result

        def attempt():
            repeat = None
            try:
                with article_time.window(deadline - monotonic()):
                    _wait_for_host(host, 1.0, "quick_retry")
                    if not self.closed.is_set() and not self.primary.host_paused(seed.final_url):
                        self.fetcher.deferred.update(self.primary.deferred.copy())
                        observed = self.fetcher.fetch(seed.final_url)
                        if (not observed.error and not observed.problem
                                and ((observed.status or 0) in range(200, 300) or observed.status in {404, 410})):
                            repeat = replace(observed, requested_url=seed.requested_url,
                                             history=[*seed.history, *observed.history],
                                             attempts=[*seed.attempts, *observed.attempts])
            except article_time.DeadlineExpired:
                pass
            except Exception as error:
                record("network", "quick_retry_error", url=seed.requested_url, error=str(error))
            finally:
                result.set_result(repeat)

        Thread(target=attempt, name="audit-quick-retry", daemon=True).start()
        record("network", "quick_retry_scheduled", url=seed.requested_url)
        return True

    def take(self, url):
        item = self.pending.get(url)
        if item is not None and item[1].done():
            del self.pending[url]
            for host, pause in self.fetcher.deferred.copy().items():
                current = self.primary.deferred.get(host)
                if pause.until > time() and (current is None or pause.until > current.until):
                    self.primary.deferred[host] = pause
            if repeat := item[1].result():
                record("network", "quick_retry_accepted", url=url, status=repeat.status)
                return repeat
        return None
