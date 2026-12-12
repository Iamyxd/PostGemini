# Persistent MCP client session to the gateway gemini endpoint.
# The gateway keeps a single transport per endpoint and its session
# teardown is fragile (aborted sessions can wedge the endpoint until
# the gateway restarts), so: connect once, serialize, reconnect on failure.
import asyncio

from mcp import ClientSession
from mcp.client.sse import sse_client


class GatewayLink:
    def __init__(self, url, log):
        self._url = url
        self._log = log
        self._lock = asyncio.Lock()
        self._session = None
        self._sse_cm = None
        self._sess_cm = None

    async def _connect(self):
        self._sse_cm = sse_client(self._url)
        read, write = await self._sse_cm.__aenter__()
        self._sess_cm = ClientSession(read, write)
        self._session = await self._sess_cm.__aenter__()
        await self._session.initialize()
        self._log.info("gateway link: connected to %s", self._url)

    async def _reset(self):
        self._session = None
        for cm in (self._sess_cm, self._sse_cm):
            if cm is not None:
                try:
                    await cm.__aexit__(None, None, None)
                except Exception:
                    pass
        self._sess_cm = None
        self._sse_cm = None

    async def _ensure(self):
        if self._session is None:
            await self._connect()
        return self._session

    async def connect_warm(self):
        async with self._lock:
            try:
                await self._ensure()
            except Exception:
                self._log.warning("gateway link: warm connect failed; retry on first use", exc_info=True)
                await self._reset()

    async def list_tools(self):
        async with self._lock:
            last = None
            for attempt in (1, 2):
                try:
                    session = await self._ensure()
                    result = await asyncio.wait_for(session.list_tools(), 30)
                    return result.tools
                except Exception as exc:
                    last = exc
                    self._log.warning("gateway link: list_tools failed (attempt %d)", attempt, exc_info=True)
                    await self._reset()
            raise RuntimeError("gateway unreachable") from last

    async def call_tool(self, name, arguments):
        async with self._lock:
            last = None
            for attempt in (1, 2):
                try:
                    session = await self._ensure()
                    result = await asyncio.wait_for(session.call_tool(name, arguments or {}), 30)
                    return result.content
                except Exception as exc:
                    last = exc
                    self._log.warning("gateway link: call_tool %s failed (attempt %d)", name, attempt, exc_info=True)
                    await self._reset()
            raise RuntimeError("gateway unreachable") from last

    async def close(self):
        async with self._lock:
            await self._reset()
