import json
import ipaddress
import os
from pathlib import Path
import socket
import ssl
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch

from link_cinderella.browser import BrowserRenderer
from link_cinderella.destination_recovery import recover_destination, refresh_address_findings, reuse_related_observation, variants
from link_cinderella.egress import BrowserGateway
from link_cinderella.html import analyze_destination
from link_cinderella.net import Fetcher, Response, access_mode
from link_cinderella.recovery import ArticleRecovery
from link_cinderella.semantic import _build_review_item, validate_verdict
from link_cinderella.run import Options, run, cleanup, review_saved
from link_cinderella.agent_review import AssistantReview

URL='https://project.example/'


class DestinationRecoveryTest(unittest.TestCase):
    def test_a_retried_exact_url_reuses_success_and_refreshes_expired_alias_failures(self):
        variant, _ = variants(URL)
        seed = Response(URL, URL, problem="timeout")
        previous = {"destination_recovery_version": 1, "supplemental": [
            {"requested_url": variant, "final_url": variant, "scope": "related_url", "http_status": 200,
             "raw_evidence": "evidence/previous.response.gz"},
        ]}
        recovery = MagicMock()
        recovery.stop_reason = ""
        with tempfile.TemporaryDirectory() as folder:
            decision = analyze_destination(seed)
            recover_destination(decision, seed, recovery, Path(folder), previous, refresh=True)
            recovery.fetch.assert_not_called()
            self.assertEqual(decision["supplemental"], previous["supplemental"])
            self.assertEqual(decision["technical_state"], "unverified")

            previous["supplemental"][0].update(http_status=None, fetch_problem="timeout", at="2020-01-01T00:00:00+00:00")
            recovery.fetch.return_value = Response(variant, variant, 200, "text/html", b"<p>Available now</p>")
            refreshed = analyze_destination(seed)
            recover_destination(refreshed, seed, recovery, Path(folder), previous, refresh=True)
            recovery.fetch.assert_called_once_with(variant, limit=500_000, diagnostic_tls=False)
            self.assertEqual(refreshed["supplemental"][0]["http_status"], 200)
            self.assertEqual(refreshed["supplemental"][0]["scope"], "related_url")

    def test_previous_run_yields_dated_substitution_without_live_confirmation(self):
        source = "https://news.example/article"

        class Network:
            def __init__(self, blocked):
                self.blocked = blocked

            def fetch(self, url):
                if url == source:
                    body = f'<article><p>Use the <a href="{URL}">old exchange</a> to buy bitcoin.</p></article>'
                    return Response(url, url, 200, "text/html", body.encode())
                if self.blocked:
                    return Response(url, url, 403, at="2026-11-23T12:00:00+00:00")
                return Response(url, url, 200, "text/html", b"<title>Roof repair service</title><p>We replace roof tiles.</p>",
                                at="2026-10-31T12:00:00+00:00")

        with tempfile.TemporaryDirectory() as folder:
            previous, current, replay = (Path(folder) / name for name in ("previous", "current", "replay"))
            for location, blocked in ((previous, False), (current, True)):
                run(location, Options(urls=[source], capture_for_review=True, max_recovery_requests=0, assistant_search=False),
                    fetcher=Network(blocked))
            review_saved(current, replay, capture_for_review=True, source_runs=(previous,))
            review = AssistantReview(replay)
            item = review.batch()["items"][0]
            self.assertEqual(item["destination_evidence_scopes"]["d_dated"], "dated_page")
            self.assertIn("Roof repair service", item["destination_evidence"]["d_dated"])
            review.submit([{"id": item["id"], "pass": item["pass"], "state": "replaced",
                            "article_evidence_id": "a1", "destination_evidence_id": "d_dated",
                            "explanation": "The captured page offered roof repair services."}])
            self.assertEqual(review.batch()["remaining"], 0)
            review.finish()
            report = json.loads((replay / "reviewed" / "report.json").read_text(encoding="utf-8"))
            result = report["occurrences"][0]
            self.assertEqual(result["semantic"]["state"], "not_established")
            dated = result["editorial_review"]["dated_substitution"]
            self.assertTrue(dated["at"].startswith("2026-10-31"))
            self.assertEqual(report["summary"]["substitution_addresses"], 0)
            self.assertEqual(report["summary"]["dated_substitution_addresses"], 1)
            self.assertTrue((replay / "reviewed" / dated["evidence_file"]).is_file())

    def test_existing_www_variant_replaces_budget_warning_with_related_evidence(self):
        exact = "https://www.project.example/"
        decision = analyze_destination(Response(exact, exact, problem="timeout", error="TLS timeout"))
        decision["destination_recovery_stop"] = "Recovery budget exhausted"
        refresh_address_findings(decision)
        related = {"requested_url": URL, "http_status": 200, "raw_evidence": "evidence/response.gz",
                   "excerpt": "Registration form", "transport_verified": True}
        self.assertTrue(reuse_related_observation(decision, {URL: related}))
        refresh_address_findings(decision)
        self.assertNotIn("destination_recovery_limited", {f["kind"] for f in decision["findings"]})
        self.assertEqual(decision["supplemental"][0]["scope"], "related_url")
        self.assertEqual(decision["technical_state"], "unverified")

    def test_cached_native_failure_is_not_retried_and_old_transport_version_is_invalidated(self):
        from link_cinderella.reuse import ReusingRenderer
        saved=MagicMock();saved.reused_browser=set()
        saved.destinations={URL:{'browser':{'state':'failed','final_url':URL,'problem':'blocked',
            'transport_profile':'native_js','transport_version':2}}}
        class Browser:
            calls=0
            def render_challenge(self,seed):self.calls+=1
        browser=Browser();wrapper=ReusingRenderer(saved,browser)
        result=wrapper.render_challenge(Response(URL,URL,403,problem='access_challenge'))
        self.assertEqual(result.state,'failed')
        self.assertEqual(browser.calls,0)
        saved.destinations[URL]['browser']['transport_version']=0
        wrapper.render_challenge(Response(URL,URL,403,problem='access_challenge'))
        self.assertEqual(browser.calls,1)

    def test_supplementary_evidence_survives_article_cleanup(self):
        source='https://news.example/article'
        class Network:
            def fetch(self,url):
                return (Response(url,url,200,'text/html',f'<article><p>Use the <a href="{URL}">old exchange</a>.</p></article>'.encode())
                        if url==source else Response(url,url,error='TLS timeout',problem='timeout'))
        class RecoveryClient:
            def fetch(self,url,limit):
                return Response(url,url,200,'text/html',b'<title>Different protocol</title><p>Electronic cash protocol.</p>')
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder)/'capture'
            run(root,Options(urls=[source],capture_for_review=True,assistant_search=False),fetcher=Network(),recovery_fetcher=RecoveryClient())
            review=AssistantReview(root)
            review.submit([dict(id=0,state='not_established',article_evidence_id='a1',risk_kind='purpose_changed',
                                risk_evidence_id='d_s_0',risk_explanation='Другой вариант адреса показывает иной протокол.')])
            review.finish();cleanup(root,confirmed=True)
            final=json.loads((root/'reviewed/report.json').read_text(encoding='utf-8'))
            name=final['destinations'][0]['supplemental'][0]['raw_evidence']
            finding=next(f for f in final['occurrences'][0]['editorial_review']['findings']
                         if f['kind']=='environment')
            self.assertIn('Другой вариант адреса показывает иной протокол.',finding['statement'])
            self.assertEqual(finding['confidence'],'indicated')
            self.assertEqual(finding['evidence']['destination_evidence_id'],'d_s_0')
            self.assertTrue((root/'reviewed'/name).is_file())
            self.assertFalse((root/'articles').exists())

    @unittest.skipUnless(os.environ.get('LINK_CINDERELLA_TEST_BROWSER'),'не настроен браузер')
    def test_real_native_browser_cannot_bypass_gateway_for_loopback(self):
        local='https://127.0.0.1/'
        opened=[]; original=socket.create_connection
        def connect(address,*args,**kwargs):
            opened.append(address[0])
            return original(address,*args,**kwargs)
        with BrowserRenderer(executable=os.environ['LINK_CINDERELLA_TEST_BROWSER']) as renderer:
            with patch('link_cinderella.egress.socket.create_connection',side_effect=connect):
                result=renderer.render_challenge(Response(local,local,403,body=b'Enable JavaScript and cookies to continue'))
        self.assertEqual(result.state,'failed')
        self.assertTrue(all(ipaddress.ip_address(address).is_global for address in opened))
        self.assertTrue(any('Local or special-purpose' in x['reason'] for x in result.limited_resources))

    def test_gateway_enforces_one_shared_byte_cap(self):
        upstream,remote=socket.socketpair()
        try:
            remote.sendall(b'X'*100)
            with BrowserGateway(seconds=3,max_bytes=8) as gateway:
                with patch('link_cinderella.egress._public_addresses',return_value=['93.184.216.34']), \
                     patch('link_cinderella.egress.socket.create_connection',return_value=upstream):
                    with socket.socket() as client:
                        client.settimeout(2);client.connect(gateway.server.server_address)
                        client.sendall(b'CONNECT public.example:443 HTTP/1.1\r\n\r\n')
                        received=b''
                        while True:
                            data=client.recv(4096)
                            if not data:break
                            received+=data
                self.assertEqual(gateway.bytes,8)
                self.assertEqual(gateway.limit,'byte budget')
                self.assertEqual(received.split(b'\r\n\r\n',1)[1],b'X'*8)
        finally:
            upstream.close();remote.close()

    def test_variants_are_related_and_success_is_not_a_primary_page(self):
        class Client:
            requests=received_bytes=0
            def fetch(self,url,limit):
                self.called=url
                return Response(url,'https://other.example/',200,'text/html',b'<title>Other protocol</title><p>A different protocol.</p>')
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder); (root/'evidence').mkdir()
            client=Client(); recovery=ArticleRecovery(client,root/'cache',max_requests=2,source_runs=[])
            seed=Response(URL,URL,problem='timeout',error='TLS timeout')
            decision=analyze_destination(seed)
            recover_destination(decision,seed,recovery,root/'evidence')
            self.assertEqual(client.called,'http://www.project.example/')
            self.assertEqual(decision['technical_state'],'unverified')
            extra=decision['supplemental'][0]
            self.assertEqual(extra['scope'],'related_url')
            self.assertTrue((root/extra['raw_evidence']).is_file())
            again=analyze_destination(seed)
            with patch.object(client,'fetch',side_effect=AssertionError('must reuse')):
                recover_destination(again,seed,recovery,root/'evidence',decision)
            self.assertEqual(again['supplemental'],decision['supplemental'])
        self.assertEqual(variants('https://1.1.1.1/'),[])
        self.assertEqual(variants('https://api.account.project.example/'),[])

    def test_quarantine_does_not_follow_redirect_or_change_normal_tls(self):
        client=Fetcher(interval=0)
        response=MagicMock(status=301)
        response.getheader.side_effect=lambda key,default=None: {'Location':'https://claims.example/','Content-Type':'text/html'}.get(key,default)
        connection=MagicMock(); connection.getresponse.return_value=response
        connection.sock.getpeercert.return_value=b'public certificate'
        with patch.object(client,'_open',return_value=connection) as opening:
            result=client.fetch_tls_diagnostic(URL)
        self.assertEqual(opening.call_count,1)
        self.assertFalse(result.transport_verified)
        self.assertEqual(result.final_url,URL)
        self.assertEqual(result.history[-1]['to'],'https://claims.example/')
        response.read.assert_not_called()
        self.assertEqual(connection.request.call_args.args[:2],('GET','/'))
        self.assertEqual(client.tls.verify_mode,ssl.CERT_REQUIRED)
        self.assertTrue(client.tls.check_hostname)

    def test_resume_spent_budget_reuses_diagnostic_and_only_fetches_pending_hop(self):
        class Client:
            requests=received_bytes=0
            def fetch_tls_diagnostic(self,url,limit):
                return Response(url,url,301,'text/html',history=[{'url':url,'status':301,'to':'https://claims.example/'}],transport_verified=False)
            def fetch(self,url,limit):
                self.called=url
                return Response(url,url,200,'text/html',b'<title>Claims</title>')
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder); evidence=root/'evidence'; evidence.mkdir(); client=Client()
            seed=Response(URL,URL,problem='tls_certificate_error',error='expired')
            first=analyze_destination(seed)
            recover_destination(first,seed,ArticleRecovery(client,root/'cache',max_requests=1,source_runs=[]),evidence)
            self.assertTrue(first['destination_recovery_stop'])
            second=analyze_destination(seed)
            with patch.object(client,'fetch_tls_diagnostic',side_effect=AssertionError('already checked')):
                recover_destination(second,seed,ArticleRecovery(client,root/'cache',max_requests=3,source_runs=[]),evidence,first)
            self.assertEqual(client.called,'https://claims.example/')
            self.assertNotIn('destination_recovery_stop',second)
            self.assertEqual(second['supplemental'][-1]['http_status'],200)

    def test_scope_guard_rejects_false_preservation_but_keeps_warning(self):
        ref={'article_title':'Old exchange','anchor':'Old exchange','context':'Use Old exchange to trade.', 'url':URL}
        observation={'final_url':URL,'supplemental':[{'scope':'related_url','requested_url':'http://www.project.example/',
            'final_url':'https://other.example/','http_status':200,'at':'2026-11-18','title':'Other protocol',
            'excerpt':'Privacy preserving electronic cash protocol.'}]}
        item=_build_review_item(0,ref,observation)
        raw=dict(state='preserved',article_evidence_id='a1',destination_evidence_id='d_s_0',explanation='Same name.')
        self.assertTrue(validate_verdict(item,raw,'fixture')['evidence_error'])
        raw.update(state='not_established',risk_kind='purpose_changed',risk_evidence_id='d_s_0',
                   risk_explanation='На другом варианте адреса открыт иной протокол.')
        result=validate_verdict(item,raw,'fixture')
        self.assertEqual(result['state'],'not_established')
        self.assertIn('The exact link is unverified',result['alerts'][0]['summary'])

    def test_explicit_block_is_not_an_executable_challenge(self):
        blocked=Response(URL,URL,403,body=b'<title>Attention Required! | Cloudflare</title>Sorry, you have been blocked')
        challenge=Response(URL,URL,403,body=b'Enable JavaScript and cookies to continue')
        self.assertEqual(access_mode(blocked),'blocked')
        self.assertEqual(access_mode(challenge),'javascript_challenge')
        browser=BrowserRenderer()
        self.assertIsNone(browser.render_challenge(blocked))
        self.assertIsNone(browser.fetch_native(blocked))

    def test_generic_redirect_warns_and_normal_brand_homepage_does_not(self):
        for url,expected in [('https://source.example/reports/specific-market-report-through-2025',True),
                             ('https://source.example/2018/12/26/short-slug',True),
                             ('https://source.example/en/company',False)]:
            d={'requested_url':url,'final_url':'https://source.example/','history':[{'url':url,'status':301,'to':'https://source.example/'}],'findings':[]}
            refresh_address_findings(d)
            self.assertEqual(bool(d['findings']),expected)

    def test_sale_route_is_distinct_from_an_access_denial(self):
        from link_cinderella.run import _refresh_observation
        sale = 'https://www.hugedomains.com/domain_profile.cfm?d=project.example'
        response = Response(URL, sale, 403, problem='access_challenge', access_provider='Cloudflare')
        blocked = analyze_destination(response)
        _refresh_observation(blocked)
        self.assertEqual(blocked['availability']['state'], 'access_restricted')
        response.history = [{'url': URL, 'status': 302, 'to': sale}]
        listed = analyze_destination(response)
        _refresh_observation(listed)
        self.assertEqual(listed['availability']['state'], 'domain_sale_redirect')
        self.assertEqual(listed['source_state'], 'not_established')
        deferred = analyze_destination(Response(URL, sale, problem='deferred', transport_verified=False,
                                                history=response.history))
        _refresh_observation(deferred)
        self.assertEqual(deferred['availability']['state'], 'domain_sale_redirect')

    def test_sale_page_is_detected_on_exact_search_url_without_a_redirect(self):
        from link_cinderella.run import _refresh_observation
        search = URL + '?s=report'
        page = (b'<title>project.example for sale | Marketplace</title>'
                b'<main>Domain for sale. project.example. Buy now. Make an offer.</main>')
        observed = analyze_destination(Response(search, search, 200, 'text/html', page))
        _refresh_observation(observed)
        self.assertEqual(observed['availability']['state'], 'domain_sale_page')
        observed['browser'] = {'main_status': 200, 'final_url': search, 'title': 'Search results',
                               'state': 'rendered', 'visible_text': 'Results for report'}
        _refresh_observation(observed)
        self.assertEqual(observed['availability']['state'], 'readable')
        unrelated_copy = analyze_destination(Response(search, search, 200, 'text/html',
            page.replace(b'project.example', b'other.example')))
        _refresh_observation(unrelated_copy)
        self.assertEqual(unrelated_copy['availability']['state'], 'readable')

    def test_vietnamese_betting_title_flags_saved_identity(self):
        from link_cinderella.run import _refresh_observation
        d = analyze_destination(Response(URL, URL, 200, 'text/html', b'<title>Generic page</title>'))
        d['title'] = 'Example — Nhà Cái Cá Cược Bóng Đá, Lô Đề'
        _refresh_observation(d)
        self.assertIn('gambling_title', {f['kind'] for f in d['findings']})

    def test_semantic_queue_prioritizes_function_change_and_keeps_each_context(self):
        from link_cinderella.semantic import review_candidates
        stable = 'https://stable.example/'
        report = 'https://source.example/'
        refs = [
            {'fetch_url': stable, 'context': 'The organisation website'},
            {'fetch_url': report, 'context': 'Download the wallet software'},
            {'fetch_url': stable, 'context': 'The company website'},
            {'fetch_url': report, 'context': 'Its exchange statistics'},
        ]
        pages = {
            stable: analyze_destination(Response(stable, stable, 200, 'text/html', b'<title>Company</title>')),
            report: analyze_destination(Response(report, report, 200, 'text/html', b'<title>Hardware Reviews</title>')),
        }
        candidates, _ = review_candidates(refs, pages)
        self.assertEqual(list(candidates), [1, 3, 0, 2])

    def test_blank_redirect_shell_finds_marketplace_without_browser_budget(self):
        source = 'https://news.example/article'
        targets = ['https://wallet.example/blog/android', 'https://wallet.example/blog/ios']
        home = 'https://brand.example/'
        lander = home + 'lander'
        listing = 'https://forsale.godaddy.com/forsale/brand.example'

        class Network:
            def fetch(self, url):
                if url == source:
                    links = ' '.join(f'<a href="{target}">Wallet release</a>' for target in targets)
                    return Response(url, url, 200, 'text/html', f'<article><p>{links}</p></article>'.encode())
                return Response(url, home, 200, 'text/html',
                                b'<html><head><script>window.onload=function(){window.location.href="/lander"}</script></head></html>',
                                history=[{'url': url, 'status': 301, 'to': home}])

        class RecoveryClient:
            requests = received_bytes = 0

            def __init__(self):
                self.calls = []

            def fetch(self, url, limit):
                self.calls.append((url, limit))
                return Response(url, listing, 403, history=[{'url': url, 'status': 307, 'to': listing}])

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / 'capture'
            recovery = RecoveryClient()
            run(root, Options(urls=[source], max_browser=0), fetcher=Network(), recovery_fetcher=recovery)
            report = json.loads((root / 'capture.json').read_bytes())
            self.assertEqual(recovery.calls, [(lander, 160_000)])
            self.assertEqual(report['summary']['browser_budget_used'], 0)
            for decision in report['destinations']:
                self.assertEqual(decision['availability']['state'], 'domain_sale_redirect')
                self.assertEqual(decision['availability']['evidence']['listing_status'], 403)
                self.assertEqual(decision['availability']['evidence']['listed_domain'], 'brand.example')
                self.assertEqual(decision['javascript_state'], 'redirect_followed')
                self.assertTrue((root / decision['raw_evidence']).is_file())
            for ref in report['occurrences']:
                self.assertEqual(ref['editorial_review']['action']['kind'], 'replace_or_remove')
                self.assertTrue(any('HTTP 403' in f['statement'] for f in ref['editorial_review']['findings']))

            from link_cinderella.continuation import resume
            root = Path(folder) / 'previous'
            browser = MagicMock()
            run(root, Options(urls=[source], max_browser=0, max_recovery_requests=0),
                fetcher=Network(), renderer=browser, recovery_fetcher=RecoveryClient())
            self.assertEqual(json.loads((root / 'capture.json').read_bytes())['summary']['pending_work']['browser'], 2)
            no_downloads = MagicMock()
            recovery = RecoveryClient()
            resumed = resume(root, max_browser=0, max_recovery_requests=20,
                             fetcher=no_downloads, renderer=browser, recovery_fetcher=recovery)
            self.assertEqual(resumed['destination_availability'], {'domain_sale_redirect': 2})
            self.assertEqual(recovery.calls, [(lander, 160_000)])
            no_downloads.fetch.assert_not_called()
            browser.render.assert_not_called()

    def test_sale_route_can_use_browser_navigation_even_if_last_document_is_denied(self):
        from link_cinderella.run import _refresh_observation
        home = 'https://brand.example/'
        lander = home + 'lander'
        listing = 'https://forsale.godaddy.com/forsale/brand.example'
        seed = Response(URL, home, 200, 'text/html', history=[{'url': URL, 'status': 301, 'to': home}])
        decision = analyze_destination(seed)
        denied = {'url': lander, 'final_url': listing, 'status': 403,
                  'history': [{'url': lander, 'status': 307, 'to': listing}]}
        decision['browser'] = {'final_url': 'chrome-error://chromewebdata/', 'main_status': 200,
                               'navigation': [{'url': home, 'final_url': home, 'status': 200,
                                               'history': seed.history}, denied]}
        _refresh_observation(decision)
        self.assertEqual(decision['availability']['state'], 'domain_sale_redirect')
        unrelated = 'https://forsale.godaddy.com/forsale/unrelated.example'
        denied.update(final_url=unrelated, history=[{'url': lander, 'status': 307, 'to': unrelated}])
        _refresh_observation(decision)
        self.assertEqual(decision['availability']['state'], 'empty_or_unreadable')

    def test_redirect_shortcut_ignores_readable_pages_and_dynamic_or_external_scripts(self):
        from link_cinderella.destination_recovery import follow_client_redirect
        recovery = MagicMock()
        for raw in (
            b'<p>Original content</p><script>location.href="/lander"</script>',
            b'<script>if (ready) location.href="/lander"</script>',
            b'<script>location.href="https://another.example/lander"</script>',
            b'<script>location.href="/lander"</script><script src="app.js"></script>',
            b'<template><script>location.href="/lander"</script></template>',
        ):
            seed = Response(URL, URL, 200, 'text/html', raw)
            self.assertFalse(follow_client_redirect(analyze_destination(seed), seed, recovery, {}))
        recovery.fetch.assert_not_called()

    def test_truncated_response_gets_one_bounded_read_from_final_url(self):
        from link_cinderella.destination_recovery import expand_truncated_response
        final = 'https://destination.example/report'
        route = [{'url': URL, 'status': 302, 'to': final}]
        seed = Response(URL, final, 200, 'text/html', b'partial', history=route, truncated=True)
        recovery = MagicMock()
        recovery.fetch.return_value = Response(final, final, 200, 'text/html', b'complete document')
        result, detail = expand_truncated_response(seed, recovery)
        recovery.fetch.assert_called_once_with(final, limit=5_000_000)
        self.assertEqual(result.requested_url, URL)
        self.assertEqual(result.history, route)
        self.assertEqual(recovery.fetch.return_value.requested_url, final)
        self.assertEqual(recovery.fetch.return_value.history, [])
        self.assertFalse(result.truncated)
        self.assertEqual(detail['initial_bytes'], 7)

    def test_gateway_rejects_private_target_before_upstream_connection(self):
        with BrowserGateway(seconds=3) as gateway:
            with patch('link_cinderella.egress._public_addresses',side_effect=ValueError('private address')):
                with socket.socket() as client:
                    client.settimeout(2); client.connect(gateway.server.server_address)
                    client.sendall(b'CONNECT 127.0.0.1:443 HTTP/1.1\r\n\r\n')
                    self.assertIn(b'502',client.recv(4096))
            self.assertEqual(gateway.connections,0)

    def test_native_js_enforces_post_frame_policy_and_uses_gateway(self):
        renderer=BrowserRenderer(); renderer.playwright=MagicMock()
        browser=renderer.playwright.chromium.launch.return_value
        context=browser.new_context.return_value
        page=context.new_page.return_value; session=context.new_cdp_session.return_value
        callbacks={}; events={}; commands=[]
        page.on.side_effect=lambda name,fn:events.update({name:fn})
        session.on.side_effect=lambda name,fn:callbacks.update({name:fn})
        def command(name,args=None):
            commands.append((name,args))
            return {'frameTree':{'frame':{'id':'main'}}} if name=='Page.getFrameTree' else {}
        session.send.side_effect=command
        page.url=URL; page.title.return_value='Original resource'; page.content.return_value='<body>Original resource</body>'
        page.locator.return_value.inner_text.return_value='Original resource'
        def navigate(*args,**kwargs):
            for rid,method,url,kind,frame in [
                ('asset','GET','https://cdn.example/main.js','Script','main'),
                ('challenge','POST',URL+'cdn-cgi/challenge-platform/check','XHR','main'),
                ('payment','POST',URL+'payment','XHR','main'),
                ('foreign_frame','GET','https://other.example/','Document','child')]:
                callbacks['Fetch.requestPaused'](dict(requestId=rid,request=dict(method=method,url=url),resourceType=kind,frameId=frame))
            response=MagicMock(status=200,url=URL,frame=page.main_frame)
            events['response'](response)
        page.goto.side_effect=navigate
        with patch('link_cinderella.egress.BrowserGateway') as gateway_class:
            gateway=gateway_class.return_value.__enter__.return_value
            gateway.address='http://127.0.0.1:1234';gateway.deadline=time.monotonic()+4
            gateway.limit='';gateway.denials=[];gateway.bytes=100;gateway.connections=1
            result=renderer.render_challenge(Response(URL,URL,403,body=b'Enable JavaScript and cookies to continue'))
        self.assertEqual(result.transport_profile,'native_js')
        self.assertEqual(result.main_status,200)
        self.assertEqual({args['requestId'] for name,args in commands if name=='Fetch.continueRequest'}, {'asset','challenge'})
        self.assertEqual({args['requestId'] for name,args in commands if name=='Fetch.failRequest'}, {'payment','foreign_frame'})
        self.assertNotIn('ignore_https_errors',browser.new_context.call_args.kwargs)
        self.assertIsNone(renderer.render_challenge(Response(URL,URL,403,body=b'Enable JavaScript and cookies to continue')))
