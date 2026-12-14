"""Local, opt-in GitHub Pages publication. Importing this module has no side effects.

Integration: call handle_publishing_request(handler, method, path, payload) before
other demo routes. The handler must expose _json(value, status=200). Optionally
set handler.publishing_service to an injected Publisher, or handler.db_path to a
test/local database path. Otherwise config's
project_path(load_config().database_path) selects the database. No token is ever
accepted from an HTTP caller.

Bundle contract: provider(demo_id) -> {"version": str, "files": {path: bytes|str}}.
The lazy default is demos.get_publication_bundle(demo_id, database_path=Path).
Paths are demo-relative; the provider must export ONLY selected public materials,
using the same safe renderer as preview/export, never scan the application tree.

Settings POST: owner, repo, branch (default main), dedicated_repository=true,
enable_pages (default false). It validates an EXISTING public, initialized demo
repository with GETs only. enable_pages permits branch-source configuration ONLY
during an explicit publish action. No repository/branch creation API exists here.

Official API references (checked 2026-11-16):
https://docs.github.com/en/rest/git/trees
https://docs.github.com/en/rest/git/commits
https://docs.github.com/en/rest/git/refs
https://docs.github.com/en/rest/pages/pages
https://cli.github.com/manual/gh_auth_token
https://docs.github.com/en/pages/getting-started-with-github-pages/github-pages-limits
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import posixpath
import re
import shutil
import sqlite3
import subprocess
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from contextlib import closing
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path, PurePosixPath
from urllib.error import HTTPError, URLError
from urllib.parse import quote, unquote, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .config import load_config, project_path


MARKER = "_lead_hunter_publication.txt"
ACTIVE = {"queued", "publishing", "unpublishing"}
SUFFIXES = {".html", ".css", ".js", ".png", ".jpg", ".jpeg", ".webp", ".gif",
            ".avif", ".ico", ".svg", ".woff", ".woff2", ".ttf", ".otf"}
ROOT_FILES = {"README.md", "LICENSE", "LICENSE.md", ".gitignore", ".nojekyll",
              "index.html", "404.html"}
MAX_BUNDLE = 25 * 1024 * 1024
LIMITS_URL = "https://docs.github.com/en/pages/getting-started-with-github-pages/github-pages-limits"
NOTICE = ("Только статические демо и портфолио, не действующий коммерческий сайт, магазин или SaaS. "
          "Без платежей, работающих форм и сбора персональных данных. Снятие не удаляет "
          "историю Git, кеши и чужие копии. Ссылки не истекают автоматически.")
ERRORS = {
    "authentication": "Установите GitHub CLI (gh) и выполните gh auth login --hostname github.com на компьютере либо задайте GH_TOKEN локально. Не передавайте токен в чат или интерфейс.",
    "github": "Ошибка запроса GitHub. Проверьте локальную авторизацию, права на репозиторий и лимиты запросов.",
    "repository": "Выберите существующий публичный репозиторий с начальным коммитом только для статических демо.",
    "repository_contents": "В репозитории есть посторонние файлы. Выберите отдельный репозиторий только для демо.",
    "settings": "Укажите владельца, репозиторий, существующую ветку и dedicated_repository=true. Поля токенов запрещены.",
    "settings_busy": "Дождитесь завершения публикаций перед изменением настроек репозитория.",
    "repository_bound": "Перед сменой репозитория снимите демо с публикации в исходном репозитории.",
    "not_configured": "Выберите и проверьте отдельный публичный репозиторий GitHub в настройках публикации.",
    "pages_disabled": "Pages не включён. Явно разрешите enable_pages в настройках публикации.",
    "pages_source": "Pages должен использовать корень выбранной ветки. Разрешите enable_pages для настройки при публикации.",
    "pages_domain": "Используйте стандартный HTTPS-адрес github.io репозитория, не собственный домен.",
    "bundle": "Нужен index.html и только статические файлы демо с безопасными относительными путями, не более 25 МБ.",
    "demo_missing": "Демо не найдено. Сначала сохраните локальный черновик.",
    "demo_provider": "Экспорт демо ещё не подключён к модулю публикации.",
    "conflict": "Репозиторий изменён параллельно. Повторите публикацию. Чужие изменения не перезаписаны.",
    "build": "Сборка GitHub Pages завершилась ошибкой. Проверьте подробности сборки в репозитории.",
    "verification": "Не удалось подтвердить развёртывание Pages и точную публичную версию. Проверьте Pages и повторите.",
    "removal": "Снятие не подтверждено: путь демо должен вернуть HTTP 404 или 410, а не главную страницу с HTTP 200.",
    "interrupted": "Публикация прервана или истекло время задания. Проверьте Pages и повторите действие вручную.",
    "internal": "Не удалось завершить публикацию. Проверьте локальное хранилище и подключение GitHub.",
    "request": "Недопустимые поля запроса публикации или неверный UUID демо.",
}


class PublishingError(Exception):
    """Only fixed, non-secret error messages cross the HTTP/storage boundary."""

    def __init__(self, code: str, status: int = 400):
        self.code = code if code in ERRORS else "internal"
        self.status = status
        super().__init__(ERRORS[self.code])


class GitHubError(PublishingError):
    def __init__(self, status: int):
        self.remote_status = status
        super().__init__("authentication" if status == 401 else "github", 502)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _demo_id(value: str) -> str:
    try:
        result = str(uuid.UUID(value))
    except (ValueError, AttributeError, TypeError):
        raise PublishingError("request") from None
    if value not in {result, result.replace("-", "")}:
        raise PublishingError("request")
    return value


def resolve_github_token() -> str:
    """Resolve per REST request; never retain credentials in a client or settings."""
    token = os.environ.get("GH_TOKEN", "").strip()
    if not token:
        try:
            result = subprocess.run(
                ["gh", "auth", "token", "--hostname", "github.com"],
                capture_output=True, text=True, timeout=15, check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if result.returncode == 0:
                token = result.stdout.strip()
        except (OSError, subprocess.SubprocessError):
            pass
    if not token or any(c.isspace() for c in token):
        raise PublishingError("authentication", 503)
    return token


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class GitHubClient:
    """Stateless authenticated transport; no response body/error text is logged."""

    def request(self, method: str, path: str, payload: dict | None = None):
        if not path.startswith("/repos/") or ".." in path or ":" in path:
            raise PublishingError("request")
        request = Request(
            "https://api.github.com" + path,
            data=json.dumps(payload).encode() if payload is not None else None,
            headers={"Authorization": "Bearer " + resolve_github_token(),
                     "Accept": "application/vnd.github+json",
                     "Content-Type": "application/json", "User-Agent": "Lead-Hunter-Publisher",
                     "X-GitHub-Api-Version": "2022-11-28"}, method=method,
        )
        try:
            with build_opener(_NoRedirect()).open(request, timeout=30) as response:
                body = response.read(8 * 1024 * 1024 + 1)
                if len(body) > 8 * 1024 * 1024:
                    raise PublishingError("github", 502)
                return json.loads(body) if body else {}
        except HTTPError as exc:
            status = exc.code
            exc.close()
            raise GitHubError(status) from None
        except (URLError, OSError, ValueError):
            raise PublishingError("github", 502) from None


def _public_get(url: str) -> tuple[int, bytes]:
    """No Authorization, cookies, redirects, or third-party fallback host."""
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not re.fullmatch(r"[a-z0-9-]+\.github\.io", parsed.netloc):
        raise PublishingError("pages_domain")
    request = Request(url, headers={"Cache-Control": "no-cache", "Pragma": "no-cache",
                                    "User-Agent": "Lead-Hunter-Publisher"})
    try:
        with build_opener(_NoRedirect()).open(request, timeout=15) as response:
            return response.status, response.read(MAX_BUNDLE + 1)
    except HTTPError as exc:
        status = exc.code
        exc.close()
        return status, b""
    except (URLError, OSError):
        return 0, b""


def _file_path(path: str, *, marker: bool = False) -> bool:
    if not isinstance(path, str) or len(path) > 240 or "\\" in path or "%" in path:
        return False
    parts = path.split("/")
    if any(not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", p) or p in {".", ".."}
           for p in parts):
        return marker and path == MARKER
    if any(p.lower() in {"node_modules", "backups", "diagnostics", "logs", "tests", "lead_hunter"}
           for p in parts):
        return False
    return PurePosixPath(path).suffix.lower() in SUFFIXES or (marker and path == MARKER)


def _relative_reference(value: str, filename: str) -> None:
    value = unquote(value.strip())
    parsed = urlsplit(value)
    if parsed.scheme or parsed.netloc or not parsed.path:
        return
    resolved = posixpath.normpath(posixpath.join(posixpath.dirname(filename), parsed.path))
    if value.startswith(("/", "\\")) or "\\" in value or resolved == ".." or resolved.startswith("../"):
        raise PublishingError("bundle")


class _References(HTMLParser):
    def __init__(self, filename: str):
        super().__init__()
        self.filename = filename

    def handle_starttag(self, tag, attrs):
        if tag in {"base", "form"}:
            raise PublishingError("bundle")
        for name, value in attrs:
            if name in {"src", "href", "poster", "action"} and value:
                _relative_reference(value, self.filename)
            if name == "srcset" and value:
                for entry in value.split(","):
                    if entry.strip():
                        _relative_reference(entry.strip().split()[0], self.filename)


def prepare_bundle(bundle: Mapping) -> tuple[str, str, dict[str, bytes]]:
    if not isinstance(bundle, Mapping) or set(bundle) != {"version", "files"}:
        raise PublishingError("bundle")
    version, files = bundle["version"], bundle["files"]
    if not isinstance(version, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", version):
        raise PublishingError("bundle")
    if not isinstance(files, Mapping) or not files or len(files) > 500 or "index.html" not in files:
        raise PublishingError("bundle")
    output, total = {}, 0
    digest = hashlib.sha256(version.encode())
    for path, content in sorted(files.items()):
        if not _file_path(path) or path == MARKER or not isinstance(content, (str, bytes)):
            raise PublishingError("bundle")
        content = content.encode("utf-8") if isinstance(content, str) else content
        total += len(content)
        if total > MAX_BUNDLE:
            raise PublishingError("bundle")
        suffix = PurePosixPath(path).suffix.lower()
        if suffix in {".html", ".css"}:
            try:
                decoded = content.decode("utf-8")
            except UnicodeError:
                raise PublishingError("bundle") from None
            if suffix == ".html":
                _References(path).feed(decoded)
            for reference in re.findall(r"url\(\s*['\"]?([^)'\"]+)", decoded, flags=re.I):
                _relative_reference(reference, path)
        digest.update(path.encode() + b"\0" + hashlib.sha256(content).digest())
        output[path] = content
    fingerprint = digest.hexdigest()
    output["index.html"] += ('\n<!-- lead-hunter-publication:' + fingerprint + ' -->\n').encode()
    output[MARKER] = fingerprint.encode()
    return version, fingerprint, output


_LOCK = threading.RLock()
_REPO_LOCKS: dict[tuple[str, str], threading.Lock] = {}
_SERVICES: dict[str, "Publisher"] = {}


class Publisher:
    def __init__(self, database_path: str | Path, *, settings_path: str | Path | None = None,
                 bundle_provider: Callable | None = None, github_factory: Callable = GitHubClient,
                 http_get: Callable = _public_get, timeout: float = 300, poll_interval: float = 2):
        self.database_path = Path(database_path).resolve()
        self.settings_path = Path(settings_path) if settings_path else self.database_path.with_name("publishing-settings.json")
        self.bundle_provider = bundle_provider or self._bundle
        self.github_factory, self.http_get = github_factory, http_get
        self.timeout, self.poll_interval = timeout, poll_interval
        self._threads: set[threading.Thread] = set()
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS demo_publications (
                demo_id TEXT PRIMARY KEY, status TEXT NOT NULL DEFAULT 'draft',
                action TEXT, job_id TEXT, requested_version TEXT, draft_version TEXT,
                published_version TEXT, published_draft_version TEXT, url TEXT,
                owner TEXT, repo TEXT, branch TEXT, commit_sha TEXT,
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                requested_at TEXT, published_at TEXT, unpublished_at TEXT,
                error TEXT, error_code TEXT, lease_until REAL
            )""")

    def _connect(self):
        db = sqlite3.connect(str(self.database_path), timeout=30)
        db.row_factory = sqlite3.Row
        return db

    def _bundle(self, demo_id):
        try:
            from .demos import get_publication_bundle
        except ImportError:
            raise PublishingError("demo_provider", 503) from None
        return get_publication_bundle(demo_id, database_path=self.database_path)

    def settings(self) -> dict:
        try:
            data = json.loads(self.settings_path.read_text(encoding="utf-8"))
            result = self._settings_values(data)
            result["validated_at"] = data.get("validated_at")
        except FileNotFoundError:
            result = {}
        except (ValueError, TypeError, OSError):
            raise PublishingError("settings") from None
        configured = bool(result)
        cli_installed = bool(shutil.which("gh"))
        auth_available = bool(os.environ.get("GH_TOKEN", "").strip())
        if not auth_available and cli_installed:
            try:
                auth_available = bool(resolve_github_token())
            except PublishingError:
                pass
        result.update({"configured": configured, "connected": configured and auth_available,
                       "auth_available": auth_available, "gh_installed": cli_installed,
                       "auth_instructions": ERRORS["authentication"], "notice": NOTICE, "limits_url": LIMITS_URL,
                       "auth_method": "GH_TOKEN" if os.environ.get("GH_TOKEN") else "gh auth token",
                       "connection_step": ("ready_to_publish" if configured else "select_repository") if auth_available
                       else ("authenticate" if cli_installed else "install_gh_or_set_GH_TOKEN"),
                       "remote_publication_verified": False})
        return result

    @staticmethod
    def _settings_values(data: dict) -> dict:
        allowed = {"owner", "repo", "branch", "enable_pages", "dedicated_repository", "validated_at"}
        if not isinstance(data, dict) or set(data) - allowed:
            raise PublishingError("settings")
        owner, repo, branch = data.get("owner"), data.get("repo"), data.get("branch", "main")
        if (not isinstance(owner, str) or not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?", owner)
                or not isinstance(repo, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}", repo)
                or repo.lower().replace("-", "_") == "lead_hunter"
                or not isinstance(branch, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_./-]{0,199}", branch)
                or any(p.startswith(".") or p.endswith((".", ".lock")) or not p for p in branch.split("/"))
                or ".." in branch or data.get("dedicated_repository") is not True
                or type(data.get("enable_pages", False)) is not bool):
            raise PublishingError("settings")
        return {"owner": owner, "repo": repo, "branch": branch,
                "dedicated_repository": True, "enable_pages": data.get("enable_pages", False)}

    @staticmethod
    def _prefix(settings):
        return "/repos/" + settings["owner"] + "/" + settings["repo"]

    def _snapshot(self, client, settings, branch=None):
        root = self._prefix(settings)
        ref = client.request("GET", root + "/git/ref/heads/" + quote(branch or settings["branch"], safe=""))
        commit = client.request("GET", root + "/git/commits/" + ref["object"]["sha"])
        tree = client.request("GET", root + "/git/trees/" + commit["tree"]["sha"] + "?recursive=1")
        if tree.get("truncated"):
            raise PublishingError("repository_contents")
        entries = tree["tree"]
        for item in entries:
            path = item["path"]
            if item["type"] == "tree":
                continue
            parts = path.split("/", 2)
            demo_file = False
            if len(parts) == 3 and parts[0] == "d":
                try:
                    _demo_id(parts[1])
                    demo_file = _file_path(parts[2], marker=True)
                except PublishingError:
                    pass
            if item.get("mode") != "100644" or item["type"] != "blob" or not (path in ROOT_FILES or demo_file):
                raise PublishingError("repository_contents")
        return ref["object"]["sha"], commit["tree"]["sha"], entries

    def _validate_repository(self, client, settings):
        try:
            repo = client.request("GET", self._prefix(settings))
        except GitHubError as exc:
            if exc.remote_status in {404, 409}:
                raise PublishingError("repository") from None
            raise
        if (repo.get("private") is not False or repo.get("visibility", "public") != "public"
                or repo.get("archived") or repo.get("disabled") or not repo.get("permissions", {}).get("push")
                or repo.get("full_name", "").lower() != (settings["owner"] + "/" + settings["repo"]).lower()):
            raise PublishingError("repository")
        try:
            snapshot = self._snapshot(client, settings)
            if repo.get("default_branch") != settings["branch"]:
                self._snapshot(client, settings, repo["default_branch"])
        except GitHubError as exc:
            if exc.remote_status in {404, 409}:
                raise PublishingError("repository") from None
            raise
        return snapshot

    def save_settings(self, payload: dict) -> dict:
        settings = self._settings_values(payload)
        self._validate_repository(self.github_factory(), settings)
        with _LOCK, closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM demo_publications WHERE status IN ('queued','publishing','unpublishing')").fetchone():
                raise PublishingError("settings_busy", 409)
            bound = db.execute("SELECT owner,repo,branch FROM demo_publications WHERE url IS NOT NULL OR commit_sha IS NOT NULL").fetchall()
            if any(tuple(str(x).lower() for x in row) != tuple(settings[k].lower() for k in ("owner", "repo", "branch")) for row in bound):
                raise PublishingError("repository_bound", 409)
            settings["validated_at"] = _now()
            self.settings_path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.settings_path.with_name(self.settings_path.name + "." + uuid.uuid4().hex + ".tmp")
            try:
                temporary.write_text(json.dumps(settings, indent=2), encoding="utf-8")
                os.replace(temporary, self.settings_path)
            finally:
                temporary.unlink(missing_ok=True)
        return self.settings()

    def publication(self, demo_id: str) -> dict:
        demo_id = _demo_id(demo_id)
        with closing(self._connect()) as db, db:
            db.execute("""UPDATE demo_publications SET status='error', error=?, error_code='interrupted',
                       updated_at=?, lease_until=NULL WHERE demo_id=?
                       AND status IN ('queued','publishing','unpublishing') AND lease_until < ?""",
                       (ERRORS["interrupted"], _now(), demo_id, time.time()))
            row = db.execute("SELECT * FROM demo_publications WHERE demo_id=?", (demo_id,)).fetchone()
        result = dict(row) if row else {"demo_id": demo_id, "status": "draft", "url": None,
                                       "published_version": None, "error": None, "job_id": None}
        result.pop("lease_until", None)
        return result

    def _update(self, demo_id, job_id, **fields):
        fields["updated_at"] = _now()
        with closing(self._connect()) as db, db:
            db.execute("UPDATE demo_publications SET " + ",".join(k + "=?" for k in fields)
                       + " WHERE demo_id=? AND job_id=?", (*fields.values(), demo_id, job_id))

    def start(self, demo_id: str, action: str) -> dict:
        demo_id = _demo_id(demo_id)
        if action not in {"publish", "unpublish"}:
            raise PublishingError("request")
        with _LOCK:
            current = self.publication(demo_id)
            if current["status"] in ACTIVE:
                return current
        settings = self.settings()
        if not settings["configured"]:
            raise PublishingError("not_configured", 409)
        files, version, fingerprint = None, None, None
        if action == "publish":
            try:
                version, fingerprint, files = prepare_bundle(self.bundle_provider(demo_id))
            except (KeyError, FileNotFoundError):
                raise PublishingError("demo_missing", 404) from None
            except PublishingError:
                raise
            except Exception as exc:
                if getattr(exc, "status", None) == 404:
                    raise PublishingError("demo_missing", 404) from None
                raise PublishingError("bundle") from None
        with _LOCK, closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            latest_settings = self.settings()
            if any(latest_settings.get(k) != settings.get(k) for k in ("owner", "repo", "branch", "enable_pages")):
                raise PublishingError("settings_busy", 409)
            row = db.execute("SELECT * FROM demo_publications WHERE demo_id=?", (demo_id,)).fetchone()
            if row and row["status"] in ACTIVE:
                result = dict(row)
                result.pop("lease_until", None)
                return result
            if action == "publish" and row and row["status"] == "published" and row["published_version"] == fingerprint:
                result = dict(row)
                result.pop("lease_until", None)
                return result
            if action == "unpublish" and (not row or row["status"] in {"draft", "unpublished"}):
                result = dict(row) if row else current
                result.pop("lease_until", None)
                return result
            if row and (row["url"] or row["commit_sha"]) and row["owner"] and tuple(str(row[k]).lower() for k in ("owner", "repo", "branch")) != tuple(settings[k].lower() for k in ("owner", "repo", "branch")):
                raise PublishingError("repository_bound", 409)
            job_id, stamp = uuid.uuid4().hex, _now()
            db.execute("""INSERT INTO demo_publications(demo_id,created_at,updated_at) VALUES (?,?,?)
                          ON CONFLICT(demo_id) DO NOTHING""", (demo_id, stamp, stamp))
            db.execute("""UPDATE demo_publications SET status='queued', action=?, job_id=?,
                       requested_version=?, draft_version=COALESCE(?,draft_version), owner=?,repo=?,branch=?,
                       requested_at=?,updated_at=?,error=NULL,error_code=NULL,lease_until=? WHERE demo_id=?""",
                       (action, job_id, fingerprint, version, settings["owner"], settings["repo"], settings["branch"],
                        stamp, stamp, time.time() + max(self.timeout, 30) + 3600, demo_id))
        thread = threading.Thread(target=self._worker,
                                  args=(demo_id, action, job_id, settings, files, version, fingerprint),
                                  name="demo-publication-" + job_id[:8], daemon=True)
        with _LOCK:
            self._threads.add(thread)
        try:
            thread.start()
        except Exception:
            with _LOCK:
                self._threads.discard(thread)
            self._update(demo_id, job_id, status="error", error=ERRORS["internal"], error_code="internal", lease_until=None)
            raise PublishingError("internal", 500) from None
        return self.publication(demo_id)

    def wait(self, timeout: float = 10) -> None:
        """Join local workers for tests or orderly server shutdown."""
        deadline = time.monotonic() + timeout
        with _LOCK:
            threads = list(self._threads)
        for thread in threads:
            thread.join(max(0, deadline - time.monotonic()))

    def _pages(self, client, settings, *, configure: bool):
        root = self._prefix(settings)
        try:
            pages = client.request("GET", root + "/pages")
        except GitHubError as exc:
            if exc.remote_status != 404:
                raise
            if not configure or not settings["enable_pages"]:
                raise PublishingError("pages_disabled", 409) from None
            client.request("POST", root + "/pages", {"build_type": "legacy", "source": {"branch": settings["branch"], "path": "/"}})
            pages = client.request("GET", root + "/pages")
        source = pages.get("source", {})
        if pages.get("build_type") != "legacy" or source != {"branch": settings["branch"], "path": "/"}:
            if not configure or not settings["enable_pages"]:
                raise PublishingError("pages_source", 409)
            client.request("PUT", root + "/pages", {"build_type": "legacy", "source": {"branch": settings["branch"], "path": "/"}})
            pages = client.request("GET", root + "/pages")
            if pages.get("build_type") != "legacy" or pages.get("source") != {"branch": settings["branch"], "path": "/"}:
                raise PublishingError("pages_source", 409)
        owner, repo = settings["owner"].lower(), settings["repo"]
        expected = "https://" + owner + ".github.io/" + ("" if repo.lower() == owner + ".github.io" else repo + "/")
        if pages.get("cname") or pages.get("html_url") != expected:
            raise PublishingError("pages_domain", 409)
        return expected

    def _commit(self, client, settings, demo_id, files):
        root, prefix = self._prefix(settings), "d/" + demo_id + "/"
        blobs = {}
        if files is not None:
            for path, content in files.items():
                blob = client.request("POST", root + "/git/blobs", {"encoding": "base64", "content": base64.b64encode(content).decode("ascii")})
                blobs[prefix + path] = blob["sha"]
        for attempt in range(3):
            parent, base_tree, entries = self._validate_repository(client, settings)
            old = {item["path"] for item in entries if item["type"] == "blob" and item["path"].startswith(prefix)}
            changes = [{"path": p, "mode": "100644", "type": "blob", "sha": None} for p in sorted(old - blobs.keys())]
            changes += [{"path": p, "mode": "100644", "type": "blob", "sha": sha} for p, sha in blobs.items()]
            if not any(item["path"] == ".nojekyll" for item in entries):
                changes.append({"path": ".nojekyll", "mode": "100644", "type": "blob", "content": ""})
            if not any(item["path"] == "index.html" for item in entries):
                changes.append({"path": "index.html", "mode": "100644", "type": "blob",
                                "content": '<!doctype html><html lang="en"><meta charset="utf-8"><title>Demo showcase</title><body></body></html>'})
            if not changes:
                return parent
            tree = client.request("POST", root + "/git/trees", {"base_tree": base_tree, "tree": changes})
            commit = client.request("POST", root + "/git/commits", {"message": "Update static demo " + demo_id, "tree": tree["sha"], "parents": [parent]})
            try:
                client.request("PATCH", root + "/git/refs/heads/" + quote(settings["branch"], safe=""), {"sha": commit["sha"], "force": False})
                return commit["sha"]
            except GitHubError as exc:
                if exc.remote_status not in {409, 422}:
                    raise
                if attempt == 2:
                    raise PublishingError("conflict", 409) from None

    def _confirm(self, client, settings, commit, url, fingerprint):
        deadline = time.monotonic() + self.timeout
        while True:
            try:
                build = client.request("GET", self._prefix(settings) + "/pages/builds/latest")
            except GitHubError as exc:
                if exc.remote_status != 404:
                    raise
                build = {}
            if build.get("commit") == commit:
                if build.get("status") == "errored":
                    raise PublishingError("build", 502)
                if build.get("status") == "built":
                    if fingerprint is None:
                        checks = [self.http_get(url + path)[0] for path in ("", "index.html", MARKER)]
                        if all(status in {404, 410} for status in checks):
                            return
                    else:
                        status, html = self.http_get(url)
                        marker_status, marker = self.http_get(url + MARKER)
                        expected = ("<!-- lead-hunter-publication:" + fingerprint + " -->").encode()
                        if status == marker_status == 200 and expected in html and marker.strip() == fingerprint.encode():
                            return
            if time.monotonic() >= deadline:
                raise PublishingError("removal" if fingerprint is None else "verification", 504)
            time.sleep(self.poll_interval)

    def _worker(self, demo_id, action, job_id, settings, files, version, fingerprint):
        key = (settings["owner"].lower(), settings["repo"].lower())
        with _LOCK:
            lock = _REPO_LOCKS.setdefault(key, threading.Lock())
        try:
            # Serialize commit + deployment verification, so another local demo's
            # build cannot replace the exact commit while it is being confirmed.
            with lock:
                self._update(demo_id, job_id, status="publishing" if action == "publish" else "unpublishing")
                client = self.github_factory()
                self._validate_repository(client, settings)
                if action == "unpublish":
                    base = self._pages(client, settings, configure=False)
                commit = self._commit(client, settings, demo_id, files)
                self._update(demo_id, job_id, commit_sha=commit)
                if action == "publish":
                    base = self._pages(client, settings, configure=True)
                url = base + "d/" + demo_id + "/"
                client.request("POST", self._prefix(settings) + "/pages/builds", {})
                self._confirm(client, settings, commit, url, fingerprint)
                if action == "publish":
                    self._update(demo_id, job_id, status="published", published_version=fingerprint,
                                 published_draft_version=version, url=url, published_at=_now(), unpublished_at=None,
                                 error=None, error_code=None, lease_until=None)
                else:
                    self._update(demo_id, job_id, status="unpublished", url=None,
                                 published_version=None, published_draft_version=None, commit_sha=None,
                                 unpublished_at=_now(), error=None, error_code=None, lease_until=None)
        except Exception as exc:
            code = exc.code if isinstance(exc, PublishingError) else "internal"
            try:
                self._update(demo_id, job_id, status="error", error=ERRORS[code], error_code=code, lease_until=None)
            except Exception:
                # If local storage is unavailable, retain the lease for interrupted
                # recovery. Never let a thread traceback expose remote exception text.
                pass
        finally:
            with _LOCK:
                self._threads.discard(threading.current_thread())


def _publisher_for(database_path) -> Publisher:
    database = str(Path(database_path).resolve())
    with _LOCK:
        if database not in _SERVICES:
            _SERVICES[database] = Publisher(database)
        return _SERVICES[database]


def default_publisher() -> Publisher:
    return _publisher_for(project_path(load_config().database_path))


def handle_publishing_request(handler, method: str, path: str, payload=None) -> bool:
    """Return False without side effects for unrelated routes; otherwise respond."""
    path = urlsplit(path).path
    match = re.fullmatch(r"/api/demos/([^/]+)/(publish|unpublish|publication)", path)
    if path != "/api/publishing/settings" and not match:
        return False
    try:
        service = getattr(handler, "publishing_service", None)
        if service is None:
            database = getattr(handler, "db_path", None) or getattr(getattr(handler, "state", None), "db_path", None)
            service = _publisher_for(database) if database else default_publisher()
        if path == "/api/publishing/settings" and method == "GET":
            handler._json(service.settings())
        elif path == "/api/publishing/settings" and method == "POST":
            handler._json(service.save_settings(payload))
        elif match and match[2] == "publication" and method == "GET":
            handler._json({"publication": service.publication(match[1])})
        elif match and match[2] in {"publish", "unpublish"} and method == "POST":
            if payload is not None and (not isinstance(payload, dict) or payload):
                raise PublishingError("request")
            result = service.start(match[1], match[2])
            handler._json({"publication": result}, 202 if result["status"] in ACTIVE else 200)
        else:
            handler._json({"error": "Метод не поддерживается", "error_code": "method"}, 405)
    except PublishingError as exc:
        handler._json({"error": str(exc), "error_code": exc.code}, exc.status)
    except Exception:
        handler._json({"error": ERRORS["internal"], "error_code": "internal"}, 500)
    return True
