"""Owner-configured install metadata and the share target's browser entry points."""
import hashlib
import json
from html import escape

from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from . import share_inbox

SHARE_TARGET = "/share-target"


def register(app, settings, static, pages, assets):
    manifest = json.loads((static / "manifest.webmanifest").read_text())
    if settings.pwa_name:
        manifest["name"] = settings.pwa_name
        manifest["short_name"] = settings.pwa_name
    if settings.pwa_short_name:
        manifest["short_name"] = settings.pwa_short_name

    icons = {}
    if settings.pwa_icon_dir:
        for icon in manifest["icons"]:
            name = icon["src"].rsplit("/", 1)[1]
            data = (settings.pwa_icon_dir / name).read_bytes()
            width, height = (int(n) for n in icon["sizes"].split("x"))
            if (data[:8] != b"\x89PNG\r\n\x1a\n" or data[12:16] != b"IHDR"
                    or data[16:24] != width.to_bytes(4, "big") + height.to_bytes(4, "big")):
                raise ValueError(f"AI_MANAGER_PWA_ICON_DIR must provide {name} as a {icon['sizes']} PNG")
            digest = hashlib.sha256(data).hexdigest()
            icon["src"] = f"/pwa-icons/{digest}/{name}"
            icons[digest, name] = data

    @app.get("/manifest.webmanifest")
    def pwa_manifest():
        return JSONResponse(manifest, media_type="application/manifest+json")

    @app.get("/pwa-icons/{digest}/{name}")
    def pwa_icon(digest: str, name: str):
        data = icons.get((digest, name))
        if data is None:
            return Response(status_code=404)
        return Response(data, media_type="image/png", headers={"Cache-Control": "public, max-age=31536000, immutable"})

    share_page = (pages["share.html"]
                  .replace("{{pwa_icon}}", manifest["icons"][0]["src"])
                  .replace("{{chunk_bytes}}", str(share_inbox.CHUNK_BYTES))
                  .replace("{{pwa_name}}", escape(manifest["name"])))

    @app.get("/share")
    def share_page_get():
        return HTMLResponse(share_page)

    @app.post(SHARE_TARGET)
    def share_target_without_worker():
        # The worker normally consumes this navigation locally. The server never reads the multipart body.
        return RedirectResponse("/share?error=worker", status_code=303)

    scripts = {name: f"/static/assets/{digest}/{name}" for digest, name in assets
               if name in {"share-store.js", "share-worker.js"}}
    limits = json.dumps({
        "fileBytes": share_inbox.MAX_FILE_BYTES, "batchBytes": share_inbox.MAX_BATCH_BYTES,
        "batchFiles": share_inbox.MAX_BATCH_FILES, "localBytes": share_inbox.MAX_INBOX_BYTES,
        "pendingBatches": share_inbox.MAX_PENDING, "retainedBatches": share_inbox.MAX_BATCHES,
    })
    worker = (
        f'const shareLimits = {limits};\n'
        f'importScripts({json.dumps(scripts["share-store.js"])}, {json.dumps(scripts["share-worker.js"])});\n'
    )

    @app.get("/share-worker.js")
    def share_worker():
        return Response(worker, media_type="text/javascript")
