"""Run the API with uvicorn on one dual-stack socket: IPv4 and IPv6 on port 8080.

    python -m deploy.serve            # the image's CMD; PORT overrides 8080

Why not plain `uvicorn app.main:app --host ::`: Fly's proxy (public traffic to api.tillset.com)
reaches the machine over a private IPv4 address, while the web app reaches the API over the
private network (6PN), which is IPv6 only. One process has to accept both. `--host 0.0.0.0` is
IPv4 only; `--host ::` is IPv6 only, because asyncio (and uvloop) set IPV6_V6ONLY on every IPv6
listening socket they create. So this binds the socket itself with IPV6_V6ONLY off and hands it
to uvicorn, which then serves exactly as `uvicorn app.main:app` would with these options:

- one process (no --workers): each process starts the Prometheus listener on :9091, a second
  one could not bind it, and the rate limiter is per process. Sync endpoints run on uvicorn's
  thread pool, so one process still serves requests concurrently.
- no proxy headers: client IPs come from Fly-Client-IP via TRUST_PROXY (app/ratelimit.py), and
  nothing else reads request.client.
- 20s graceful shutdown on SIGTERM (fly.toml's kill_timeout is longer), no Server header.

To run it the way the image does, from the repo root: `deploy/entrypoint.sh python -m deploy.serve`.
"""

import os
import socket

import uvicorn

HOST = "::"


def dual_stack_socket(port: int, host: str = HOST) -> socket.socket:
    sock = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
    sock.bind((host, port))
    sock.set_inheritable(True)
    return sock


def main() -> None:
    port = int(os.environ.get("PORT", "8080"))
    config = uvicorn.Config(
        "app.main:app",
        host=HOST,
        port=port,
        proxy_headers=False,
        server_header=False,
        timeout_graceful_shutdown=20,
    )
    uvicorn.Server(config).run(sockets=[dual_stack_socket(port)])


if __name__ == "__main__":
    main()
