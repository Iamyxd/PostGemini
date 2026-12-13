"""PostGemini owner-only control plane. No OAuth bearer grants permit owner access."""
import asyncio
import hashlib
import json
import secrets
import shutil
import threading
import time
from collections import deque
from pathlib import Path
from urllib.parse import quote, urlsplit

from starlette.datastructures import Headers
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response

from policy import RateLimit, origin, permissions
from task_mailbox import TaskMailboxError, _read, _write, _directory, _file

WEB = Path(__file__).parent / "web"
COOKIE = "__Host-pgowner"
EVENTS = {"done": "任务已交付", "question": "任务等待答复", "error": "交付异常"}
ACTIONS = {"publish_task", "upload_attachment", "answer_question", "request_revision",
           "release_task", "cancel_task", "ask_question"}
HARDEN = {"Cache-Control": "private, no-store, no-transform", "X-Content-Type-Options": "nosniff",
          "Content-Security-Policy": "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
                                     "object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'; "
                                     "img-src 'self' data:; connect-src 'self'",
          "Referrer-Policy": "no-referrer", "X-Frame-Options": "DENY"}


def fingerprint(value):
    return hashlib.sha256(value.encode()).hexdigest()


class Control:
    def __init__(self, address, state, public, pages, mailbox, store, owner_ok, gateway, sender, log, cf):
        self.origin = origin(address) if address else ""
        self.host = urlsplit(self.origin).netloc
        self.state = Path(state)
        self.public = Path(public)
        self.pages = pages
        self.mailbox = mailbox
        self.store = store
        self.owner_ok = owner_ok
        self.gateway = gateway
        self.sender = sender
        self.log = log
        self.cf = cf
        self.lock = threading.RLock()
        self.sessions = {}
        self.limit = RateLimit(6, 600)
        self.total = RateLimit(60, 600)
        self.started = time.time()
        self.metrics = deque(maxlen=2000)
        self.config = self.state / "dashboard.json"
        self.settings = json.loads(_read(self.config)) if self.config.exists() else {"pages": {}, "alerts": []}
        self.outbox = self.state / "notifications"
        self.outbox.mkdir(mode=0o700, exist_ok=True)

    def save(self, key, value):
        with self.lock:
            updated = {**self.settings, key: value}
            _write(self.config, json.dumps(updated, ensure_ascii=False), self.state)
            self.settings = updated

    def page(self, slug, **changes):
        with self.lock:
            entries = self.settings["pages"]
            info = dict(entries.get(slug, {}))
            if changes:
                info.update(changes)
                self.save("pages", {**entries, slug: info})
            return info

    def available(self, slug):
        info = self.page(slug)
        return not info.get("disabled") and (not info.get("expires") or info["expires"] > time.time())

    def clients(self):
        with self.store._lock:
            db = self.store._db
            clients = db.execute("SELECT client_id,created,data FROM clients ORDER BY created DESC").fetchall()
            grants = {}
            for table in ("access_tokens", "refresh_tokens"):
                for row in db.execute(f"SELECT client_id, scope, expires FROM {table} WHERE expires>?", (time.time(),)):
                    item = grants.setdefault(row["client_id"], {"until": 0, "scopes": set()})
                    item["until"] = max(item["until"], row["expires"])
                    item["scopes"].update(permissions(row["scope"] or "wechat"))
        result = []
        for row in clients:
            key = row["client_id"]
            data = json.loads(row["data"])
            grant = grants.get(key, {})
            result.append({"id": fingerprint(key)[:12], "name": str(data.get("client_name") or "未命名客户端")[:100],
                           "created": row["created"], "until": grant.get("until", 0),
                           "scopes": sorted(grant.get("scopes", [])),
                           "hosts": sorted({urlsplit(url).hostname or "" for url in data["redirect_uris"]})})
        return result

    def identity(self, short, revoke=False):
        with self.store._lock, self.store._db:
            db = self.store._db
            matches = [r[0] for r in db.execute("SELECT client_id FROM clients") if fingerprint(r[0])[:12] == short]
            if len(matches) != 1:
                raise ValueError()
            cid = matches[0]
            if revoke:
                for table in ("codes", "access_tokens", "refresh_tokens"):
                    db.execute(f"DELETE FROM {table} WHERE client_id=?", (cid,))
            return fingerprint(cid)

    def metric(self, tool, elapsed, failed):
        with self.lock:
            self.metrics.append((tool, round(elapsed * 1000), failed))

    def overview(self):
        tasks = self.mailbox.overview()
        pages = []
        for p in sorted(self.public.glob("*.html"), key=lambda x: x.stat().st_mtime, reverse=True):
            if p.is_symlink() or not p.is_file():
                continue
            info = self.page(p.stem)
            pages.append({**info, "slug": p.stem, "bytes": p.stat().st_size, "time": p.stat().st_mtime,
                          "url": self.pages + "/p/" + p.stem, "active": self.available(p.stem)})
        disk = shutil.disk_usage(self.state)
        with self.lock:
            metrics = list(self.metrics)
        return {"tasks": tasks, "pages": pages, "clients": self.clients(), "alerts": self.settings["alerts"],
                "metrics": metrics, "online": self.gateway.connected, "started": self.started,
                "free": disk.free, "total": disk.total, "now": time.time(),
                "queued": len(list(self.outbox.glob("*.json"))), "uncertain": len(list(self.outbox.glob("*.sending")))}

    def enqueue(self, event, task_id, version):
        if event not in self.settings["alerts"]:
            return
        key = fingerprint(f"{event}:{task_id}:{version}")
        path = self.outbox / (key + ".json")
        with self.lock:
            if any(self.outbox.glob(key + ".*")):
                return
            _write(path, json.dumps({"kind": event, "id": task_id}), self.outbox)

    async def notifications(self):
        while True:
            await asyncio.sleep(3)
            if not self.sender or not self.gateway.connected:
                continue
            try:
                for item in sorted(self.outbox.glob("*.json")):
                    record = json.loads(_read(item))
                    if record["kind"] not in self.settings["alerts"]:
                        item.rename(item.with_suffix(".skipped"))
                        continue
                    task = await asyncio.to_thread(self.mailbox.inspect, record["id"])
                    if not self.gateway.connected:
                        break
                    text = (f"PostGemini · {EVENTS[record['kind']]}\n{task['title'][:100]}\n"
                            f"任务 {task['id']}\n交付文件 {len(task['files'])} 份")
                    # Leave uncertain sends for manual review instead of repeating them.
                    sending = item.with_suffix(".sending")
                    item.rename(sending)
                    await self.gateway.reply({"sender_id": self.sender, "text": text})
                    sending.rename(item.with_suffix(".sent"))
            except Exception as exc:
                self.log.warning("Notification pending review (%s)", type(exc).__name__)

    def file(self, params):
        with self.mailbox._lock_task(params["task_id"]) as task:
            meta = json.loads(_read(task / "meta.json"))
            folder = (task / "attachments" if params.get("input") == "1"
                      else _directory(task, meta, int(params.get("version", meta.get("version", 1)))))
            name = params["filename"]
            data = _file(folder, name)
            if params.get("download") == "1":
                return Response(data.encode(), media_type="application/octet-stream",
                                headers={"Content-Disposition": "attachment; filename*=UTF-8''" + quote(name, safe="")})
            return JSONResponse({"text": data[:200000], "truncated": len(data) > 200000})

    def action(self, body):
        op = body.pop("op")
        if op in ACTIONS:
            if op == "publish_task":
                body["from"] = "Owner"
            if op == "ask_question":
                body["by"] = "Owner"
            return self.mailbox.call(op, body, "", owner=True)
        if op == "assign":
            client = next((r for r in self.clients() if r["id"] == body["client"] and "tasks" in r["scopes"]), None)
            if not client or body["role"] not in ("claimant", "publisher"):
                raise ValueError()
            return self.mailbox.assign(body["task_id"], self.identity(client["id"]), client["name"], body["role"])
        if op == "revoke":
            self.identity(body["client"], revoke=True)
        elif op == "alerts":
            if not isinstance(body["events"], list) or not set(body["events"]) <= EVENTS.keys():
                raise ValueError()
            self.save("alerts", body["events"])
        elif op == "page":
            slug = body["slug"]
            if not slug.isascii() or not slug.replace("-", "").replace("_", "").isalnum():
                raise ValueError()
            if not (self.public / (slug + ".html")).is_file():
                raise ValueError()
            expires = int(body.get("expires") or 0)
            if expires and expires <= time.time():
                raise TaskMailboxError("请选择未来的到期时间。")
            self.page(slug, expires=expires, disabled=bool(body.get("disabled")))
        else:
            raise ValueError()
        return {"ok": True}

    async def handle(self, request):
        path = request.url.path
        if request.method == "GET" and path in ("/", "/app.js", "/style.css", "/mark.svg"):
            return FileResponse(WEB / ("index.html" if path == "/" else path[1:]))
        if request.method == "POST" and (request.headers.get("origin") != self.origin or
                                         request.headers.get("content-type") != "application/json"):
            return Response(status_code=403)
        key = fingerprint(request.cookies.get(COOKIE, ""))
        login = path == "/api/login" and request.method == "POST"
        now = time.monotonic()
        if not login and self.sessions.get(key, 0) <= now:
            return JSONResponse({"error": "请登录后继续"}, status_code=401)
        if request.method == "POST":
            raw = bytearray()
            async for chunk in request.stream():
                if len(raw) + len(chunk) > (4096 if login else 8*1024*1024):
                    return JSONResponse({"error": "请求内容过大"}, status_code=413)
                raw.extend(chunk)
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise ValueError()
            if login:
                ip = request.client.host if request.client else "unknown"
                if self.cf and ip in ("127.0.0.1", "::1"):
                    ip = request.headers.get("cf-connecting-ip", ip)
                if self.limit.exceeded(ip) or self.total.exceeded("login"):
                    return JSONResponse({"error": "请求过多，请稍后再试"}, status_code=429)
                if not isinstance(data.get("code"), str) or not self.owner_ok(data["code"].strip()):
                    return JSONResponse({"error": "Owner Code 不正确"}, status_code=403)
                session = secrets.token_urlsafe(32)
                self.sessions = {k: v for k, v in self.sessions.items() if v > now and k != key}
                self.sessions[fingerprint(session)] = now + 28800
                response = JSONResponse({"ok": True})
                response.set_cookie(COOKIE, session, secure=True, httponly=True, samesite="strict", max_age=28800)
                return response
            if path == "/api/logout":
                self.sessions.pop(key, None)
                response = JSONResponse({"ok": True})
                response.delete_cookie(COOKIE, secure=True, httponly=True, samesite="strict")
                return response
            if path == "/api/action":
                return JSONResponse(await asyncio.to_thread(self.action, data))
        if request.method == "GET":
            if path == "/api/overview":
                return JSONResponse(await asyncio.to_thread(self.overview))
            if path == "/api/task":
                return JSONResponse(await asyncio.to_thread(self.mailbox.inspect, request.query_params["id"], True))
            if path == "/api/file":
                return await asyncio.to_thread(self.file, request.query_params)
        return Response(status_code=404)

    async def __call__(self, scope, receive, send):
        try:
            response = await self.handle(Request(scope, receive))
        except TaskMailboxError as exc:
            response = JSONResponse({"error": str(exc)}, status_code=409)
        except (ValueError, TypeError, KeyError, AttributeError):
            response = JSONResponse({"error": "请检查输入或刷新后再试"}, status_code=400)
        except Exception as exc:
            self.log.error("Dashboard error (%s)", type(exc).__name__)
            response = JSONResponse({"error": "暂时无法完成操作"}, status_code=500)
        response.headers.update(HARDEN)
        await response(scope, receive, send)
