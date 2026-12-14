import base64
import copy
import http.client
import io
import json
import os
import tempfile
import threading
import time
import unittest
import zipfile
from contextlib import ExitStack, closing, contextmanager
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import unquote, urlsplit

from bs4 import BeautifulSoup
from PIL import Image

from lead_hunter import web
from lead_hunter.browser_source import BrowserSearchResult
from lead_hunter.config import AppConfig
from lead_hunter.db import LeadStore
from lead_hunter.models import Lead


@contextmanager
def local_server(handler=web.LeadHunterHandler):
    server = ThreadingHTTPServer(('127.0.0.1', 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def request(port, path, method='GET', headers=None, payload=None):
    status, data, _ = request_raw(port, path, method, headers, payload)
    return status, json.loads(data) if data else None


def request_raw(port, path, method='GET', headers=None, payload=None):
    connection = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
    try:
        connection.request(
            method, path,
            body=json.dumps(payload) if payload is not None else None,
            headers=headers or {},
        )
        response = connection.getresponse()
        data = response.read()
        return response.status, data, dict(response.getheaders())
    finally:
        connection.close()


def fixture_lead(index, city='Abinsk', category='repair', **overrides):
    values = dict(
        company_name=f'Supplier {index:04}', city=city, category=category,
        address=f'{city}, building {index}', phone=f'+7861{index:07}',
        source='browser:2gis', source_url=f'https://2gis.ru/firm/{10000 + index}',
        website=f'https://supplier{index}.example',
        website_status='WEBSITE_VERIFIED', location_match=True,
    )
    values.update(overrides)
    return Lead(**values)


class LocalRequestSecurityTests(unittest.TestCase):
    def test_untrusted_hosts_are_rejected_before_route_or_database_access(self):
        with local_server() as port, patch.object(web, 'LeadStore') as store, patch.object(web, 'start_search') as search:
            for host in ('attacker.example', f'localhost.attacker.example:{port}',
                         f'127.0.0.1.attacker.example:{port}', '127.0.0.1:1',
                         f'attacker.example@127.0.0.1:{port}'):
                for method, path in (('GET', '/api/leads'), ('POST', '/api/search')):
                    with self.subTest(host=host, method=method):
                        status, body = request(port, path, method, {'Host': host})
                        self.assertEqual(status, 403)
                        self.assertIn('error', body)
            store.assert_not_called()
            search.assert_not_called()

    def test_cross_origin_posts_cannot_start_search_or_mutate_leads(self):
        with local_server() as port, patch.object(web, 'LeadStore') as store, patch.object(web, 'start_search') as search:
            headers = [
                {'Origin': 'https://attacker.example'},
                {'Origin': 'null'},
                {'Origin': f'http://localhost.attacker.example:{port}'},
                {'Origin': 'http://127.0.0.1:1'},
                {'Origin': f'https://127.0.0.1:{port}'},
                {'Sec-Fetch-Site': 'cross-site'},
                {'Origin': f'http://127.0.0.1:{port}', 'Sec-Fetch-Site': 'cross-site'},
            ]
            for header in headers:
                for path in ('/api/search', '/api/leads/1/relevant', '/api/leads/1/website-label', '/api/leads/delete', '/api/leads/clear'):
                    with self.subTest(headers=header, path=path):
                        status, body = request(port, path, 'POST', header)
                        self.assertEqual(status, 403)
                        self.assertIn('error', body)
            store.assert_not_called()
            search.assert_not_called()

    def test_localhost_and_loopback_requests_reach_guarded_handler(self):
        class Probe(web.LeadHunterHandler):
            def _get(self):
                self._json({'ok': True})

            def _payload(self):
                raise ValueError('Reached guarded POST')

        with local_server(Probe) as port:
            for host in (f'localhost:{port}', f'127.0.0.1:{port}'):
                with self.subTest(host=host):
                    status, body = request(port, '/', headers={'Host': host})
                    self.assertEqual((status, body), (200, {'ok': True}))
                    for extra in ({}, {'Origin': f'http://{host}', 'Sec-Fetch-Site': 'same-origin'}):
                        status, body = request(port, '/api/search', 'POST', {'Host': host, **extra})
                        self.assertEqual(status, 400)
                        self.assertEqual(body['error'], 'Reached guarded POST')


class WorkspaceAPISecurityTests(unittest.TestCase):
    def test_manual_site_label_only_overrides_the_saved_badge(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'test.sqlite'
            config = AppConfig(database_path=str(path))
            with closing(LeadStore(path)) as store:
                store.upsert(fixture_lead(1, website=None, website_status='NO_WEBSITE', lead_score=35, is_relevant=True))
                store.upsert(fixture_lead(2))
            endpoint = '/api/leads/1/website-label'
            with patch.object(web, 'load_config', return_value=config), local_server() as port:
                for payload in ({}, {'status':False}, {'status':[]}, {'status':'WEBSITE_VERIFIED'}, {'status':'present','website':'https://invented.test'}):
                    self.assertEqual(request(port, endpoint, 'POST', payload=payload)[0], 400)
                self.assertEqual(request(port, '/api/leads/2/website-label', 'POST', payload={'status':'present'})[0], 404)
                self.assertEqual(request(port, endpoint, 'POST', payload={'status':'present'})[0], 200)
                _, result = request(port, '/api/leads?view=relevant&verified_only=1')
                row, = result['leads']
                self.assertEqual((row['manual_website_status'], row['website_status'], row['website'], row['lead_score']), ('present','NO_WEBSITE',None,35))
                self.assertEqual(request(port, endpoint, 'POST', payload={'status':None})[0], 200)
            with closing(LeadStore(path)) as store:
                row, = store.browser_leads(relevant=True)
                self.assertIsNone(row['manual_website_status'])
                self.assertEqual(row['website_status'], 'NO_WEBSITE')

    def test_channel_filter_matches_contacts_exposed_from_either_saved_field(self):
        with tempfile.TemporaryDirectory() as directory, closing(LeadStore(Path(directory) / 'test.sqlite')) as store:
            for index, field in enumerate(('social_links', 'external_profiles'), start=1):
                store.upsert(fixture_lead(index, **{field: 'https://max.ru/business_bot'}))
            exposed = [row for row in store.browser_leads() if any(
                link['label'] == 'Max' for link in web._lead_row(row)['social_links'])]
            self.assertEqual(len(exposed), 2)
            self.assertEqual(store.browser_leads(filters={'channel': 'Max'}, count_only=True), 2)
            self.assertEqual({row['id'] for row in store.browser_leads(filters={'channel': 'Max'})},
                             {row['id'] for row in exposed})

    def test_api_paginates_over_200_filtered_rows_and_preserves_favorites(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'test.sqlite'
            config = AppConfig(database_path=str(path))
            with closing(LeadStore(path)) as store:
                for index in range(1, 238):
                    self.assertTrue(store.upsert(fixture_lead(index)))
                store.upsert(fixture_lead(300, city='Other city'))
                store.upsert(fixture_lead(301, company_name='Excluded by query'))
                store.upsert(fixture_lead(302, phone=None))
                for index in (400, 401):
                    store.upsert(fixture_lead(index, is_relevant=True))
                expected = {row['id'] for row in store.conn.execute('SELECT id FROM leads WHERE company_name LIKE ? AND city = ? AND phone IS NOT NULL AND is_relevant = 0', ('Supplier%', 'Abinsk'))}
                selected = {row['id'] for row in store.browser_leads(relevant=True)}

            with patch.object(web, 'load_config', return_value=config), patch.object(LeadStore, 'export_csv', return_value=0), local_server() as port:
                seen = []
                for page in range(1, 8):
                    status, body = request(port, f'/api/leads?verified_only=0&q=supplier&city=Abinsk&channel=phone&sort=newest&page_size=37&page={page}')
                    self.assertEqual(status, 200)
                    self.assertEqual(body['total'], 237)
                    self.assertEqual((body['page'], body['page_size']), (page, 37))
                    self.assertEqual(len(body['leads']), 37 if page < 7 else 15)
                    self.assertTrue(all(not row['is_relevant'] for row in body['leads']))
                    seen.extend(row['id'] for row in body['leads'])
                self.assertEqual(len(seen), len(set(seen)))
                self.assertEqual(set(seen), expected)
                self.assertEqual(seen, sorted(seen, reverse=True))
                status, body = request(port, '/api/leads?verified_only=0&view=relevant&page_size=1')
                self.assertEqual(status, 200)
                self.assertEqual(body['total'], 2)
                self.assertTrue(body['leads'][0]['is_relevant'])
                status, body = request(port, '/api/leads?verified_only=0&page=100')
                self.assertEqual((status, body['leads'], body['total']), (200, [], 240))
                status, body = request(port, '/api/leads?verified_only=0&page_size=10000')
                self.assertEqual((status, body['page_size'], len(body['leads'])), (200, 100, 100))
                for query in ('page=bad', 'page_size=bad', 'lead_min=bad'):
                    status, body = request(port, '/api/leads?' + query)
                    self.assertEqual(status, 400)
                    self.assertIn('error', body)

            with closing(LeadStore(path)) as reopened:
                self.assertEqual({row['id'] for row in reopened.browser_leads(relevant=True)}, selected)
                self.assertEqual(reopened.browser_leads(count_only=True), 242)

    def test_multicombination_limit_metrics_and_existing_selection_survive(self):
        visits = []
        acceptances = []
        cities = ['Abinsk', 'Krasnodar']
        categories = ['repair', 'windows']
        payload = {'cities': cities, 'categories': categories, 'limit': 3, 'workers': 2}
        original_payload = copy.deepcopy(payload)

        class Browser:
            def __init__(self, config):
                pass

            def search(self, params, **kwargs):
                visits.append((params.city, params.niche, kwargs['limit'], kwargs['workers']))
                batch = len(visits)
                result = BrowserSearchResult(discovered=5, cards_opened=4, skipped=2, duplicates=1)
                result.stats.update(cards_found=5, cards_attempted=4, cards_processed=4, errors=1, card_seconds=2.0)
                if batch == 1:
                    acceptances.append(kwargs['accept_lead'](fixture_lead(900)))
                    acceptances.append(kwargs['accept_lead'](fixture_lead(901, location_match=False)))
                lead = fixture_lead(batch, city=params.city, category=params.niche)
                acceptances.append(kwargs['accept_lead'](lead))
                if acceptances[-1]:
                    result.leads.append(lead)
                kwargs['on_metrics']({**result.stats, 'phase': 'finished'})
                return result

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'test.sqlite'
            config = AppConfig(database_path=str(path))
            with closing(LeadStore(path)) as store:
                store.upsert(fixture_lead(900, is_relevant=True))
                selected_id = store.browser_leads(relevant=True)[0]['id']
            with patch.object(web, 'load_config', return_value=config), patch.object(web, 'MapsBrowserAgent', Browser), patch.object(LeadStore, 'export_csv', return_value=0):
                job_id = web.start_search(payload)
                try:
                    deadline = time.monotonic() + 5
                    while web.JOBS[job_id]['status'] in {'queued', 'running', 'waiting'} and time.monotonic() < deadline:
                        time.sleep(.01)
                    snapshot = copy.deepcopy(web.JOBS[job_id])
                    self.assertEqual(snapshot['status'], 'done', snapshot)
                    self.assertEqual(snapshot['inserted'], 3)
                    self.assertEqual(snapshot['target'], 3)
                    self.assertEqual(snapshot['combinations'], 4)
                    self.assertEqual((snapshot['discovered'], snapshot['opened'], snapshot['skipped']), (15, 12, 6))
                    self.assertEqual(snapshot['duplicates'], 4)
                    metrics = snapshot['metrics']['2gis']
                    self.assertEqual((metrics['new_leads'], metrics['cards_found'], metrics['errors']), (3, 15, 3))
                    self.assertEqual(metrics['card_seconds'], 6.0)
                    self.assertGreater(metrics['elapsed_seconds'], 0)
                    self.assertEqual(visits, [('Abinsk', 'repair', 3, 2), ('Abinsk', 'windows', 2, 2), ('Krasnodar', 'repair', 1, 2)])
                    self.assertEqual(acceptances, [False, False, True, True, True])
                    self.assertEqual(payload, original_payload)
                    with closing(LeadStore(path)) as store:
                        self.assertEqual(store.browser_leads(count_only=True), 4)
                        self.assertEqual([row['id'] for row in store.browser_leads(relevant=True)], [selected_id])
                        self.assertEqual(store.browser_run_stats(1)[0]['stats']['new_leads'], 3)
                finally:
                    with web.JOBS_LOCK:
                        if job_id in web.JOBS:
                            web.JOBS[job_id]['cancel_requested'] = True
                    for thread in threading.enumerate():
                        if thread.name == f'lead-search-{job_id[:8]}':
                            thread.join(timeout=5)
                    with web.JOBS_LOCK:
                        web.JOBS.pop(job_id, None)


class DemoSecurityTests(unittest.TestCase):
    def setUp(self):
        from lead_hunter.demos import DemoStore

        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'demo-security.sqlite'
        with closing(LeadStore(self.path)) as store:
            store.upsert(fixture_lead(1, social_links='https://max.ru/business_bot',
                                      outreach_message='PRIVATE_OUTREACH_SENTINEL',
                                      lead_reasons='PRIVATE_SCORE_SENTINEL', is_relevant=True))
        self.store = DemoStore(self.path)
        self.demo = self.store.create(1)
        self.demo_id = self.demo['id']

    @staticmethod
    def image_payload(color='red', suffix=b''):
        output = io.BytesIO()
        Image.new('RGB', (12, 8), color).save(output, format='PNG')
        return base64.b64encode(output.getvalue() + suffix).decode('ascii')

    def test_hostile_copy_is_text_and_ai_contacts_do_not_replace_verified_contacts(self):
        document = copy.deepcopy(self.demo['document'])
        payload = '<script>window.QA_INJECTED=1</script><img src=x onerror=alert(1)>{{7*7}}'
        document['hero']['title'] = payload
        document['company']['description'] = payload
        document['services'] = [{'title': payload, 'description': payload}]
        document['contacts'] = {'phone': '+79999999999', 'website': 'javascript:alert(1)',
                                'max': 'https://max.ru/invented_ai_contact'}
        imported = self.store.import_text(self.demo_id, '```json\n' + json.dumps(document) + '\n```')
        self.assertEqual(imported['errors'], [])
        self.assertEqual(imported['document']['contacts'], self.demo['document']['contacts'])
        bundle = self.store.build_bundle(self.demo_id)
        soup = BeautifulSoup(bundle['index.html'], 'html.parser')
        self.assertEqual(soup.h1.get_text(), payload)
        self.assertFalse(soup.select('script, iframe, object, embed, form, [onerror], [onclick]'))
        self.assertIn('{{7*7}}', soup.get_text())
        self.assertNotIn('invented_ai_contact', str(soup))
        self.assertFalse(any((a.get('href') or '').startswith('javascript:') for a in soup.select('a')))

    def test_bad_import_preserves_raw_input_last_good_preview_and_reopened_draft(self):
        good_bundle = self.store.build_bundle(self.demo_id)
        revision = self.demo['revision']
        for text in ('{"company":', '{"schema_version":1,"schema_version":2}',
                     json.dumps({**self.demo['document'], 'script': 'alert(1)'}),
                     json.dumps({**self.demo['document'], 'appearance': {'accent': 'red;}</style><script>x</script>'}})):
            with self.subTest(text=text):
                result = self.store.import_text(self.demo_id, text)
                self.assertTrue(result['errors'])
                self.assertTrue(all(error['field'] for error in result['errors']))
                self.assertEqual(result['raw_import'], text)
                self.assertEqual(result['revision'], revision)
                self.assertEqual(self.store.build_bundle(self.demo_id), good_bundle)
        from lead_hunter.demos import DemoStore
        reopened = DemoStore(self.path)
        self.assertEqual(reopened.get(self.demo_id)['document'], self.demo['document'])
        self.assertEqual(reopened.build_bundle(self.demo_id), good_bundle)

    def test_email_address_cannot_become_mailto_headers(self):
        from lead_hunter.demos import DemoError

        address = 'sales?bcc=other@example.com'
        try:
            self.store.update(self.demo_id, manual_contacts={'email': address})
        except DemoError:
            return
        soup = BeautifulSoup(self.store.build_bundle(self.demo_id)['index.html'], 'html.parser')
        href = soup.select_one('a[href^="mailto:"]')['href']
        parsed = urlsplit(href)
        self.assertEqual(parsed.query, '')
        self.assertEqual(parsed.fragment, '')
        self.assertEqual(unquote(parsed.path), address)

    def test_upload_reencodes_image_and_zip_contains_only_selected_demo_materials(self):
        private = b'PRIVATE_IMAGE_METADATA_SENTINEL'
        uploaded = self.store.upload_asset(self.demo_id, 'photo.png', self.image_payload(suffix=private))
        selected_path = uploaded['assets'][0]['path']
        uploaded = self.store.upload_asset(self.demo_id, 'unselected.png', self.image_payload('blue'))
        self.assertEqual(len(uploaded['assets']), 2)
        sibling = self.store.create(1)
        self.store.upload_asset(sibling['id'], 'sibling.png', self.image_payload('green'))
        current = self.store.get(self.demo_id)
        document = copy.deepcopy(current['document'])
        document['hero']['image'] = selected_path
        self.store.update(self.demo_id, document, notes='PRIVATE_NOTES_SENTINEL', revision=current['revision'])
        bundle = self.store.build_bundle(self.demo_id)
        self.assertEqual(set(bundle), {'index.html', 'style.css', selected_path})
        with zipfile.ZipFile(io.BytesIO(self.store.export_zip(self.demo_id))) as archive:
            self.assertEqual(set(archive.namelist()), set(bundle))
            self.assertEqual({name: archive.read(name) for name in archive.namelist()}, bundle)
            for name in archive.namelist():
                self.assertFalse(Path(name).is_absolute())
                self.assertNotIn('..', name.split('/'))
                for secret in (private, b'PRIVATE_NOTES_SENTINEL', b'PRIVATE_SCORE_SENTINEL',
                               b'PRIVATE_OUTREACH_SENTINEL', b'verified_contacts_json'):
                    self.assertNotIn(secret, archive.read(name))
        self.assertEqual(len(self.store.list()), 2)

    def test_invalid_upload_names_and_active_content_are_rejected(self):
        from lead_hunter.demos import DemoError

        for filename in ('../photo.png', 'assets/photo.png', 'C:\\private.png', '..', '\x00.png'):
            with self.subTest(filename=filename), self.assertRaises(DemoError):
                self.store.upload_asset(self.demo_id, filename, self.image_payload())
        for content in (b'<svg xmlns="http://www.w3.org/2000/svg" onload="alert(1)"/>',
                        b'<html><script>alert(1)</script></html>', b'not an image'):
            with self.subTest(content=content), self.assertRaises(DemoError):
                self.store.upload_asset(self.demo_id, 'photo.png', base64.b64encode(content).decode())
        self.assertEqual(self.store.get(self.demo_id)['assets'], [])

    def test_assets_from_another_demo_and_paths_are_never_imported(self):
        for image in ('../photo.png', 'file:///private.png', 'https://attacker.example/photo.png',
                      'assets/' + 'a' * 32 + '.png'):
            document = copy.deepcopy(self.demo['document'])
            document['hero']['image'] = image
            with self.subTest(image=image):
                result = self.store.import_text(self.demo_id, json.dumps(document))
                self.assertTrue(result['errors'])
                self.assertIsNone(result['document']['hero']['image'])

    def test_created_draft_id_and_publication_bundle_are_accepted_by_publisher(self):
        from lead_hunter.publishing import Publisher, prepare_bundle

        publisher = Publisher(self.path, github_factory=Mock(side_effect=AssertionError('No remote access')))
        self.assertEqual(publisher.publication(self.demo_id)['status'], 'draft')
        bundle = publisher._bundle(self.demo_id)
        version, fingerprint, materials = prepare_bundle(bundle)
        self.assertTrue(version)
        self.assertTrue(fingerprint)
        self.assertEqual(bundle, publisher._bundle(self.demo_id))
        self.assertEqual(bundle['files'], self.store.build_bundle(self.demo_id))

    def test_existing_app_contacts_and_external_profiles_survive_demo_creation(self):
        max_link = 'max://max.ru/u/Profile_hash-1'
        viber_link = 'https://invite.viber.com/?g2=AQAbc%2Bdef%2Fghi%3D'
        telegram_link = 'https://t.me/company'
        with closing(LeadStore(self.path)) as store:
            store.update_lead(1, {'social_links': f'{max_link}, {viber_link}',
                                  'external_profiles': telegram_link})
        demo = self.store.create(1)
        for channel, expected in (('max', max_link), ('viber', viber_link), ('telegram', telegram_link)):
            with self.subTest(channel=channel):
                self.assertEqual(demo['document']['contacts'][channel], expected)

    def test_collector_multiphone_value_keeps_a_real_callable_number(self):
        numbers = ['+78610000001', '+78610000002']
        with closing(LeadStore(self.path)) as store:
            store.update_lead(1, {'phone': ', '.join(numbers)})
        demo = self.store.create(1)
        self.assertIn(demo['document']['contacts']['phone'], numbers)
        soup = BeautifulSoup(self.store.build_bundle(demo['id'])['index.html'], 'html.parser')
        self.assertIn(soup.select_one('a[href^="tel:"]')['href'], ['tel:' + number for number in numbers])

    def test_http_demo_listing_is_scoped_to_requested_company(self):
        with closing(LeadStore(self.path)) as store:
            store.upsert(fixture_lead(2))
        self.store.create(2)
        handler = type('BoundDemoHandler', (web.LeadHunterHandler,), {'demo_store': self.store})
        with local_server(handler) as port:
            status, body = request(port, '/api/demos?lead_id=1')
            self.assertEqual(status, 200)
            self.assertEqual([demo['id'] for demo in body['demos']], [self.demo_id])
            status, body = request(port, '/api/demos?lead_id=999999')
            self.assertEqual((status, body['demos']), (200, []))

    def test_full_http_import_preview_zip_and_unconfigured_publication(self):
        from lead_hunter.publishing import Publisher

        forbidden_network = Mock(side_effect=AssertionError('No remote publication during QA'))
        publisher = Publisher(self.path, github_factory=forbidden_network)
        handler = type('BoundDemoHandler', (web.LeadHunterHandler,),
                       {'demo_store': self.store, 'publishing_service': publisher})
        with local_server(handler) as port, patch.object(web, 'load_config', return_value=AppConfig(database_path=str(self.path))):
            status, body = request(port, '/api/demos', 'POST', payload={'lead_id': 1, 'style': 'beauty'})
            self.assertEqual(status, 201)
            demo = body['demo']
            status, prompt = request(port, f'/api/demos/{demo["id"]}/prompt')
            self.assertEqual(status, 200)
            status, result = request(port, f'/api/demos/{demo["id"]}/import', 'POST',
                                     payload={'text': json.dumps(prompt['example']), 'revision': demo['revision']})
            self.assertEqual(status, 200)
            self.assertTrue(result['ok'])
            status, preview, headers = request_raw(port, result['demo']['preview_url'])
            self.assertEqual(status, 200)
            self.assertIn("default-src 'none'", headers['Content-Security-Policy'])
            self.assertNotIn('allow-scripts', headers['Content-Security-Policy'])
            self.assertEqual(headers['X-Content-Type-Options'], 'nosniff')
            status, exported, headers = request_raw(port, result['demo']['export_url'])
            self.assertEqual(status, 200)
            self.assertEqual(headers['Content-Type'], 'application/zip')
            with zipfile.ZipFile(io.BytesIO(exported)) as archive:
                self.assertEqual(archive.read('index.html'), preview)
                status, css, _ = request_raw(port, result['demo']['preview_url'] + 'style.css')
                self.assertEqual(status, 200)
                self.assertEqual(archive.read('style.css'), css)
            status, body = request(port, f'/api/demos/{demo["id"]}/publication')
            self.assertEqual(status, 200)
            self.assertIsNone(body['publication']['url'])
            status, body = request(port, f'/api/demos/{demo["id"]}/publish', 'POST', payload={})
            self.assertEqual(status, 409)
            self.assertEqual(body['error_code'], 'not_configured')
            self.assertNotIn('url', body)
            forbidden_network.assert_not_called()

    def test_real_drafts_publish_update_remove_one_without_touching_leads(self):
        from lead_hunter import publishing
        from test_publishing import FakeGitHub, SETTINGS

        github = FakeGitHub()
        publisher = publishing.Publisher(self.path, github_factory=lambda: github,
                                          http_get=github.get, timeout=.1, poll_interval=.001)
        sibling = self.store.create(1, 'construction')
        with closing(LeadStore(self.path)) as store:
            lead_rows = [dict(row) for row in store.conn.execute('SELECT * FROM leads ORDER BY id')]

        def run(demo_id, action='publish'):
            try:
                publisher.start(demo_id, action)
            finally:
                publisher.wait(5)
            self.assertFalse(publisher._threads)
            result = publisher.publication(demo_id)
            self.assertEqual(result['status'], 'published' if action == 'publish' else 'unpublished', result)
            return result

        with patch.dict(os.environ, {'GH_TOKEN': 'OFFLINE_TEST_NOT_A_CREDENTIAL'}):
            publisher.save_settings(SETTINGS)
            first = run(self.demo_id)
            other = run(sibling['id'])
            prefix = f'd/{self.demo_id}/'
            other_prefix = f'd/{sibling["id"]}/'
            other_files = {path: data for path, data in github.files().items() if path.startswith(other_prefix)}
            document = copy.deepcopy(self.store.get(self.demo_id)['document'])
            document['hero']['title'] = 'Locally edited title'
            self.store.update(self.demo_id, document, notes='PRIVATE_LOCAL_NOTE')
            self.assertEqual(publisher.publication(self.demo_id)['published_version'], first['published_version'])
            updated = run(self.demo_id)
            self.assertEqual(updated['url'], first['url'])
            self.assertNotEqual(updated['published_version'], first['published_version'])
            local_bundle = self.store.build_bundle(self.demo_id)
            removed = run(self.demo_id, 'unpublish')
            self.assertIsNone(removed['url'])
            self.assertFalse(any(path.startswith(prefix) for path in github.files()))
            self.assertEqual({path: data for path, data in github.files().items() if path.startswith(other_prefix)}, other_files)
            self.assertEqual(publisher.publication(sibling['id'])['url'], other['url'])
            self.assertEqual(self.store.build_bundle(self.demo_id), local_bundle)
            self.assertEqual(self.store.get(self.demo_id)['notes'], 'PRIVATE_LOCAL_NOTE')
            self.assertEqual(len(self.store.list()), 2)
            for content in github.files().values():
                self.assertNotIn(b'PRIVATE_LOCAL_NOTE', content)
                self.assertNotIn(b'PRIVATE_OUTREACH_SENTINEL', content)
                self.assertNotIn(b'OFFLINE_TEST_NOT_A_CREDENTIAL', content)
        with closing(LeadStore(self.path)) as store:
            self.assertEqual([dict(row) for row in store.conn.execute('SELECT * FROM leads ORDER BY id')], lead_rows)


@unittest.skipUnless(os.environ.get('LEAD_HUNTER_FRONTEND_QA') == '1',
                     'Opt-in real browser workflow checks: LEAD_HUNTER_FRONTEND_QA=1')
class FrontendWorkflowSecurityTests(unittest.TestCase):
    def setUp(self):
        from playwright.sync_api import sync_playwright
        from lead_hunter.demos import DemoStore
        from lead_hunter.publishing import Publisher

        stack = ExitStack()
        self.addCleanup(stack.close)
        directory = stack.enter_context(tempfile.TemporaryDirectory())
        path = Path(directory) / 'frontend.sqlite'
        with closing(LeadStore(path)) as store:
            store.upsert(fixture_lead(1))
            store.upsert(fixture_lead(2))
        self.store = DemoStore(path)
        self.first, self.second = self.store.create(1), self.store.create(2)
        handler = type('FrontendQAHandler', (web.LeadHunterHandler,),
                       {'demo_store': self.store, 'publishing_service': Publisher(path)})
        stack.enter_context(patch.object(web, 'load_config', return_value=AppConfig(database_path=str(path))))
        stack.enter_context(patch.object(LeadStore, 'export_csv', return_value=0))
        port = stack.enter_context(local_server(handler))
        playwright = stack.enter_context(sync_playwright())
        browser = playwright.chromium.launch(headless=True)
        stack.callback(browser.close)
        self.page = browser.new_page()
        self.page.set_default_timeout(5000)
        self.page.route('https://**/*', lambda route: route.abort())
        self.page.goto(f'http://127.0.0.1:{port}/', wait_until='networkidle')
        self.page.wait_for_selector('[data-open="1"]')

    def test_late_company_response_cannot_replace_current_company_demos(self):
        held = []
        self.page.route('**/api/demos?lead_id=1', lambda route: held.append(route))
        self.page.evaluate('void openCompany(1)')
        self.page.wait_for_timeout(100)
        self.page.evaluate('void openCompany(2)')
        self.page.wait_for_selector(f'#company-demos [data-demo-id="{self.second["id"]}"]')
        self.assertTrue(held)
        held[0].fulfill(status=200, content_type='application/json', body=json.dumps({'demos': [self.first]}))
        self.page.wait_for_timeout(150)
        self.assertEqual(self.page.locator('#company-details h2').inner_text(), 'Supplier 0002')
        self.assertEqual(self.page.locator('#company-demos [data-demo-id]').evaluate_all(
            '(nodes) => nodes.map(node => node.dataset.demoId)'), [self.second['id']])

    def test_image_upload_preserves_unsaved_material_notes(self):
        uploaded = self.store.upload_asset(self.first['id'], 'existing.png', DemoSecurityTests.image_payload('blue'))
        selected = uploaded['assets'][0]['path']
        self.page.evaluate('openDemo(' + json.dumps(self.first['id']) + ')')
        self.page.locator('#demo-notes').fill('UNSAVED USER NOTES')
        self.page.locator('#demo-style').select_option('beauty')
        self.page.locator('#hero-image').select_option(selected)
        self.page.locator('#logo-image').select_option(selected)
        self.page.locator('#demo-upload').set_input_files({
            'name': 'image.png', 'mimeType': 'image/png',
            'buffer': base64.b64decode(DemoSecurityTests.image_payload()),
        })
        self.page.wait_for_function('() => demo.assets.length === 2 && !demoBusy')
        self.assertEqual(self.page.locator('#demo-notes').input_value(), 'UNSAVED USER NOTES')
        self.assertEqual(self.page.locator('#demo-style').input_value(), 'beauty')
        self.assertEqual(self.page.locator('#hero-image').input_value(), selected)
        self.assertEqual(self.page.locator('#logo-image').input_value(), selected)
        saved = self.store.get(self.first['id'])
        self.assertEqual(saved['notes'], 'UNSAVED USER NOTES')
        self.assertEqual(saved['document']['style'], 'beauty')
        self.assertEqual(saved['document']['hero']['image'], selected)
        self.assertEqual(saved['document']['appearance']['logo'], selected)

    def test_prompt_uses_current_materials_without_erasing_unapplied_json(self):
        self.page.evaluate('openDemo(' + json.dumps(self.first['id']) + ')')
        self.page.locator('[data-step="import"]').click()
        self.page.wait_for_function('() => !demoBusy && document.querySelector("#demo-prompt").value.length > 0')
        self.page.locator('#demo-import').fill('UNAPPLIED JSON TEXT')
        self.page.locator('[data-step="prepare"]').click()
        self.page.locator('#demo-notes').fill('LATEST USER MATERIALS')
        self.page.locator('#demo-style').select_option('construction')
        self.page.locator('[data-step="import"]').click()
        self.page.wait_for_function('() => !demoBusy && document.querySelector("#demo-prompt").value.includes("LATEST USER MATERIALS")')
        self.assertEqual(self.page.locator('#demo-import').input_value(), 'UNAPPLIED JSON TEXT')
        saved = self.store.get(self.first['id'])
        self.assertEqual(saved['notes'], 'LATEST USER MATERIALS')
        self.assertEqual(saved['document']['style'], 'construction')

    def test_changing_demo_clears_previous_clients_public_link_before_loading(self):
        url = f'https://offline-test.github.io/demos/d/{self.first["id"]}/'
        self.page.route('**/api/demos/' + self.first['id'] + '/publication', lambda route: route.fulfill(
            status=200, content_type='application/json', body=json.dumps({'publication': {
                'status': 'published', 'published_version': 'offline-fixture',
                'published_draft_version': '1', 'url': url,
            }})))
        self.page.evaluate('openDemo(' + json.dumps(self.first['id']) + ')')
        self.page.wait_for_function('url => document.querySelector("#public-url").href === url', arg=url)
        self.page.evaluate('document.querySelector("#demo-dialog").close()')
        held = []
        self.page.route('**/api/demos/' + self.second['id'] + '/publication', lambda route: held.append(route))
        self.page.evaluate('openDemo(' + json.dumps(self.second['id']) + ')')
        self.page.wait_for_timeout(100)
        try:
            self.assertTrue(self.page.locator('#public-link').evaluate('(node) => node.hidden'))
            self.assertNotEqual(self.page.locator('#public-url').get_attribute('href'), url)
            self.assertTrue(self.page.evaluate('!publishingStatus?.published_version'))
        finally:
            for route in held:
                route.fulfill(status=200, content_type='application/json', body=json.dumps({
                    'publication': {'status': 'draft', 'url': None, 'published_version': None},
                }))


class PublishingSecurityTests(unittest.TestCase):
    demo_id = '12345678-1234-4234-9234-123456789abc'
    other_id = '87654321-4321-4321-8321-cba987654321'
    settings = {'owner': 'offline-test', 'repo': 'demo-showcase', 'branch': 'main',
                'dedicated_repository': True, 'enable_pages': False, 'configured': True}

    def test_bundle_rejects_traversal_internal_files_and_root_asset_links(self):
        from lead_hunter.publishing import PublishingError, prepare_bundle

        for name in ('../secret.png', '/secret.png', 'assets/../../secret.png',
                     'assets\\secret.png', '%2e%2e/secret.png', '.env', 'leads.db',
                     'leads.csv', 'backups/photo.png', 'diagnostics/log.js', 'lead_hunter/web.py'):
            with self.subTest(name=name), self.assertRaises(PublishingError):
                prepare_bundle({'version': '1', 'files': {'index.html': '<h1>Demo</h1>', name: b'private'}})
        for content in ('<img src="/assets/photo.png">', '<link href="../../app.css">',
                        '<base href="https://example.test/">', '<form action="/send"></form>'):
            with self.subTest(content=content), self.assertRaises(PublishingError):
                prepare_bundle({'version': '1', 'files': {'index.html': content}})

    def test_bundle_fingerprint_is_stable_and_changes_with_materials_or_version(self):
        from lead_hunter.publishing import prepare_bundle

        files = {'index.html': '<img src="assets/photo.png">', 'assets/photo.png': b'image'}
        first = prepare_bundle({'version': '1', 'files': files})
        second = prepare_bundle({'version': '1', 'files': dict(reversed(list(files.items())))})
        self.assertEqual(first, second)
        changed = prepare_bundle({'version': '1', 'files': {**files, 'assets/photo.png': b'new image'}})
        self.assertNotEqual(first[1], changed[1])
        self.assertNotEqual(first[1], prepare_bundle({'version': '2', 'files': files})[1])

    def test_remove_one_demo_commit_never_removes_sibling(self):
        from lead_hunter.publishing import MARKER, Publisher

        prefix = f'd/{self.demo_id}/'
        sibling = f'd/{self.other_id}/index.html'
        entries = [{'path': p, 'type': 'blob', 'mode': '100644'} for p in
                   (prefix + 'index.html', prefix + 'assets/photo.png', prefix + MARKER,
                    sibling, 'index.html', '.nojekyll')]
        client = Mock()
        client.request.side_effect = [{'sha': 'new-tree'}, {'sha': 'new-commit'}, {}]
        with tempfile.TemporaryDirectory() as directory:
            publisher = Publisher(Path(directory) / 'test.sqlite')
            with patch.object(publisher, '_validate_repository', return_value=('parent', 'base-tree', entries)):
                self.assertEqual(publisher._commit(client, self.settings, self.demo_id, None), 'new-commit')
            tree_payload = client.request.call_args_list[0].args[2]
            self.assertEqual(tree_payload['base_tree'], 'base-tree')
            self.assertEqual({change['path'] for change in tree_payload['tree']},
                             {prefix + 'index.html', prefix + 'assets/photo.png', prefix + MARKER})
            self.assertTrue(all(change['sha'] is None for change in tree_payload['tree']))
            self.assertFalse(client.request.call_args_list[-1].args[2]['force'])

    def test_missing_auth_never_reports_publication_or_fabricated_url(self):
        from lead_hunter.publishing import Publisher, PublishingError

        client = Mock()
        client.request.side_effect = PublishingError('authentication', 503)
        public_get = Mock(side_effect=AssertionError('No public requests without authorization'))
        with tempfile.TemporaryDirectory() as directory:
            publisher = Publisher(Path(directory) / 'test.sqlite', github_factory=lambda: client,
                                  bundle_provider=lambda _: {'version': '1', 'files': {'index.html': '<h1>Demo</h1>'}},
                                  http_get=public_get, timeout=0, poll_interval=0)
            with patch.object(publisher, 'settings', return_value=self.settings):
                try:
                    publisher.start(self.demo_id, 'publish')
                finally:
                    publisher.wait()
            result = publisher.publication(self.demo_id)
            self.assertEqual((result['status'], result['error_code']), ('error', 'authentication'))
            self.assertIsNone(result['url'])
            self.assertIsNone(result['published_version'])
            public_get.assert_not_called()
            self.assertTrue(all(call.args[0] == 'GET' for call in client.request.call_args_list))

    def test_stale_public_page_and_200_removal_fallback_cannot_be_confirmed(self):
        from lead_hunter.publishing import Publisher, PublishingError

        client = Mock()
        client.request.return_value = {'commit': 'commit', 'status': 'built'}
        with tempfile.TemporaryDirectory() as directory:
            publisher = Publisher(Path(directory) / 'test.sqlite',
                                  http_get=lambda _: (200, b'old page or fallback'), timeout=0, poll_interval=0)
            for fingerprint, error in (('new-fingerprint', 'verification'), (None, 'removal')):
                with self.subTest(fingerprint=fingerprint), self.assertRaises(PublishingError) as raised:
                    publisher._confirm(client, self.settings, 'commit',
                                       f'https://offline-test.github.io/demo-showcase/d/{self.demo_id}/', fingerprint)
                self.assertEqual(raised.exception.code, error)


if __name__ == '__main__':
    unittest.main()
