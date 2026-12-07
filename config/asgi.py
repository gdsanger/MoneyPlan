"""
ASGI config for MoneyPlan project.

It exposes the ASGI callable as a module-level variable named ``application``.
One process serves both the Django web app and the MCP endpoint at ``/mcp``:
a small router sends ``/mcp`` and ``/mcp/...`` to the MCP app and everything
else to Django.

Production: gunicorn config.asgi:application -k uvicorn_worker.UvicornWorker
"""

import os

from django.core.asgi import get_asgi_application

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')

django_asgi_app = get_asgi_application()

from mcp_server.app import build_mcp_asgi_app  # noqa: E402  (needs Django set up)

MCP_PATH = '/mcp'


def _is_mcp_path(path):
    return path == MCP_PATH or path.startswith(MCP_PATH + '/')


class ProtocolRouter:
    def __init__(self, django_app, mcp_app):
        self.django_app = django_app
        self.mcp_app = mcp_app

    async def __call__(self, scope, receive, send):
        if scope['type'] == 'lifespan':
            # Only the MCP app needs a lifespan (FastMCP session manager).
            await self.mcp_app(scope, receive, send)
        elif scope['type'] == 'http' and _is_mcp_path(scope['path']):
            if scope['path'] != MCP_PATH:
                # Starlette would 307-redirect /mcp/ to /mcp; normalise instead.
                scope = dict(scope, path=MCP_PATH, raw_path=MCP_PATH.encode())
            await self.mcp_app(scope, receive, send)
        else:
            await self.django_app(scope, receive, send)


application = ProtocolRouter(django_asgi_app, build_mcp_asgi_app())
