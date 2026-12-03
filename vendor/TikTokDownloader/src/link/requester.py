from re import compile
from typing import TYPE_CHECKING

from ..custom import IMPERSONATE, wait
from ..custom.function import metadata_delay
from ..tools import DownloaderError, Retry, capture_error_request
from ..tools.error import RequestBlocked

if TYPE_CHECKING:
    from curl_cffi.requests import AsyncSession, get, head

    from ..config import Parameter

__all__ = ["Requester"]


class Requester:
    URL = compile(r"(https?://[^\s\"<>\\^`{|}，。；！？、【】《》]+)")

    def __init__(
        self,
        params: "Parameter",
        client: "AsyncSession",
        headers: dict[str, str],
        impersonate: str = IMPERSONATE,
    ):
        self.embedded = getattr(params, "embedded", False)
        self.client = client
        self.headers = headers
        self.impersonate = impersonate
        self.log = params.logger
        self.max_retry = params.max_retry
        self.timeout = params.timeout

    def require_standalone(self):
        if self.embedded:
            raise DownloaderError("Raw link resolution is disabled in embedded mode")

    async def run(
        self,
        text: str,
        proxy: str = None,
    ) -> str:
        self.require_standalone()
        urls = self.URL.finditer(text)
        if not urls:
            return ""
        result = []
        for i in urls:
            result.append(
                await self.request_url(
                    u := i.group(),
                    proxy=proxy,
                )
                or u
            )
            await wait()
        return " ".join(i for i in result if i)

    @Retry.retry
    @capture_error_request
    async def request_url(
        self,
        url: str,
        content="url",
        proxy: str = None,
    ):
        self.require_standalone()
        match bool(proxy):
            # case True, True:
            #     response = self.request_url_head_proxy(
            #         url,
            #         proxy,
            #     )
            # case True, False:
            #     response = await self.request_url_head(url)
            case True:
                response = self.request_url_get_proxy(
                    url,
                    proxy,
                )
            case False:
                response = await self.request_url_get(url)
            case _:
                raise DownloaderError
        self.log.info(f"Share GET HTTP {response.status_code}", False)
        if metadata_delay.get() is not None and response.status_code == 429:
            raise RequestBlocked("分享链接请求触发限流（HTTP 429）")
        match content:
            case "text":
                return response.text
            case "content":
                return response.content
            case "json":
                return response.json()
            case "headers":
                return response.headers
            case "url":
                return str(response.url)
            case _:
                raise DownloaderError

    async def request_url_head(
        self,
        url: str,
    ):
        self.require_standalone()
        return await self.client.head(
            url,
            headers=self.headers,
        )

    def request_url_head_proxy(
        self,
        url: str,
        proxy: str,
    ):
        self.require_standalone()
        return head(
            url,
            headers=self.headers,
            proxy=proxy,
            impersonate=self.impersonate,
            allow_redirects=True,
            verify=True,
            timeout=self.timeout,
        )

    async def request_url_get(
        self,
        url: str,
    ):
        self.require_standalone()
        response = await self.client.get(
            url,
            headers=self.headers,
        )
        response.raise_for_status()
        return response

    def request_url_get_proxy(
        self,
        url: str,
        proxy: str,
    ):
        self.require_standalone()
        response = get(
            url,
            headers=self.headers,
            proxy=proxy,
            impersonate=self.impersonate,
            allow_redirects=True,
            verify=True,
            timeout=self.timeout,
        )
        response.raise_for_status()
        return response
