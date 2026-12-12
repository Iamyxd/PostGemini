#!/usr/bin/env python3
"""WeChat gateway -> Gemini web bridge.

Sits in front of the local wechat-clawbot gateway's per-endpoint legacy-SSE
MCP channel (endpoint "gemini") and re-exposes the same tools over
Streamable HTTP at /mcp, protected by a single-owner OAuth 2.1
authorization server (DCR + authorization_code/PKCE-S256 + refresh_token).

Binds 127.0.0.1 only. Public exposure is a separate, later step.
State (clients, codes, tokens) lives in SQLite next to this file's dir.
The owner consent code is read from a 0600 file on every authorize attempt.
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
from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route

from mcp import types
from mcp.client.sse import sse_client
from mcp import ClientSession
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from task_mailbox import TASK_TOOLS, TaskMailbox, TaskMailboxError

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("wechat-gemini-bridge")

BASE_DIR = os.environ.get("BRIDGE_DIR", "/opt/wechat-gemini-bridge")
DB_PATH = os.path.join(BASE_DIR, "state.db")
OWNER_CODE_PATH = os.path.join(BASE_DIR, "owner-code")
ISSUER = os.environ.get("BRIDGE_ISSUER", "http://127.0.0.1:8790").rstrip("/")
HOST = os.environ.get("BRIDGE_HOST", "127.0.0.1")
PORT = int(os.environ.get("BRIDGE_PORT", "8790"))
GATEWAY_SSE = os.environ.get("GATEWAY_SSE", "http://127.0.0.1:8765/mcp/gemini/sse")

WECHAT_SENDER_ID = os.environ.get("WECHAT_SENDER_ID", "").strip()

PUBLIC_DIR = os.path.join(BASE_DIR, "public")
MAX_HTML_BYTES = 5 * 1024 * 1024

ACCESS_TTL = 3600
REFRESH_TTL = 30 * 24 * 3600
CODE_TTL = 600
SCOPES = ["wechat"]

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

    def take_code(self, code):
        with self._lock, self._db:
            row = self._db.execute(
                "SELECT * FROM codes WHERE code_hash=?", (_hash(code),)).fetchone()
            if row is None or row["used"] or row["expires"] < time.time():
                return None
            self._db.execute("UPDATE codes SET used=1 WHERE code_hash=?", (_hash(code),))
            return dict(row)

    def put_token(self, table, token, client_id, scope, ttl):
        with self._lock, self._db:
            self._db.execute(
                f"INSERT INTO {table} VALUES (?,?,?,?)",
                (_hash(token), client_id, scope, time.time() + ttl))

    def get_token(self, table, token):
        with self._lock:
            row = self._db.execute(
                f"SELECT * FROM {table} WHERE token_hash=?", (_hash(token),)).fetchone()
        if row is None or row["expires"] < time.time():
            return None
        return dict(row)

    def delete_token(self, table, token):
        with self._lock, self._db:
            self._db.execute(f"DELETE FROM {table} WHERE token_hash=?", (_hash(token),))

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
    if not expected or not candidate:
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

def _issue_tokens(client_id: str, scope: str | None):
    access = secrets.token_urlsafe(32)
    refresh = secrets.token_urlsafe(32)
    store.put_token("access_tokens", access, client_id, scope, ACCESS_TTL)
    store.put_token("refresh_tokens", refresh, client_id, scope, REFRESH_TTL)
    return {
        "access_token": access,
        "token_type": "Bearer",
        "expires_in": ACCESS_TTL,
        "refresh_token": refresh,
        "scope": scope or " ".join(SCOPES),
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
    redirect_uris = body.get("redirect_uris") or []
    if not isinstance(redirect_uris, list) or not redirect_uris:
        return _oauth_error("invalid_redirect_uri", 400, "redirect_uris required")
    for uri in redirect_uris:
        parsed = urlparse(uri)
        if parsed.scheme not in ("https", "http"):
            return _oauth_error("invalid_redirect_uri", 400, f"bad scheme: {uri}")
    grant_types = body.get("grant_types") or ["authorization_code"]
    if "authorization_code" not in grant_types:
        grant_types.append("authorization_code")
    if "refresh_token" not in grant_types:
        grant_types.append("refresh_token")
    auth_method = body.get("token_endpoint_auth_method") or "client_secret_basic"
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
        "scope": body.get("scope") or " ".join(SCOPES),
    }
    store.put_client(client_id, secret_hash, data)
    log.info("DCR: registered client_id=%s name=%r auth_method=%s from %s",
             client_id, data["client_name"], auth_method,
             request.client.host if request.client else "?")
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
    if q.get("redirect_uri") not in client["redirect_uris"]:
        return None, "redirect_uri not registered for this client"
    if q.get("response_type") != "code":
        return None, "response_type must be code"
    if not q.get("code_challenge"):
        return None, "code_challenge required (PKCE)"
    if q.get("code_challenge_method", "S256") != "S256":
        return None, "code_challenge_method must be S256"
    return client, None

def _consent_page(q: dict, client: dict, error: str = ""):
    hidden = "".join(
        f'<input type="hidden" name="{html.escape(k)}" value="{html.escape(v)}">'
        for k, v in q.items())
    err = f'<p style="color:#b00">{html.escape(error)}</p>' if error else ""
    name = html.escape(client.get("client_name") or client["client_id"])
    redirect_host = html.escape(urlparse(q.get("redirect_uri", "")).netloc)
    return HTMLResponse(f"""<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>Authorize WeChat bridge</title></head>
<body style="font-family:sans-serif;max-width:34em;margin:3em auto;padding:0 1em">
<h2>Authorize access to the WeChat bridge</h2>
<p>Client <strong>{name}</strong> (redirect: {redirect_host}) is asking to send
and receive WeChat messages through your bot, scope:
<strong>{html.escape(q.get('scope') or 'wechat')}</strong>.</p>
<p>Only the owner should approve this. Enter the owner code to continue.</p>
{err}
<form method="post" action="/authorize">
{hidden}
<label>Owner code: <input type="password" name="owner_code" autocomplete="off"
 style="width:100%"></label>
<p><button type="submit" style="padding:.5em 1.5em">Approve</button></p>
</form></body></html>""")

async def authorize_get(request: Request):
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
    form = {k: v for k, v in (await request.form()).items()}
    owner_code = form.pop("owner_code", "")
    client, err = _validate_authorize_params(form)
    if err:
        _record_failure(ip)
        return Response(f"Authorization request rejected: {err}", status_code=400)
    if not _owner_code_ok(owner_code):
        _record_failure(ip)
        log.warning("authorize denied: bad owner code ip=%s client_id=%s",
                    ip, form.get("client_id"))
        return _consent_page(form, client, "Invalid owner code.")
    _clear_failures(ip)
    code = secrets.token_urlsafe(32)
    store.put_code(code, form["client_id"], form["redirect_uri"],
                   form["code_challenge"], form.get("scope"))
    log.info("authorize approved: client_id=%s ip=%s", form["client_id"], ip)
    params = {"code": code}
    if form.get("state"):
        params["state"] = form["state"]
    sep = "&" if "?" in form["redirect_uri"] else "?"
    return RedirectResponse(
        form["redirect_uri"] + sep + urlencode(params), status_code=302)

async def token_endpoint(request: Request):
    form = {k: v for k, v in (await request.form()).items()}
    client, err_resp = _client_auth(request, form)
    if err_resp is not None:
        log.warning("token: client auth failed ip=%s",
                    request.client.host if request.client else "?")
        return err_resp
    grant = form.get("grant_type")
    if grant == "authorization_code":
        code = form.get("code", "")
        rec = store.take_code(code) if code else None
        if rec is None:
            return _oauth_error("invalid_grant", 400, "code invalid, used or expired")
        if rec["client_id"] != client["client_id"]:
            return _oauth_error("invalid_grant", 400, "client mismatch")
        if form.get("redirect_uri") != rec["redirect_uri"]:
            return _oauth_error("invalid_grant", 400, "redirect_uri mismatch")
        verifier = form.get("code_verifier", "")
        if not verifier or not secrets.compare_digest(
                _b64url_sha256(verifier), rec["challenge"]):
            return _oauth_error("invalid_grant", 400, "PKCE verification failed")
        out = _issue_tokens(client["client_id"], rec["scope"])
        log.info("token: issued via authorization_code client_id=%s", client["client_id"])
        return JSONResponse(out)
    if grant == "refresh_token":
        rt = form.get("refresh_token", "")
        rec = store.get_token("refresh_tokens", rt) if rt else None
        if rec is None or rec["client_id"] != client["client_id"]:
            return _oauth_error("invalid_grant", 400, "refresh token invalid")
        store.delete_token("refresh_tokens", rt)
        out = _issue_tokens(client["client_id"], rec["scope"])
        log.info("token: issued via refresh_token client_id=%s", client["client_id"])
        return JSONResponse(out)
    return _oauth_error("unsupported_grant_type", 400)

async def revoke_endpoint(request: Request):
    form = {k: v for k, v in (await request.form()).items()}
    client, err_resp = _client_auth(request, form)
    if err_resp is not None:
        return err_resp
    tok = form.get("token", "")
    if tok:
        store.delete_token("access_tokens", tok)
        store.delete_token("refresh_tokens", tok)
        log.info("revoke: token revoked client_id=%s", client["client_id"])
    return Response(status_code=200)

async def healthz(request: Request):
    return JSONResponse({"ok": True})

# ---------------------------------------------------------- published pages

_SLUG_RE = re.compile(r"[A-Za-z0-9_-]+")

async def serve_published(request: Request):
    slug = request.path_params["slug"]
    if not _SLUG_RE.fullmatch(slug):
        return Response("not found", status_code=404)
    base = os.path.realpath(PUBLIC_DIR)
    path = os.path.realpath(os.path.join(base, slug + ".html"))
    if os.path.dirname(path) != base or not os.path.isfile(path):
        return Response("not found", status_code=404)
    return FileResponse(path, media_type="text/html")

# ------------------------------------------------------------- MCP server

mcp_server = Server("PostGemini")

from gateway_link import GatewayLink

gateway_link = GatewayLink(GATEWAY_SSE, log)
task_mailbox = TaskMailbox(os.path.join(BASE_DIR, "shard"))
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
    with open(os.path.join(PUBLIC_DIR, slug + ".html"), "wb") as f:
        f.write(data)
    url = "%s/p/%s" % (ISSUER, slug)
    log.info("publish_html: saved %d bytes -> %s", len(data), url)
    return [types.TextContent(type="text", text=url)]

@mcp_server.list_tools()
async def list_tools():
    tools = list(await gateway_link.list_tools())
    tools.append(PUBLISH_HTML_TOOL)
    tools.extend(task_tools)
    return tools

@mcp_server.call_tool()
async def call_tool(name: str, arguments: dict):
    if name == "publish_html":
        return _publish_html(arguments or {})
    if name in ("wechat_reply", "wechat_typing", "wechat_send_file"):
        if not WECHAT_SENDER_ID:
            raise ValueError("Set WECHAT_SENDER_ID on the bridge to use WeChat tools.")
        # Keep WeChat delivery bound to the destination configured by the owner.
        arguments = dict(arguments or {})
        arguments["sender_id"] = WECHAT_SENDER_ID
    return await gateway_link.call_tool(name, arguments)

call_existing_tool = mcp_server.request_handlers[types.CallToolRequest]


async def dispatch_tool(rpc: types.CallToolRequest):
    name = rpc.params.name
    if name not in TASK_TOOLS:
        return await call_existing_tool(rpc)

    # The transport keeps the ASGI Request in the SDK's per-request context.
    # Only the validated OAuth client identity is passed to the mailbox.
    request = mcp_server.request_context.request
    client_id = getattr(request.state, "task_mailbox_client_id", None) if request else None
    try:
        if not client_id:
            raise TaskMailboxError("An authenticated OAuth client is required.")
        data = await asyncio.to_thread(task_mailbox.call, name, rpc.params.arguments or {}, client_id)
    except TaskMailboxError as error:
        message = str(error)
    except Exception as error:
        log.error("task mailbox: %s failed (%s)", name, type(error).__name__)
        message = "Task mailbox storage error. Try again."
    else:
        return types.ServerResult(types.CallToolResult(
            content=[types.TextContent(type="text", text=json.dumps(data, ensure_ascii=False))],
            structuredContent=data,
        ))
    return types.ServerResult(types.CallToolResult(
        content=[types.TextContent(type="text", text=message)], isError=True,
    ))


# Preserve the SDK's original validation and routing for the existing tools.
# Mailbox validation returns fixed messages and never echoes raw input.
mcp_server.request_handlers[types.CallToolRequest] = dispatch_tool

session_manager = StreamableHTTPSessionManager(
    app=mcp_server,
    event_store=None,
    json_response=True,
    stateless=True,
    # Bearer auth below is the security boundary; the process binds
    # localhost only and any future exposure terminates at a proxy/funnel.
    security_settings=TransportSecuritySettings(
        enable_dns_rebinding_protection=False),
    # 8 MiB transport headroom so a full 5 MiB html payload (plus JSON
    # envelope/escaping) reaches the publish_html handler, whose own
    # 5 MB check produces the proper tool error. The SDK default of
    # 4 MiB would 413 legitimate under-cap pages.
    max_request_body_size=8 * 1024 * 1024,
)

@asynccontextmanager
async def lifespan(app):
    async with session_manager.run():
        log.info("bridge up: issuer=%s gateway=%s", ISSUER, GATEWAY_SSE)
        await gateway_link.connect_warm()
        try:
            yield
        finally:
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
    if scope["type"] == "http" and (
            scope["path"] == "/mcp" or scope["path"].startswith("/mcp/")):
        headers = {k.decode().lower(): v.decode()
                   for k, v in scope.get("headers", [])}
        auth = headers.get("authorization", "")
        token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
        rec = store.get_token("access_tokens", token) if token else None
        if rec is None:
            log.warning("mcp: rejected unauthenticated request path=%s", scope["path"])
            await _send_json(send, 401, {"error": "invalid_token"}, extra_headers=[
                (b"www-authenticate",
                 f'Bearer resource_metadata="{ISSUER}/.well-known/oauth-protected-resource"'.encode())])
            return
        scope = {**scope, "state": {**scope.get("state", {}), "task_mailbox_client_id": rec["client_id"]}}
        await session_manager.handle_request(scope, receive, send)
        return
    await oauth_app(scope, receive, send)

if __name__ == "__main__":
    uvicorn.run(app, host=HOST, port=PORT, log_level="info")
