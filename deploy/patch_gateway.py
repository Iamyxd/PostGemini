"""Adapt wechat-clawbot 0.4.0's two SSE routes to Starlette's ASGI interface.

Run using the gateway virtualenv's Python. Back up the package first.
"""
import hashlib
import os
from pathlib import Path
from importlib.util import find_spec

path = Path(find_spec("wechat_clawbot").origin).parent / "gateway/channels/mcp_channel.py"
source = path.read_text()
if "class _TransportEndpoint:" in source:
    raise SystemExit(0)
if hashlib.sha256(source.encode()).hexdigest() != "4f6ec7442faa3c557103e473ce11be5493fb46b7b61fac578d2ec9a0d815fcfe":
    raise SystemExit("Unexpected gateway source. Review the installed SSE adapter first.")

adapter = '''
class _TransportEndpoint:
    """The transport normally writes directly to send. Only send explicit errors here."""
    def __init__(self, handler):
        self.handler = handler

    async def __call__(self, scope, receive, send):
        from starlette.requests import Request

        response = await self.handler(Request(scope, receive, send))
        if response is not None:
            await response(scope, receive, send)


'''
source = source.replace("class MCPChannel:", adapter + "class MCPChannel:")
for method in ("_handle_sse", "_handle_messages"):
    source = source.replace(f"self.{method},", f"_TransportEndpoint(self.{method}),")
# A retiring connection must not tear down the replacement transport.
source = source.replace("finally:\n                self._write_streams.pop",
                        "finally:\n                if self._transports.get(endpoint_id) is transport:\n                    self._write_streams.pop")
start = source.index("                self._transports.pop(endpoint_id, None)")
end = source.index("\n\n", start)
source = source[:start] + "\n".join("    " + line for line in source[start:end].splitlines()) + source[end:]
compile(source, str(path), "exec")
temporary = path.with_suffix(".py.new")
temporary.write_text(source)
temporary.chmod(path.stat().st_mode & 0o777)
os.replace(temporary, path)
