import gzip
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import ssl
import unittest
from dataclasses import asdict
from unittest.mock import patch, MagicMock

from link_cinderella.agent_review import AssistantReview
from link_cinderella.artifacts import decode_gzip, read_verified_gzip
from link_cinderella.browser import BrowserResult, BrowserRenderer
from link_cinderella.html import analyze_destination, parse_article
from link_cinderella.net import Response, Fetcher
from link_cinderella.reuse import BROWSER_TLS_CACHE, ReusingFetcher, SavedCapture
from link_cinderella.run import Options, _copy_verified, _record, run
from link_cinderella.semantic import _build_review_item, validate_verdict, review_items

SOURCE = 'https://publisher.example/story'
OLD = 'https://old.example/'
NEW = 'https://new.example/'
FAILED = 'https://failed.example/'


class SystemicFixesTest(unittest.TestCase):
    def test_evicted_responses_never_trigger_another_request(self):
        saved = MagicMock(destinations={}, network_events=[])
        saved.article_response.return_value = saved.destination_response.return_value = None
        original = Response(OLD, OLD, 200, "text/html", b"first")
        other = Response(NEW, NEW, 200, "text/html", b"other")
        with tempfile.TemporaryDirectory() as folder, patch("link_cinderella.reuse.RESPONSE_CACHE_BYTES", 5):
            client = ReusingFetcher(saved, Path(folder))
            with patch.object(Fetcher, "fetch", side_effect=[original, other]) as fetch:
                self.assertEqual(client.fetch(OLD), original)
                self.assertEqual(client.fetch(NEW), other)
                self.assertEqual(client._response_bytes, 5)
                self.assertEqual(client.fetch(OLD), original)
                self.assertEqual(fetch.call_count, 2)

            saved.destination_response.side_effect = lambda url: original if url == OLD else None
            rendered = Response(OLD, OLD, 200, "text/html", b"newer")
            client._checkpoint(OLD, rendered, namespace=BROWSER_TLS_CACHE)
            client.remember_transport(OLD, rendered, browser_tls=True)
            with patch.object(Fetcher, "fetch", side_effect=AssertionError("unexpected request")):
                self.assertEqual(client.fetch(NEW), other)
                self.assertEqual(client.fetch(OLD), rendered)
            self.assertEqual(client._checkpoint(OLD), original)

    def test_repeated_runs_keep_the_callers_options_and_reuse_mode(self):
        class Network:
            def fetch(self, url):
                html = f'<article><a href="{OLD}">Research</a></article>' if url == SOURCE else '<main>Research</main>'
                return Response(url, url, 200, "text/html", html.encode())

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            capture = root / "capture"
            run(capture, Options(urls=[SOURCE], capture_for_review=True), fetcher=Network())
            options = Options(reuse_run=capture, capture_for_review=True, adaptive_js=True, max_browser=0)
            stage_evidence = SavedCapture.stage_evidence
            with patch.object(Fetcher, "fetch", side_effect=AssertionError("unexpected request")), patch.object(
                    SavedCapture, "stage_evidence", autospec=True, side_effect=stage_evidence) as stage:
                for name in ("first", "second"):
                    run(root / name, options, renderer=object())
            self.assertEqual(stage.call_count, 2)
            self.assertTrue(all(not call.kwargs for call in stage.call_args_list))
            self.assertEqual(options.urls, [])
            self.assertEqual(options.source_runs, [])
            self.assertFalse(options.render_js)

    def test_additional_article_quote_reads_only_one_verified_file(self):
        class Network:
            def fetch(self, url):
                html = (f'<article><p>See the <a href="{OLD}">research</a> on editorial archives.</p></article>'
                        if url == SOURCE else '<main><h1>Research on editorial archives</h1></main>')
                return Response(url, url, 200, "text/html", html.encode())

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / "audit"
            run(root, Options(urls=[SOURCE], capture_for_review=True), fetcher=Network())
            packet = AssistantReview(root).evidence(0, "article")
            article_id = next(iter(packet["evidence"]))
            with patch("link_cinderella.agent_review.read_verified_gzip", wraps=read_verified_gzip) as read:
                review = AssistantReview(root)
                verdict = review.submit([{"id": 0, "state": "preserved", "article_evidence_id": article_id,
                                          "destination_evidence_id": "d1", "explanation": "The cited research is available."}])
            self.assertEqual(verdict["saved"][0]["state"], "preserved")
            self.assertEqual(read.call_count, 1)
            self.assertEqual(read.call_args.args[0].parent.name, "articles")

    def test_reuse_cache_rolls_back_body_and_metadata_if_a_write_is_interrupted(self):
        with tempfile.TemporaryDirectory() as folder:
            store = Path(folder)
            client = ReusingFetcher(MagicMock(), store)
            original = Response(OLD, OLD, 200, "text/html", b"original")
            client._checkpoint(OLD, original)
            with client.response_cache._db() as db, db:
                db.execute("""CREATE TRIGGER interrupt_record BEFORE INSERT ON records
                              BEGIN SELECT RAISE(ABORT, 'interrupted'); END""")
            with self.assertRaisesRegex(sqlite3.IntegrityError, "interrupted"):
                client._checkpoint(OLD, Response(OLD, NEW, 200, "text/html", b"new body"))

            reopened = ReusingFetcher(MagicMock(), store)
            self.assertEqual(reopened._checkpoint(OLD), original)
            self.assertEqual(reopened.response_cache.summary()["distinct_bodies"], 1)
            self.assertIsNone(reopened._checkpoint(OLD, namespace="tls-diagnostic"))

    def test_reuse_reads_legacy_pairs_and_recovers_when_only_that_pair_is_broken(self):
        with tempfile.TemporaryDirectory() as folder:
            store = Path(folder)
            name = hashlib.sha256(OLD.encode()).hexdigest()
            saved = MagicMock(destinations={}, network_events=[])
            saved.article_response.return_value = saved.destination_response.return_value = None
            original = Response(OLD, OLD, 200, "text/html", b"old cache")
            meta = asdict(original)
            packed = gzip.compress(meta.pop("body"), mtime=0)
            meta["body_hash"] = hashlib.sha256(packed).hexdigest()
            legacy_body = store / (name + ".gz")
            legacy_body.write_bytes(packed)
            (store / (name + ".json")).write_text(json.dumps(meta), encoding="utf-8")
            with patch.object(Fetcher, "fetch", side_effect=AssertionError("legacy cache should be reused")):
                self.assertEqual(ReusingFetcher(saved, store).fetch(OLD), original)
            replacement = gzip.compress(b"mismatched legacy body", mtime=0)
            legacy_body.write_bytes(replacement)
            fresh = Response(OLD, OLD, 200, "text/html", b"now recovered")
            with patch.object(Fetcher, "fetch", return_value=fresh) as fetch:
                self.assertEqual(ReusingFetcher(saved, store).fetch(OLD), fresh)
                fetch.assert_called_once_with(OLD, 2_000_000)
            self.assertEqual(ReusingFetcher(saved, store)._checkpoint(OLD), fresh)
            self.assertEqual(legacy_body.read_bytes(), replacement)

    def test_a_saved_response_is_decoded_from_the_bytes_that_passed_verification(self):
        class Network:
            def fetch(self, url):
                body = (f'<article><p>Read the <a href="{OLD}">research</a>.</p></article>'
                        if url == SOURCE else "<main>Saved research</main>")
                return Response(url, url, 200, "text/html", body.encode())

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve() / "audit"
            run(root, Options(urls=[SOURCE], capture_for_review=True, max_recovery_requests=0), fetcher=Network())
            capture = SavedCapture(root)
            evidence = capture.destinations[OLD]["raw_evidence"]
            path = root / evidence
            def replace_after_verification(packed):
                path.write_bytes(gzip.compress(b"<main>Different bytes</main>", mtime=0))
                return decode_gzip(packed)

            with patch("link_cinderella.artifacts.decode_gzip", side_effect=replace_after_verification) as decode:
                body = capture.body(root, evidence, capture.manifest["protected_files"][evidence])
            decode.assert_called_once()
            self.assertEqual(body, b"<main>Saved research</main>")

    def test_partial_copy_with_a_wrong_hash_is_removed(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            source, output = root / "original.gz", root / "copy.gz"
            source.write_bytes(b"snapshot")
            expected = _record(source)
            source.write_bytes(b"replaced")
            with self.assertRaisesRegex(ValueError, "does not match the manifest"):
                _copy_verified(source, output, expected)
            self.assertFalse(output.exists())

    def test_scan_automatically_uses_native_transport_after_rejection(self):
        native_calls=[]
        class Network:
            def fetch(self,url):
                if url==SOURCE:
                    return Response(url,url,200,'text/html',f'<article><p>Try <a href="{OLD}">old exchange</a>.</p></article>'.encode())
                return Response(url,url,403,'text/html',b'<title>Blocked</title>',problem='access_challenge')
        class Browser:
            def fetch_native(self,seed):
                native_calls.append(seed.requested_url)
                return Response(seed.requested_url,seed.final_url,200,'text/html',b'<title>New Casino</title><p>Casino games and bonuses.</p>')
            def render(self,seed):
                self.asserted_body=seed.body
                return BrowserResult('rendered',seed.final_url,'New Casino','Casino games and bonuses.',seed.body,main_status=200)
        browser=Browser()
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder)/'capture'
            run(root,Options(urls=[SOURCE],capture_for_review=True,max_browser=1),fetcher=Network(),renderer=browser)
            result=json.loads((root/'capture.json').read_text(encoding='utf-8'))
        self.assertEqual(native_calls,[OLD])
        self.assertEqual(result['destinations'][0]['http_status'],200)
        self.assertIn(b'Casino',browser.asserted_body)

    def test_adult_redirect_address_warns_without_claiming_unread_content(self):
        from link_cinderella.run import _refresh_observation
        observation={'requested_url':OLD,'final_url':'https://videos-porn.example/category/porn-video/', 'findings':[]}
        _refresh_observation(observation)
        self.assertEqual(observation['findings'][0]['kind'],'adult_destination_address')
        self.assertIn('may be inaccessible',observation['findings'][0]['summary'])
        ordinary={'requested_url':OLD,'final_url':'https://research.example/porn-addiction-study', 'findings':[]}
        _refresh_observation(ordinary)
        self.assertEqual(ordinary['findings'],[])

    def test_native_transport_skips_rate_limits_bad_certificates_and_private_dns(self):
        browser = BrowserRenderer()
        browser.playwright = MagicMock()
        with patch('link_cinderella.browser._public_addresses') as dns:
            for status, problem in [(429, 'rate_limited'), (None, 'tls_certificate_error'),(None,'deferred')]:
                self.assertIsNone(browser.fetch_native(Response(OLD, OLD, status, problem=problem)))
            dns.assert_not_called()
        with patch('link_cinderella.browser._public_addresses', side_effect=ValueError('private address')):
            result = browser.fetch_native(Response(OLD, OLD, 403))
        self.assertEqual(result.problem, 'native_browser_error')
        browser.playwright.chromium.launch.assert_not_called()

    def test_native_transport_guards_redirects_methods_assets_and_pauses_host(self):
        renderer = BrowserRenderer()
        renderer.playwright = MagicMock()
        browser = renderer.playwright.chromium.launch.return_value
        context = browser.new_context.return_value
        page, session = context.new_page.return_value, context.new_cdp_session.return_value
        callbacks, events, commands = {}, {}, []
        page.on.side_effect = lambda name, fn: events.update({name:fn})
        session.on.side_effect = lambda name, fn: callbacks.update({name:fn})
        def command(name, args=None):
            commands.append((name, args))
            return {'frameTree':{'frame':{'id':'main'}}} if name == 'Page.getFrameTree' else {}
        session.send.side_effect = command
        def navigate(*args, **kwargs):
            pause = callbacks['Fetch.requestPaused']
            for rid, method, kind, frame, url in [
                ('ok','GET','Document','main',OLD), ('post','POST','Document','main',OLD),
                ('asset','GET','Script','main',OLD), ('frame','GET','Document','child',OLD),
                ('private','GET','Document','main','http://127.0.0.1/')]:
                pause(dict(requestId=rid, request=dict(method=method,url=url),resourceType=kind,frameId=frame))
            pause(dict(requestId='redirect',request=dict(method='GET',url=OLD),responseStatusCode=302,
                       responseHeaders=[dict(name='Location',value='http://127.0.0.1/')]))
            pause(dict(requestId='large',request=dict(method='GET',url=OLD),responseStatusCode=200,
                       responseHeaders=[dict(name='Content-Length',value='9000000')]))
            pause(dict(requestId='small',request=dict(method='GET',url=OLD),responseStatusCode=403,
                       responseHeaders=[dict(name='Content-Length',value='28')]))
            response = MagicMock(status=403, url=OLD)
            response.all_headers.return_value = {'content-type':'text/html','server':'cloudflare'}
            response.body.return_value = b'<title>Blocked</title>'
            events['response'](response)
        page.goto.side_effect = navigate
        with patch('link_cinderella.browser._public_addresses', return_value=['93.184.216.34']):
            result = renderer.fetch_native(Response(OLD, OLD, 403))
            self.assertIsNone(renderer.fetch_native(Response(OLD, OLD, 403)))
        allowed = [args['requestId'] for name, args in commands if name=='Fetch.continueRequest']
        rejected = [args['requestId'] for name, args in commands if name=='Fetch.failRequest']
        self.assertEqual(allowed, ['ok'])
        self.assertEqual(set(rejected), {'post','asset','frame','private','redirect','large'})
        self.assertTrue(result.truncated)
        self.assertIn('MAP * ~NOTFOUND', str(renderer.playwright.chromium.launch.call_args))
        self.assertEqual([args['requestId'] for name,args in commands if name=='Fetch.continueResponse'], ['small'])
        self.assertFalse(browser.new_context.call_args.kwargs['java_script_enabled'])
        self.assertNotIn('ignore_https_errors',browser.new_context.call_args.kwargs)

    def test_history_exact_url_date_budget_cache_and_survival_after_cleanup(self):
        from link_cinderella.history import collect_history
        from link_cinderella.run import cleanup, completed_run, verified_report
        class Network:
            def fetch(self, url):
                html = (f'<meta property="article:published_time" content="2020-01-02"><article><p>Use <a href="{OLD}">live charts</a>.</p></article>'
                        if url==SOURCE else '<title>Editorial forecasts</title><p>New editorial service.</p>')
                return Response(url,url,200,'text/html',html.encode())
        class Archive(Fetcher):
            def __init__(self, wrong=False):
                super().__init__(interval=0)
                self.calls=[]; self.wrong=wrong
            def fetch(self, url, limit=2_000_000):
                self.calls.append(url); self.requests+=1
                if 'wayback/available?' in url:
                    self.assertion_url=url
                    body=json.dumps({'archived_snapshots':{'closest':{'available':True,'status':'200',
                        'url':'https://web.archive.org/web/20200103000000/'+OLD}}}).encode()
                    result=Response(url,url,200,'application/json',body)
                else:
                    result=Response(url,url.replace('old.example','wrong.example') if self.wrong else url,
                                    200,'text/html',b'<title>Live charts</title><p>Live market data service.</p>')
                self.received_bytes+=len(result.body)
                return result
            fetch_archive = fetch
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder)/'capture'
            run(root,Options(urls=[SOURCE],capture_for_review=True),fetcher=Network())
            client=Archive()
            first=collect_history(root,0,fetcher=client)
            self.assertTrue(first['available'])
            self.assertEqual(first['additional_usage']['requests'],2)
            self.assertIn('timestamp=20200102',client.assertion_url)
            self.assertTrue(collect_history(root,0,fetcher=client)['cached'])
            self.assertEqual(len(client.calls),2)
            review=AssistantReview(root)
            item=review.items[0]
            aid=next(k for k,v in item['article_evidence'].items() if v.startswith('Historical destination'))
            review.submit([dict(id=0,state='replaced',article_evidence_id=aid,destination_evidence_id='d1',
                                explanation='Сервис графиков заменён редакционными прогнозами.')])
            review.finish()
            with patch('link_cinderella.net.Fetcher.fetch',side_effect=AssertionError('successful pages must be reused')):
                reused=run(Path(folder)/'reused',Options(reuse_run=root,capture_for_review=True))
            self.assertEqual(reused['reused_verdicts'],1)
            cleanup(root,confirmed=True)
            final=(root/'reviewed').resolve()
            report=verified_report(final,completed_run(final))
            self.assertTrue((final/first['record']['evidence_file']).is_file())
            self.assertEqual(report['occurrences'][0]['semantic']['article_proof_kind'],'historical_destination_context')
            other=Path(folder)/'other'
            run(other,Options(urls=[SOURCE],capture_for_review=True),fetcher=Network())
            denied=collect_history(other,0,fetcher=Archive(wrong=True))
            self.assertFalse(denied['available'])
            self.assertIn('different URL',denied['reason'])

    def test_certificate_errors_stay_visible_with_validation_enabled(self):
        client = Fetcher(interval=0)
        with patch.object(client, '_open', side_effect=ssl.SSLCertVerificationError(1, 'certificate expired')):
            result = client.fetch(OLD)
        self.assertEqual(result.problem, 'tls_certificate_error')
        self.assertEqual(client.tls.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(client.tls.check_hostname)

    def test_partial_http_can_supply_positive_evidence_with_explicit_limits(self):
        ref = {'article_title': 'A specific poll', 'anchor': 'the poll', 'context': 'Read the specific poll.', 'url': OLD, 'fetch_url': OLD}
        observation = {'final_url': OLD, 'http_status': 200, 'technical_state': 'unverified',
                       'source_state': 'not_established', 'title': 'Generic poll index', 'excerpt': 'Poll news', 'truncated': True}
        items, decisions = review_items([ref], {OLD: observation})
        self.assertEqual(len(items), 1)
        self.assertTrue(items[0]['capture_limits']['http_truncated'])

    def test_extra_saved_evidence_ids_work_across_calls_and_finalization(self):
        class Network:
            def fetch(self, url):
                body = (f'<article><p>Use the <a href="{OLD}">old exchange</a>.</p></article>' if url == SOURCE
                        else '<title>Brand</title><p>Opening text</p><p>A replacement museum is now here.</p>')
                return Response(url, url, 200, 'text/html', body.encode())
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)/'capture'
            run(root, Options(urls=[SOURCE], capture_for_review=True), fetcher=Network())
            extra = AssistantReview(root).evidence(0, 'destination', 'replacement museum')
            self.assertEqual(extra['network_requests'], 0)
            did = next(iter(extra['evidence']))
            reply = AssistantReview(root).submit([{'id':0, 'state':'replaced', 'article_evidence_id':'a1',
                'destination_evidence_id':did, 'explanation':'Вместо биржи открывается музей.'}])
            self.assertEqual(reply['remaining'], 0)
            result = AssistantReview(root).finish()
            self.assertEqual(result['semantic_states'], {'replaced':1})

    def test_all_semantic_body_sections_and_caption_context_survive(self):
        html = f'''<meta property="article:published_time" content="2020-04-29T10:18:31Z">
        <article><div class="article__body leading-text"><p>Intro <a href="{NEW}">Source</a></p></div>
        <div class="article__body overflow-x-hidden"><p>Worldwide cases on April 23.</p>
        <p><img src="/chart.jpg" alt="Worldwide cases chart"></p><p>Source: <a href="{OLD}">ECDC</a></p>
        <aside><a href="https://ad.example/">Ad</a></aside></div></article>'''
        _, _, links = parse_article(html, SOURCE)
        self.assertEqual([link.fetch_url for link in links], [NEW, OLD])
        self.assertEqual(links[1].published_at, '2020-04-29T10:18:31Z')
        self.assertIn('Worldwide cases', links[1].context_before)
        self.assertEqual(links[1].images[0]['url'], 'https://publisher.example/chart.jpg')

    def test_single_promotional_link_is_separate_from_cited_material(self):
        result = analyze_destination(Response(OLD, OLD, 200, 'text/html',
            '<article>Original research</article><aside><a href="/offer">ボンズカジノのキャッシュバック</a></aside>'.encode()))
        self.assertIn('gambling_promotional_links', {f['kind'] for f in result['findings']})
        ordinary = analyze_destination(Response(OLD, OLD, 200, 'text/html',
            b'<article><a href="/research">Casino addiction prevention research</a></article>'))
        self.assertNotIn('gambling_promotional_links', {f['kind'] for f in ordinary['findings']})
        labelled = analyze_destination(Response(OLD, OLD, 200, 'text/html',
            b'<aside class="advertisement"><a href="/offer">Best casino bonus</a></aside>'))
        self.assertNotIn('gambling_promotional_links', {f['kind'] for f in labelled['findings']})

    def test_betting_offer_requires_visible_external_unsponsored_invitation(self):
        # A visible betting CTA is recorded independently. Ordinary mentions, labelled ads,
        # hidden offers and internal links must not enter this category.
        for html, expected in (
            ('<a href="https://operator.example/">CƯỢC 8XBET</a>', True),
            ('<a href="https://operator.example/">Research on betting at 8XBET</a>', False),
            ('<a rel="sponsored" href="https://operator.example/">Cược 8XBET</a>', False),
            ('<a hidden href="https://operator.example/">Cược 8XBET</a>', False),
            ('<a href="/news">Cược 8XBET</a>', False),
        ):
            with self.subTest(html=html):
                result = analyze_destination(Response(OLD, OLD, 200, "text/html", html.encode()))
                self.assertEqual(any(f["kind"] == "sports_betting_promotion" for f in result["findings"]), expected)

    def test_warning_is_validated_and_does_not_require_replacement(self):
        ref = {'article_title': 'A scientific project', 'anchor': 'the project',
               'context': 'The project funds open science.', 'url': OLD}
        observation = {'final_url': OLD, 'title': 'Project', 'excerpt': 'The project funds open science.',
                       'blocks': [{'kind': 'heading', 'text': 'Compare casino welcome bonuses'}]}
        item = _build_review_item(0, ref, observation)
        risk_id = next(key for key, text in item['destination_evidence'].items() if 'bonuses' in text)
        raw = {'state': 'not_established', 'explanation': 'Сервис не проверен.', 'article_evidence_id': 'a2',
               'risk_kind': 'environment_changed', 'risk_evidence_id': risk_id,
               'risk_explanation': 'В окружении научного проекта продвигаются казино-бонусы.'}
        result = validate_verdict(item, raw, 'fixture')
        self.assertEqual(result['state'], 'not_established')
        self.assertEqual(result['alerts'][0]['kind'], 'environment_changed')
        from link_cinderella.semantic import validate_saved_verdict
        self.assertEqual(validate_saved_verdict(item,result)['alerts'],result['alerts'])
        raw['risk_evidence_id'] = 'fabricated'
        self.assertTrue(validate_verdict(item, raw, 'fixture')['evidence_error'])

    def test_partial_render_with_ads_keeps_warning_and_completes_material_review(self):
        from link_cinderella.semantic import MATERIAL_REVIEW_VERSION, needs_material_recheck

        ref = {"article_title": "Research", "anchor": "Science Project",
               "context": "The Science Project publishes open data.", "url": OLD}
        observation = {"final_url": OLD, "title": "Science Project", "excerpt": "Science Project",
                       "blocks": [{"kind": "heading", "text": "Compare casino welcome bonuses"}],
                       "availability": {"state": "readable"}}
        item = _build_review_item(0, ref, observation)
        item.update(browser_state="partial", signal_types=["gambling_promotional_links"])
        risk_id = next(key for key, value in item["destination_evidence"].items() if "bonuses" in value)
        raw = {"state": "preserved", "article_evidence_id": "a2", "destination_evidence_id": "d1",
               "explanation": "The title names the cited project.", "risk_kind": "environment_changed",
               "risk_evidence_id": risk_id, "risk_explanation": "The project page advertises casinos."}
        verdict = validate_verdict(item, raw, "chat-assistant")
        self.assertEqual(verdict["state"], "not_established")
        self.assertEqual(verdict["material_review_version"], MATERIAL_REVIEW_VERSION)
        self.assertEqual(verdict["alerts"][0]["kind"], "environment_changed")
        self.assertFalse(needs_material_recheck(verdict, observation))

    def test_reuse_reextracts_without_network_for_loaded_html_or_javascript(self):
        html = f'''<article><div class="article__body leading-text"><p>A <a href="{NEW}">new tool</a>.</p></div>
        <div class="article__body overflow-x-hidden"><p>Read <a href="{OLD}">original tool</a> and <a href="{FAILED}">failed tool</a>.</p></div></article>'''
        calls, renders = [], []
        def network(client, url, limit=2_000_000):
            calls.append(url)
            if url == SOURCE:
                return Response(url, url, 200, 'text/html', html.encode())
            if url == FAILED and len(calls) < 4:
                return Response(url, url, error='SSL failure')
            return Response(url, url, 200, 'text/html', b'<title>Original tool</title><p>Original tool documentation.</p>')
        class Browser:
            def render(self, response):
                renders.append(response.requested_url)
                return BrowserResult('rendered', response.final_url, 'Original tool', 'Original tool documentation.',
                                     b'<p>Original tool documentation.</p>', main_status=200)
        original_parser = parse_article
        def legacy(body, url, **kwargs):
            title, selector, links = original_parser(body, url, **kwargs)
            return title, selector, [link for link in links if link.fetch_url != NEW]
        with tempfile.TemporaryDirectory() as folder:
            first, second = Path(folder)/'first', Path(folder)/'second'
            with patch('link_cinderella.net.Fetcher.fetch', network), patch('link_cinderella.article_read.parse_article', legacy):
                run(first, Options(urls=[SOURCE], capture_for_review=True, assistant_search=False), renderer=Browser())
            review = AssistantReview(first)
            review.submit([{'id': 0, 'state': 'preserved', 'explanation': 'Документация сохранилась',
                            'article_evidence_id': 'a1', 'destination_evidence_id': 'd1'}])
            review.finish()
            calls.clear(); renders.clear()
            def missing_only(client, url, limit=2_000_000):
                self.assertIn(url, {NEW, FAILED})
                calls.append(url)
                return Response(url, url, 200, 'text/html', b'<title>Original tool</title><p>Original tool documentation.</p>')
            with patch('link_cinderella.net.Fetcher.fetch', missing_only):
                summary = run(second, Options(urls=[SOURCE], reuse_run=first, capture_for_review=True, assistant_search=False),
                              renderer=Browser())
            self.assertEqual(set(calls), {NEW, FAILED})
            self.assertEqual(set(renders), {NEW, FAILED})
            self.assertEqual(summary['reuse']['articles'], 1)
            self.assertEqual(summary['reuse']['destinations'], 1)
            self.assertEqual(summary['reuse']['browser_pages'], 1)
            self.assertEqual(summary['reused_verdicts'], 1)
            report = json.loads((second/'capture.json').read_text(encoding='utf-8'))
            self.assertEqual(len(report['occurrences']), 3)
