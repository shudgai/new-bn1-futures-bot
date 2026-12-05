"""Same-origin protection for state-changing dashboard operations."""

from __future__ import annotations

from urllib.parse import urlsplit

from fastapi import HTTPException, Request


def require_dashboard_control_origin(request: Request) -> None:
    """Reject browser cross-origin writes without requiring a dashboard password."""
    origin = request.headers.get("origin", "")
    host = request.headers.get("host", "")
    if origin and (not host or urlsplit(origin).netloc.casefold() != host.casefold()):
        raise HTTPException(status_code=403, detail="操作來源驗證失敗")

    fetch_site = request.headers.get("sec-fetch-site", "").casefold()
    if fetch_site in {"cross-site", "same-site"}:
        raise HTTPException(status_code=403, detail="操作來源驗證失敗")
