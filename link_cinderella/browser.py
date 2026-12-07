from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .net import Fetcher, Response, same_site, site_host, url_for_fetch, _public_addresses, access_mode
from urllib.parse import urlsplit
from functools import wraps
from .browser_deadline import BrowserDeadline


def is_internal_page(url: str) -> bool:
    return bool(url) and urlsplit(url).scheme not in {"http", "https"}


def _native_browser_allowed(seed: Response) -> bool:
    return (access_mode(seed) not in {"blocked", "javascript_challenge", "rate_limit"}
            and seed.problem not in {"deferred", "tls_certificate_error", "budget_exhausted", "dns_error"})


def native_browser_eligible(seed: Response) -> bool:
    return _native_browser_allowed(seed) and (
        seed.status in {403, 503} or seed.problem in {"access_challenge", "timeout", "network_error"}
    )


def bounded_page(method):
    @wraps(method)
    def render(self, seed):
        if not self.browser:
            return method(self, seed)
        for retry in (False, True):
            deadline = None
            try:
                if not self.browser.is_connected():
                    self._launch_browser()
                deadline = BrowserDeadline(self.browser, self.page_timeout)
                result = method(self, seed)
            except Exception as exc:
                if deadline is not None and deadline.expired:
                    result = BrowserResult('failed', seed.final_url)
                elif self.browser.is_connected() and type(exc).__name__ != 'TargetClosedError':
                    raise
                elif retry:
                    return BrowserResult('failed', seed.final_url,
                                         problem='The isolated browser exited. The audit continued')
                else:
                    continue
            finally:
                if deadline is not None:
                    deadline.cancel()
            if deadline.expired:
                result.state = 'failed'
                result.problem = (f'The JavaScript check reached its time limit ({self.page_timeout:g} s). '
                                  'The isolated browser stopped and the audit continued')
            return result
    return render


@dataclass
class BrowserResult:
    state: str
    final_url: str
    title: str = ""
    visible_text: str = ""
    dom: bytes = b""
    navigation: list[dict] = field(default_factory=list)
    hidden_anchors: list[dict] = field(default_factory=list)
    problem: str = ""
    skipped_requests: int = 0
    resource_errors: int = 0
    main_status: int | None = None
    limited_resources: list[dict[str, str]] = field(default_factory=list)
    transport_profile: str = ''
    transport_bytes: int = 0
    transport_connections: int = 0
    transport_version: int = 0


class BrowserRenderer:
    """Executes page JavaScript in a disposable Chromium context using audited public GETs."""

    def __init__(self, *, executable: str | None = None, settle_ms: int = 900,
                 fetcher: Fetcher | None = None, page_timeout: float = 40):
        self.executable = executable
        self.settle_ms = settle_ms
        self.page_timeout = page_timeout
        self.fetcher = fetcher or Fetcher(timeout=2.2, interval=0.15)
        self.playwright: Any = None
        self.browser: Any = None
        self.native_paused = set()
        self.challenge_attempted = set()

    def __enter__(self):
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:
            raise ValueError('Install browser support: pip install ".[browser]"') from exc
        self.playwright = sync_playwright().start()
        try:
            self._launch_browser()
        except Exception as exc:
            self.playwright.stop()
            raise ValueError(f"Could not start isolated Chromium: {str(exc).splitlines()[0]}") from exc
        return self

    def _launch_browser(self):
        options = {"executable_path": self.executable} if self.executable else {}
        self.browser = self.playwright.chromium.launch(
                headless=True, chromium_sandbox=True, **options,
                args=["--proxy-server=http://127.0.0.1:9", "--proxy-bypass-list=<-loopback>",
                      "--disable-quic", "--disable-background-networking", "--no-first-run"],
            )

    def __exit__(self, exc_type, exc, tb):
        try:
            if self.browser:
                self.browser.close()
        finally:
            if self.playwright:
                self.playwright.stop()

    @bounded_page
    def render(self, seed: Response) -> BrowserResult:
        result = BrowserResult("failed", seed.final_url)
        if not self.browser:
            result.problem = "The browser is not running"
            return result
        context = self.browser.new_context(service_workers="block", accept_downloads=False,
                                           permissions=[], viewport={"width": 1280, "height": 900})
        page = context.new_page()
        page.set_default_timeout(3500)
        fetched = {seed.final_url: seed}
        document_host = site_host(seed.final_url)
        budget = {"documents": 4, "resources": 12}
        larger_script_available = True

        def record_limit(url: str, kind: str, reason: str) -> None:
            entry = {"host": site_host(url), "type": kind, "reason": reason}
            if entry not in result.limited_resources and len(result.limited_resources) < 16:
                result.limited_resources.append(entry)

        def handle(route):
            nonlocal document_host, larger_script_available
            request = route.request
            is_main = request.is_navigation_request() and request.resource_type == "document"
            try:
                is_main = is_main and request.frame == page.main_frame
                url = url_for_fetch(request.url)
                allowed_asset = (request.resource_type in {"script", "stylesheet", "xhr", "fetch"}
                                 and same_site(url, document_host))
                if request.method != "GET" or not (is_main or allowed_asset):
                    result.skipped_requests += 1
                    if request.resource_type in {"xhr", "fetch", "eventsource"}:
                        record_limit(url, request.resource_type, "browser access policy")
                    route.abort()
                    return
                limit = "documents" if is_main else "resources"
                if budget[limit] <= 0:
                    result.skipped_requests += 1
                    if is_main or request.resource_type in {"script", "xhr", "fetch"}:
                        record_limit(url, request.resource_type, "request limit")
                    route.abort()
                    return
                budget[limit] -= 1
                if url not in fetched:
                    response = self.fetcher.fetch(url, limit=1_500_000 if is_main else 600_000)
                    if (larger_script_available and request.resource_type == "script"
                            and response.status == 200 and response.truncated
                            and response.final_url == url):
                        larger_script_available = False
                        response = self.fetcher.fetch(url, limit=3_000_000)
                    fetched[url] = response
                response = fetched[url]
                if is_main:
                    document_host = site_host(response.final_url)
                    result.navigation.append({"url": url, "final_url": response.final_url, "status": response.status,
                                              "history": response.history, "error": response.error})
                if not response.status or response.error or response.truncated:
                    result.resource_errors += 1
                    if response.truncated:
                        record_limit(url, request.resource_type, "response size limit")
                    route.abort()
                    return
                if request.resource_type in {"xhr", "fetch", "script"} and response.status >= 400:
                    record_limit(url, request.resource_type, f"HTTP {response.status}")
                if response.final_url != url:
                    fetched[response.final_url] = response
                    route.fulfill(status=302, headers={"Location": response.final_url})
                    return
                if is_main:
                    result.main_status = response.status
                mime = response.media_type or ("text/html" if is_main else "application/octet-stream")
                route.fulfill(status=response.status, headers={"Content-Type": mime}, body=response.body)
            except Exception:
                result.resource_errors += 1
                try:
                    route.abort()
                except Exception:
                    pass

        try:
            context.route("**/*", handle)
            context.route_web_socket("**/*", lambda route: route.close())
            page.on("popup", lambda popup: popup.close())
            try:
                page.goto(seed.final_url, wait_until="domcontentloaded", timeout=5500)
            except Exception as exc:
                result.problem = str(exc).splitlines()[0][:300]
            page.wait_for_timeout(self.settle_ms)
            if is_internal_page(page.url) or not result.main_status:
                result.final_url = page.url
                result.problem = result.problem or "The browser did not retrieve the destination page"
                return result
            snapshot_script = r'''() => ({
                url: location.href, title: document.title,
                html: document.documentElement.outerHTML.slice(0, 2500000),
                text: (document.body?.innerText || '').slice(0, 12000),
                anchors: [...document.querySelectorAll('a[href]')].slice(0, 2000).flatMap(a => {
                    let reason = '';
                    for (let n=a; n && n.nodeType===1; n=n.parentElement) {
                        const s = getComputedStyle(n), r=n.getBoundingClientRect();
                        if (s.display === 'none' || s.visibility === 'hidden' || s.opacity === '0') {
                            reason = 'CSS ' + s.display + ' / ' + s.visibility + ' / ' + s.opacity; break;
                        }
                        if ((s.position === 'absolute' || s.position === 'fixed') && (r.right < 0 || r.bottom < 0)) {
                            reason = 'element positioned offscreen'; break;
                        }
                    }
                    return [{href:a.href, anchor:(a.textContent||'').trim().slice(0,250),
                             html:a.outerHTML.slice(0,500), hidden_by:reason}];
                })
            })'''
            # A redirect may replace the execution context between load and DOM inspection.
            # Retry the observation, not the download, and keep all navigation evidence.
            for snapshot_attempt in range(3):
                try:
                    observation = page.evaluate(snapshot_script)
                    break
                except Exception as exc:
                    if snapshot_attempt == 2 or not any(message in str(exc).lower() for message in
                            ('execution context was destroyed', 'cannot find context', 'navigation')):
                        raise
                    page.wait_for_timeout(250)
                    try:
                        page.wait_for_load_state('domcontentloaded', timeout=3500)
                    except Exception:
                        pass
            result.final_url = observation["url"]
            if is_internal_page(result.final_url):
                result.problem = result.problem or "The browser opened an internal error page"
                return result
            result.title = observation["title"][:300]
            result.visible_text = observation["text"]
            anchors = observation["anchors"]
            visible = {a["href"] for a in anchors if not a["hidden_by"]}
            result.hidden_anchors = [a for a in anchors if a["hidden_by"] and a["href"] not in visible]
            result.dom = observation['html'].encode('utf-8')[:2_500_000]
            result.state = ("partial" if result.resource_errors or result.problem or result.limited_resources
                            else "rendered")
            return result
        except Exception as exc:
            result.problem = str(exc).splitlines()[0][:300]
            result.final_url = page.url
            return result
        finally:
            try:
                context.close()
            except Exception:
                if self.browser.is_connected():
                    raise

    def render_challenge(self, seed: Response) -> BrowserResult | None:
        """One real-TLS JS session for an automatic challenge; never clicks CAPTCHA."""
        import time
        from .egress import BrowserGateway
        host=urlsplit(seed.final_url).hostname or ''
        if (access_mode(seed) != "javascript_challenge" or host in self.challenge_attempted
                or self.fetcher.host_paused(seed.final_url)):
            return None
        self.challenge_attempted.add(host)
        result=BrowserResult('failed',seed.final_url,transport_profile='native_js',transport_version=2)
        browser=context=None
        with BrowserGateway() as gateway:
            try:
                browser=self.playwright.chromium.launch(headless=True,chromium_sandbox=True,
                    **({'executable_path':self.executable} if self.executable else {}),
                    proxy={'server':gateway.address,'bypass':'<-loopback>'},
                    args=['--disable-quic','--disable-background-networking','--no-first-run',
                          '--force-webrtc-ip-handling-policy=disable_non_proxied_udp'])
                context=browser.new_context(service_workers='block',accept_downloads=False,permissions=[])
                page=context.new_page()
                context.route_web_socket('**/*',lambda route:route.close())
                page.on('popup',lambda popup:popup.close())
                session=context.new_cdp_session(page)
                session.send('Network.enable')
                main_frame=session.send('Page.getFrameTree')['frameTree']['frame']['id']
                remaining=50
                def pause(event):
                    nonlocal remaining
                    rid=event['requestId']; request=event['request']
                    try:
                        url=url_for_fetch(request['url']); parts=urlsplit(url)
                        cf=parts.hostname=='challenges.cloudflare.com'
                        navigation=event.get('resourceType')=='Document'
                        main=event.get('frameId')==main_frame
                        post=(request['method']=='POST' and
                              ((same_site(url,site_host(seed.final_url)) and parts.path.startswith('/cdn-cgi/challenge-platform/'))
                               or (cf and parts.path.startswith(('/cdn-cgi/','/turnstile/'))))
                              and len(request.get('postData','').encode())<=128_000)
                        allowed=(remaining>0 and (request['method']=='GET' or post)
                                 and (not navigation or main or cf))
                        if allowed:
                            remaining-=1
                            session.send('Fetch.continueRequest',{'requestId':rid})
                        else:
                            result.skipped_requests+=1
                            session.send('Fetch.failRequest',{'requestId':rid,'errorReason':'BlockedByClient'})
                    except Exception:
                        result.skipped_requests+=1
                        try: session.send('Fetch.failRequest',{'requestId':rid,'errorReason':'BlockedByClient'})
                        except Exception: pass
                session.on('Fetch.requestPaused',pause)
                session.send('Fetch.enable',{'patterns':[{'urlPattern':'*','requestStage':'Request'}]})
                def response_received(response):
                    if response.request.is_navigation_request() and response.frame==page.main_frame:
                        result.main_status=response.status
                        result.navigation.append({'url':response.url,'status':response.status})
                        if response.status in {429, 503} and self.fetcher.record_browser_rate_limit(
                            response.url, response.status, response.header_value("retry-after")
                        ):
                            gateway.limit = "The site rate limited the browser check"
                            gateway.deadline = time.monotonic()
                page.on('response',response_received)
                try:
                    page.goto(seed.final_url,wait_until='domcontentloaded',timeout=12000)
                except Exception as exc:
                    result.problem=str(exc).splitlines()[0][:250]
                if not result.main_status or is_internal_page(page.url):
                    result.final_url = page.url
                    return result
                while time.monotonic()<gateway.deadline-2:
                    if gateway.limit: break
                    page.wait_for_timeout(800)
                    text=page.locator('body').inner_text(timeout=1000)[:12000]
                    if result.main_status and result.main_status<400 and not any(
                            word in text.lower() for word in ('verifying you are human','enable javascript and cookies','just a moment')):
                        break
                    if 'sorry, you have been blocked' in text.lower(): break
                result.final_url=page.url
                if is_internal_page(result.final_url):
                    result.problem = result.problem or "The browser opened an internal error page"
                    return result
                result.title=page.title()[:300]
                result.visible_text=page.locator('body').inner_text(timeout=1000)[:12000]
                result.dom=page.content().encode()[:2_500_000]
                result.hidden_anchors=page.evaluate(r'''() => [...document.querySelectorAll('a[href]')].slice(0,2000).flatMap(a=>{
                    for(let n=a;n&&n.nodeType===1;n=n.parentElement){
                        const s=getComputedStyle(n),r=n.getBoundingClientRect();
                        if(s.display==='none'||s.visibility==='hidden'||s.opacity==='0'||
                           ((s.position==='absolute'||s.position==='fixed')&&(r.right<0||r.bottom<0)))
                            return [{href:a.href,anchor:(a.textContent||'').trim().slice(0,250),html:a.outerHTML.slice(0,500),hidden_by:'CSS/computed layout'}];
                    } return [];
                })''')
                if result.main_status and result.main_status<400 and result.dom:
                    result.state='partial' if result.skipped_requests or gateway.limit or gateway.denials else 'rendered'
                    result.problem='' if not gateway.limit else gateway.limit
                else:
                    result.state='partial' if result.dom else 'failed'
                    result.problem=(result.problem+'; ' if result.problem else '')+'The site challenged the automated browser session. Further attempts on this host were stopped'
                    self.native_paused.add(host)
                if remaining<=0 or gateway.limit:
                    result.limited_resources.append({'host':host,'type':'native_js','reason':gateway.limit or '50-request limit'})
                if gateway.denials:
                    result.limited_resources.append({'host':host,'type':'native_js','reason':'; '.join(gateway.denials)[:350]})
            except Exception as exc:
                result.problem=str(exc).splitlines()[0][:300]
            finally:
                result.transport_bytes=gateway.bytes
                result.transport_connections=gateway.connections
                if gateway.denials and not result.limited_resources:
                    result.limited_resources.append({'host':host,'type':'native_js','reason':'; '.join(gateway.denials)[:350]})
                if result.main_status is None or result.main_status>=400:
                    self.native_paused.add(host)
                if context: context.close()
                if browser: browser.close()
        return result

    def fetch_native(self, seed: Response, limit=2_000_000) -> Response | None:
        """One native-TLS document attempt. JS/assets are handled by render().

        Each allowed hostname is resolved, checked and pinned before Chromium starts.
        No POST, scripts, frames, WebSocket or new-origin navigation is permitted.
        A blocked native attempt pauses this transport for that host.
        """
        if not _native_browser_allowed(seed) or self.fetcher.host_paused(seed.final_url):
            return None
        host = urlsplit(seed.final_url).hostname or ''
        if host in self.native_paused:
            return None
        if any(a.get('request_profile') == 'native_browser' for a in seed.attempts):
            if seed.status != 200:
                self.native_paused.add(host)
            return None
        if not native_browser_eligible(seed):
            return None
        result = Response(seed.requested_url, seed.final_url, history=list(seed.history))
        browser = context = None
        try:
            mappings, allowed = [], set()
            for candidate in dict.fromkeys([host, host.removeprefix('www.') if host.startswith('www.') else 'www.' + host]):
                try:
                    addresses = _public_addresses(candidate, 443)
                except (OSError, ValueError):
                    if candidate == host:
                        raise
                    continue
                address = next((a for a in addresses if ':' not in a), addresses[0])
                if ':' in address:
                    address = '[' + address + ']'
                mappings.append('MAP ' + candidate + ' ' + address)
                allowed.add(candidate)
            browser = self.playwright.chromium.launch(headless=True, chromium_sandbox=True,
                **({'executable_path':self.executable} if self.executable else {}),
                args=['--no-proxy-server','--disable-background-networking','--disable-quic',
                      '--host-resolver-rules=' + ','.join([*mappings, 'MAP * ~NOTFOUND'])])
            context = browser.new_context(service_workers='block',accept_downloads=False,java_script_enabled=False)
            page = context.new_page()
            documents = []
            budget = {'requests':4,'bytes':0,'exhausted':False}
            context.route_web_socket('**/*',lambda route:route.close())
            page.on('popup',lambda popup:popup.close())
            page.on('response',lambda response: documents.append(response) if response.request.is_navigation_request() else None)
            session = context.new_cdp_session(page)
            session.send('Network.enable')
            main_frame = session.send('Page.getFrameTree')['frameTree']['frame']['id']
            def paused(event):
                request_id = event['requestId']
                try:
                    request = event['request']
                    parts = urlsplit(url_for_fetch(request['url']))
                    if 'responseStatusCode' in event:
                        headers = {h['name'].lower():h['value'] for h in event.get('responseHeaders',[])}
                        location = headers.get('location')
                        if 300 <= event['responseStatusCode'] < 400 and location:
                            following = urlsplit(url_for_fetch(location,request['url']))
                            if following.hostname not in allowed:
                                session.send('Fetch.failRequest',{'requestId':request_id,'errorReason':'BlockedByClient'})
                                return
                        if int(headers.get('content-length','0')) > limit:
                            budget['exhausted'] = True
                            session.send('Fetch.failRequest',{'requestId':request_id,'errorReason':'BlockedByClient'})
                            return
                        session.send('Fetch.continueResponse',{'requestId':request_id})
                    elif (request['method'] == 'GET' and event.get('resourceType') == 'Document'
                          and event.get('frameId') == main_frame and parts.hostname in allowed
                          and budget['requests'] > 0 and not self.fetcher.host_paused(request["url"])):
                        budget['requests'] -= 1
                        session.send('Fetch.continueRequest',{'requestId':request_id})
                    else:
                        session.send('Fetch.failRequest',{'requestId':request_id,'errorReason':'BlockedByClient'})
                except Exception:
                    try:
                        session.send('Fetch.failRequest',{'requestId':request_id,'errorReason':'BlockedByClient'})
                    except Exception:
                        pass
            session.on('Fetch.requestPaused',paused)
            session.send('Fetch.enable',{'patterns':[{'urlPattern':'*','requestStage':'Request'},
                                                    {'urlPattern':'*','requestStage':'Response'}]})
            def received(event):
                budget['bytes'] += event.get('dataLength',0)
                if budget['bytes'] > limit and not budget['exhausted']:
                    budget['exhausted'] = True
                    try:
                        session.send('Page.stopLoading')
                    except Exception:
                        pass
            session.on('Network.dataReceived',received)
            try:
                page.goto(seed.final_url,wait_until='domcontentloaded',timeout=10000)
            except Exception as exc:
                result.error = str(exc).splitlines()[0][:300]
            if not documents:
                result.problem = 'native_browser_error'
                return result
            response = documents[-1]
            headers = response.all_headers()
            result.status, result.final_url = response.status, response.url
            result.media_type = headers.get('content-type','').split(';')[0].lower()
            result.response_headers = {key:headers[key.lower()] for key in ('Server','CF-Ray','Retry-After') if key.lower() in headers}
            pause = self.fetcher.record_browser_rate_limit(result.final_url, result.status, headers.get("retry-after"))
            result.history = list(seed.history)
            for redirect in documents[:-1]:
                following = redirect.all_headers().get('location')
                if following:
                    result.history.append({'url':redirect.url,'status':redirect.status,'to':url_for_fetch(following,redirect.url)})
            if budget['exhausted']:
                result.truncated, result.problem, result.error = True, 'native_byte_limit', 'The browser response reached its data limit'
            else:
                body = response.body()
                result.body, result.truncated = body[:limit],len(body)>limit
                if 200 <= response.status < 300:
                    result.error = ''
                else:
                    result.problem = 'rate_limited' if response.status == 429 else 'access_challenge'
                    result.error = f'Native browser returned HTTP {response.status}'
                    result.access_provider = 'Cloudflare' if 'cloudflare' in headers.get('server','').lower() else ''
            if pause:
                result.problem = "rate_limited"
                self.fetcher._annotate_pause(result, urlsplit(result.final_url).hostname, pause)
            return result
        except Exception as exc:
            result.problem, result.error = 'native_browser_error', str(exc).splitlines()[0][:300]
            return result
        finally:
            result.attempts = [*seed.attempts, {'url':seed.final_url,'final_url':result.final_url,'at':result.at,
                'status':result.status,'error':result.error,'problem':result.problem,'request_profile':'native_browser',
                'history':result.history,'requests':max(1,len(locals().get('documents',[])))}]
            if result.status != 200 or result.error:
                self.native_paused.add(host)
            if context: context.close()
            if browser: browser.close()
