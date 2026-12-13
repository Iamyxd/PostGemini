"""Isolated OAuth and MCP integration checks. No live account or network required."""
import asyncio
import os
import secrets
import sys
import tempfile
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bin"))


async def check(directory):
    base = "https://mcp.example.org"
    pages = "https://page.example.org"
    callback = "http://127.0.0.1:9090/callback"
    owner = secrets.token_urlsafe(20)
    os.environ.update(BRIDGE_DIR=directory, BRIDGE_STATE_DIR=directory, BRIDGE_ISSUER=base,
                      BRIDGE_PAGES=pages, GATEWAY_SSE="http://127.0.0.1:1/sse",
                      WECHAT_SENDER_ID="", BRIDGE_ORIGINS="", BRIDGE_CLOUDFLARE="0")
    Path(directory, "owner-code").write_text(owner)
    import bridge

    async with bridge.lifespan(bridge.oauth_app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=bridge.app), base_url=base) as client:
        assert (await client.get("/mcp")).status_code == 401
        assert (await client.get("/mcp", headers={"Origin": pages})).status_code == 403
        assert (await client.get(pages + "/authorize")).status_code == 404
        assert (await client.post("/register", content=b" " * 65537)).status_code == 413
        assert (await client.post("/register", json={"redirect_uris": ["http://example.org/"]})).status_code == 400

        async def login(scope):
            response = await client.post("/register", json={
                "redirect_uris": [callback], "token_endpoint_auth_method": "none", "scope": scope})
            assert response.status_code == 201
            cid = response.json()["client_id"]
            verifier = secrets.token_urlsafe(48)
            params = dict(client_id=cid, redirect_uri=callback, response_type="code",
                          code_challenge=bridge._b64url_sha256(verifier), code_challenge_method="S256")
            assert (await client.get("/authorize", params=params)).status_code == 200
            assert (await client.get("/authorize", params=dict(params, resource=pages))).status_code == 400
            consent = await client.post("/authorize", data=dict(params, owner_code=owner))
            assert consent.status_code == 302
            code = parse_qs(urlsplit(consent.headers["location"]).query)["code"][0]
            grant = dict(client_id=cid, code=code, code_verifier=verifier, grant_type="authorization_code",
                         redirect_uri=callback, resource=base + "/mcp")
            wrong = dict(grant, code_verifier=secrets.token_urlsafe(48))
            assert (await client.post("/token", data=wrong)).status_code == 400
            response = await client.post("/token", data=grant)
            assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
            assert (await client.post("/token", data=grant)).status_code == 400
            refresh = dict(client_id=cid, grant_type="refresh_token", refresh_token=response.json()["refresh_token"])
            response = await client.post("/token", data=refresh)
            assert response.status_code == 200
            assert (await client.post("/token", data=refresh)).status_code == 400
            return cid, response.json()["access_token"]

        cid, token = await login("wechat")
        second, restricted = await login("tasks")
        await client.post("/revoke", data={"client_id": second, "token": token})

        async def rpc(auth, name=None, **args):
            req = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
            if name:
                req.update(method="tools/call", params=dict(name=name, arguments=args))
            response = await client.post("/mcp", json=req, headers={
                "Authorization": "Bearer " + auth, "Accept": "application/json, text/event-stream"})
            assert response.status_code == 200
            return response.json()["result"]

        assert len((await rpc(token))["tools"]) == 7
        assert len((await rpc(restricted))["tools"]) == 6
        assert (await rpc(restricted, "publish_html", html="example"))["isError"]
        for name in ("wechat_send_file", "wechat_typing", "wechat_reply"):
            assert (await rpc(token, name, text="test"))["isError"]
        task = (await rpc(token, "publish_task", title="test", content="example"))["structuredContent"]
        tid = task["task_id"]
        assert (await rpc(token, "list_tasks"))["structuredContent"]["tasks"][0]["id"] == tid
        assert not (await rpc(restricted, "claim_task", task_id=tid, by="worker"))["isError"]
        assert (await rpc(token, "claim_task", task_id=tid, by="second"))["isError"]
        await rpc(token, "ask_question", task_id=tid, by="agent", question="ready?")
        result = dict(task_id=tid, filename="a.md", content="answer", note="done")
        assert (await rpc(token, "submit_result", **result))["isError"]
        assert (await rpc(restricted, "submit_result", **dict(result, filename="../a")))["isError"]
        assert not (await rpc(restricted, "submit_result", **result))["isError"]
        result = (await rpc(token, "get_result", task_id=tid))["structuredContent"]
        assert result["status"] == "done" and "ready?" in result["questions"]
        assert len(result["files"]) == 2 and "submit_result" in result["history"]
        url = (await rpc(token, "publish_html", html="<p>test</p>"))["content"][0]["text"]
        assert url.startswith(pages + "/p/") and len(url.split("/")[-1]) == 14
        assert (await client.get(url.replace(pages, base))).headers["location"] == url
        page = await client.get(url)
        assert page.text == "<p>test</p>" and "no-transform" in page.headers["cache-control"]
        await client.post("/revoke", data={"client_id": cid, "token": token})
        assert (await client.get("/mcp", headers={"Authorization": "Bearer " + token})).status_code == 401
        assert not bridge.gateway_link.connected
        print("PASS OAuth, scopes, offline discovery, task workflow, page isolation, revocation")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as runtime:
        asyncio.run(check(runtime))
