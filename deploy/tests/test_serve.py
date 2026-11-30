"""deploy/serve.py: one socket that accepts IPv4 (Fly's proxy) and IPv6 (6PN, the web app)."""

import socket
from typing import Any

import pytest

from deploy import serve

pytestmark = pytest.mark.skipif(not socket.has_ipv6, reason="no IPv6 on this host")


def connect(family: socket.AddressFamily, host: str, port: int) -> None:
    with socket.socket(family, socket.SOCK_STREAM) as client:
        client.settimeout(2)
        client.connect((host, port))


def test_dual_stack_socket_accepts_ipv4_and_ipv6() -> None:
    sock = serve.dual_stack_socket(0)
    try:
        assert sock.family == socket.AF_INET6
        assert sock.getsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY) == 0
        assert sock.get_inheritable()
        sock.listen()
        port = sock.getsockname()[1]
        connect(socket.AF_INET, "127.0.0.1", port)
        connect(socket.AF_INET6, "::1", port)
        sock.settimeout(2)
        for _ in range(2):
            conn, _addr = sock.accept()
            conn.close()
    finally:
        sock.close()


def test_main_serves_the_app_on_the_dual_stack_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    class FakeServer:
        def __init__(self, config: Any) -> None:
            seen["config"] = config

        def run(self, sockets: list[socket.socket]) -> None:
            seen["sockets"] = sockets
            for s in sockets:
                s.close()

    monkeypatch.setenv("PORT", "0")
    monkeypatch.setattr(serve.uvicorn, "Server", FakeServer)
    serve.main()
    config = seen["config"]
    assert config.app == "app.main:app"
    assert config.proxy_headers is False
    assert config.server_header is False
    assert config.timeout_graceful_shutdown == 20
    assert getattr(config, "workers", None) in (None, 1)
    [sock] = seen["sockets"]
    assert sock.family == socket.AF_INET6
