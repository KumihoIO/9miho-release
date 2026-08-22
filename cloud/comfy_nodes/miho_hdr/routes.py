"""Local-only cleanup route for exact 9miho-owned ComfyUI history files."""

from __future__ import annotations

from pathlib import Path

import folder_paths
from aiohttp import web

from .archive_utils import delete_owned_history_files


OWNED_HISTORY_DELETE_ROUTE = "/miho/v1/owned-history-files"
_LOOPBACK = {"127.0.0.1", "::1"}


async def delete_owned_history(request):
    peer = request.transport.get_extra_info("peername") if request.transport else None
    if peer and str(peer[0]) not in _LOOPBACK:
        return web.json_response({"error": "loopback requests only"}, status=403)
    try:
        payload = await request.json()
        entries = payload.get("files") if isinstance(payload, dict) else None
        deleted = delete_owned_history_files(
            Path(folder_paths.get_output_directory()), entries
        )
    except (OSError, ValueError, web.HTTPException) as exc:
        return web.json_response({"error": str(exc)}, status=400)
    return web.json_response({"deleted": deleted})


def register_cleanup_route() -> bool:
    """Register after PromptServer exists; boot probes may import without one."""

    try:
        from server import PromptServer
    except ImportError:
        return False
    prompt_server = getattr(PromptServer, "instance", None)
    if prompt_server is None:
        return False
    prompt_server.routes.delete(OWNED_HISTORY_DELETE_ROUTE)(delete_owned_history)
    return True
