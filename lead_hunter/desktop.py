"""Private loopback server for the native WebView2 host."""
from __future__ import annotations

import sqlite3
import secrets
import sys
import tempfile
import threading
from contextlib import closing
from http.server import ThreadingHTTPServer
from pathlib import Path

from . import config


def import_database(source: Path, target: Path) -> None:
    """First install only. SQLite backup includes committed WAL transactions."""
    if target.exists() or not source.is_file():
        raise ValueError("Нужна существующая база и пустая папка назначения")
    with tempfile.TemporaryDirectory(dir=target.parent) as folder:
        tmp = Path(folder) / "copy.db"
        _backup(source, tmp)
        tmp.rename(target)


def _backup(source, tmp):
    with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as src:
        src.execute("SELECT company_name, id, source, phone FROM leads LIMIT 1")
        dst = sqlite3.connect(tmp)
        try:
            src.backup(dst)
            if dst.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise ValueError("Не удалось проверить копию базы")
        finally:
            dst.close()


def main():
    data = Path.cwd()
    if len(sys.argv) == 3 and sys.argv[1] == "--import":
        import_database(Path(sys.argv[2]), data / "leads.db")
        return
    config.BASE_DIR = data
    from . import web
    web.configure_logging()
    session = secrets.token_hex(32)

    class DesktopHandler(web.LeadHunterHandler):
        def _local_request(self):
            if not super()._local_request():
                return False
            # Standalone previews use opaque demo IDs and may open in the system browser.
            if self.command == 'GET' and self.path.startswith('/demo/'):
                return True
            if self.headers.get('X-Paxom-Session') != session:
                self.send_error(403)
                return False
            return True

    # Keep a stable origin so that localStorage and IndexedDB survive restarts.
    with ThreadingHTTPServer(("127.0.0.1", 48139), DesktopHandler) as server:
        def parent():
            sys.stdin.buffer.read(1)  # EOF also fires if the host crashes.
            with web.JOBS_LOCK:
                for job in web.JOBS.values():
                    job["cancel_requested"] = True
            server.shutdown()

        threading.Thread(target=parent, daemon=True).start()
        print("READY " + session, flush=True)
        server.serve_forever(poll_interval=.2)
        for thread in threading.enumerate():
            if thread.name.startswith("lead-search-"):
                thread.join(timeout=18)


if __name__ == "__main__":
    main()
