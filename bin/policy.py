"""Public endpoint and single-owner OAuth policies."""
import ipaddress
import os
import time
from collections import OrderedDict
from urllib.parse import urlsplit

from starlette.datastructures import Headers
from starlette.responses import Response

# Preserve grants issued before 1.2. New clients may request narrower scopes.
SCOPES = ["wechat", "tasks", "pages", "messages"]
DEFAULT_SCOPE = "wechat"


def permissions(scope):
    values = set(scope.split())
    if not values or values.difference(SCOPES):
        return set()
    if DEFAULT_SCOPE in values:
        return set(SCOPES[1:])
    return values


def valid_redirect(uri):
    if not isinstance(uri, str) or len(uri) > 2048 or "#" in uri or "\\" in uri:
        return False
    if any(ord(c) <= 32 or ord(c) == 127 for c in uri):
        return False
    try:
        parts = urlsplit(uri)
        if not parts.hostname or parts.username is not None or parts.port == 0:
            return False
        if parts.scheme == "https":
            return True
        return parts.scheme == "http" and parts.hostname in {"127.0.0.1", "::1", "localhost"}
    except ValueError:
        return False


def origin(value):
    value = value.rstrip("/")
    if not valid_redirect(value) or urlsplit(value).path or "?" in value:
        raise ValueError("Configure an HTTPS origin or HTTP loopback URL")
    return value


class RateLimit:
    def __init__(self, maximum, period):
        self.maximum = maximum
        self.period = period
        self.entries = OrderedDict()

    def exceeded(self, key):
        now = time.monotonic()
        start, count = self.entries.pop(key, (now, 0))
        if now - start >= self.period:
            start, count = now, 0
        self.entries[key] = (start, count + 1)
        if len(self.entries) > 4096:
            self.entries.popitem(last=False)
        return count >= self.maximum


class Boundary:
    def __init__(self, issuer, pages, port):
        self.hosts = [urlsplit(issuer).netloc, f"127.0.0.1:{port}", f"localhost:{port}"]
        self.page_host = urlsplit(pages).netloc if pages != issuer else None
        self.origins = [issuer] + [origin(item.strip()) for item in
                                   os.getenv("BRIDGE_ORIGINS", "").split(",") if item.strip()]
        self.issuer = issuer
        self.registration = RateLimit(20, 600)
        self.registration_total = RateLimit(120, 600)
        self.trust_cf = os.getenv("BRIDGE_CLOUDFLARE") == "1"

    def check(self, scope):
        headers = Headers(scope=scope)
        host = headers.get("host", "").lower()
        path = scope["path"]
        if len(headers.getlist("host")) != 1:
            return Response(status_code=400)
        if self.page_host and host == self.page_host:
            if not path.startswith("/p/") or scope["method"] not in ("GET", "HEAD"):
                return Response(status_code=404)
        elif host not in self.hosts:
            return Response(status_code=421)
        if path == "/mcp" or path.startswith("/mcp/") or (path == "/authorize" and scope["method"] == "POST"):
            origins = headers.getlist("origin")
            allowed = [self.issuer, "null"] if path == "/authorize" else self.origins
            if origins and (len(origins) != 1 or origins[0] not in allowed):
                return Response(status_code=403)
        if self.trust_cf and scope.get("client") and scope["client"][0] in ("127.0.0.1", "::1"):
            address = headers.get("cf-connecting-ip")
            if address:
                try:
                    scope["client"] = (str(ipaddress.ip_address(address)), 0)
                except ValueError:
                    return Response(status_code=400)
        if path == "/register" and scope["method"] == "POST":
            ip = scope["client"][0] if scope.get("client") else "unknown"
            if self.registration.exceeded(ip) or self.registration_total.exceeded("all"):
                return Response(status_code=429, headers={"Retry-After": "600"})


async def oauth_request(app, scope, receive, send):
    if scope["method"] == "POST":
        body = bytearray()
        while True:
            chunk = await receive()
            if chunk["type"] == "http.disconnect":
                return
            if len(body) + len(chunk.get("body", b"")) > 65536:
                return await Response(status_code=413)(scope, receive, send)
            body.extend(chunk.get("body", b""))
            if not chunk.get("more_body"):
                break

        async def replay():
            return {"type": "http.request", "body": bytes(body), "more_body": False}

        receive = replay

    async def private_send(message):
        if message["type"] == "http.response.start":
            message["headers"].extend([
                (b"cache-control", b"no-store"),
                (b"referrer-policy", b"no-referrer"),
                (b"content-security-policy", b"default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'"),
                (b"x-content-type-options", b"nosniff"),
            ])
        await send(message)

    await app(scope, receive, private_send)
