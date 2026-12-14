"""No live GitHub calls, credentials, browser, or production database are used."""

import base64
import copy
import hashlib
import io
import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
import uuid
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError

from lead_hunter import publishing as pub


DEMO_A = "2253d80a-35bb-45cf-a65a-d437465e6f31"
DEMO_B = "b4639d61-b619-429f-937c-99c61ff8e560"
TOKEN = "ghp_" + "z" * 36
SETTINGS = {"owner": "example", "repo": "demo-showcase", "branch": "main",
            "dedicated_repository": True, "enable_pages": True}


def bundle(version="v1", label="Sample"):
    return {"version": version, "files": {
        "index.html": '<!doctype html><html><head><link rel="stylesheet" href="assets/style.css"></head><body>' + label + '</body></html>',
        "assets/style.css": 'body{color:#123;background-image:url("photo.png")}',
        "assets/photo.png": b"selected-image",
    }}


class FakeGitHub:
    """Small Git object store, including non-fast-forward rejection and deployment."""

    def __init__(self):
        self.blobs, self.trees, self.commits = {}, {}, {}
        self.calls = []
        self.current = self.new_commit({"README.md": b"Static demo showcase"})
        self.pages = None
        self.deployed = {}
        self.build_status = "built"
        self.build_commit = None
        self.auto_deploy = True
        self.private = False
        self.default_branch = "main"
        self.permissions = {"push": True, "admin": True}
        self.truncated = False
        self.conflicts = 0
        self.conflict_file = "d/" + DEMO_B + "/assets/concurrent.css"
        self.fallback_200 = False
        self.block = None
        self.entered = threading.Event()
        self.remote_error = None

    def blob(self, content):
        sha = hashlib.sha1(b"blob" + content).hexdigest()
        self.blobs[sha] = content
        return sha

    def tree(self, entries):
        sha = hashlib.sha1(json.dumps(entries, sort_keys=True).encode()).hexdigest()
        self.trees[sha] = dict(entries)
        return sha

    def new_commit(self, files):
        tree = self.tree({p: self.blob(c) for p, c in files.items()})
        sha = uuid.uuid4().hex
        self.commits[sha] = {"tree": {"sha": tree}, "parents": []}
        return sha

    def files(self, commit=None):
        commit = self.commits[commit or self.current]
        return {p: self.blobs[s] for p, s in self.trees[commit["tree"]["sha"]].items()}

    def request(self, method, path, payload=None):
        self.calls.append((method, path, copy.deepcopy(payload)))
        if self.remote_error:
            raise self.remote_error
        root = "/repos/example/demo-showcase"
        if not path.startswith(root):
            raise AssertionError("Unexpected repository")
        path = path[len(root):]
        if method == "GET" and path == "":
            return {"private": self.private, "visibility": "private" if self.private else "public",
                    "default_branch": self.default_branch, "permissions": self.permissions,
                    "full_name": "example/demo-showcase"}
        if method == "GET" and path.startswith("/git/ref/heads/"):
            if path not in {"/git/ref/heads/main", "/git/ref/heads/site%2Fdemos"}:
                raise pub.GitHubError(404)
            return {"object": {"sha": self.current}}
        if method == "GET" and path.startswith("/git/commits/"):
            return copy.deepcopy(self.commits[path.rsplit("/", 1)[1]])
        if method == "GET" and path.startswith("/git/trees/"):
            sha = path.rsplit("/", 1)[1].split("?")[0]
            return {"truncated": self.truncated, "tree": [
                {"path": p, "sha": s, "mode": "100644", "type": "blob"}
                for p, s in self.trees[sha].items()]}
        if method == "POST" and path == "/git/blobs":
            self.entered.set()
            if self.block:
                if not self.block.wait(5):
                    raise AssertionError("Test worker did not unblock")
            return {"sha": self.blob(base64.b64decode(payload["content"]))}
        if method == "POST" and path == "/git/trees":
            entries = dict(self.trees[payload["base_tree"]])
            for item in payload["tree"]:
                if "content" in item:
                    entries[item["path"]] = self.blob(item["content"].encode())
                elif item["sha"] is None:
                    if item["path"] not in entries:
                        raise AssertionError("GitHub rejects deletion of absent files")
                    del entries[item["path"]]
                else:
                    entries[item["path"]] = item["sha"]
            return {"sha": self.tree(entries)}
        if method == "POST" and path == "/git/commits":
            sha = uuid.uuid4().hex
            self.commits[sha] = {"tree": {"sha": payload["tree"]}, "parents": payload["parents"]}
            return {"sha": sha}
        if method == "PATCH" and path.startswith("/git/refs/heads/"):
            if payload["force"] is not False:
                raise AssertionError("Never force update")
            if self.conflicts:
                self.conflicts -= 1
                self.current = self.new_commit(self.files() | {self.conflict_file: b"concurrent change"})
                raise pub.GitHubError(422)
            if self.commits[payload["sha"]]["parents"] != [self.current]:
                raise pub.GitHubError(409)
            self.current = payload["sha"]
            return {}
        if path == "/pages":
            if method == "GET":
                if self.pages is None:
                    raise pub.GitHubError(404)
                return copy.deepcopy(self.pages)
            if method in {"POST", "PUT"}:
                self.pages = {"build_type": payload["build_type"], "source": payload["source"],
                              "html_url": "https://example.github.io/demo-showcase/", "cname": None}
                return copy.deepcopy(self.pages)
        if method == "POST" and path == "/pages/builds":
            if self.auto_deploy:
                self.deployed = self.files()
            return {"status": "queued"}
        if method == "GET" and path == "/pages/builds/latest":
            return {"status": self.build_status, "commit": self.build_commit or self.current}
        raise AssertionError("Unexpected request: " + method + " " + path)

    def get(self, url):
        if not url.startswith("https://example.github.io/demo-showcase/"):
            raise AssertionError("Unexpected public host")
        path = url.split("/demo-showcase/", 1)[1]
        path += "index.html" if path.endswith("/") else ""
        if path in self.deployed:
            return 200, self.deployed[path]
        return (200, b"Home page fallback") if self.fallback_200 else (404, b"Not found")


class Handler:
    def __init__(self, service):
        self.publishing_service = service
        self.responses = []

    def _json(self, value, status=200):
        self.responses.append((status, value))


class PublishingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.database = Path(self.temp.name) / "test.sqlite"
        self.github = FakeGitHub()
        self.bundles = {DEMO_A: bundle(), DEMO_B: bundle(label="Other demo")}
        self.provider = Mock(side_effect=lambda demo_id: self.bundles[demo_id])
        self.service = pub.Publisher(self.database, bundle_provider=self.provider,
                                     github_factory=lambda: self.github, http_get=self.github.get,
                                     timeout=.03, poll_interval=.002)
        self.addCleanup(self.service.wait)
        self.env = patch.dict(os.environ, {"GH_TOKEN": TOKEN})
        self.env.start()
        self.addCleanup(self.env.stop)

    def configure(self, **values):
        return self.service.save_settings(SETTINGS | values)

    def run_job(self, demo_id=DEMO_A, action="publish"):
        result = self.service.start(demo_id, action)
        self.service.wait(5)
        self.assertFalse(self.service._threads)
        return self.service.publication(demo_id)

    def test_settings_validation_only_reads_existing_repository(self):
        result = self.configure()
        self.assertTrue(result["configured"])
        self.assertTrue(result["connected"])
        self.assertIsNone(self.github.pages)
        self.assertTrue(all(call[0] == "GET" for call in self.github.calls))
        saved = json.loads(self.service.settings_path.read_text())
        self.assertEqual(set(saved), set(SETTINGS) | {"validated_at"})
        self.assertNotIn(TOKEN, self.service.settings_path.read_text())
        self.assertNotIn("url", result)
        self.assertIn("SaaS", result["notice"])

    def test_settings_reject_tokens_private_app_repo_and_unsafe_paths(self):
        for values in ({"token": TOKEN}, {"GH_TOKEN": TOKEN}, {"repo": "lead_hunter"},
                       {"repo": "lead-hunter"}, {"repo": "../app"}, {"owner": "a/b"},
                       {"branch": "main/../bad"}, {"branch": "main.lock"},
                       {"dedicated_repository": False}, {"enable_pages": "true"}):
            with self.subTest(values=values), self.assertRaises(pub.PublishingError):
                self.configure(**values)
        self.assertFalse(self.github.calls)
        self.github.private = True
        with self.assertRaises(pub.PublishingError):
            self.configure()
        self.assertFalse(self.service.settings_path.exists())

    def test_settings_reject_application_files_and_truncated_tree(self):
        for path in ("leads.db", ".env", "lead_hunter/main.py", "leads.csv", "backup.zip",
                     "d/" + DEMO_A + "/notes.json", "d/not-a-uuid/index.html"):
            with self.subTest(path=path):
                self.github.current = self.github.new_commit({"README.md": b"ok", path: b"private"})
                with self.assertRaises(pub.PublishingError) as raised:
                    self.configure()
                self.assertEqual(raised.exception.code, "repository_contents")
        self.github.current = self.github.new_commit({"README.md": b"ok"})
        self.github.truncated = True
        with self.assertRaises(pub.PublishingError):
            self.configure()

    def test_missing_connection_honest_status_and_local_draft_still_readable(self):
        with patch.dict(os.environ, {}, clear=True), patch.object(pub.shutil, "which", return_value=None):
            result = self.service.settings()
        self.assertFalse(result["connected"])
        self.assertFalse(result["auth_available"])
        self.assertEqual(result["connection_step"], "install_gh_or_set_GH_TOKEN")
        self.assertIn("gh auth login", result["auth_instructions"])
        self.assertFalse(result["remote_publication_verified"])
        draft = self.service.publication(DEMO_A)
        self.assertEqual(draft["status"], "draft")
        self.assertIsNone(draft["url"])
        with self.assertRaises(pub.PublishingError) as raised:
            self.service.start(DEMO_A, "publish")
        self.assertEqual(raised.exception.code, "not_configured")
        self.assertFalse(self.provider.called)

    def test_publish_requires_build_and_exact_version_on_page_and_marker(self):
        self.configure()
        state = self.run_job()
        self.assertEqual(state["status"], "published", state)
        self.assertEqual(state["url"], "https://example.github.io/demo-showcase/d/" + DEMO_A + "/")
        self.assertEqual(state["published_draft_version"], "v1")
        self.assertTrue(state["published_at"])
        self.assertIsNone(state["error"])
        self.assertIn(state["published_version"].encode(), self.github.deployed["d/" + DEMO_A + "/index.html"])
        self.assertIn(".nojekyll", self.github.files())
        self.assertNotIn(DEMO_A.encode(), self.github.files()["index.html"])
        self.assertEqual(self.bundles[DEMO_A], bundle())

    def test_no_fake_url_on_stale_build_or_stale_http_or_build_error(self):
        self.configure()
        for failure in ("old_build", "old_http", "build_error", "marker_missing"):
            with self.subTest(failure=failure):
                self.github.build_commit = "old" if failure == "old_build" else None
                self.github.auto_deploy = failure not in {"old_http", "marker_missing"}
                self.github.deployed = {}
                self.github.build_status = "errored" if failure == "build_error" else "built"
                if failure == "marker_missing":
                    _, fingerprint, files = pub.prepare_bundle(self.bundles[DEMO_A])
                    self.github.deployed = {"d/" + DEMO_A + "/index.html": files["index.html"]}
                state = self.run_job()
                self.assertEqual(state["status"], "error")
                self.assertIsNone(state["url"])
                self.assertIsNone(state["published_version"])
                self.assertIsNone(state["published_at"])

    def test_update_and_removal_preserve_other_demo_and_local_drafts(self):
        self.configure()
        self.assertEqual(self.run_job()["status"], "published")
        b_state = self.run_job(DEMO_B)
        b_files = {p: c for p, c in self.github.files().items() if DEMO_B in p}
        self.bundles[DEMO_A] = bundle("v2", "Updated")
        del self.bundles[DEMO_A]["files"]["assets/photo.png"]
        updated = self.run_job()
        self.assertEqual(updated["status"], "published")
        self.assertNotIn("d/" + DEMO_A + "/assets/photo.png", self.github.files())
        removed = self.run_job(action="unpublish")
        self.assertEqual(removed["status"], "unpublished", removed)
        self.assertIsNone(removed["url"])
        self.assertTrue(removed["unpublished_at"])
        self.assertFalse(any(DEMO_A in p for p in self.github.files()))
        self.assertEqual({p: c for p, c in self.github.files().items() if DEMO_B in p}, b_files)
        self.assertEqual(self.service.publication(DEMO_B)["url"], b_state["url"])
        self.assertEqual(self.bundles[DEMO_A]["version"], "v2")

    def test_unpublish_does_not_accept_200_homepage_fallback(self):
        self.configure()
        published = self.run_job()
        self.github.fallback_200 = True
        failed = self.run_job(action="unpublish")
        self.assertEqual(failed["status"], "error")
        self.assertEqual(failed["error_code"], "removal")
        self.assertIsNone(failed["unpublished_at"])
        self.assertEqual(failed["url"], published["url"])
        self.assertFalse(any(DEMO_A in p for p in self.github.files()))
        self.github.fallback_200 = False
        self.assertEqual(self.run_job(action="unpublish")["status"], "unpublished")

    def test_removal_accepts_410_but_rejects_redirect_or_network_failure(self):
        self.configure()
        self.run_job()
        for status in (301, 0, 403):
            self.service.http_get = lambda url, s=status: (s, b"")
            self.assertEqual(self.run_job(action="unpublish")["status"], "error")
        self.service.http_get = lambda url: (410, b"")
        self.assertEqual(self.run_job(action="unpublish")["status"], "unpublished")

    def test_publish_and_unpublish_idempotency(self):
        self.configure()
        first = self.run_job()
        count = len(self.github.calls)
        second = self.service.start(DEMO_A, "publish")
        self.assertEqual(first["job_id"], second["job_id"])
        self.assertEqual(count, len(self.github.calls))
        self.assertNotIn("lease_until", second)
        removed = self.run_job(action="unpublish")
        count = len(self.github.calls)
        self.assertEqual(self.service.start(DEMO_A, "unpublish")["job_id"], removed["job_id"])
        self.assertEqual(count, len(self.github.calls))
        self.assertEqual(self.service.start(DEMO_B, "unpublish")["status"], "draft")

    def test_double_clicks_across_instances_do_not_spawn_duplicate_jobs(self):
        self.configure()
        self.github.block = threading.Event()
        self.addCleanup(self.github.block.set)
        first = self.service.start(DEMO_A, "publish")
        self.assertTrue(self.github.entered.wait(2))
        second_service = pub.Publisher(self.database, bundle_provider=self.provider,
                                       github_factory=lambda: self.github, http_get=self.github.get)
        for service in (self.service, second_service):
            self.assertEqual(service.start(DEMO_A, "publish")["job_id"], first["job_id"])
            self.assertEqual(service.start(DEMO_A, "unpublish")["job_id"], first["job_id"])
        self.github.block.set()
        self.service.wait(5)
        refs = [c for c in self.github.calls if c[0] == "PATCH"]
        self.assertEqual(len(refs), 1)

    def test_concurrent_requests_reserve_exactly_one_sqlite_job(self):
        self.configure()
        barrier = threading.Barrier(2)
        self.provider.side_effect = lambda demo_id: (barrier.wait(3), self.bundles[demo_id])[1]
        self.github.block = threading.Event()
        self.addCleanup(self.github.block.set)
        outputs, errors = [], []

        def start():
            try:
                outputs.append(self.service.start(DEMO_A, "publish"))
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=start) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(5)
            self.assertFalse(thread.is_alive())
        self.assertFalse(errors, errors)
        self.assertEqual(len(outputs), 2)
        self.assertEqual(outputs[0]["job_id"], outputs[1]["job_id"])
        self.github.block.set()
        self.service.wait(5)

    def test_different_demos_serialize_deployments_and_preserve_both(self):
        self.configure()
        self.github.block = threading.Event()
        self.addCleanup(self.github.block.set)
        self.service.start(DEMO_A, "publish")
        self.assertTrue(self.github.entered.wait(2))
        self.service.start(DEMO_B, "publish")
        self.github.block.set()
        self.service.wait(5)
        for demo in (DEMO_A, DEMO_B):
            self.assertEqual(self.service.publication(demo)["status"], "published")
            self.assertIn("d/" + demo + "/index.html", self.github.files())

    def test_conflicting_ref_is_rebased_additively_without_force(self):
        self.configure()
        self.github.conflicts = 1
        state = self.run_job()
        self.assertEqual(state["status"], "published", state)
        self.assertEqual(self.github.files()[self.github.conflict_file], b"concurrent change")
        self.assertTrue(all(c[2]["force"] is False for c in self.github.calls if c[0] == "PATCH"))
        self.github.conflicts = 3
        self.bundles[DEMO_A] = bundle("v2")
        failed = self.run_job()
        self.assertEqual(failed["error_code"], "conflict")
        self.assertEqual(failed["published_version"], state["published_version"])

    def test_pages_configuration_only_occurs_on_publish_and_with_consent(self):
        self.configure(enable_pages=False)
        failed = self.run_job()
        self.assertEqual(failed["error_code"], "pages_disabled")
        self.assertIsNone(failed["url"])
        self.assertIsNone(self.github.pages)
        self.configure(enable_pages=True)
        self.assertIsNone(self.github.pages)
        self.assertEqual(self.run_job()["status"], "published")
        pages_writes = [c for c in self.github.calls if c[1].endswith("/pages") and c[0] != "GET"]
        self.assertEqual(len(pages_writes), 1)
        self.assertEqual(pages_writes[0][2]["source"], {"branch": "main", "path": "/"})

    def test_wrong_pages_source_and_custom_domain_do_not_report_success(self):
        self.configure(enable_pages=False)
        self.github.pages = {"build_type": "workflow", "source": {}, "html_url": "https://example.github.io/demo-showcase/"}
        self.assertEqual(self.run_job()["error_code"], "pages_source")
        self.configure(enable_pages=True)
        self.assertEqual(self.run_job()["status"], "published")
        self.github.pages["cname"] = "customer.example"
        self.bundles[DEMO_A] = bundle("v2")
        self.assertEqual(self.run_job()["error_code"], "pages_domain")

    def test_settings_change_blocked_during_job_and_when_remote_content_bound(self):
        self.configure()
        self.github.block = threading.Event()
        self.addCleanup(self.github.block.set)
        self.service.start(DEMO_A, "publish")
        self.assertTrue(self.github.entered.wait(2))
        with self.assertRaises(pub.PublishingError) as raised:
            self.configure()
        self.assertEqual(raised.exception.code, "settings_busy")
        self.github.block.set()
        self.service.wait(5)
        with patch.object(self.service, "_validate_repository", return_value=None):
            with self.assertRaises(pub.PublishingError) as raised:
                self.configure(repo="another-demo-repository")
        self.assertEqual(raised.exception.code, "repository_bound")

    def test_expired_job_is_error_not_automatically_republished(self):
        self.configure()
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("""INSERT INTO demo_publications(demo_id,status,job_id,created_at,updated_at,lease_until)
                          VALUES (?,'publishing','old-job','old','old',?)""", (DEMO_A, time.time() - 10))
        result = self.service.publication(DEMO_A)
        self.assertEqual(result["error_code"], "interrupted")
        self.assertIsNone(result["url"])
        self.assertFalse(self.provider.called)
        self.assertTrue(all(c[0] == "GET" for c in self.github.calls))

    def test_own_table_init_preserves_existing_data_and_is_repeatable(self):
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("CREATE TABLE browser_leads(id INTEGER PRIMARY KEY,is_relevant INTEGER)")
            db.execute("INSERT INTO browser_leads VALUES(1,1)")
        pub.Publisher(self.database)
        pub.Publisher(self.database)
        with closing(sqlite3.connect(self.database)) as db, db:
            self.assertEqual(db.execute("SELECT * FROM browser_leads").fetchall(), [(1, 1)])

    def test_draft_edits_do_not_change_published_version_or_auto_publish(self):
        self.configure()
        before = self.run_job()
        self.bundles[DEMO_A] = bundle("v2", "Local edits")
        count = len(self.github.calls)
        after = self.service.publication(DEMO_A)
        self.assertEqual(after["published_version"], before["published_version"])
        self.assertEqual(after["published_draft_version"], "v1")
        self.assertEqual(len(self.github.calls), count)
        restarted = pub.Publisher(self.database)
        self.assertEqual(restarted.publication(DEMO_A)["url"], before["url"])

    def test_internal_and_github_errors_never_leak_tokens_or_response_text(self):
        self.configure()
        for exc in (RuntimeError(TOKEN + " echoed remote response"), pub.GitHubError(403)):
            self.github.remote_error = exc
            result = self.run_job()
            self.assertEqual(result["status"], "error")
            self.assertIsNone(result["url"])
            handler = Handler(self.service)
            pub.handle_publishing_request(handler, "GET", "/api/demos/" + DEMO_A + "/publication")
            self.assertNotIn(TOKEN, json.dumps(handler.responses))
            self.assertNotIn(TOKEN.encode(), self.database.read_bytes())
            self.assertNotIn(TOKEN, self.service.settings_path.read_text())

    def test_bundle_rejects_private_files_unsafe_paths_and_root_local_assets(self):
        for filename in (".env", "lead.db", "leads.csv", "config.json", "secret.txt", "backup.zip",
                         "../index.html", "/index.html", "assets\\secret.png", "a/../../x.css",
                         "assets/%2e%2e/secret.js", "logs/trace.js", "app.py", pub.MARKER):
            with self.subTest(filename=filename):
                invalid = bundle()
                invalid["files"][filename] = b"must-not-upload"
                with self.assertRaises(pub.PublishingError):
                    pub.prepare_bundle(invalid)
        for html in ('<img src="/assets/photo.png">', '<base href="https://example.com/">',
                     '<img src="../../leads.db">', '<form action="https://example.com">x</form>',
                     '<img srcset="/images/a.png 2x, assets/photo.png 1x">'):
            with self.subTest(html=html):
                invalid = bundle()
                invalid["files"]["index.html"] = html
                with self.assertRaises(pub.PublishingError):
                    pub.prepare_bundle(invalid)
        self.assertTrue(pub.prepare_bundle(bundle())[2])
        self.assertFalse(self.github.calls)

    def test_bundle_size_limit_and_missing_index(self):
        invalid = bundle()
        invalid["files"].pop("index.html")
        with self.assertRaises(pub.PublishingError):
            pub.prepare_bundle(invalid)
        with patch.object(pub, "MAX_BUNDLE", 10), self.assertRaises(pub.PublishingError):
            pub.prepare_bundle(bundle())

    def test_handler_routes_and_empty_body_contract(self):
        handler = Handler(self.service)
        with patch.object(pub, "default_publisher", side_effect=AssertionError("No unrelated side effects")):
            self.assertFalse(pub.handle_publishing_request(handler, "GET", "/api/leads"))
        self.assertTrue(pub.handle_publishing_request(handler, "GET", "/api/publishing/settings"))
        self.assertEqual(handler.responses[-1][0], 200)
        self.assertTrue(pub.handle_publishing_request(handler, "POST", "/api/publishing/settings", SETTINGS))
        self.assertTrue(pub.handle_publishing_request(handler, "GET", "/api/demos/" + DEMO_A + "/publication"))
        self.assertEqual(handler.responses[-1][1]["publication"]["status"], "draft")
        for body in ({"token": TOKEN}, {"owner": "evil"}, [], "invalid"):
            pub.handle_publishing_request(handler, "POST", "/api/demos/" + DEMO_A + "/publish", body)
            self.assertEqual(handler.responses[-1][0], 400)
        pub.handle_publishing_request(handler, "DELETE", "/api/demos/" + DEMO_A + "/publication")
        self.assertEqual(handler.responses[-1][0], 405)
        pub.handle_publishing_request(handler, "POST", "/api/demos/not-a-uuid/publish", {})
        self.assertEqual(handler.responses[-1][0], 400)
        pub.handle_publishing_request(handler, "POST", "/api/demos/" + DEMO_A + "/publish", {})
        self.assertIn(handler.responses[-1][0], {200, 202})
        self.assertNotIn(TOKEN, json.dumps(handler.responses))
        self.service.wait(5)

    def test_default_service_uses_patchable_project_database_configuration(self):
        with patch.object(pub, "load_config", return_value=SimpleNamespace(database_path=str(self.database))), \
                patch.object(pub, "project_path", side_effect=Path), patch.dict(pub._SERVICES, {}, clear=True):
            service = pub.default_publisher()
            self.assertEqual(service.database_path, self.database.resolve())
            self.assertIs(service, pub.default_publisher())

    def test_lazy_demo_provider_contract(self):
        export = Mock(return_value=bundle())
        fake = SimpleNamespace(get_publication_bundle=export)
        with patch.dict("sys.modules", {"lead_hunter.demos": fake}):
            self.assertEqual(pub.Publisher(self.database)._bundle(DEMO_A), bundle())
        export.assert_called_once_with(DEMO_A, database_path=self.database.resolve())

    def test_real_demo_helper_uuid_and_safe_bundle_publish_end_to_end(self):
        from lead_hunter.demos import DemoStore
        from lead_hunter.demo_http import handle_demo_request

        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("CREATE TABLE leads(id INTEGER PRIMARY KEY,company_name TEXT,city TEXT,category TEXT,phone TEXT,notes TEXT)")
            db.execute("INSERT INTO leads VALUES(1,'Sample studio','Sample city','Services','+79001234567','PRIVATE_LEAD_NOTES')")
        store = DemoStore(self.database)
        demo = store.create(1)
        self.assertEqual(len(demo["id"]), 32)
        self.service.bundle_provider = self.service._bundle
        self.configure()
        handler = Handler(self.service)
        for action in ("publish", "unpublish", "publication"):
            self.assertFalse(handle_demo_request(handler, "GET", "/api/demos/" + demo["id"] + "/" + action))
        state = self.run_job(demo["id"])
        self.assertEqual(state["status"], "published", state)
        self.assertEqual(state["published_draft_version"], str(demo["revision"]))
        public_content = b"\n".join(self.github.files().values())
        self.assertNotIn(b"PRIVATE_LEAD_NOTES", public_content)
        self.assertNotIn(TOKEN.encode(), public_content)
        self.assertIn("Демонстрационная версия".encode(), public_content)
        self.assertEqual(self.run_job(demo["id"], "unpublish")["status"], "unpublished")
        self.assertEqual(store.get(demo["id"])["revision"], demo["revision"])

    def test_missing_demo_returns_404_without_any_remote_write(self):
        from lead_hunter.demos import DemoError

        self.configure()
        self.provider.side_effect = DemoError("not found", status=404)
        with self.assertRaises(pub.PublishingError) as raised:
            self.service.start(DEMO_A, "publish")
        self.assertEqual(raised.exception.status, 404)
        self.assertTrue(all(call[0] == "GET" for call in self.github.calls))

    def test_settings_changed_during_bundle_generation_cannot_publish_old_target(self):
        self.configure()

        def changed(demo_id):
            values = SETTINGS | {"repo": "new-showcase", "validated_at": "now"}
            self.service.settings_path.write_text(json.dumps(values))
            return bundle()

        self.provider.side_effect = changed
        with self.assertRaises(pub.PublishingError) as raised:
            self.service.start(DEMO_A, "publish")
        self.assertEqual(raised.exception.code, "settings_busy")
        self.assertTrue(all(call[0] == "GET" for call in self.github.calls))

    def test_missing_branch_has_concrete_repository_setup_error(self):
        with self.assertRaises(pub.PublishingError) as raised:
            self.configure(branch="missing-branch")
        self.assertEqual(raised.exception.code, "repository")
        self.assertTrue(all(call[0] == "GET" for call in self.github.calls))

    def test_handler_database_override_never_initializes_production_database(self):
        handler = Handler(None)
        handler.db_path = self.database
        with patch.object(pub, "default_publisher", side_effect=AssertionError("Must not touch production")):
            self.assertTrue(pub.handle_publishing_request(handler, "GET", "/api/publishing/settings"))
        self.assertEqual(handler.responses[-1][0], 200)
        with pub._LOCK:
            pub._SERVICES.pop(str(self.database.resolve()), None)

    def test_storage_failure_does_not_log_unsanitized_worker_exception(self):
        self.configure()
        errors = io.StringIO()
        with patch.object(self.service, "_update", side_effect=RuntimeError(TOKEN)), patch("sys.stderr", errors):
            self.service._worker(DEMO_A, "publish", "mock-job", SETTINGS, {}, "v1", "mock-version")
        self.assertNotIn(TOKEN, errors.getvalue())


class TransportTests(unittest.TestCase):
    def test_environment_token_is_ephemeral_and_cli_not_invoked(self):
        with patch.dict(os.environ, {"GH_TOKEN": TOKEN}), patch.object(pub.subprocess, "run") as run:
            self.assertEqual(pub.resolve_github_token(), TOKEN)
        run.assert_not_called()
        self.assertNotIn(TOKEN, repr(vars(pub.GitHubClient())))

    def test_gh_auth_token_is_captured_no_shell_or_stdout_logging(self):
        with patch.dict(os.environ, {}, clear=True), patch.object(pub.subprocess, "run", return_value=SimpleNamespace(returncode=0, stdout=TOKEN + "\n")) as run:
            self.assertEqual(pub.resolve_github_token(), TOKEN)
        args, kwargs = run.call_args
        self.assertEqual(args[0], ["gh", "auth", "token", "--hostname", "github.com"])
        self.assertTrue(kwargs["capture_output"])
        self.assertNotIn("shell", kwargs)
        with patch.dict(os.environ, {}, clear=True), patch.object(pub.subprocess, "run", side_effect=FileNotFoundError(TOKEN)):
            with self.assertRaises(pub.PublishingError) as raised:
                pub.resolve_github_token()
        self.assertNotIn(TOKEN, str(raised.exception))

    def test_github_transport_uses_auth_only_on_api_and_no_redirects(self):
        response = Mock()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=None)
        response.read.return_value = b'{"ok": true}'
        opener = Mock()
        opener.open.return_value = response
        client = pub.GitHubClient()
        with patch.dict(os.environ, {"GH_TOKEN": TOKEN}), patch.object(pub, "build_opener", return_value=opener) as build:
            self.assertEqual(client.request("GET", "/repos/example/demo-showcase"), {"ok": True})
        request = opener.open.call_args.args[0]
        self.assertEqual(request.get_header("Authorization"), "Bearer " + TOKEN)
        self.assertTrue(request.full_url.startswith("https://api.github.com/repos/"))
        self.assertIsInstance(build.call_args.args[0], pub._NoRedirect)
        self.assertFalse(vars(client))
        self.assertIsNone(pub._NoRedirect().redirect_request(None, None, 302, "", {}, "https://evil.example"))

    def test_transport_errors_are_sanitized_and_public_get_is_unauthenticated(self):
        opener = Mock()
        opener.open.side_effect = HTTPError("https://api.github.com", 403, TOKEN, {}, None)
        with patch.dict(os.environ, {"GH_TOKEN": TOKEN}), patch.object(pub, "build_opener", return_value=opener):
            with self.assertRaises(pub.GitHubError) as raised:
                pub.GitHubClient().request("GET", "/repos/example/demo-showcase")
        self.assertNotIn(TOKEN, str(raised.exception))
        for status in (200, 302, 404, 410):
            with self.subTest(status=status):
                response = Mock()
                response.__enter__ = Mock(return_value=response)
                response.__exit__ = Mock(return_value=None)
                response.status = status
                response.read.return_value = b"page"
                opener.open.side_effect = None if status == 200 else HTTPError("url", status, TOKEN, {}, None)
                opener.open.return_value = response
                with patch.object(pub, "build_opener", return_value=opener):
                    self.assertEqual(pub._public_get("https://example.github.io/demo-showcase/")[0], status)
                request = opener.open.call_args.args[0]
                self.assertIsNone(request.get_header("Authorization"))
        opener.open.side_effect = URLError(TOKEN)
        with patch.object(pub, "build_opener", return_value=opener):
            self.assertEqual(pub._public_get("https://example.github.io/demo-showcase/"), (0, b""))
        with self.assertRaises(pub.PublishingError):
            pub._public_get("https://evil.example/")


if __name__ == "__main__":
    unittest.main()
