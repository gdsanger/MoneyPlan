"""
Builds the MCP ASGI app that is mounted at /mcp inside the shared ASGI
application (see config/asgi.py).
"""
from .auth import TokenAuthMiddleware
from .server import mcp


def build_mcp_asgi_app():
    return TokenAuthMiddleware(mcp.streamable_http_app())
