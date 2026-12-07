from __future__ import annotations

import gzip
import hashlib
import http.client
import io
import ipaddress
import re
import select
import socket
import ssl
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from threading import Lock, local
from urllib.parse import quote, urljoin, urlsplit, urlunsplit

from . import article_time
from .audit_journal import enabled as journaling, record

AUDIT_USER_AGENT = "LinkCinderella/0.2 (public editorial link audit)"
TRANSIENT_PAUSE_SECONDS = 120
DNS_PAUSE_SECONDS = 600
ACCESS_PAUSE_SECONDS = 900

BROWSER_USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36")


def checked_at() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _wait_for_host(host, seconds, reason):
    if not journaling():
        article_time.sleep(seconds)
        return
    started = time.perf_counter()
    try:
        article_time.sleep(seconds)
    finally:
        record("network", "host_wait", host=host, reason=reason,
               requested_seconds=round(seconds, 3), elapsed_seconds=round(time.perf_counter() - started, 3))


def failed_attempt_fresh(at: str | None, seconds: int = 600) -> bool:
    try:
        captured = datetime.fromisoformat(at)
        if captured.tzinfo is None:
            captured = captured.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - captured).total_seconds() < seconds
    except (ValueError, TypeError):
        return True


def url_for_fetch(raw: str, base: str = "") -> str:
    """Keep scheme, path and query distinct. Fragments are kept on the occurrence."""
    raw = raw.strip()
    if not raw or any(ch.isspace() or ord(ch) < 32 for ch in raw) or "\\" in raw:
        raise ValueError("Invalid URL")
    p = urlsplit(urljoin(base, raw))
    if p.scheme not in {"http", "https"} or not p.hostname or p.username is not None:
        raise ValueError("Use a public HTTP(S) URL without credentials")
    if p.port not in {None, 80 if p.scheme == "http" else 443}:
        raise ValueError("Use the standard HTTP(S) port")
    host = p.hostname.rstrip(".").encode("idna").decode("ascii").lower()
    if "%" in host:
        raise ValueError("Invalid hostname")
    authority = f"[{host}]" if ":" in host else host
    path = quote(p.path or "/", safe="/%:@!$&'()*+,;=-._~")
    query = quote(p.query, safe="%:/?@!$&'()*+,;=-._~")
    return urlunsplit((p.scheme, authority, path, query, ""))


def site_host(url: str) -> str:
    return (urlsplit(url).hostname or "").lower().removeprefix("www.")


def same_site(url: str, host: str) -> bool:
    candidate = site_host(url)
    return bool(host) and (candidate == host or candidate.endswith("." + host))


@dataclass
class Response:
    requested_url: str
    final_url: str
    status: int | None = None
    media_type: str = ""
    body: bytes = b""
    history: list[dict] = field(default_factory=list)
    error: str = ""
    truncated: bool = False
    at: str = field(default_factory=checked_at)
    problem: str = ""
    retry_after: str = ""
    access_provider: str = ""
    pause_reason: str = ""
    paused_host: str = ""
    attempts: list[dict] = field(default_factory=list)
    response_headers: dict[str, str] = field(default_factory=dict)
    transport_verified: bool = True
    certificate_sha256: str = ''
    certificate_validity: dict = field(default_factory=dict)

    pause_until: float = 0.0

    def access_details(self) -> dict:
        return {"fetch_problem": self.problem, "retry_after": self.retry_after,
                "access_provider": self.access_provider, "pause_reason": self.pause_reason,
                "paused_host": self.paused_host, "pause_until": self.pause_until, "attempts": self.attempts,
                "response_headers": self.response_headers, 'transport_verified': self.transport_verified,
                'certificate_sha256': self.certificate_sha256, 'certificate_validity':self.certificate_validity,
                'access_mode':access_mode(self)}


@dataclass(frozen=True)
class HostPause:
    status: int | None
    reason: str
    retry_after: str
    provider: str = ""
    until: float = 0.0


def saved_pause_until(until, at, reason, retry):
    if until or not reason:
        return until or 0.0
    try:
        started = datetime.fromisoformat(at).timestamp()
    except (TypeError, ValueError, OSError):
        return 0.0
    delay = {"transient_error": TRANSIENT_PAUSE_SECONDS, "dns_error": DNS_PAUSE_SECONDS}.get(reason, ACCESS_PAUSE_SECONDS)
    return retry_deadline(retry or "", default_seconds=delay, now=started)


def _public_addresses(host: str, port: int) -> list[str]:
    rows = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    addresses = sorted({row[4][0] for row in rows}, key=lambda ip: (":" in ip, ip))
    if not addresses:
        raise OSError("DNS returned no address")
    for address in addresses:
        ip = ipaddress.ip_address(address)
        if not ip.is_global or ip.is_multicast or ip.is_reserved or ip.is_loopback:
            raise ValueError("Local or special-purpose network address")
    return addresses


class Fetcher:
    """Read-only public HTTP client. DNS addresses are checked and pinned per hop."""

    def __init__(self, timeout: float = 10, interval: float = 0.6, *,
                 request_limit: int | None = None, byte_limit: int | None = None,
                 max_attempts: int = 2):
        self.timeout = timeout
        self.interval = interval
        self.request_limit, self.byte_limit = request_limit, byte_limit
        self.requests, self.received_bytes = 0, 0
        if max_attempts not in {1, 2}:
            raise ValueError("Use one attempt or one attempt with a retry")
        self.max_attempts = max_attempts
        self.last_request: dict[str, float] = {}
        self.deferred: dict[str, HostPause] = {}
        self.challenge_streaks: dict[str, tuple[str, int]] = {}
        self.failure_streaks: dict[str, str] = {}
        self.browser_hosts: set[str] = set()
        self._host_locks = {}
        self._counter_lock = Lock()
        self._thread_counts = local()
        try:
            import truststore
            self.tls = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        except ImportError:
            self.tls = ssl.create_default_context()
        self.tls.verify_mode = ssl.CERT_REQUIRED
        self.tls.check_hostname = True

    def share_host_state(self, other: Fetcher) -> None:
        self.last_request = other.last_request
        self.deferred = other.deferred
        self.challenge_streaks = other.challenge_streaks
        self.failure_streaks = other.failure_streaks
        self.browser_hosts = other.browser_hosts
        self._host_locks = other._host_locks

    def _host_lock(self, host: str):
        return self._host_locks.setdefault(host, Lock())

    def host_paused(self, url: str) -> bool:
        pause = self.deferred.get(urlsplit(url).hostname)
        return bool(pause and (not pause.until or pause.until > time.time()))

    def record_browser_rate_limit(self, url: str, status: int, retry_header: str | None) -> HostPause | None:
        if status != 429 and not (status == 503 and retry_header):
            return None
        host = urlsplit(url).hostname
        if not host:
            return None
        retry = _retry_time(retry_header)
        pause = HostPause(status, "rate_limited", retry, until=retry_deadline(retry, default_seconds=15 * 60))
        with self._host_lock(host):
            self.deferred[host] = pause
        return pause

    @contextmanager
    def publisher_batch(self, host):
        """Keep at most one verified connection for this worker's article batch."""
        worker = self._thread_counts
        worker.publisher_host, worker.connection = host, None
        try:
            yield
        finally:
            if worker.connection is not None:
                worker.connection.close()
            worker.publisher_host, worker.connection = None, None

    def _open(self, url: str, *, tls_context=None) -> http.client.HTTPConnection:
        p = urlsplit(url)
        host = p.hostname
        assert host is not None
        port = 443 if p.scheme == "https" else 80
        addresses = article_time.resolve(_public_addresses, host, port)
        pause = self.last_request.get(host, 0) + self.interval - time.monotonic()
        if pause > 0:
            _wait_for_host(host, pause, "request_spacing")
        self.last_request[host] = time.monotonic()
        worker = self._thread_counts
        if p.scheme == "https" and tls_context is None and host == getattr(worker, "publisher_host", None):
            cached, worker.connection = worker.connection, None
            if cached is not None:
                try:
                    sock = cached.sock
                    if sock and sock.getpeername()[0] in addresses and not select.select([sock], [], [], 0)[0]:
                        sock.settimeout(article_time.timeout(self.timeout))
                        return cached
                except OSError:
                    pass
                cached.close()
        connection = http.client.HTTPConnection(host, port, timeout=self.timeout)
        connection.auto_open = False  # Only use the socket pinned below.
        last_error = None
        for address in addresses[:4]:
            try:
                sock = socket.create_connection((address, port), timeout=article_time.timeout(self.timeout))
                if p.scheme == "https":
                    try:
                        if article_time.remaining() is not None:
                            sock.settimeout(article_time.timeout(self.timeout))
                        sock = (tls_context or self.tls).wrap_socket(sock, server_hostname=host)
                    except OSError:
                        sock.close()
                        raise
                connection.sock = sock
                return connection
            except OSError as exc:
                last_error = exc
        raise last_error or OSError("Connection could not be established")

    def fetch(self, url: str, limit: int = 2_000_000, *, allow_retry: bool = True) -> Response:
        attempts = []
        retry_url = url
        max_attempts = self.max_attempts if allow_retry else 1
        for attempt in range(max_attempts):
            # Retry the failed hop directly. Earlier redirect hops are retained in the evidence.
            started_requests = getattr(self._thread_counts, "requests", 0)
            browser_headers = attempt > 0 or urlsplit(retry_url).hostname in self.browser_hosts
            result = self._fetch_once(retry_url, limit, browser_headers=browser_headers)
            result.requested_url = url
            if attempts:
                result.history = [*attempts[0]["history"], *result.history]
            if result.status in {408, 500, 502, 503, 504, 520, 521, 522, 523, 524} and not result.problem:
                result.problem = "server_error"
            transient = result.problem in {"timeout", "network_error", "server_error"} or (
                result.status == 403 and not result.problem and not browser_headers)
            attempts.append({"url": retry_url, "final_url": result.final_url, "at": result.at,
                             "status": result.status, "problem": result.problem, "error": result.error,
                             "history": result.history, "headers": result.response_headers,
                             "request_profile": "browser" if browser_headers else "standard",
                             "user_agent": BROWSER_USER_AGENT if browser_headers else AUDIT_USER_AGENT,
                             "requests": getattr(self._thread_counts, "requests", 0) - started_requests})
            host = urlsplit(result.final_url).hostname or ""
            if result.problem == "time_limit":
                result.attempts = attempts
                return result
            with article_time.locked(self._host_lock(host)):
                if result.problem == "dns_error":
                    pause = self.deferred.setdefault(host, HostPause(result.status, "dns_error", "", until=time.time() + DNS_PAUSE_SECONDS))
                    self._annotate_pause(result, host, pause)
                if transient:
                    previous = self.failure_streaks.get(host)
                    self.failure_streaks[host] = result.final_url
                    if previous is not None and previous != result.final_url:
                        pause = self.deferred.setdefault(host, HostPause(
                            result.status, "transient_error", "", until=time.time() + TRANSIENT_PAUSE_SECONDS))
                        self._annotate_pause(result, host, pause)
                elif result.problem != "deferred":
                    self.failure_streaks.pop(host, None)
            if browser_headers and result.status and 200 <= result.status < 400 and not result.error:
                hosts = {host, urlsplit(url).hostname, urlsplit(retry_url).hostname}
                hosts.update(urlsplit(hop["url"]).hostname for hop in result.history)
                self.browser_hosts.update(h for h in hosts if h)
                for successful_host in hosts - {host, None}:
                    with article_time.locked(self._host_lock(successful_host)):
                        self.failure_streaks.pop(successful_host, None)
            if not transient or result.pause_reason or attempt + 1 == max_attempts:
                result.attempts = attempts
                return result
            retry_url = result.final_url
            _wait_for_host(host, max(self.interval, 1.0), "transient_request_retry")
        raise AssertionError("At least one request is required")

    def fetch_tls_diagnostic(self, url: str, limit: int = 250_000) -> Response:
        """Quarantined public GET: no redirect following, JS, credentials or shared TLS changes."""
        url = url_for_fetch(url)
        if urlsplit(url).scheme != 'https':
            return Response(url,url,error='TLS diagnostics require HTTPS',problem='diagnostic_not_applicable')
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        result = self._fetch_once(url, limit, tls_context=context, follow_redirects=False)
        result.transport_verified = False
        return result

    def fetch_browser_tls(self, seed: Response, limit: int = 2_000_000) -> Response | None:
        from .browser_tls import fetch_browser_tls
        return fetch_browser_tls(self,seed,limit)

    def fetch_archive(self, url: str, limit: int) -> Response:
        return self._fetch_once(url, limit, archive_only=True)

    def fetch_archive_capture(self, url: str, limit: int) -> Response:
        return self._fetch_once(url, limit, archive_only=True, follow_redirects=False)

    def fetch_related(self, url: str, limit: int) -> Response:
        return self._fetch_once(url, limit, follow_redirects=False)

    def fetch_common_crawl(self, url: str, limit: int, span: tuple[int, int] | None = None) -> Response:
        parts = urlsplit(url)
        host = "data.commoncrawl.org" if span else "index.commoncrawl.org"
        if parts.scheme != "https" or parts.netloc != host:
            raise ValueError("Invalid Common Crawl URL")
        return self._fetch_once(url, limit, follow_redirects=False, span=span)

    def fetch_urlscan(self, url: str, limit: int, *, api_key: str = "") -> Response:
        parts = urlsplit(url)
        search = parts.path == "/api/v1/search/" and not api_key
        result = re.fullmatch(r"/api/v1/result/[0-9a-f-]{36}/", parts.path) and not parts.query
        if parts.scheme != "https" or parts.netloc != "urlscan.io" or not (search or result):
            raise ValueError("Invalid urlscan API URL")
        headers = {"api-key": api_key} if api_key else None
        return self._fetch_once(url, limit, follow_redirects=False, extra_headers=headers)

    def _fetch_once(self, url: str, limit: int = 2_000_000, *, browser_headers: bool = False,
                    tls_context=None, follow_redirects: bool = True, archive_only: bool = False,
                    span: tuple[int, int] | None = None, extra_headers: dict[str, str] | None = None) -> Response:
        result = Response(url, url)
        seen = set()
        for _ in range(12):
            connection = host_lock = expired_pause = timer = None
            try:
                current = url_for_fetch(result.final_url)
                result.status, result.media_type = None, ""
                if current in seen:
                    result.problem = "redirect_loop"
                    raise ValueError("Redirect loop")
                seen.add(current)
                parsed = urlsplit(current)
                host = parsed.hostname
                assert host is not None
                if archive_only and (parsed.scheme != "https" or host not in {"archive.org", "web.archive.org"}):
                    result.problem = "archive_redirect_outside"
                    result.error = "The archive redirected outside the archive hosts"
                    return result
                lock = self._host_lock(host)
                article_time.acquire(lock)
                host_lock = lock
                pause = self.deferred.get(host)
                if pause and pause.until and pause.until <= time.time():
                    expired_pause = self.deferred.pop(host)
                    pause = None
                if pause:
                    result.problem = "deferred"
                    self._annotate_pause(result, host, pause)
                    cause = "repeated network or server errors" if pause.reason == "transient_error" else (
                        'a DNS error' if pause.reason=='dns_error' else
                        f"an access challenge ({pause.provider})" if pause.provider else f"HTTP {pause.status}")
                    result.error = f"The request was deferred after {cause} on this host"
                    if pause.retry_after:
                        result.error += f" (Retry-After: {pause.retry_after})"
                    return result
                if ((self.request_limit is not None and self.requests >= self.request_limit)
                        or (self.byte_limit is not None and self.received_bytes >= self.byte_limit)):
                    result.problem = "budget_exhausted"
                    result.error = "The shared recovery request or data limit was reached"
                    return result
                connection = self._open(current, tls_context=tls_context) if tls_context else self._open(current)
                # Once connected, give the response the remainder of this article's
                # window. Restarting a slow but healthy transfer can waste that time.
                left = article_time.remaining()
                if left is not None and connection.sock is not None:
                    connection.sock.settimeout(left)
                timer = article_time.stop_socket_at_deadline(getattr(connection, "sock", None))
                result.transport_verified = parsed.scheme == 'https' and tls_context is None
                if tls_context and connection.sock:
                    certificate=connection.sock.getpeercert(binary_form=True)
                    result.certificate_sha256 = hashlib.sha256(certificate).hexdigest()
                    try:
                        from cryptography import x509
                        parsed_certificate=x509.load_der_x509_certificate(certificate)
                        result.certificate_validity={'not_before':parsed_certificate.not_valid_before_utc.isoformat(),
                            'not_after':parsed_certificate.not_valid_after_utc.isoformat(),
                            'verified':False,'at':result.at}
                    except (ImportError,ValueError):
                        pass
                target = urlunsplit(("", "", parsed.path, parsed.query, ""))
                with self._counter_lock:
                    self.requests += 1
                self._thread_counts.requests = getattr(self._thread_counts, "requests", 0) + 1
                keep_connection = (parsed.scheme == "https" and current == url and not browser_headers
                                   and tls_context is None and not span and not extra_headers and not archive_only
                                   and host == getattr(self._thread_counts, "publisher_host", None))
                headers = {
                    # The underlying connection class would otherwise append :443.
                    "Host": parsed.netloc,
                    "User-Agent": BROWSER_USER_AGENT if browser_headers else AUDIT_USER_AGENT,
                    "Accept-Encoding": "identity",
                    "Connection": "keep-alive" if keep_connection else "close",
                }
                if span:
                    start, end = span
                    headers["Range"] = f"bytes={start}-{end}"
                if extra_headers:
                    headers.update(extra_headers)
                self.last_request[host] = time.monotonic()
                connection.request("GET", target, headers=headers)
                response = connection.getresponse()
                result.status = response.status
                result.final_url = current
                result.media_type = response.getheader("Content-Type", "").split(";")[0].lower()
                result.response_headers = {name: value for name in (
                    "Server", "CF-Ray", "Retry-After", "cf-mitigated", "x-vercel-mitigated", "x-vercel-id", "Content-Range")
                    if (value := response.getheader(name, ""))}
                if archive_only and not follow_redirects:
                    result.response_headers.update({name: value for name in
                        ("Memento-Datetime", "X-Archive-Src", "X-Archive-Orig-Location", "Location")
                        if (value := response.getheader(name, ""))})
                location = response.getheader("Location")
                if response.status in {301, 302, 303, 307, 308} and location:
                    following = url_for_fetch(location, current)
                    hop = {"url": current, "status": response.status, "to": following}
                    if "#" in location:
                        hop["fragment"] = urlsplit(location).fragment
                    result.history.append(hop)
                    if not follow_redirects:
                        return result
                    result.final_url = following
                    continue
                try:
                    capacity = min(limit, self.byte_limit - self.received_bytes) if self.byte_limit is not None else limit
                    body = response.read(capacity + 1)
                    article_time.remaining()
                    wire_size = len(body)
                    if len(body) <= capacity and response.getheader("Content-Encoding", "").lower() == "gzip":
                        with gzip.GzipFile(fileobj=io.BytesIO(body)) as zipped:
                            body = zipped.read(capacity + 1)
                    with self._counter_lock:
                        self.received_bytes += max(wire_size, len(body))
                    result.body, result.truncated = body[:capacity], len(body) > capacity
                    if result.truncated and capacity < limit:
                        result.problem = "budget_exhausted"
                        result.error = "The shared recovery data limit was reached"
                finally:
                    self._record_access_result(host, response, result)
                if follow_redirects and not archive_only and not extra_headers and not span and host in {"t.co", "pic.twitter.com"}:
                    from .x_posts import short_link_hop
                    if hop := short_link_hop(result):
                        result.history.append(hop)
                        result.final_url = hop["to"]
                        result.body, result.response_headers = b"", {}
                        continue
                if (keep_connection and result.status == 200 and not result.problem and not result.truncated
                        and not response.will_close and response.isclosed() and response.length in (0, None)
                        and connection.sock is not None):
                    self._thread_counts.connection, connection = connection, None
                return result
            except (OSError, ValueError, EOFError, http.client.HTTPException) as exc:
                try:
                    article_time.remaining()
                except article_time.DeadlineExpired as deadline_error:
                    exc = deadline_error
                result.error = result.error or f"{type(exc).__name__}: {exc}"
                if isinstance(exc, article_time.DeadlineExpired):
                    result.problem = "time_limit"
                    result.status, result.body = None, b""
                elif isinstance(exc, socket.gaierror):
                    result.problem = 'dns_error'
                elif isinstance(exc, (TimeoutError, socket.timeout)):
                    result.problem = "timeout"
                elif isinstance(exc, ssl.SSLCertVerificationError):
                    result.problem = "tls_certificate_error"
                elif isinstance(exc, ssl.SSLError):
                    result.problem = "tls_error"
                elif isinstance(exc, (OSError, EOFError, http.client.HTTPException)):
                    result.problem = "network_error"
                return result
            finally:
                try:
                    if timer is not None:
                        timer.cancel()
                        timer.join()
                    if connection is not None:
                        connection.close()
                finally:
                    if host_lock is not None:
                        if expired_pause and host not in self.deferred:
                            failed = result.problem in {"timeout", "network_error", "dns_error", "access_challenge"} or (
                                result.status in {408, 500, 502, 503, 504, 520, 521, 522, 523, 524})
                            if failed:
                                delay = ACCESS_PAUSE_SECONDS if result.problem == "access_challenge" else (
                                    DNS_PAUSE_SECONDS if result.problem == "dns_error" else TRANSIENT_PAUSE_SECONDS)
                                reason = result.problem if result.problem in {"dns_error", "access_challenge"} else "transient_error"
                                pause = HostPause(result.status, reason, "", result.access_provider, time.time() + delay)
                                self.deferred[host] = pause
                                self._annotate_pause(result, host, pause)
                        host_lock.release()
        result.problem = "redirect_limit"
        result.error = "The redirect limit of 12 was reached"
        return result

    def _record_access_result(self, host: str, response: http.client.HTTPResponse, result: Response) -> None:
        provider = _challenge_provider(response, result.body)
        retry_header = response.getheader("Retry-After")
        retry = _retry_time(retry_header)
        rate_limited = response.status == 429 or (response.status == 503 and bool(retry_header))
        streak = 0
        if provider:
            previous, count = self.challenge_streaks.get(host, ("", 0))
            streak = count + 1 if previous == provider else 1
            self.challenge_streaks[host] = provider, streak
            result.problem = "access_challenge"
            result.access_provider = provider
            result.error = f"{provider} access challenge (HTTP {response.status})"
        else:
            self.challenge_streaks.pop(host, None)
            if rate_limited:
                result.problem = "rate_limited"
                result.error = f"Request rate limited (HTTP {response.status})"
        if rate_limited or streak >= 2:
            kind = "access_challenge" if provider else "rate_limited"
            until = retry_deadline(retry, default_seconds=15 * 60) if rate_limited else time.time() + ACCESS_PAUSE_SECONDS
            pause = HostPause(response.status, kind, retry, provider, until)
            self.deferred[host] = pause
            self._annotate_pause(result, host, pause)

    @staticmethod
    def _annotate_pause(result: Response, host: str, pause: HostPause) -> None:
        result.retry_after = pause.retry_after
        result.access_provider = pause.provider
        result.pause_reason = pause.reason
        result.paused_host = host
        result.pause_until = pause.until


def _challenge_provider(response: http.client.HTTPResponse, body: bytes) -> str:
    if response.status == 200 and akamai_interstitial(body, response.getheader("Server", "")):
        return "Akamai"
    if response.getheader("cf-mitigated", "").lower() == "challenge":
        return "Cloudflare"
    if response.getheader("x-vercel-mitigated", "").lower() == "challenge":
        return "Vercel"
    if response.status in {403, 429, 503}:
        head = body[:16_000].lower()
        if (b'cloudflare' in head and (b'sorry, you have been blocked' in head or b'attention required' in head)):
            return 'Cloudflare'
        if b"vercel security checkpoint" in head:
            return "Vercel"
        if b"enable javascript and cookies to continue" in head:
            return "the security provider"
    return ""


def akamai_interstitial(body: bytes, server: str) -> bool:
    if "akamaighost" not in (server or "").casefold():
        return False
    return any(b"bm-verify=" in meta and re.search(rb"\bhttp-equiv\s*=\s*['\"]?refresh\b", meta)
               for meta in re.findall(rb"<meta\b[^>]*>", body[:16_000].lower()))


def access_mode(response: Response) -> str:
    """Distinguish rate limits, explicit denial and executable challenge pages."""
    body = response.body[:16_000].lower()
    if response.status == 429 or response.problem == 'rate_limited':
        return 'rate_limit'
    if response.access_provider == "Akamai":
        return 'blocked'
    if response.status in {403,503} and b'cloudflare' in body and (
            b'sorry, you have been blocked' in body or b'attention required' in body):
        return 'blocked'
    if response.status in {403,503} and (response.problem == 'access_challenge' or
            b'enable javascript and cookies to continue' in body or b'verifying you are human' in body):
        return 'javascript_challenge'
    return ''


def _retry_time(value: str | None) -> str:
    if not value:
        return ""
    if value.isdecimal():
        return f"{value} s"
    try:
        return parsedate_to_datetime(value).isoformat()
    except (ValueError, TypeError, OverflowError):
        return ""


def retry_deadline(retry: str, *, default_seconds: int, now: float | None = None) -> float:
    if now is None:
        now = time.time()
    try:
        if retry.endswith((" s", " с")):
            latest = datetime(9999, 12, 31, tzinfo=timezone.utc).timestamp()
            return now + max(1, min(int(retry[:-2]), int(latest - now)))
        if retry:
            stamp = datetime.fromisoformat(retry)
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=timezone.utc)
            return max(now + 1, stamp.timestamp())
    except (ValueError, OSError, OverflowError):
        pass
    return now + default_seconds
