import json
from pathlib import Path
import tempfile
import unittest

from link_cinderella.domain_change import refresh_domain_change,site_domain
from link_cinderella.net import Response
from link_cinderella.run import Options,run
from link_cinderella.agent_review import AssistantReview


class DomainChangeTest(unittest.TestCase):
    def test_psl_handles_subdomains_country_suffix_and_private_tenants(self):
        self.assertEqual(site_domain('https://news.example.co.uk/x'),site_domain('https://www.example.co.uk/y'))
        self.assertNotEqual(site_domain('https://first.co.uk/'),site_domain('https://second.co.uk/'))
        self.assertNotEqual(site_domain('https://one.github.io/'),site_domain('https://two.github.io/'))
        self.assertEqual(site_domain('https://EXAMPLE.com./'), 'example.com')

    def test_www_and_same_site_subdomain_are_not_another_domain(self):
        for final in ['https://www.example.com/x','https://news.example.com/x']:
            d={'requested_url':'https://example.com/x','final_url':final,
               'history':[{'url':'https://example.com/x','status':301,'to':final}],'findings':[]}
            refresh_domain_change(d)
            self.assertEqual(d['findings'],[])

    def test_browser_return_to_original_domain_clears_derived_change(self):
        d={'requested_url':'https://example.com/x','final_url':'https://mirror.org/x',
           'history':[{'url':'https://example.com/x','status':301,'to':'https://mirror.org/x'}],'findings':[]}
        refresh_domain_change(d)
        self.assertTrue(d['destination_change'])
        d['browser']={'final_url':'https://example.com/x','main_status':200,'navigation':[{'url':'https://example.com/x'}]}
        refresh_domain_change(d)
        self.assertNotIn('destination_change',d)
        self.assertEqual(d['findings'],[])

    def test_preserved_material_still_has_findings_and_evidence_in_main_report(self):
        source='https://news.example/story';target='https://source.example.com/article';final='https://mirror.org/article'
        class Network:
            def fetch(self,url):
                if url==source:
                    return Response(url,url,200,'text/html',f'<article><p>Read this <a href="{target}">research report</a>.</p></article>'.encode())
                return Response(url,final,200,'text/html',b'<title>Research report</title><p>The original research report is preserved.</p>',
                    history=[{'url':url,'status':301,'to':final}])
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder)/'capture';run(root,Options(urls=[source],capture_for_review=True),fetcher=Network())
            review=AssistantReview(root);item=review.items[0]
            did=next(k for k,v in item['destination_evidence'].items() if 'original research' in v)
            review.submit([dict(id=0,state='preserved',article_evidence_id='a1',destination_evidence_id=did,
                                explanation='Оригинальный исследовательский материал сохранился по другому адресу.')])
            summary=review.finish()
            self.assertEqual(summary['semantic_states'],{'preserved':1})
            self.assertEqual(summary['preserved_on_different_domain'],1)
            report=json.loads((root/'reviewed/report.json').read_text(encoding='utf-8'))
            self.assertEqual(report['destinations'][0]['destination_change']['material_states'],['preserved'])
            self.assertTrue(any('The cited material is available. The reason for the move is undetermined.' in finding['summary']
                                for finding in report['destinations'][0]['findings']))
            self.assertTrue(report['destinations'][0]['evidence_file'])
