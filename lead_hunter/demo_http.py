"""Small dispatcher mounted before Lead Hunter's existing HTTP routes."""
from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from .demos import DemoError, DemoStore, MAX_IMAGE_BYTES, SCHEMA_VERSION, STYLES


def _store(handler):
    supplied = getattr(handler, "demo_store", None)
    if supplied is not None:
        return supplied
    path = getattr(handler, "db_path", None)
    state = getattr(handler, "state", None)
    if path is None and state is not None:
        path = getattr(state, "db_path", None)
    if path is None:
        from .config import load_config, project_path
        path = project_path(load_config().database_path)
    return DemoStore(Path(path))


def write_demo_response(handler, data: bytes, content_type: str, *, status=200, filename=None):
    handler.send_response(status)
    handler.send_header("Content-Type", content_type)
    handler.send_header("Content-Length", str(len(data)))
    handler.send_header("X-Content-Type-Options", "nosniff")
    handler.send_header("Referrer-Policy", "no-referrer")
    handler.send_header("Cache-Control", "no-store")
    if content_type.startswith("text/html"):
        handler.send_header("Content-Security-Policy", "sandbox allow-popups allow-popups-to-escape-sandbox; default-src 'none'; img-src 'self'; style-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'self'")
    if filename:
        handler.send_header("Content-Disposition", f'attachment; filename="{filename}"')
    handler.end_headers()
    handler.wfile.write(data)


def _payload(handler, payload):
    headers = getattr(handler, "headers", {})
    try:
        length = int(headers.get("Content-Length", "0"))
    except (ValueError, TypeError) as exc:
        raise DemoError("Некорректный размер запроса") from exc
    if length < 0 or length > MAX_IMAGE_BYTES * 4 // 3 + 65536:
        raise DemoError("Запрос слишком большой", status=413)
    data = handler._payload() if payload is None else payload
    if not isinstance(data, dict):
        raise DemoError("Ожидался JSON-объект")
    return data


def _only(payload, keys):
    extra = set(payload) - set(keys)
    if extra:
        raise DemoError("Неизвестные поля: " + ", ".join(sorted(extra)))


def handle_demo_request(handler, method, path, payload=None) -> bool:
    parsed = urlsplit(path)
    path = parsed.path
    listing = path == "/api/demos"
    api = re.fullmatch(r"/api/demos/([a-f0-9]{32})(?:/(import|prompt|export|assets))?/?", path)
    preview = re.fullmatch(r"/demo/([a-f0-9]{32})/(index\.html|style\.css|assets/[a-f0-9]{32}\.(?:png|jpg|webp))?", path)
    # Publication routes belong to the publisher dispatcher, not this module.
    if not listing and api is None and preview is None:
        return False
    try:
        if method not in {"GET", "POST"}:
            raise DemoError("Метод не поддерживается", status=405)
        if preview is not None:
            if method != "GET":
                raise DemoError("Метод не поддерживается", status=405)
            store = _store(handler)
            demo_id, resource = preview.groups()
            if resource and resource.startswith("assets/"):
                content, mime = store.asset_bytes(demo_id, resource)
            else:
                bundle = store.build_bundle(demo_id)
                content = bundle[resource or "index.html"]
                mime = "text/css; charset=utf-8" if resource == "style.css" else "text/html; charset=utf-8"
            write_demo_response(handler, content, mime)
            return True
        store = _store(handler)
        if listing:
            if method == "GET":
                query = parse_qs(parsed.query)
                lead_id = int(query["lead_id"][0]) if "lead_id" in query else None
                handler._json({"demos": store.list(lead_id), "styles": STYLES, "schema_version": SCHEMA_VERSION})
            else:
                data = _payload(handler, payload)
                _only(data, {"lead_id", "style"})
                demo = store.create(data.get("lead_id"), data.get("style", "business"))
                handler._json({"demo": demo}, 201)
            return True
        demo_id, action = api.groups()
        if method == "GET":
            if action is None:
                handler._json({"demo": store.get(demo_id)})
            elif action == "prompt":
                handler._json(store.prompt(demo_id))
            elif action == "export":
                write_demo_response(handler, store.export_zip(demo_id), "application/zip", filename=f"demo-{demo_id}.zip")
            else:
                raise DemoError("Метод не поддерживается", status=405)
            return True
        if action in {"prompt", "export"}:
            raise DemoError("Метод не поддерживается", status=405)
        data = _payload(handler, payload)
        if action == "import":
            _only(data, {"text", "revision"})
            demo = store.import_text(demo_id, data.get("text"), revision=data.get("revision"))
            result = {"demo": demo, "ok": not demo["errors"], "errors": demo["errors"]}
            if demo["errors"]:
                result["error"] = "Проверьте JSON: предыдущий рабочий черновик сохранён"
            handler._json(result, 422 if demo["errors"] else 200)
        elif action == "assets":
            _only(data, {"filename", "content_base64", "content"})
            demo = store.upload_asset(demo_id, data.get("filename"), data.get("content_base64", data.get("content")))
            handler._json({"demo": demo}, 201)
        else:
            _only(data, {"document", "manual_contacts", "notes", "revision"})
            demo = store.update(demo_id, data.get("document"), manual_contacts=data.get("manual_contacts"), notes=data.get("notes"), revision=data.get("revision"))
            handler._json({"demo": demo})
    except DemoError as exc:
        handler._json({"error": str(exc), "errors": exc.errors}, exc.status)
    except (ValueError, TypeError, RecursionError) as exc:
        handler._json({"error": str(exc)}, 400)
    except sqlite3.Error:
        handler._json({"error": "Не удалось прочитать или сохранить демо. Повторите попытку"}, 503)
    return True
