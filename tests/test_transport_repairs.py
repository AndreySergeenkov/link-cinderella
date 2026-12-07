import socket
import struct
import tempfile
from pathlib import Path
import unittest
from unittest.mock import MagicMock,patch
from link_cinderella.net import Fetcher,Response
from link_cinderella.browser import BrowserRenderer
from link_cinderella.html import analyze_destination
from link_cinderella.semantic import review_items,validate_verdict
from link_cinderella.reuse import ReusingRenderer

URL='https://old.example/article'
NEW='https://new.example/'


class TransportRepairsTest(unittest.TestCase):
    def test_tls_success_still_runs_javascript_with_one_page_budget(self):
        from link_cinderella.run import run,Options
        from link_cinderella.browser import BrowserResult
        source='https://publisher.example/story'
        class Network:
            def fetch(self,url):
                return (Response(url,url,200,'text/html',f'<article><p>See <a href="{URL}">source</a></p></article>'.encode())
                        if url==source else Response(url,url,403,problem='access_challenge'))
            def fetch_browser_tls(self,seed):
                return Response(seed.requested_url,seed.final_url,200,'text/html',b'<title>Source</title><p>Initial</p>')
        class Browser:
            calls=0
            def render(self,seed):
                self.calls+=1
                return BrowserResult('rendered',seed.final_url,title='After JS',visible_text='After JS',dom=b'<p>After JS</p>',main_status=200)
        with tempfile.TemporaryDirectory() as tmp:
            browser=Browser()
            result=run(Path(tmp)/'capture',Options(urls=[source],max_browser=1),fetcher=Network(),renderer=browser)
            self.assertEqual(browser.calls,1)
            self.assertEqual(result['browser_states'],{'rendered':1})

    def test_larger_js_retry_does_not_reuse_truncated_bytes_forever(self):
        from link_cinderella.reuse import ReusingFetcher
        saved=MagicMock();saved.article_response.return_value=None;saved.destination_response.return_value=None
        saved.destinations={};saved.network_events=[]
        partial=Response(URL,URL,200,'application/javascript',b'X'*10,truncated=True)
        complete=Response(URL,URL,200,'application/javascript',b'X'*18)
        with tempfile.TemporaryDirectory() as tmp:
            client=ReusingFetcher(saved,Path(tmp))
            with patch.object(Fetcher,'fetch',side_effect=[partial,complete]) as fetching:
                self.assertTrue(client.fetch(URL,10).truncated)
                self.assertFalse(client.fetch(URL,20).truncated)
                self.assertEqual(client.fetch(URL,20).body,complete.body)
                self.assertEqual(fetching.call_count,2)

    def test_native_failure_preserves_known_redirect_and_dns_has_no_protocol_retry(self):
        history=[{'url':URL,'status':301,'to':NEW}]
        renderer=BrowserRenderer();renderer.playwright=MagicMock()
        with patch('link_cinderella.browser._public_addresses',side_effect=socket.gaierror(11001,'getaddrinfo failed')):
            r=renderer.fetch_native(Response(URL,NEW,history=history,problem='network_error'))
        self.assertEqual(r.history,history)
        renderer.playwright.chromium.launch.assert_not_called()
        f=Fetcher(interval=0)
        with patch.object(f,'_open',side_effect=socket.gaierror(11001,'not found')) as opening:
            r=f.fetch(URL)
        self.assertEqual(r.problem,'dns_error');self.assertEqual(opening.call_count,1)
        with patch.object(f,'_open',side_effect=AssertionError('DNS host is paused')):
            following=f.fetch(URL+'/another')
        self.assertEqual(following.problem,'deferred');self.assertIn('DNS',following.error)
        self.assertIsNone(renderer.fetch_native(r))

    def test_png_instead_of_page_goes_to_assistant_with_measured_evidence(self):
        png=b'\x89PNG\r\n\x1a\n'+b'\x00\x00\x00\rIHDR'+struct.pack('>II',18,12)
        d=analyze_destination(Response(URL,NEW+'flag.png',200,'image/png',png,history=[{'url':URL,'status':301,'to':NEW+'flag.png'}]))
        ref={'article_title':'Bitcoin library','anchor':'library documentation','context':'Read the Bitcoin library documentation.',
             'url':URL,'fetch_url':URL}
        items,decisions=review_items([ref],{URL:d})
        self.assertEqual(len(items),1);self.assertFalse(decisions)
        did=next(k for k,v in items[0]['destination_evidence'].items() if '18 × 12' in v)
        v=validate_verdict(items[0],dict(state='citation_lost',article_evidence_id='a2',destination_evidence_id=did,
              explanation='Вместо документации получено маленькое изображение.'),'fixture')
        self.assertEqual(v['state'],'citation_lost')
        normal=analyze_destination(Response(URL+'.png',NEW+'flag.png',200,'image/png',png,history=[{'url':URL+'.png','status':301,'to':NEW+'flag.png'}]))
        self.assertNotIn('page_redirected_to_image',{x['kind'] for x in normal['findings']})

    def test_old_failed_challenge_cannot_overwrite_new_success(self):
        saved=MagicMock();saved.destinations={URL:{'browser':{'state':'failed','transport_profile':'native_js','transport_version':2}}}
        renderer=MagicMock()
        result=ReusingRenderer(saved,renderer).render_challenge(Response(URL,URL,200,'text/html',b'<p>Actual source</p>'))
        self.assertIsNone(result);renderer.render_challenge.assert_not_called()

    def test_dom_capture_recovers_navigation_without_downloading_seed_again(self):
        renderer=BrowserRenderer();renderer.browser=MagicMock()
        context=renderer.browser.new_context.return_value;page=context.new_page.return_value
        page.url=NEW
        callbacks={}
        context.route.side_effect=lambda pattern,fn:callbacks.update(handle=fn)
        def goto(*args,**kwargs):
            route=MagicMock();req=route.request
            req.method='GET';req.resource_type='document';req.url=URL;req.frame=page.main_frame
            req.is_navigation_request.return_value=True
            callbacks['handle'](route)
        page.goto.side_effect=goto
        page.evaluate.side_effect=[Exception('Execution context was destroyed, most likely because of a navigation'),
            {'url':NEW,'title':'New source','html':'<title>New source</title><p>New text</p>','text':'New text','anchors':[]}]
        with patch.object(renderer.fetcher,'fetch',side_effect=AssertionError('seed already saved')):
            result=BrowserRenderer.render.__wrapped__(renderer,Response(URL,URL,200,'text/html',b'<p>Redirect</p>'))
        self.assertEqual(result.final_url,NEW);self.assertEqual(result.title,'New source')
        self.assertIn(b'New text',result.dom);self.assertEqual(page.evaluate.call_count,2)

    def test_browser_tls_checks_each_redirect_pins_dns_and_stops_on_private_address(self):
        from curl_cffi import CurlOpt
        from link_cinderella.browser_tls import fetch_browser_tls
        client=Fetcher(interval=0);calls=[];options=[]
        def make_session(**kwargs):
            options.append(kwargs);session=MagicMock();session.__enter__.return_value=session
            def get(url,**args):
                calls.append((url,args));r=MagicMock()
                r.status_code=302;r.headers={'location':'http://127.0.0.1/','content-type':'text/html'}
                args['content_callback'](b'Redirect');return r
            session.get.side_effect=get;return session
        with patch('curl_cffi.requests.Session',side_effect=make_session),patch('link_cinderella.browser_tls._public_addresses',side_effect=[['93.184.216.34'],ValueError('private address')]):
            result=fetch_browser_tls(client,Response(URL,URL,403,problem='access_challenge'))
        self.assertEqual(len(calls),1)
        self.assertFalse(calls[0][1]['allow_redirects']);self.assertTrue(calls[0][1]['verify'])
        self.assertEqual(options[0]['curl_options'][CurlOpt.RESOLVE],['old.example:443:93.184.216.34'])
        self.assertIn('private address',result.error);self.assertEqual(result.history[-1]['to'],'http://127.0.0.1/')
        self.assertIsNone(result.status)
        self.assertIsNone(fetch_browser_tls(client,Response(URL,URL,403,problem='access_challenge')))
        with patch('curl_cffi.requests.Session') as session:
            self.assertIsNone(fetch_browser_tls(client,Response(URL,URL,429,problem='rate_limited')))
            self.assertIsNone(fetch_browser_tls(client,Response(URL,URL,403,body=b'Cloudflare Sorry, you have been blocked')))
            session.assert_not_called()

    def test_failed_cache_expires_and_successful_challenge_is_preserved(self):
        from link_cinderella.net import checked_at
        from link_cinderella.reuse import failed_attempt_fresh
        self.assertFalse(failed_attempt_fresh('2000-01-01T00:00:00+00:00'))
        self.assertTrue(failed_attempt_fresh(checked_at()))
        saved=MagicMock();saved.destinations={URL:{'at':'2000-01-01T00:00:00+00:00',
            'browser':{'transport_profile':'native_js','transport_version':2,'main_status':403}}}
        class Browser:
            calls=0
            def render_challenge(self,seed):self.calls+=1
        underlying=Browser();wrapper=ReusingRenderer(saved,underlying)
        wrapper.render_challenge(Response(URL,URL,403,problem='access_challenge'))
        self.assertEqual(underlying.calls,1)
