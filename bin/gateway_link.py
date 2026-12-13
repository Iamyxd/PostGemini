"""One task owns the SSE contexts, including reconnects and shutdown."""
import asyncio

from mcp import ClientSession, types
from mcp.client.sse import sse_client


class GatewayLink:
    def __init__(self, url, log):
        self._url = url
        self._log = log
        self._worker = None
        self._queue = asyncio.Queue(maxsize=8)
        self.connected = False
        self.tools = []

    def start(self):
        self._worker = asyncio.create_task(self._run(), name="wechat-gateway")

    async def _discover(self, session):
        result = await asyncio.wait_for(session.list_tools(), 10)
        tools = []
        for tool in result.tools:
            if tool.name == "wechat_reply":
                tools.append(tool)
            elif tool.name in ("wechat_send_file", "wechat_typing"):
                tools.append(tool.model_copy(update={
                    "description": "Unavailable in this gateway version. Do not call."
                }))
        self.tools = tools
        self.connected = True

    async def _serve(self, session):
        await asyncio.wait_for(session.initialize(), 10)
        await self._discover(session)
        self._log.info("WeChat gateway connected")
        while True:
            try:
                arguments, future = await asyncio.wait_for(self._queue.get(), 60)
            except asyncio.TimeoutError:
                await self._discover(session)
                continue
            if future.done():
                continue
            try:
                # A lost reply does not imply a failed delivery. Never retry a send.
                result = await asyncio.wait_for(session.call_tool("wechat_reply", arguments), 30)
                if not future.done():
                    future.set_result(result)
            finally:
                if not future.done():
                    future.set_result(None)

    def _disconnect(self):
        self.connected = False
        while not self._queue.empty():
            _, future = self._queue.get_nowait()
            if not future.done():
                future.set_result(None)

    async def _run(self):
        delay = 1
        while True:
            try:
                async with sse_client(self._url) as streams:
                    async with ClientSession(*streams) as session:
                        await self._serve(session)
            except Exception as exc:
                self._log.warning("WeChat gateway disconnected (%s)", type(exc).__name__)
            finally:
                if self.connected:
                    delay = 1
                self._disconnect()
            await asyncio.sleep(delay)
            delay = min(delay * 2, 30)

    async def reply(self, arguments):
        if not self.connected or self._queue.full():
            raise ValueError("WeChat gateway unavailable or busy. Message not queued.")
        future = asyncio.get_running_loop().create_future()
        self._queue.put_nowait((arguments, future))
        try:
            result = await asyncio.wait_for(future, 35)
        except asyncio.TimeoutError:
            result = None
        if result is None or result.isError:
            raise ValueError("WeChat delivery unconfirmed. Check WeChat before retrying.")
        return types.CallToolResult(content=result.content)

    async def close(self):
        if self._worker:
            self._worker.cancel()
            await asyncio.gather(self._worker, return_exceptions=True)
