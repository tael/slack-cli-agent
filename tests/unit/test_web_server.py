from __future__ import annotations

import json
from collections.abc import Mapping
from http.client import HTTPConnection
from pathlib import Path
from urllib.parse import quote

import pytest

from slack_cli_agent.web.api import TOKEN_HEADER, ApiRouter
from slack_cli_agent.web.server import TOKEN_PLACEHOLDER, WebServer


class FakeProfiles:
    def names(self) -> list[str]:
        return ["examplebot"]

    def read(self, name: str) -> dict[str, object]:
        return {"name": name}

    def save(self, name: str, data: Mapping[str, object]) -> list[str]:
        return []


class CountingMetrics:
    def __init__(self) -> None:
        self.calls = 0

    def collect(self, days: int) -> dict[str, object]:
        self.calls += 1
        return {"days": days, "calls": self.calls}


class _EmptyRoster:
    def rows(self) -> list[dict[str, object]]:
        return []


def make_router(metrics: CountingMetrics | None = None) -> ApiRouter:
    metrics = metrics if metrics is not None else CountingMetrics()
    return ApiRouter(
        profiles=FakeProfiles(),
        channels_for=lambda bot: (_ for _ in ()).throw(KeyError(bot)),
        prompts_for=lambda bot: (_ for _ in ()).throw(KeyError(bot)),
        knowledge_for=lambda bot: (_ for _ in ()).throw(KeyError(bot)),
        learned_for=lambda bot: (_ for _ in ()).throw(KeyError(bot)),
        metrics_for=lambda bot: metrics,
        roster=_EmptyRoster(),
    )


@pytest.fixture
def server():
    srv = WebServer(host="127.0.0.1", port=0, router=make_router())
    srv.start()
    yield srv
    srv.stop()


def get(port: int, path: str, headers: Mapping[str, str] | None = None) -> tuple[int, bytes]:
    conn = HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request("GET", path, headers=dict(headers or {}))
        res = conn.getresponse()
        return res.status, res.read()
    finally:
        conn.close()


def put(port: int, path: str, payload: bytes, headers: Mapping[str, str]) -> int:
    conn = HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request("PUT", path, body=payload, headers={"Content-Length": str(len(payload)), **headers})
        res = conn.getresponse()
        res.read()
        return res.status
    finally:
        conn.close()


class TestBinding:
    def test_binds_only_to_127_0_0_1(self, server: WebServer) -> None:
        assert server.host == "127.0.0.1"
        assert server.bound_address[0] == "127.0.0.1"

    def test_actual_port_is_assigned(self, server: WebServer) -> None:
        assert server.port != 0
        assert server.bound_address[1] == server.port


class TestHTTP_1_1:
    def test_reuses_connection(self, server: WebServer) -> None:
        conn = HTTPConnection("127.0.0.1", server.port, timeout=5)
        try:
            conn.request("GET", "/api/health")
            res1 = conn.getresponse()
            body1 = res1.read()
            assert res1.status == 200
            assert res1.version == 11
            conn.request("GET", "/api/health")
            res2 = conn.getresponse()
            body2 = res2.read()
            assert res2.status == 200
            assert body1 == body2
        finally:
            conn.close()

    def test_every_response_has_content_length(self, server: WebServer) -> None:
        conn = HTTPConnection("127.0.0.1", server.port, timeout=5)
        try:
            conn.request("GET", "/api/health")
            res = conn.getresponse()
            res.read()
            assert res.getheader("Content-Length") is not None
        finally:
            conn.close()


class TestStaticFiles:
    def test_missing_asset_emits_guidance_phrase_html(self, server: WebServer) -> None:
        status, body = get(server.port, "/")
        assert status == 200
        assert b"<html" in body.lower()

    def test_present_asset_emits_that_file(self, tmp_path: Path) -> None:
        assets = tmp_path / "assets"
        assets.mkdir()
        (assets / "index.html").write_text("<html>실제 화면</html>", encoding="utf-8")
        srv = WebServer(host="127.0.0.1", port=0, router=make_router(), assets_dir=assets)
        srv.start()
        try:
            status, body = get(srv.port, "/")
            assert status == 200
            assert "실제 화면".encode() in body
        finally:
            srv.stop()


class TestApiDelegation:
    def test_api_path_passed_to_router(self, server: WebServer) -> None:
        status, body = get(server.port, "/api/profiles")
        assert status == 200
        assert json.loads(body) == ["examplebot"]

    def test_missing_api_path_is_404(self, server: WebServer) -> None:
        status, _ = get(server.port, "/api/" + quote("없는것"))
        assert status == 404

    def test_reads_put_body_as_json_and_passes_it(self, server: WebServer) -> None:
        payload = json.dumps({"model": "opus-5"}).encode("utf-8")
        headers = {"Content-Type": "application/json", TOKEN_HEADER: server.token}
        assert put(server.port, "/api/profile/examplebot", payload, headers) == 200

    def test_non_json_put_body_is_400(self, server: WebServer) -> None:
        payload = "이것은 JSON 이 아니다".encode()
        headers = {"Content-Type": "text/plain", TOKEN_HEADER: server.token}
        assert put(server.port, "/api/profile/examplebot", payload, headers) == 400


class TestEntryExitCheck:
    def test_a_request_arriving_under_another_host_name_gets_403(self, server: WebServer) -> None:
        for path in ("/", "/api/profiles"):
            status, _ = get(server.port, path, {"Host": "evil.example"})
            assert status == 403

    def test_request_from_localhost_is_received(self, server: WebServer) -> None:
        status, _ = get(server.port, "/api/profiles", {"Host": f"localhost:{server.port}"})
        assert status == 200

    def test_put_without_token_is_403(self, server: WebServer) -> None:
        payload = json.dumps({"model": "opus-5"}).encode("utf-8")
        assert put(server.port, "/api/profile/examplebot", payload, {"Content-Type": "application/json"}) == 403

    def test_put_with_wrong_token_is_403(self, server: WebServer) -> None:
        payload = json.dumps({"model": "opus-5"}).encode("utf-8")
        headers = {"Content-Type": "application/json", TOKEN_HEADER: server.token + "x"}
        assert put(server.port, "/api/profile/examplebot", payload, headers) == 403

    def test_token_differs_per_server(self) -> None:
        first = WebServer(host="127.0.0.1", port=0, router=make_router())
        second = WebServer(host="127.0.0.1", port=0, router=make_router())
        assert first.token
        assert first.token != second.token

    def test_plants_a_token_on_the_screen_and_emits_it(self, tmp_path: Path) -> None:
        assets = tmp_path / "assets"
        assets.mkdir()
        (assets / "index.html").write_text(
            f'<html><meta name="console-token" content="{TOKEN_PLACEHOLDER}"></html>', encoding="utf-8"
        )
        srv = WebServer(host="127.0.0.1", port=0, router=make_router(), assets_dir=assets)
        srv.start()
        try:
            status, body = get(srv.port, "/")
            assert status == 200
            assert f'content="{srv.token}"'.encode() in body
            assert TOKEN_PLACEHOLDER.encode() not in body
        finally:
            srv.stop()

    def test_actual_screen_reads_token_and_puts_it_in_write_request(self) -> None:
        from slack_cli_agent.web.server import DEFAULT_ASSETS_DIR

        html = (DEFAULT_ASSETS_DIR / "index.html").read_text(encoding="utf-8")
        assert f'content="{TOKEN_PLACEHOLDER}"' in html
        assert TOKEN_HEADER in html


class TestMetricsCache:
    def test_same_bot_and_window_length_does_not_regather(self) -> None:
        metrics = CountingMetrics()
        srv = WebServer(host="127.0.0.1", port=0, router=make_router(metrics), cache_ttl_sec=5.0)
        srv.start()
        try:
            get(srv.port, "/api/state/examplebot?days=7")
            get(srv.port, "/api/state/examplebot?days=7")
            assert metrics.calls == 1
        finally:
            srv.stop()

    def test_different_window_lengths_are_collected_separately(self) -> None:
        metrics = CountingMetrics()
        srv = WebServer(host="127.0.0.1", port=0, router=make_router(metrics), cache_ttl_sec=5.0)
        srv.start()
        try:
            get(srv.port, "/api/state/examplebot?days=7")
            get(srv.port, "/api/state/examplebot?days=30")
            assert metrics.calls == 2
        finally:
            srv.stop()


class TestExceptionIsolation:
    def test_handler_exception_does_not_kill_the_server_thread(self) -> None:
        class BoomRouter:
            def handle(self, method, path, query, body):  # type: ignore[no-untyped-def]
                raise RuntimeError("의도한 고장")

        srv = WebServer(host="127.0.0.1", port=0, router=BoomRouter())  # type: ignore[arg-type]
        srv.start()
        try:
            status, _ = get(srv.port, "/api/health")
            assert status == 500
            status2, _ = get(srv.port, "/api/health")
            assert status2 == 500
        finally:
            srv.stop()
