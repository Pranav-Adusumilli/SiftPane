"""Bound intake bytes before JSON, multipart or webhook verification reads the body."""

from fastapi import HTTPException
from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send


class IntakeSizeLimit:
    limit = 2_000_000
    paths = ("/intake", "/webhooks/github", "/webhooks/email")

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        if scope["type"] != "http" or not scope["path"].rstrip("/").endswith(self.paths):
            return await self.app(scope, receive, send)

        length = Headers(scope=scope).get("content-length", "")
        if (
            length.isascii()
            and length.isdecimal()
            and (len(length) > 9 or int(length) > self.limit)
        ):
            response = JSONResponse({"detail": "Webhook exceeds 2 MB"}, status_code=413)
            return await response(scope, receive, send)

        remaining = self.limit

        async def bounded_receive():
            nonlocal remaining
            message = await receive()
            remaining -= len(message.get("body", b""))
            if remaining < 0:
                raise HTTPException(status_code=413, detail="Webhook exceeds 2 MB")
            return message

        await self.app(scope, bounded_receive, send)
