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
    os.environ.update(BRIDGE_ADMIN="https://admin.example.org", BRIDGE_DIR=directory, BRIDGE_STATE_DIR=directory, BRIDGE_ISSUER=base,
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

        assert len((await rpc(token))["tools"]) == 19
        assert len((await rpc(restricted))["tools"]) == 18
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
        async def call(auth, name, **args):
            response = await rpc(auth, name, task_id=job, **args)
            assert not response["isError"], (name, response["content"])
            return response["structuredContent"]

        job = (await rpc(token, "publish_task", title="review", content="ready?", attachment_count=1))["structuredContent"]["id"]
        assert (await rpc(restricted, "claim_task", task_id=job, by="early"))["isError"]
        assert (await rpc(restricted, "upload_attachment", task_id=job, filename="file", content="blocked"))["isError"]
        assert (await rpc(token, "upload_attachment", task_id=job, filename="../bad", content="blocked"))["isError"]
        await call(token, "upload_attachment", filename="source.md", content="你好🌞")
        assert (await call(restricted, "list_attachments"))["ready"]
        assert (await call(restricted, "read_attachment", filename="source.md"))["content"] == "你好🌞"
        claims = await asyncio.gather(*[rpc(restricted, "claim_task", task_id=job, by="tester") for _ in range(3)])
        assert sum(not r["isError"] for r in claims)==1
        progress = await call(restricted, "update_progress", progress="working", percent=35)
        assert progress["percent"]==35
        waiting = asyncio.create_task(call(token, "wait_for_task", after=progress["cursor"], timeout=3))
        await asyncio.sleep(.1)
        q = await call(restricted, "ask_question", by="worker", question="what?")
        changes = await waiting
        assert changes["events"][0]["question_id"] == q["question_id"] and changes["phase"]=="waiting_input"
        assert (await call(token, "wait_for_task", after=q["cursor"], timeout=0))["timed_out"]
        await call(token, "answer_question", question_id=q["question_id"], answer="ok")
        assert (await call(restricted, "get_task_status"))["phase"]=="working"
        assert (await call(restricted, "submit_result", filename="a", content="1🌞字", final=False))["status"]=="claimed"
        assert (await call(restricted, "submit_result", filename="b", content="hello", final=True))["status"]=="done"
        await call(token, "request_revision", feedback="please revise")
        assert not (await call(token, "list_result_files"))["files"]
        assert len((await call(token, "list_result_files", version=1))["files"])==2
        chunk = await call(token, "read_result_file", filename="a", limit=2, version=1)
        assert chunk["content"]=="1🌞" and chunk["next_offset"]==2
        assert (await call(token, "read_result_file", filename="a", offset=2, version=1, etag=chunk["etag"]))["content"]=="字"
        await call(restricted, "submit_result",filename="a",content="second",final=False)
        await call(restricted, "release_task")
        assert (await rpc(restricted,"submit_result",task_id=job,filename="a",content="stale"))["isError"]
        await call(token, "cancel_task",reason="end")
        assert (await call(token, "get_task_status"))["status"]=="cancelled"
        assert (await rpc(restricted,"claim_task",task_id=job,by="retry"))["isError"]
        print("PASS attachments, concurrent claim, progress, event replay, Q&A, final, versions, Unicode, release, cancel")
        admin = "https://admin.example.org"
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=bridge.app),base_url=admin) as ui:
            assert (await ui.get("/")).status_code==200
            assert (await ui.get("/api/overview",headers={"Authorization":"Bearer "+token})).status_code==401
            assert (await ui.post("/api/login",json={"code":owner})).status_code==403
            ui.headers["Origin"]=admin
            assert (await ui.post("/api/login",json={"code":owner})).status_code==200
            overview=(await ui.get("/api/overview")).json()
            assert len(overview["tasks"])==2 and len(overview["clients"])==2
            assert (await ui.get("/api/task",params={"id":job})).json()["versions"]["1"]
            assert (await ui.get("/api/file",params={"task_id":job,"version":1,"filename":"a","download":"1"})).text=="1🌞字"
            assert (await ui.get("/api/file",params={"task_id":job,"filename":"../meta.json"})).status_code==409
            slug=overview["pages"][0]["slug"]
            for disabled in [True, False]:
                assert (await ui.post("/api/action",json=dict(op="page",slug=slug,disabled=disabled))).status_code==200
                assert (await client.get(url)).status_code==(404 if disabled else 200)
            await ui.post("/api/action",json=dict(op="alerts",events=["done"]))
            bridge.control.enqueue("done",job,1)
            bridge.control.enqueue("done",job,1)
            assert (await ui.get("/api/overview")).json()["queued"]==1
            new=(await ui.post("/api/action",json=dict(op="publish_task",title="admin",content="ok"))).json()
            key=bridge._hash(second)[:12]
            assert (await ui.post("/api/action",json=dict(op="assign",task_id=new["id"],client=key,role="claimant"))).status_code==200
            assert not (await rpc(restricted,"submit_result",task_id=new["id"],filename="result",content="ok"))["isError"]
            assert (await ui.post("/api/action",json=dict(op="revoke",client=key))).status_code==200
            assert (await client.get("/mcp", headers={"Authorization": "Bearer " + restricted})).status_code==401
            assert (await ui.post("/api/logout",json={})).status_code==200
            assert (await ui.get("/api/overview")).status_code==401
        assert (await client.get("/api/overview")).status_code==404
        print("PASS dashboard auth, pages, files, alerts, owner assignment, revocation, logout")
        await client.post("/revoke", data={"client_id": cid, "token": token})
        assert (await client.get("/mcp", headers={"Authorization": "Bearer " + token})).status_code == 401
        assert not bridge.gateway_link.connected
        print("PASS OAuth, scopes, offline discovery, task workflow, page isolation, revocation")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as runtime:
        asyncio.run(check(runtime))
