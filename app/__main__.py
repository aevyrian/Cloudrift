import os

import uvicorn

from .main import DEFAULT_REQUEST_DRAIN_S, SHUTDOWN_BUDGET_S, make_app


if __name__ == "__main__":
    try:
        drain = int(os.environ.get("APP_REQUEST_DRAIN_TIMEOUT_S", DEFAULT_REQUEST_DRAIN_S))
        if not 0 <= drain < SHUTDOWN_BUDGET_S:
            raise ValueError
    except ValueError:
        raise SystemExit(f"APP_REQUEST_DRAIN_TIMEOUT_S must be an integer in [0, {SHUTDOWN_BUDGET_S - 1}]") from None
    # 媒体元素使用短效签名，不让访问日志记录其完整 URL。
    uvicorn.run(make_app(shutdown_budget_s=SHUTDOWN_BUDGET_S - drain), host="0.0.0.0",
                port=int(os.environ.get("PORT", "8090")), access_log=False, proxy_headers=False,
                timeout_graceful_shutdown=drain)
