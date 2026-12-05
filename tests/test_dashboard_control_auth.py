from types import SimpleNamespace

import pytest
from fastapi import HTTPException


def _request(headers):
    return SimpleNamespace(headers=headers)


def test_dashboard_control_accepts_same_origin_without_password():
    from core.services.dashboard_control_auth import require_dashboard_control_origin

    assert require_dashboard_control_origin(
        _request({"host": "dashboard.example:8006", "origin": "https://dashboard.example:8006"}),
    ) is None


def test_dashboard_control_rejects_cross_origin_writes():
    from core.services.dashboard_control_auth import require_dashboard_control_origin

    with pytest.raises(HTTPException) as cross_origin:
        require_dashboard_control_origin(
            _request({"host": "localhost", "origin": "https://attacker.example"}),
        )
    assert cross_origin.value.status_code == 403

    with pytest.raises(HTTPException) as fetch_site:
        require_dashboard_control_origin(
            _request({"host": "localhost", "sec-fetch-site": "cross-site"}),
        )
    assert fetch_site.value.status_code == 403


def test_dashboard_write_routes_use_origin_guard_without_password_dependency():
    from core.services.dashboard_control_auth import require_dashboard_control_origin
    from services.api import app

    paths = {
        "/api/ai-trade-analysis", "/api/restart", "/api/toggle",
        "/api/manual_close", "/api/reset_account",
    }
    routes = {
        route.path: route
        for route in app.routes
        if getattr(route, "path", None) in paths
    }
    assert set(routes) == paths
    for route in routes.values():
        assert any(
            dependency.call is require_dashboard_control_origin
            for dependency in route.dependant.dependencies
        )


def test_dashboard_ui_does_not_prompt_for_or_send_a_password():
    from pathlib import Path

    html = Path(__file__).resolve().parents[1].joinpath("web", "index.html").read_text()
    assert "dashboardControlPassword" not in html
    assert "X-Dashboard-Control-Password" not in html
    assert "輸入看板操作密碼" not in html
