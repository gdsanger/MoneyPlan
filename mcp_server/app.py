"""
Builds the MCP ASGI app that is mounted at /mcp inside the shared ASGI
application (see config/asgi.py).
"""
from .auth import OAuthBearerMiddleware
from .server import mcp


def build_mcp_asgi_app():
    return OAuthBearerMiddleware(mcp.streamable_http_app())
