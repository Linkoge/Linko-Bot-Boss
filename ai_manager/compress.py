"""Gzip for complete text answers (HTML, JS, CSS, JSON) of a client that accepts it.

Only an answer that arrives whole in one piece is touched. Event streams, audio, file downloads, partial content and
answers with an ETag pass through unchanged, piece by piece as they are sent."""
import asyncio
import gzip

from starlette.datastructures import Headers, MutableHeaders

TYPES = {"text/html", "text/css", "text/javascript", "application/javascript", "application/json"}
MIN_BYTES = 1024  # below this it saves no packet; it also keeps the small answers that carry the CSRF token as they are
SKIP = ("content-encoding", "content-disposition", "content-range", "etag")


def accepts_gzip(header: str) -> bool:
    for item in header.lower().split(","):
        name, _, options = item.partition(";")
        if name.strip() == "gzip":
            weight = options.replace(" ", "").removeprefix("q=")
            return not weight or weight.strip("0.") != ""
    return False


class Compress:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        accepted = accepts_gzip(Headers(scope=scope).get("accept-encoding", ""))
        held = None

        async def forward(message):
            nonlocal held
            if message["type"] == "http.response.start":
                headers = MutableHeaders(raw=message["headers"])
                if (headers.get("content-type", "").split(";")[0].strip().lower() in TYPES
                        and not any(name in headers for name in SKIP)):
                    held = message  # until its first piece shows whether it is whole
                    return
            elif held:
                start, held = held, None
                body = message.get("body", b"")
                if not message.get("more_body") and len(body) >= MIN_BYTES:
                    headers = MutableHeaders(scope=start)
                    headers.add_vary_header("Accept-Encoding")
                    if accepted:
                        body = await asyncio.to_thread(gzip.compress, body, 5)
                        headers["Content-Encoding"] = "gzip"
                        headers["Content-Length"] = str(len(body))
                        message = {**message, "body": body}
                await send(start)
            await send(message)

        await self.app(scope, receive, forward)
