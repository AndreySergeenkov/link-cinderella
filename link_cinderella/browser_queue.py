from __future__ import annotations

from collections import Counter
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextlib import AbstractContextManager, ExitStack
from typing import Callable

from .browser import BrowserRenderer, BrowserResult
from .net import Response, site_host


PAUSED_BROWSER = "The host was paused before the browser check started"


class _BrowserWorker:
    def __init__(self, open_browser: Callable[[], AbstractContextManager[BrowserRenderer]]):
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="audit-browser")
        self.open_browser = open_browser
        self.context = ExitStack()
        self.browser = None

    def render(self, seed: Response, host_paused: Callable[[str], bool]) -> BrowserResult:
        if not host_paused(seed.final_url):
            if self.browser is None:
                self.browser = self.context.enter_context(self.open_browser())
            if not host_paused(seed.final_url):
                return self.browser.render(seed)
        return BrowserResult("failed", seed.final_url, problem=PAUSED_BROWSER)

    def close(self) -> None:
        try:
            self.executor.submit(self.context.close).result()
        finally:
            self.executor.shutdown()


class BrowserQueue:
    """Run bounded browser checks while the audit continues collecting HTTP responses."""

    def __init__(self, workers: int, open_browser: Callable[[], AbstractContextManager[BrowserRenderer]],
                 host_paused: Callable[[str], bool]):
        self.workers = [_BrowserWorker(open_browser) for _ in range(workers)]
        self.host_paused = host_paused
        self.pending: dict[Future[BrowserResult], tuple[str, _BrowserWorker, Callable[[BrowserResult], None]]] = {}
        self.capacity = 4 * workers

    def __enter__(self):
        return self

    def submit(self, seed: Response, apply: Callable[[BrowserResult], None]) -> None:
        self.collect()
        if len(self.pending) >= self.capacity:
            self.collect(block=True)
        host = site_host(seed.final_url)
        counts = Counter(worker for _, worker, _ in self.pending.values())
        worker = next((worker for origin, worker, _ in self.pending.values() if origin == host), None)
        if worker is None:
            worker = min(self.workers, key=counts.__getitem__)
        future = worker.executor.submit(worker.render, seed, self.host_paused)
        self.pending[future] = (host, worker, apply)

    def collect(self, *, block: bool = False) -> None:
        if not self.pending:
            return
        done = (wait(self.pending, return_when=FIRST_COMPLETED).done if block
                else {future for future in self.pending if future.done()})
        for future in tuple(self.pending):
            if future in done:
                _, _, apply = self.pending.pop(future)
                apply(future.result())

    def drain(self) -> None:
        while self.pending:
            self.collect(block=True)

    def __exit__(self, exc_type, exc, traceback):
        with ExitStack() as cleanup:
            for worker in self.workers:
                cleanup.callback(worker.close)
            try:
                if exc_type is None:
                    self.drain()
            finally:
                for future in self.pending:
                    future.cancel()
