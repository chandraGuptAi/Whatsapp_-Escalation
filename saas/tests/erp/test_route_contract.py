"""Every original ERP endpoint must survive the package relocation."""
import json
from dataclasses import replace
from pathlib import Path

from app.main import build_app
from app.core.erp.settings import Settings


def test_all_original_erp_routes_are_preserved(tmp_path):
    settings = replace(Settings(), database_url="", sqlite_path=str(tmp_path / "erp.db"),
                       whatsapp_autostart=False, scheduler_enabled=False)
    app = build_app(settings, service_token="test-only")
    module = next(route.app for route in app.routes if getattr(route, "path", None) == "/api/escalation")
    expected = {tuple(row) for row in json.loads(Path(__file__).with_name("route_contract.json").read_text())}
    actual = {(method.upper(), "/api/escalation" + path)
              for path, operations in module.openapi()["paths"].items()
              for method in operations if method in {"get", "post", "put", "patch", "delete"}}
    try:
        assert expected <= actual
        assert len(expected) == 76
    finally:
        module.state.runtimes.close()
