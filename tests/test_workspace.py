import tempfile
import csv
import io
import threading
import time
import unittest
from pathlib import Path
from contextlib import closing
from unittest.mock import patch
from http.server import ThreadingHTTPServer
from urllib.request import urlopen

from lead_hunter.db import LeadStore
from lead_hunter.models import Lead
from lead_hunter.config import AppConfig
from lead_hunter.browser_source import BrowserSearchResult


class WorkspaceTests(unittest.TestCase):
    def test_csv_download_reads_current_database_without_replacing_working_csv(self):
        import lead_hunter.web as web
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'db.sqlite'
            with closing(LeadStore(path)) as store:
                store.upsert(Lead(company_name='CSV supplier', city='Abinsk', phone='+78610000000', source='browser:2gis'))
            config = AppConfig(database_path=str(path))
            with patch.object(web, 'load_config', return_value=config):
                server = ThreadingHTTPServer(('127.0.0.1', 0), web.LeadHunterHandler)
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    with urlopen(f'http://127.0.0.1:{server.server_port}/api/export') as response:
                        self.assertEqual(response.status, 200)
                        self.assertIn('attachment', response.headers['Content-Disposition'])
                        rows = list(csv.DictReader(io.StringIO(response.read().decode('utf-8-sig'))))
                    self.assertEqual(len(rows), 1)
                    self.assertEqual(rows[0]['name'], 'CSV supplier')
                finally:
                    server.shutdown()
                    server.server_close()
                    thread.join(timeout=5)

    def test_all_matching_rows_can_be_paginated_and_favorites_persist(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'db.sqlite'
            with closing(LeadStore(path)) as store:
                for index in range(235):
                    store.upsert(Lead(company_name=f'Компания {index}', city='Абинск', source='browser:2gis', source_url=f'https://2gis.ru/firm/{index+1}', phone=f'+786100{index:05}'))
                store.set_relevant(1, True)
                self.assertEqual(store.browser_leads(relevant=False, count_only=True), 234)
                ids = []
                for offset in range(0, 234, 40):
                    ids.extend(row['id'] for row in store.browser_leads(40, relevant=False, offset=offset))
                self.assertEqual(len(ids), 234)
                self.assertEqual(len(set(ids)), 234)
                self.assertEqual(store.browser_leads(filters={'q': 'КОМПАНИЯ 23'}, count_only=True), 6)
                self.assertEqual(store.browser_leads(filters={'city': 'Москва'}, count_only=True), 0)
            with closing(LeadStore(path)) as reopened:
                self.assertEqual(len(reopened.browser_leads(relevant=True)), 1)

    def test_combinations_share_one_global_limit(self):
        import lead_hunter.web as web
        visits = []

        class Browser:
            def __init__(self, config):
                pass

            def search(self, params, **kwargs):
                visits.append((params.city, params.niche, kwargs['limit']))
                result = BrowserSearchResult()
                index = len(visits)
                lead = Lead(company_name=f'Сервис {index}', city=params.city, address=f'{params.city}, дом {index}', category=params.niche, source='browser:2gis', source_url=f'https://2gis.ru/firm/{index}', phone=f'+786100000{index:02}', website=f'https://supplier{index}.example', website_status='WEBSITE_VERIFIED', location_match=True)
                if kwargs['accept_lead'](lead):
                    result.leads.append(lead)
                return result

        with tempfile.TemporaryDirectory() as directory:
            config = AppConfig(database_path=str(Path(directory) / 'db.sqlite'))
            with patch.object(web, 'load_config', return_value=config), patch.object(web, 'MapsBrowserAgent', Browser), patch.object(LeadStore, 'export_csv', return_value=0):
                job = web.start_search({'cities': ['Абинск', 'Краснодар'], 'categories': ['ремонт', 'окна'], 'limit': 3})
                until = time.monotonic() + 5
                while web.JOBS[job]['status'] in {'queued', 'running', 'waiting'} and time.monotonic() < until:
                    time.sleep(.01)
                self.assertEqual(web.JOBS[job]['status'], 'done', web.JOBS[job])
                self.assertEqual(web.JOBS[job]['inserted'], 3)
                self.assertEqual(visits, [('Абинск', 'ремонт', 3), ('Абинск', 'окна', 2), ('Краснодар', 'ремонт', 1)])
                web.JOBS.pop(job)
