"""生产服务入口：SIGTERM 时先停交易引擎与 SSE，再让 Uvicorn 优雅退出。"""
from __future__ import annotations

import uvicorn

from web import server


class TraderServer(uvicorn.Server):
    def handle_exit(self, sig, frame):  # noqa: ARG002
        try:
            (server.manager or server.engine).stop()
        except Exception:
            pass
        super().handle_exit(sig, frame)


def main() -> None:
    config = uvicorn.Config(
        server.app,
        host="0.0.0.0",
        port=80,
        log_level="warning",
        timeout_graceful_shutdown=5,
    )
    TraderServer(config).run()


if __name__ == "__main__":
    main()
