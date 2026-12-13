#!/usr/bin/env python3
"""WeChat gateway -> Gemini web bridge.

Sits in front of the local wechat-clawbot gateway's per-endpoint legacy-SSE
MCP channel (endpoint "gemini") and re-exposes the same tools over
Streamable HTTP at /mcp, protected by a single-owner OAuth 2.1
authorization server (DCR + authorization_code/PKCE-S256 + refresh_token).

Binds 127.0.0.1 only. Public exposure is a separate, later step.
State (clients, codes, tokens) lives in SQLite next to this file's dir.
The owner consent code is read from a restricted file on every authorize attempt.
"""
import asyncio
import base64
import hashlib
import html
import json
import logging
import os
import re
import secrets
import sqlite3
import string
import threading
import time
from contextlib import asynccontextmanager
from urllib.parse import urlencode, urlparse

import uvicorn
from starlette.applications import Starlette
from starlette.datastructures import Headers
from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route

from mcp import types
from gateway_link import GatewayLink
from control import Control
from policy import Boundary, DEFAULT_SCOPE, SCOPES, oauth_request, origin, permissions, valid_redirect
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from task_mailbox import TASK_TOOLS, TaskMailbox, TaskMailboxError

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("wechat-gemini-bridge")

BASE_DIR = os.environ.get("BRIDGE_DIR", "/opt/wechat-gemini-bridge")
DB_PATH = os.path.join(os.environ.get("BRIDGE_STATE_DIR", BASE_DIR), "state.db")
OWNER_CODE_PATH = os.path.join(BASE_DIR, "owner-code")
ISSUER = origin(os.environ.get("BRIDGE_ISSUER", "http://127.0.0.1:8790"))
PAGES = origin(os.environ.get("BRIDGE_PAGES", ISSUER))
RESOURCE = ISSUER + "/mcp"
HOST = os.environ.get("BRIDGE_HOST", "127.0.0.1")
PORT = int(os.environ.get("BRIDGE_PORT", "8790"))
GATEWAY_SSE = os.environ.get("GATEWAY_SSE", "http://127.0.0.1:8765/mcp/gemini/sse")

WECHAT_SENDER_ID = os.environ.get("WECHAT_SENDER_ID", "").strip()

PUBLIC_DIR = os.path.join(BASE_DIR, "public")
MAX_HTML_BYTES = 5 * 1024 * 1024

ACCESS_TTL = 3600
REFRESH_TTL = 30 * 24 * 3600
CODE_TTL = 600
boundary = Boundary(ISSUER, PAGES, PORT)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("mcp.server.transport_security").setLevel(logging.ERROR)

# ---------------------------------------------------------------- storage

def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()

class Store:
    def __init__(self, path: str):
        self._lock = threading.Lock()
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        with self._lock, self._db:
            self._db.executescript(
                """
                CREATE TABLE IF NOT EXISTS clients(
                    client_id TEXT PRIMARY KEY, secret_hash TEXT,
                    data TEXT NOT NULL, created REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS codes(
                    code_hash TEXT PRIMARY KEY, client_id TEXT NOT NULL,
                    redirect_uri TEXT NOT NULL, challenge TEXT NOT NULL,
                    scope TEXT, expires REAL NOT NULL, used INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE IF NOT EXISTS access_tokens(
                    token_hash TEXT PRIMARY KEY, client_id TEXT NOT NULL,
                    scope TEXT, expires REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS refresh_tokens(
                    token_hash TEXT PRIMARY KEY, client_id TEXT NOT NULL,
                    scope TEXT, expires REAL NOT NULL);
                """
            )

            # One database serves exactly one canonical MCP resource, including
            # legacy grants migrated in place on the first v1.2 startup.
            self._db.execute("CREATE TABLE IF NOT EXISTS audience (id INTEGER PRIMARY KEY, resource TEXT NOT NULL)")
            self._db.execute("INSERT OR IGNORE INTO audience VALUES (1,?)", (RESOURCE,))
            if self._db.execute("SELECT resource FROM audience WHERE id=1").fetchone()[0] != RESOURCE:
                raise RuntimeError("OAuth state belongs to another resource")

    def cleanup(self):
        with self._lock, self._db:
            now = time.time()
            for table in ("codes", "access_tokens", "refresh_tokens"):
                self._db.execute(f"DELETE FROM {table} WHERE expires < ?", (now,))

    def put_client(self, client_id, secret_hash, data):
        with self._lock, self._db:
            self._db.execute(
                "INSERT INTO clients VALUES (?,?,?,?)",
                (client_id, secret_hash, json.dumps(data), time.time()))

    def get_client(self, client_id):
        with self._lock:
            row = self._db.execute(
                "SELECT * FROM clients WHERE client_id=?", (client_id,)).fetchone()
        if row is None:
            return None
        d = json.loads(row["data"])
        d["_secret_hash"] = row["secret_hash"]
        return d

    def put_code(self, code, client_id, redirect_uri, challenge, scope):
        with self._lock, self._db:
            self._db.execute(
                "INSERT INTO codes VALUES (?,?,?,?,?,?,0)",
                (_hash(code), client_id, redirect_uri, challenge, scope,
                 time.time() + CODE_TTL))

    def take_code(self, code, client_id, redirect_uri, verifier):
        with self._lock, self._db:
            row = self._db.execute(
                "SELECT * FROM codes WHERE code_hash=?", (_hash(code),)).fetchone()
            if row is None or row["used"] or row["expires"] < time.time():
                return None
            if row["client_id"] != client_id or row["redirect_uri"] != redirect_uri:
                return None
            if not secrets.compare_digest(_b64url_sha256(verifier), row["challenge"]):
                return None
            updated = self._db.execute(
                "UPDATE codes SET used=1 WHERE code_hash=? AND used=0", (_hash(code),))
            if not updated.rowcount:
                return None
            return dict(row)

    def issue(self, client_id, scope, access, refresh, previous=None):
        with self._lock, self._db:
            now = time.time()
            if previous is not None:
                deleted = self._db.execute(
                    "DELETE FROM refresh_tokens WHERE token_hash=? AND client_id=? AND expires>=?",
                    (_hash(previous), client_id, now))
                if not deleted.rowcount:
                    return False
            self._db.execute("INSERT INTO access_tokens VALUES (?,?,?,?)",
                             (_hash(access), client_id, scope, now + ACCESS_TTL))
            self._db.execute("INSERT INTO refresh_tokens VALUES (?,?,?,?)",
                             (_hash(refresh), client_id, scope, now + REFRESH_TTL))
            return True

    def get_token(self, table, token):
        with self._lock:
            row = self._db.execute(
                f"SELECT * FROM {table} WHERE token_hash=?", (_hash(token),)).fetchone()
        if row is None or row["expires"] < time.time():
            return None
        return dict(row)

    def delete_token(self, table, token, client_id):
        with self._lock, self._db:
            self._db.execute(f"DELETE FROM {table} WHERE token_hash=? AND client_id=?", (_hash(token), client_id))

store = Store(DB_PATH)

# ------------------------------------------------------------ rate limiting

_failures: dict[str, list[float]] = {}
_fail_lock = threading.Lock()

def _rate_limited(ip: str) -> bool:
    now = time.time()
    with _fail_lock:
        hits = [t for t in _failures.get(ip, []) if now - t < 600]
        _failures[ip] = hits
        return len(hits) >= 5

def _record_failure(ip: str):
    with _fail_lock:
        _failures.setdefault(ip, []).append(time.time())
        if len(_failures) > 4096:
            _failures.pop(next(iter(_failures)))

def _clear_failures(ip: str):
    with _fail_lock:
        _failures.pop(ip, None)

def _owner_code_ok(candidate: str) -> bool:
    try:
        with open(OWNER_CODE_PATH) as f:
            expected = f.read().strip()
    except OSError:
        log.error("owner code file unreadable; failing closed")
        return False
    if not expected or not candidate or not candidate.isascii():
        return False
    return secrets.compare_digest(candidate, expected)

# ---------------------------------------------------------------- helpers

def _b64url_sha256(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode()).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()

def _client_auth(request: Request, form: dict):
    """Return (client_dict, error_response). Supports basic + post + none."""
    client_id = form.get("client_id")
    client_secret = form.get("client_secret")
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("basic "):
        try:
            decoded = base64.b64decode(auth[6:]).decode()
            cid, _, csec = decoded.partition(":")
            from urllib.parse import unquote_plus
            client_id = unquote_plus(cid)
            client_secret = unquote_plus(csec)
        except Exception:
            return None, _oauth_error("invalid_client", 401)
    if not client_id:
        return None, _oauth_error("invalid_client", 401)
    client = store.get_client(client_id)
    if client is None:
        return None, _oauth_error("invalid_client", 401)
    if client.get("_secret_hash"):
        if not client_secret or not secrets.compare_digest(
                _hash(client_secret), client["_secret_hash"]):
            return None, _oauth_error("invalid_client", 401)
    return client, None

def _oauth_error(error: str, status: int = 400, description: str = ""):
    body = {"error": error}
    if description:
        body["error_description"] = description
    resp = JSONResponse(body, status_code=status)
    if status == 401:
        resp.headers["WWW-Authenticate"] = 'Basic realm="oauth"'
    return resp

def _issue_tokens(client_id: str, scope: str | None, previous=None):
    access = secrets.token_urlsafe(32)
    refresh = secrets.token_urlsafe(32)
    scope = scope or DEFAULT_SCOPE
    if not store.issue(client_id, scope, access, refresh, previous):
        return None
    return {
        "access_token": access,
        "token_type": "Bearer",
        "expires_in": ACCESS_TTL,
        "refresh_token": refresh,
        "scope": scope or DEFAULT_SCOPE,
    }

# ------------------------------------------------------------ OAuth routes

async def well_known_as(request: Request):
    return JSONResponse({
        "issuer": ISSUER,
        "authorization_endpoint": f"{ISSUER}/authorize",
        "token_endpoint": f"{ISSUER}/token",
        "registration_endpoint": f"{ISSUER}/register",
        "revocation_endpoint": f"{ISSUER}/revoke",
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported":
            ["client_secret_basic", "client_secret_post", "none"],
        "revocation_endpoint_auth_methods_supported":
            ["client_secret_basic", "client_secret_post", "none"],
        "scopes_supported": SCOPES,
    })

async def well_known_pr(request: Request):
    return JSONResponse({
        "resource": f"{ISSUER}/mcp",
        "authorization_servers": [ISSUER],
        "bearer_methods_supported": ["header"],
        "scopes_supported": SCOPES,
    })

async def register(request: Request):
    try:
        body = await request.json()
    except Exception:
        return _oauth_error("invalid_client_metadata", 400, "JSON body required")
    if not isinstance(body, dict):
        return _oauth_error("invalid_client_metadata")
    for field in ("client_name", "token_endpoint_auth_method", "scope"):
        if field in body and not isinstance(body[field], str):
            return _oauth_error("invalid_client_metadata")
    for field in ("grant_types", "response_types"):
        if field in body and (not isinstance(body[field], list)
                              or not all(isinstance(v, str) for v in body[field])):
            return _oauth_error("invalid_client_metadata")
    if not permissions(body.get("scope") or DEFAULT_SCOPE):
        return _oauth_error("invalid_scope")
    redirect_uris = body.get("redirect_uris") or []
    if not isinstance(redirect_uris, list) or not redirect_uris:
        return _oauth_error("invalid_redirect_uri", 400, "redirect_uris required")
    if len(redirect_uris) > 32 or not all(valid_redirect(uri) for uri in redirect_uris):
        return _oauth_error("invalid_redirect_uri")
    grant_types = body.get("grant_types") or ["authorization_code"]
    if "authorization_code" not in grant_types:
        grant_types.append("authorization_code")
    if "refresh_token" not in grant_types:
        grant_types.append("refresh_token")
    auth_method = body.get("token_endpoint_auth_method") or "client_secret_basic"
    if auth_method not in ("none", "client_secret_basic", "client_secret_post"):
        return _oauth_error("invalid_client_metadata")
    client_id = secrets.token_urlsafe(18)
    secret = None
    secret_hash = None
    if auth_method != "none":
        secret = secrets.token_urlsafe(32)
        secret_hash = _hash(secret)
    data = {
        "client_id": client_id,
        "redirect_uris": redirect_uris,
        "grant_types": grant_types,
        "response_types": body.get("response_types") or ["code"],
        "token_endpoint_auth_method": auth_method,
        "client_name": body.get("client_name") or "",
        "scope": body.get("scope") or DEFAULT_SCOPE,
    }
    store.put_client(client_id, secret_hash, data)
    log.info("OAuth client registered")
    out = dict(data)
    out["client_id_issued_at"] = int(time.time())
    if secret is not None:
        out["client_secret"] = secret
        out["client_secret_expires_at"] = 0
    return JSONResponse(out, status_code=201)

def _validate_authorize_params(q: dict):
    """Return (client, error_str). Never redirect to an unvalidated URI."""
    client_id = q.get("client_id", "")
    client = store.get_client(client_id) if client_id else None
    if client is None:
        return None, "unknown client_id"
    registered = client.get("scope") or DEFAULT_SCOPE
    requested = q.get("scope") or registered
    if not permissions(requested) or not permissions(requested) <= permissions(registered):
        return None, "invalid scope"
    q["scope"] = requested
    if q.get("resource", RESOURCE) != RESOURCE:
        return None, "invalid resource"
    if not valid_redirect(q.get("redirect_uri")) or q.get("redirect_uri") not in client["redirect_uris"]:
        return None, "redirect_uri not registered for this client"
    if q.get("response_type") != "code":
        return None, "response_type must be code"
    if not re.fullmatch(r"[A-Za-z0-9_-]{43}", q.get("code_challenge", "")):
        return None, "code_challenge required (PKCE)"
    if q.get("code_challenge_method", "S256") != "S256":
        return None, "code_challenge_method must be S256"
    return client, None

def _consent_page(q: dict, client: dict, error: str = ""):
    hidden = "".join(
        f'<input type="hidden" name="{html.escape(k)}" value="{html.escape(v)}">'
        for k, v in q.items() if k in {"client_id", "redirect_uri", "scope", "state",
                                     "code_challenge", "code_challenge_method", "resource", "response_type"})
    err = f'<p style="color:#b00">{html.escape(error)}</p>' if error else ""
    name = html.escape(client.get("client_name") or client["client_id"])
    redirect_host = html.escape(urlparse(q.get("redirect_uri", "")).netloc)
    return HTMLResponse(f"""<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>Authorize PostGemini</title></head>
<body style="font-family:sans-serif;max-width:34em;margin:3em auto;padding:0 1em">
<h2>Authorize PostGemini</h2>
<p>Client <strong>{name}</strong> (redirect: {redirect_host}) requests access to
<strong>{html.escape(", ".join(sorted(permissions(q["scope"]))))}</strong>.</p>
<p>Only the owner should approve this. Enter the owner code to continue.</p>
{err}
<form method="post" action="/authorize">
{hidden}
<label>Owner code: <input type="password" name="owner_code" autocomplete="off"
 style="width:100%"></label>
<p><button type="submit" style="padding:.5em 1.5em">Approve</button></p>
</form></body></html>""")

async def authorize_get(request: Request):
    if len(request.query_params.getlist("resource")) > 1:
        return _oauth_error("invalid_target")
    q = dict(request.query_params)
    client, err = _validate_authorize_params(q)
    if err:
        return Response(f"Authorization request rejected: {err}", status_code=400)
    return _consent_page(q, client)

async def authorize_post(request: Request):
    ip = request.client.host if request.client else "?"
    if _rate_limited(ip):
        log.warning("authorize rate-limited ip=%s", ip)
        return Response("Too many failed attempts; try again later.", status_code=429)
    fields = await request.form()
    if len(fields.getlist("resource")) > 1 or not all(isinstance(v, str) for v in fields.values()):
        return _oauth_error("invalid_request")
    form = dict(fields)
    owner_code = form.pop("owner_code", "")
    client, err = _validate_authorize_params(form)
    if err:
        _record_failure(ip)
        return Response(f"Authorization request rejected: {err}", status_code=400)
    if not _owner_code_ok(owner_code):
        _record_failure(ip)
        log.warning("OAuth approval rejected")
        return _consent_page(form, client, "Invalid owner code.")
    _clear_failures(ip)
    code = secrets.token_urlsafe(32)
    store.put_code(code, form["client_id"], form["redirect_uri"],
                   form["code_challenge"], form.get("scope"))
    log.info("OAuth authorization approved")
    params = {"code": code}
    if form.get("state"):
        params["state"] = form["state"]
    sep = "&" if "?" in form["redirect_uri"] else "?"
    return RedirectResponse(
        form["redirect_uri"] + sep + urlencode(params), status_code=302)

async def token_endpoint(request: Request):
    fields = await request.form()
    if len(fields.getlist("resource")) > 1 or not all(isinstance(v, str) for v in fields.values()):
        return _oauth_error("invalid_request")
    form = dict(fields)
    client, err_resp = _client_auth(request, form)
    if err_resp is not None:
        log.warning("token: client auth failed ip=%s",
                    request.client.host if request.client else "?")
        return err_resp
    if form.get("resource", RESOURCE) != RESOURCE:
        return _oauth_error("invalid_target")
    grant = form.get("grant_type")
    if grant == "authorization_code":
        code = form.get("code", "")
        verifier = form.get("code_verifier", "")
        if not code or not re.fullmatch(r"[a-zA-Z0-9._~-]{43,128}", verifier):
            return _oauth_error("invalid_grant")
        rec = store.take_code(code, client["client_id"], form.get("redirect_uri"), verifier)
        if rec is None:
            return _oauth_error("invalid_grant")
        out = _issue_tokens(client["client_id"], rec["scope"])
        log.info("OAuth tokens issued")
        return JSONResponse(out)
    if grant == "refresh_token":
        rt = form.get("refresh_token", "")
        rec = store.get_token("refresh_tokens", rt) if rt else None
        if rec is None or rec["client_id"] != client["client_id"]:
            return _oauth_error("invalid_grant", 400, "refresh token invalid")
        if "scope" in form and form["scope"] != rec["scope"]:
            return _oauth_error("invalid_scope")
        out = _issue_tokens(client["client_id"], rec["scope"], rt)
        if out is None:
            return _oauth_error("invalid_grant")
        log.info("OAuth tokens issued")
        return JSONResponse(out)
    return _oauth_error("unsupported_grant_type", 400)

async def revoke_endpoint(request: Request):
    fields = await request.form()
    if len(fields.getlist("resource")) > 1 or not all(isinstance(v, str) for v in fields.values()):
        return _oauth_error("invalid_request")
    form = dict(fields)
    client, err_resp = _client_auth(request, form)
    if err_resp is not None:
        return err_resp
    tok = form.get("token", "")
    if tok:
        store.delete_token("access_tokens", tok, client["client_id"])
        store.delete_token("refresh_tokens", tok, client["client_id"])
        log.info("OAuth revocation processed")
    return Response(status_code=200)

async def healthz(request: Request):
    return JSONResponse({"ok": True, "version": "2.0.0", "gateway_connected": gateway_link.connected})

# ---------------------------------------------------------- published pages

_SLUG_RE = re.compile(r"[A-Za-z0-9_-]+")

async def serve_published(request: Request):
    slug = request.path_params["slug"]
    if not _SLUG_RE.fullmatch(slug) or not control.available(slug):
        return Response("not found", status_code=404)
    if boundary.page_host and request.url.netloc.lower() != boundary.page_host:
        return RedirectResponse(f"{PAGES}/p/{slug}", status_code=307, headers={"Referrer-Policy": "no-referrer"})
    base = os.path.realpath(PUBLIC_DIR)
    path = os.path.realpath(os.path.join(base, slug + ".html"))
    if os.path.dirname(path) != base or not os.path.isfile(path):
        return Response("not found", status_code=404)
    headers = {
        "Cache-Control": "private, no-store, no-transform",
        "Referrer-Policy": "no-referrer",
        "X-Content-Type-Options": "nosniff",
    }
    if not boundary.page_host:
        headers["Content-Security-Policy"] = "sandbox allow-scripts allow-forms allow-downloads"
    return FileResponse(path, media_type="text/html", headers=headers)

# ------------------------------------------------------------- MCP server

mcp_server = Server("PostGemini", version="2.0.0")

gateway_link = GatewayLink(GATEWAY_SSE, log)
task_mailbox = TaskMailbox(os.path.join(BASE_DIR, "shard"))
control = Control(os.getenv("BRIDGE_ADMIN", ""), os.path.dirname(DB_PATH), PUBLIC_DIR, PAGES,
                  task_mailbox, store, _owner_code_ok, gateway_link, WECHAT_SENDER_ID, log, boundary.trust_cf)
if control.host and control.host in (*boundary.hosts, boundary.page_host):
    raise RuntimeError("Use an independent admin origin")
task_tools = [types.Tool(**definition) for definition in TASK_TOOLS.values()]

PUBLISH_HTML_TOOL = types.Tool(
    name="publish_html",
    description=("Publish a complete, self-contained HTML document to a public URL "
                 "and return that URL. Use it when the user wants a shareable web "
                 "link for rendered or interactive HTML."),
    inputSchema={
        "type": "object",
        "properties": {
            "html": {"type": "string",
                     "description": "The complete HTML document to publish (max 5 MB)."},
            "title": {"type": "string",
                      "description": "Optional short title describing the page."},
        },
        "required": ["html"],
    },
)

def _publish_html(arguments: dict):
    content = arguments.get("html")
    if not isinstance(content, str) or not content:
        raise ValueError("publish_html: html is required and must be a non-empty string")
    data = content.encode("utf-8")
    if len(data) > MAX_HTML_BYTES:
        raise ValueError(
            "publish_html: html is %d bytes, exceeding the 5 MB limit" % len(data))
    os.makedirs(PUBLIC_DIR, exist_ok=True)
    slug = "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(14))
    with open(os.path.join(PUBLIC_DIR, slug + ".html"), "xb") as f:
        f.write(data)
    url = "%s/p/%s" % (PAGES, slug)
    title = arguments.get("title")
    if isinstance(title, str) and title.strip():
        control.page(slug, title=title.strip()[:160])
    log.info("publish_html: saved %d bytes", len(data))
    return [types.TextContent(type="text", text=url)]

def tool_scope(name):
    if name in TASK_TOOLS:
        return "tasks"
    if name == "publish_html":
        return "pages"
    return "messages"


@mcp_server.list_tools()
async def list_tools():
    allowed = mcp_server.request_context.request.state.permissions
    tools = [*gateway_link.tools, PUBLISH_HTML_TOOL, *task_tools]
    return [tool for tool in tools if tool_scope(tool.name) in allowed]


@mcp_server.call_tool(validate_input=False)
async def call_tool(name: str, arguments: dict):
    if name == "publish_html":
        return await asyncio.to_thread(_publish_html, arguments or {})
    if name in ("wechat_typing", "wechat_send_file"):
        raise ValueError("This operation is unavailable in the current WeChat gateway.")
    if name != "wechat_reply":
        raise ValueError("Unknown tool.")
    if not WECHAT_SENDER_ID:
        raise ValueError("WeChat delivery is not configured.")
    text = (arguments or {}).get("text")
    if not isinstance(text, str) or not text.strip():
        raise ValueError("wechat_reply requires nonempty text.")
    return await gateway_link.reply({"sender_id": WECHAT_SENDER_ID, "text": text})


call_existing_tool = mcp_server.request_handlers[types.CallToolRequest]


async def dispatch_tool(rpc: types.CallToolRequest):
    started = time.monotonic()
    failed = True
    try:
        result = await _dispatch_tool(rpc)
        failed = bool(result.root.isError)
        return result
    finally:
        name = rpc.params.name
        if name in TASK_TOOLS or name in ("publish_html", "wechat_reply", "wechat_typing", "wechat_send_file"):
            control.metric(name, time.monotonic() - started, failed)


async def _dispatch_tool(rpc: types.CallToolRequest):
    name = rpc.params.name
    request = mcp_server.request_context.request
    if not request or tool_scope(name) not in request.state.permissions:
        return types.ServerResult(types.CallToolResult(
            content=[types.TextContent(type="text", text="Insufficient OAuth scope.")], isError=True))
    if name not in TASK_TOOLS:
        return await call_existing_tool(rpc)

    client_id = getattr(request.state, "task_mailbox_client_id", None) if request else None
    try:
        if not client_id:
            raise TaskMailboxError("An authenticated OAuth client is required.")
        args = rpc.params.arguments or {}
        if name == "wait_for_task":
            data = await task_mailbox.wait(args, client_id)
            if not store.get_token("access_tokens", request.state.bearer):
                raise TaskMailboxError("Authorization expired.")
        else:
            data = await asyncio.to_thread(task_mailbox.call, name, args, client_id)
    except TaskMailboxError as error:
        message = str(error)
    except Exception as error:
        log.error("task mailbox: %s failed (%s)", name, type(error).__name__)
        message = "Task mailbox storage error. Try again."
    else:
        if name == "submit_result" and data["status"] == "done":
            await queue_alert("done", data["task_id"], data["version"])
        elif name == "ask_question":
            await queue_alert("question", data["task_id"], data["question_id"])
        return types.ServerResult(types.CallToolResult(
            content=[types.TextContent(type="text", text=json.dumps(data, ensure_ascii=False))],
            structuredContent=data,
        ))
    if name == "submit_result" and "error" in control.settings["alerts"]:
        try:
            item = await asyncio.to_thread(task_mailbox.inspect, args.get("task_id", ""))
            if item["claimant_id"] == _hash(client_id)[:12]:
                await queue_alert("error", item["id"], item["cursor"])
        except (TaskMailboxError, TypeError, OSError):
            pass
    return types.ServerResult(types.CallToolResult(
        content=[types.TextContent(type="text", text=message)], isError=True,
    ))


async def queue_alert(kind, task_id, version):
    try:
        await asyncio.to_thread(control.enqueue, kind, task_id, version)
    except OSError:
        log.warning("Notification queue unavailable")


mcp_server.request_handlers[types.CallToolRequest] = dispatch_tool

session_manager = StreamableHTTPSessionManager(
    app=mcp_server,
    event_store=None,
    json_response=True,
    stateless=True,
    security_settings=TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=boundary.hosts,
        allowed_origins=boundary.origins),
    # 8 MiB transport headroom so a full 5 MiB html payload (plus JSON
    # envelope/escaping) reaches the publish_html handler, whose own
    # 5 MB check produces the proper tool error. The SDK default of
    # 4 MiB would 413 legitimate under-cap pages.
    max_request_body_size=8 * 1024 * 1024,
)

async def cleanup_loop():
    while True:
        try:
            await asyncio.to_thread(store.cleanup)
        except sqlite3.Error:
            log.error("OAuth cleanup failed")
        await asyncio.sleep(3600)


@asynccontextmanager
async def lifespan(app):
    async with session_manager.run():
        gateway_link.start()
        cleanup = asyncio.create_task(cleanup_loop())
        notifications = asyncio.create_task(control.notifications())
        try:
            yield
        finally:
            cleanup.cancel()
            notifications.cancel()
            await asyncio.gather(cleanup, notifications, return_exceptions=True)
            await gateway_link.close()

oauth_app = Starlette(routes=[
    Route("/.well-known/oauth-authorization-server", well_known_as),
    Route("/.well-known/oauth-protected-resource", well_known_pr),
    Route("/.well-known/oauth-protected-resource/mcp", well_known_pr),
    Route("/register", register, methods=["POST"]),
    Route("/authorize", authorize_get, methods=["GET"]),
    Route("/authorize", authorize_post, methods=["POST"]),
    Route("/token", token_endpoint, methods=["POST"]),
    Route("/revoke", revoke_endpoint, methods=["POST"]),
    Route("/p/{slug}", serve_published),
    Route("/healthz", healthz),
], lifespan=lifespan)

# ------------------------------------------------------------- ASGI entry

async def _send_json(send, status: int, body: dict, extra_headers=None):
    payload = json.dumps(body).encode()
    headers = [(b"content-type", b"application/json"),
               (b"content-length", str(len(payload)).encode())]
    if extra_headers:
        headers += extra_headers
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": payload})

async def app(scope, receive, send):
    if scope["type"] != "http":
        return await oauth_app(scope, receive, send)
    if control.host and Headers(scope=scope).getlist("host") == [control.host]:
        return await control(scope, receive, send)
    rejection = boundary.check(scope)
    if rejection is not None:
        return await rejection(scope, receive, send)
    if control.origin and scope["path"] in ("/admin", "/admin/"):
        return await RedirectResponse(control.origin + "/")(scope, receive, send)
    if scope["path"] == "/mcp" or scope["path"].startswith("/mcp/"):
        auth = Headers(scope=scope).get("authorization", "")
        token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
        rec = store.get_token("access_tokens", token) if token else None
        if rec is None:
            await _send_json(send, 401, {"error": "invalid_token"}, extra_headers=[
                (b"www-authenticate",
                 f'Bearer resource_metadata="{ISSUER}/.well-known/oauth-protected-resource"'.encode())])
            return
        state = {
            **scope.get("state", {}),
            "task_mailbox_client_id": rec["client_id"],
            "permissions": permissions(rec["scope"] or DEFAULT_SCOPE),
            "bearer": token,
        }
        scope = {**scope, "state": state}
        await session_manager.handle_request(scope, receive, send)
        return
    if scope["path"] in {"/authorize", "/register", "/token", "/revoke"}:
        return await oauth_request(oauth_app, scope, receive, send)
    await oauth_app(scope, receive, send)

if __name__ == "__main__":
    uvicorn.run(app, host=HOST, port=PORT, log_level="info", access_log=False, proxy_headers=False)
