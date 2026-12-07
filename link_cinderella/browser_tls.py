"""One browser-consistent TLS attempt for an executable access challenge."""
import time
from urllib.parse import urlsplit
from .net import Response, _public_addresses, access_mode, url_for_fetch

VERSION=1


def fetch_browser_tls(client, seed, limit=2_000_000):
    if access_mode(seed)!='javascript_challenge' or seed.status==429:
        return None
    host=urlsplit(seed.final_url).hostname
    attempted=getattr(client,'browser_tls_hosts',None)
    if attempted is None:
        attempted=client.browser_tls_hosts=set()
    if host in attempted or any(a.get('request_profile')=='browser_tls' for a in seed.attempts):
        return None
    try:
        from curl_cffi.requests import Session
        from curl_cffi import CurlOpt
    except ImportError:
        return None
    attempted.add(host)
    result=Response(seed.requested_url,seed.final_url,history=list(seed.history))
    current=seed.final_url;seen=set();started=client.requests;deadline=time.monotonic()+30
    try:
        for _ in range(8):
            current=url_for_fetch(current);parts=urlsplit(current);host=parts.hostname
            result.final_url=current
            result.status=None;result.body=b'';result.media_type='';result.response_headers={}
            if current in seen:
                result.error='Redirect loop during browser TLS retrieval';result.problem='redirect_loop';break
            seen.add(current)
            if host in client.deferred:
                result.error='Requests to this host are paused';result.problem='deferred';break
            if ((client.request_limit is not None and client.requests>=client.request_limit) or
                    (client.byte_limit is not None and client.received_bytes>=client.byte_limit)):
                result.error='The recovery budget was reached';result.problem='budget_exhausted';break
            remaining=deadline-time.monotonic()
            if remaining<=0:
                result.error='Browser TLS retrieval timed out';result.problem='timeout';break
            port=443 if parts.scheme=='https' else 80
            addresses=_public_addresses(host,port)
            address=addresses[0]
            if ':' in address:address='['+address+']'
            wait=client.last_request.get(host,0)+client.interval-time.monotonic()
            if wait>0:time.sleep(wait)
            client.last_request[host]=time.monotonic()
            capacity=min(limit,client.byte_limit-client.received_bytes) if client.byte_limit is not None else limit
            chunks=[];received=0;truncated=False
            def receive(data):
                nonlocal received,truncated
                available=max(0,capacity-received)
                chunks.append(data[:available]);received+=len(data)
                client.received_bytes+=len(data)
                if received>capacity:
                    truncated=True;return 0
                return len(data)
            with Session(impersonate='chrome',trust_env=False,curl_options={
                    CurlOpt.RESOLVE:[f'{host}:{port}:{address}'],CurlOpt.MAXFILESIZE_LARGE:capacity,
                    CurlOpt.PROXY:''}) as session:
                client.requests+=1
                response=session.get(current,timeout=min(client.timeout,remaining),allow_redirects=False,
                                     verify=True,http_version='v2',content_callback=receive)
            result.status=response.status_code;result.body=b''.join(chunks);result.truncated=truncated
            result.media_type=response.headers.get('content-type','').split(';')[0].lower()
            result.response_headers={k:response.headers[k] for k in ('Server','CF-Ray','cf-mitigated','Retry-After') if k in response.headers}
            result.transport_verified=parts.scheme=='https'
            class Headers:
                status=response.status_code
                def getheader(self,key,default=None):return response.headers.get(key,default)
            client._record_access_result(host,Headers(),result)
            location=response.headers.get('location')
            if result.status in {301,302,303,307,308} and location:
                following=url_for_fetch(location,current)
                result.history.append({'url':current,'status':result.status,'to':following})
                current=following;result.final_url=current
                continue
            break
        else:
            result.error='The browser TLS redirect limit was reached';result.problem='redirect_limit'
    except Exception as exc:
        result.error=str(exc).splitlines()[0][:300];result.problem='browser_tls_error'
        result.body=b''.join(locals().get('chunks',[]))
        result.truncated=locals().get('truncated',False)
    result.attempts=[*seed.attempts,{'url':seed.final_url,'final_url':result.final_url,'at':result.at,
        'status':result.status,'problem':result.problem,'error':result.error,'history':result.history,
        'headers':result.response_headers,'request_profile':'browser_tls','transport_version':VERSION,
        'requests':client.requests-started}]
    return result
