from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Union

from curl_cffi.requests import AsyncSession, Session

from ..custom import IMPERSONATE, TIMEOUT, USERAGENT
from ..tools import DownloaderError
from .capture import capture_error_params
from .retry import Retry

if TYPE_CHECKING:
    from ..record import BaseLogger, LoggerManager
    from ..testers import Logger

__all__ = ["request_params", "create_client"]


def create_client(
    timeout=TIMEOUT,
    headers: dict | None = None,
    proxy: str | None = None,
    impersonate=IMPERSONATE,
    *args,
    **kwargs,
) -> AsyncSession:
    return AsyncSession(
        headers=headers,
        timeout=timeout,
        allow_redirects=True,
        verify=True,
        proxy=proxy,
        impersonate=impersonate,
        *args,
        **kwargs,
    )


async def request_params(
    logger: Union[
        "BaseLogger",
        "LoggerManager",
        "Logger",
    ],
    url: str,
    method: str = "POST",
    params: dict | str = "",
    data: dict | str = "",
    useragent=USERAGENT,
    timeout=TIMEOUT,
    headers: dict | None = None,
    resp="headers",
    proxy: str | None = None,
    impersonate=IMPERSONATE,
    egress_gateway=None,
    egress_purpose=None,
    network_errors=(),
    **kwargs,
):
    if egress_gateway is not None:
        try:
            response = await egress_gateway.request(
                egress_purpose, method, url, params=params or None, data=data or None,
                headers=headers, max_redirects=0, timeout=timeout,
            )
            response.raise_for_status()
        except network_errors as exc:
            logger.error(f"Bootstrap {method} failed ({type(exc).__name__})")
            return None
        return response_value(response, resp)
    with Session(
        headers=headers
        or {
            "Content-Type": "application/json; charset=utf-8",
            # "Referer": "https://www.douyin.com/"
        },
        allow_redirects=True,
        timeout=timeout,
        verify=True,
        proxy=proxy,
        impersonate=impersonate,
    ) as client:
        return await request(
            logger,
            client,
            method,
            url,
            resp,
            params=params,
            data=data,
            **kwargs,
        )


@Retry.retry_lite
@capture_error_params
async def request(
    logger: Union[
        "BaseLogger",
        "LoggerManager",
        "Logger",
    ],
    client: Session,
    method: str,
    url: str,
    resp="json",
    **kwargs,
):
    response = client.request(method, url, **kwargs)
    response.raise_for_status()
    return response_value(response, resp)


def response_value(response, resp):
    match resp:
        case "headers":
            return response.headers
        case "text":
            return response.text
        case "content":
            return response.content
        case "json":
            return response.json()
        case "url":
            return str(response.url)
        case "response":
            return response
        case _:
            raise DownloaderError

@asynccontextmanager
async def stream_media(gateway, purpose, url, headers, timeout):
    # Wave 1 strips all redirect headers. Retry the vetted terminal CDN once
    # when it ignored Range; this keeps probing bounded and resume offsets intact.
    async with gateway.stream(purpose, "GET", url, headers=headers, timeout=timeout) as response:
        if response.status_code != 200 or response.url == url or not headers.get("Range", "").startswith("bytes=") or headers["Range"] == "bytes=0-":
            yield response
            return
        final_url = response.url
    async with gateway.stream(purpose, "GET", final_url, headers=headers, timeout=timeout) as response:
        yield response
