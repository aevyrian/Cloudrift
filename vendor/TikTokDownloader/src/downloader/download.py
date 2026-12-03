from asyncio import CancelledError, Semaphore, create_task, gather, shield, to_thread
from contextlib import AsyncExitStack, nullcontext
from datetime import datetime
from hashlib import sha256
from io import open as open_file
import os
from os import fstat
from pathlib import Path
import re
from sys import exc_info
from time import time
from types import SimpleNamespace
from typing import TYPE_CHECKING, Callable, Union

from aiofiles import open
from curl_cffi.requests import Response
from curl_cffi.requests.exceptions import HTTPError, RequestException
from rich.progress import (
    BarColumn,
    DownloadColumn,
    Progress,
    SpinnerColumn,
    TextColumn,
    TimeElapsedColumn,
    TimeRemainingColumn,
    TransferSpeedColumn,
)

from ..custom import (
    MAX_WORKERS,
    PROGRESS,
)
from ..tools import (
    CacheError,
    DownloaderError,
    FakeProgress,
    Retry,
    beautify_string,
    format_size,
)
from ..tools.error import MediaHTTPError, RequestBlocked
from ..tools.session import stream_media
from ..translation import _

if TYPE_CHECKING:
    from curl_cffi.requests import AsyncSession

    from ..config import Parameter
    from ..manager import DownloadRecorder
    from ..module import FFMPEG
    from ..record import BaseLogger
    from ..tools import ColorfulConsole

__all__ = ["Downloader"]


class Downloader:
    semaphore = Semaphore(MAX_WORKERS)
    media_blocked = None
    partial_opener = None
    disk_guard = None
    disk_space_error = None
    disk_low_errors = ()
    verify_existing = None
    CONTENT_TYPE_MAP = {
        "image/png": "png",
        "image/jpeg": "jpeg",
        "image/webp": "webp",
        "video/mp4": "mp4",
        "video/quicktime": "mov",
        "audio/mp4": "m4a",
        "audio/mpeg": "mp3",
        "application/octet-stream": "mp4",
    }
    WRITE_BUFFER_SIZE = 1024 * 1024 * 100

    def __init__(
        self,
        params: "Parameter",
        server_mode: bool = False,
    ):
        self.cleaner = params.CLEANER
        self.egress_gateway = getattr(params, "egress_gateway", None)
        self.egress_purposes = getattr(params, "egress_purposes", None)
        self.egress_denied = getattr(params, "egress_denied", ())
        self.egress_network_errors = getattr(params, "egress_network_errors", ())
        self.client: "AsyncSession" = params.client
        self.client_tiktok: "AsyncSession" = params.client_tiktok
        self.headers: dict = params.headers_download
        self.headers_tiktok: dict = params.headers_download_tiktok
        self.user_agent: str = params.user_agent
        self.user_agent_tiktok: str = params.user_agent_tiktok
        self.log: "BaseLogger" = params.logger
        self.console: "ColorfulConsole" = params.console
        self.root: Path = params.root
        self.folder_name: str = params.folder_name
        self.name_format: list[str] = params.name_format
        self.desc_length: int = params.desc_length
        self.name_length: int = params.name_length
        self.split: str = params.split
        self.folder_mode: bool = params.folder_mode
        self.music: bool = params.music
        self.dynamic_cover: bool = params.dynamic_cover
        self.static_cover: bool = params.static_cover
        # self.cookie = params.cookie
        # self.cookie_tiktok = params.cookie_tiktok
        self.proxy = params.proxy
        self.proxy_tiktok = params.proxy_tiktok
        self.download: bool = params.download
        self.max_size: int = params.max_size
        self.chunk: int = params.chunk
        self.max_retry: int = params.max_retry
        self.recorder: "DownloadRecorder" = params.recorder
        self.timeout: int | float = params.timeout
        self.ffmpeg: "FFMPEG" = params.ffmpeg
        self.cache: Path = params.cache
        self.truncate: int = params.truncate
        self.general_progress_object: Callable[..., Progress | FakeProgress] = (
            self.init_general_progress(
                server_mode,
            )
        )

    def init_general_progress(
        self,
        server_mode: bool = False,
    ) -> Callable[..., Progress | FakeProgress]:
        if server_mode:
            return self.__fake_progress_object
        return self.__general_progress_object

    @staticmethod
    def __fake_progress_object(
        *args,
        **kwargs,
    ) -> FakeProgress:
        return FakeProgress()

    def __general_progress_object(self) -> Progress:
        """文件下载进度条"""
        return Progress(
            TextColumn(
                "[progress.description]{task.description}",
                style=PROGRESS,
                justify="left",
            ),
            SpinnerColumn(),
            BarColumn(bar_width=20),
            "[progress.percentage]{task.percentage:>3.1f}%",
            "•",
            DownloadColumn(binary_units=True),
            "•",
            TimeRemainingColumn(),
            console=self.console,
            transient=True,
            expand=True,
        )

    def __live_progress_object(self) -> Progress:
        """直播下载进度条"""
        return Progress(
            TextColumn(
                "[progress.description]{task.description}",
                style=PROGRESS,
                justify="left",
            ),
            SpinnerColumn(),
            BarColumn(bar_width=20),
            "•",
            TransferSpeedColumn(),
            "•",
            TimeElapsedColumn(),
            console=self.console,
            transient=True,
            expand=True,
        )

    async def run(
        self,
        data: Union[list[dict], list[tuple]],
        type_: str,
        tiktok: bool = False,
        **kwargs,
    ) -> bool:
        if not self.download or not data:
            return False
        self.log.info(_("开始下载作品文件"))
        match type_:
            case "batch":
                return await self.run_batch(data, tiktok, **kwargs)
            case "detail":
                return await self.run_general(data, tiktok, **kwargs)
            case "music":
                await self.run_music(data, **kwargs)
            case "live":
                await self.run_live(data, tiktok, **kwargs)
            case _:
                raise ValueError

    async def run_batch(
        self,
        data: list[dict],
        tiktok: bool,
        mode: str = "",
        mark: str = "",
        user_id: str = "",
        user_name: str = "",
        mix_id: str = "",
        mix_title: str = "",
        collect_id: str = "",
        collect_name: str = "",
    ) -> None:
        root = self.storage_folder(
            mode,
            *self.data_classification(
                mode,
                mark,
                user_id,
                user_name,
                mix_id,
                mix_title,
                collect_id,
                collect_name,
            ),
        )
        return await self.batch_processing(
            data,
            root,
            tiktok=tiktok,
        )

    async def run_general(
        self,
        data: list[dict],
        tiktok: bool,
        **kwargs,
    ) -> None:
        root = self.storage_folder(mode="detail")
        return await self.batch_processing(
            data,
            root,
            tiktok=tiktok,
        )

    async def run_music(
        self,
        data: list[dict],
        **kwargs,
    ) -> None:
        root = self.root.joinpath("Music")
        tasks = []
        for i in data:
            name = self.generate_music_name(i)
            temp_root, actual_root = self.deal_folder_path(
                root,
                name,
                False,
            )
            self.download_music(
                tasks,
                name,
                i["id"],
                i,
                temp_root,
                actual_root,
                "download",
                True,
                type_=_("音乐"),
            )
        await self.downloader_chart(
            tasks, SimpleNamespace(), self.general_progress_object(), **kwargs
        )

    async def run_live(
        self,
        data: list[tuple],
        tiktok: bool = False,
        **kwargs,
    ) -> None:
        if getattr(self, "egress_gateway", None) is not None:
            raise DownloaderError("Live FFmpeg networking is disabled in embedded mode")
        if not data or not self.download:
            return
        download_command = []
        self.generate_live_commands(
            data,
            download_command,
        )
        self.console.info(
            _("程序将会调用 ffmpeg 下载直播，关闭 DouK-Downloader 不会中断下载！"),
        )
        self.__download_live(download_command, tiktok)

    def generate_live_commands(
        self,
        data: list[tuple],
        commands: list,
        suffix: str = "mp4",
    ) -> None:
        root = self.root.joinpath("Live")
        root.mkdir(exist_ok=True)
        for i, f, m in data:
            name = self.cleaner.filter_name(
                f"{i['title']}{self.split}{i['nickname']}{self.split}{datetime.now():%Y-%m-%d %H.%M.%S}.{suffix}",
                f"{int(time())}{self.split}{datetime.now():%Y-%m-%d %H.%M.%S}.{suffix}",
            )
            path = root.joinpath(name)
            commands.append(
                (
                    m,
                    str(path.resolve()),
                )
            )

    def __download_live(
        self,
        commands: list,
        tiktok: bool,
    ) -> None:
        self.ffmpeg.download(
            commands,
            self.proxy_tiktok if tiktok else self.proxy,
            self.user_agent_tiktok if tiktok else self.user_agent,
        )

    async def batch_processing(self, data: list[dict], root: Path, **kwargs):
        count = SimpleNamespace(
            downloaded_image=set(),
            skipped_image=set(),
            downloaded_video=set(),
            skipped_video=set(),
            downloaded_live=set(),
            skipped_live=set(),
        )
        tasks = []
        for item in data:
            item["desc"] = beautify_string(
                item["desc"],
                self.desc_length,
            )
            name = self.generate_detail_name(item)
            temp_root, actual_root = self.deal_folder_path(
                root,
                name,
                self.folder_mode,
            )
            params = {
                "tasks": tasks,
                "name": name,
                "id_": item["id"],
                "item": item,
                "temp_root": temp_root,
                "actual_root": actual_root,
            }
            if (t := item["type"]) == _("图集"):
                await self.download_image(
                    **params,
                    type_=_("图集"),
                    skipped=count.skipped_image,
                )
            elif t == _("视频"):
                await self.download_video(
                    **params,
                    type_=_("视频"),
                    skipped=count.skipped_video,
                )
            elif t == _("实况"):
                await self.download_image(
                    suffix="mp4",
                    type_=_("实况"),
                    **params,
                    skipped=count.skipped_live,
                )
            else:
                raise DownloaderError
            self.download_music(
                **params,
                type=_("音乐"),
            )
            self.download_cover(**params)
        success = await self.downloader_chart(tasks, count, self.general_progress_object(), **kwargs)
        self.statistics_count(count)
        return success

    async def downloader_chart(
        self,
        tasks: list[tuple],
        count: SimpleNamespace,
        progress: Progress,
        semaphore: Semaphore = None,
        **kwargs,
    ):
        with progress:
            tasks = [
                create_task(self.request_file(
                    *task,
                    count=count,
                    **kwargs,
                    progress=progress,
                    semaphore=semaphore,
                ))
                for task in tasks
            ]
            try:
                results = await gather(*tasks)
            finally:
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await gather(*tasks, return_exceptions=True)
            return all(result is True for result in results)

    def deal_folder_path(
        self,
        root: Path,
        name: str,
        folder_mode: bool = False,
    ) -> tuple[Path, Path]:
        """生成文件的临时路径和目标路径"""
        root = self.create_detail_folder(root, name, folder_mode)
        if self.partial_opener is None:
            root.mkdir(exist_ok=True)
        cache = self.cache.joinpath(name)
        actual = root.joinpath(name)
        return cache, actual

    async def is_downloaded(self, id_: str) -> bool:
        return await self.recorder.has_id(id_)

    @staticmethod
    def is_exists(path: Path) -> bool:
        return path.exists()

    async def is_skip(self, id_: str, path: Path) -> bool:
        return await self.is_downloaded(id_) or self._existing(path)

    def _existing(self, path: Path) -> bool:
        if self.verify_existing is not None:
            return self.verify_existing(path)
        return path.is_symlink() or (self.is_exists(path) and (not path.is_file() or path.stat().st_size > 0))

    async def download_image(
        self,
        tasks: list,
        name: str,
        id_: str,
        item: SimpleNamespace,
        skipped: set,
        temp_root: Path,
        actual_root: Path,
        suffix: str = "jpeg",
        type_: str = _("图集"),
    ) -> None:
        if not item["downloads"]:
            self.log.error(
                _("【{type}】{name} 提取文件下载地址失败，跳过下载").format(
                    type=type_, name=name
                )
            )
            return
        suffixes = {suffix, "jpeg", "jpg", "png", "webp", "avif", "heic"}
        if type_ == _("实况"):
            suffixes.update({"mp4", "m4v", "mov", "mkv", "webm"})
        for index, img in enumerate(
            item["downloads"],
            start=1,
        ):
            if await self.is_downloaded(id_):
                skipped.add(id_)
                self.log.info(
                    _("【{type}】{name} 存在下载记录，跳过下载").format(
                        type=type_, name=name
                    )
                )
                break
            p = actual_root.with_name(f"{name}_{index}.{suffix}")
            paths = (actual_root.with_name(f"{name}_{index}.{extension}") for extension in suffixes)
            existing = next((path for path in paths if (
                self._existing(path) if self.verify_existing is not None else
                path.is_symlink() or (path.is_file() and path.stat().st_size > 0)
            )), None)
            if existing is not None:
                self.log.info(
                    _("【{type}】{name}_{index} 文件已存在，跳过下载").format(
                        type=type_, name=name, index=index
                    )
                )
                self.log.info(f"文件路径: {existing.resolve()}", False)
                skipped.add(id_)
                continue
            tasks.append(
                (
                    img,
                    temp_root.with_name(f"{name}_{index}.{suffix}"),
                    p,
                    f"【{type_}】{name}_{index}",
                    id_,
                    suffix,
                )
            )

    async def download_video(
        self,
        tasks: list[tuple],
        name: str,
        id_: str,
        item: SimpleNamespace,
        skipped: set,
        temp_root: Path,
        actual_root: Path,
        suffix: str = "mp4",
        type_: str = _("视频"),
    ) -> None:
        if not item["downloads"]:
            self.log.error(
                _("【{type}】{name} 提取文件下载地址失败，跳过下载").format(
                    type=type_, name=name
                )
            )
            return
        p = actual_root.with_name(f"{name}.{suffix}")
        paths = (actual_root.with_name(f"{name}.{extension}")
                 for extension in {suffix, "mp4", "m4v", "mov", "mkv", "webm"})
        existing = next((path for path in paths if self._existing(path)), None)
        if existing is not None or await self.is_downloaded(id_):
            existing = existing or p
            self.log.info(
                _("【{type}】{name} 存在下载记录或文件已存在，跳过下载").format(
                    type=type_, name=name
                )
            )
            self.log.info(f"文件路径: {existing.resolve()}", False)
            skipped.add(id_)
            return
        tasks.append(
            (
                item["downloads"],
                temp_root.with_name(f"{name}.{suffix}"),
                p,
                f"【{type_}】{name}",
                id_,
                suffix,
            )
        )

    def download_music(
        self,
        tasks: list,
        name: str,
        id_: str,
        item: dict,
        temp_root: Path,
        actual_root: Path,
        key: str = "music_url",
        switch: bool = False,
        suffix: str = "mp3",
        type_: str = _("音乐"),
        **kwargs,
    ) -> None:
        if self.check_deal_music(
            url := item[key],
            p := actual_root.with_name(f"{name}.{suffix}"),
            switch,
        ):
            tasks.append(
                (
                    url,
                    temp_root.with_name(f"{name}.{suffix}"),
                    p,
                    _("【{type}】{name}").format(
                        type=type_,
                        name=name,
                    ),
                    id_,
                    suffix,
                )
            )

    def download_cover(
        self,
        tasks: list,
        name: str,
        id_: str,
        item: SimpleNamespace,
        temp_root: Path,
        actual_root: Path,
        static_suffix: str = "jpeg",
        dynamic_suffix: str = "webp",
        **kwargs,
    ) -> None:
        if all(
            (
                self.static_cover,
                url := item["static_cover"],
                not self.is_exists(
                    p := actual_root.with_name(f"{name}.{static_suffix}")
                ),
            )
        ):
            tasks.append(
                (
                    url,
                    temp_root.with_name(f"{name}.{static_suffix}"),
                    p,
                    f"【封面】{name}",
                    id_,
                    static_suffix,
                )
            )
        if all(
            (
                self.dynamic_cover,
                url := item["dynamic_cover"],
                not self.is_exists(
                    p := actual_root.with_name(f"{name}.{dynamic_suffix}")
                ),
            )
        ):
            tasks.append(
                (
                    url,
                    temp_root.with_name(f"{name}.{dynamic_suffix}"),
                    p,
                    f"【动图】{name}",
                    id_,
                    dynamic_suffix,
                )
            )

    def check_deal_music(
        self,
        url: str,
        path: Path,
        switch: bool = False,
    ) -> bool:
        """未传入 switch 参数则判断音乐下载开关设置"""
        return all((switch or self.music, url, not self.is_exists(path)))

    @Retry.retry
    async def request_file(
        self,
        url: str,
        temp: Path,
        actual: Path,
        show: str,
        id_: str,
        suffix: str,
        count: SimpleNamespace,
        progress: Progress,
        headers: dict = None,
        tiktok=False,
        unknown_size=False,
        semaphore: Semaphore = None,
    ) -> bool | None:
        async with semaphore or self.semaphore:
            if self.media_blocked is not None and self.media_blocked.is_set():
                raise RequestBlocked("媒体服务器触发限流（HTTP 429）")
            if self.partial_opener is None:
                actual.parent.mkdir(parents=True, exist_ok=True)
            temp = actual.with_name("." + actual.name + ".part")
            client = self.client_tiktok if tiktok else self.client
            response = None
            headers = self.__adapter_headers(
                headers,
                tiktok,
            )
            partial_stack = AsyncExitStack()
            partial = None
            resume = resume_path = None
            try:
                # length, suffix = await self.__head_file(client, url, headers, suffix, )
                if self.partial_opener is not None:
                    partial = await partial_stack.enter_async_context(open(temp, "ab", opener=self.partial_opener))
                    part_info = fstat(partial.fileno())
                    resume_path = temp.with_name(temp.name + ".resume")
                    resume, position = await self._finish_io(self._read_checkpoint, resume_path, part_info)
                    headers["Range"] = f"bytes={position}-"
                else:
                    position = self.__update_headers_range(headers, temp)
                headers["Accept-Encoding"] = "identity"
                gateway = getattr(self, "egress_gateway", None)
                if gateway is not None:
                    response = await partial_stack.enter_async_context(stream_media(gateway, self.egress_purposes.MEDIA, url, headers, self.timeout))
                else:
                    response = await client.request("GET", url, headers=headers, stream=True)
                    partial_stack.push_async_callback(response.aclose)
                if response.status_code == 416:
                    raise CacheError(_("文件缓存异常，尝试重新下载"))
                if gateway is not None and response.status_code >= 400:
                    # Reuse the existing HTTP state/cooldown handling.
                    raise HTTPError("Guarded media response returned an HTTP error")
                response.raise_for_status()
                length, suffix = self._extract_content(
                    response.headers,
                    suffix,
                )
                etag = self._entity_key(url, response) if partial is not None else None
                if response.status_code == 200:
                    position = 0
                elif response.status_code == 206:
                    content_range = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", response.headers.get("Content-Range", ""))
                    if not content_range:
                        raise CacheError("续传响应缺少有效 Content-Range，重新下载")
                    start, end, total = map(int, content_range.groups())
                    if start != position or not start <= end < total or (length and length != end - start + 1):
                        raise CacheError("续传偏移或响应长度不匹配，重新下载")
                    length = total
                    if position and partial is not None and (length, etag) != resume[1:]:
                        raise CacheError("续传媒体身份或总长度已变化，重新下载")
                else:
                    raise CacheError("下载响应不是 200 或 206")
                self._record_response(
                    response,
                    show,
                    length,
                )
                match self._download_initial_check(
                    length,
                    unknown_size,
                    show,
                ):
                    case 1:
                        return await self.download_file(
                            temp,
                            actual.with_suffix(
                                f".{suffix}",
                            ),
                            show,
                            id_,
                            response,
                            length,
                            position,
                            count,
                            progress,
                            partial=partial,
                            checkpoint=(resume_path, etag, resume is not None) if partial is not None else None,
                        )
                    case 0:
                        return False
                    case -1:
                        return False
                    case _:
                        raise DownloaderError
            except getattr(self, "egress_denied", ()):
                raise
            except self.disk_low_errors:
                raise
            except HTTPError:
                code = response.status_code if response is not None else '未知'
                if code == 429 and self.media_blocked is not None:
                    self.media_blocked.set()
                    raise RequestBlocked("媒体服务器触发限流（HTTP 429）") from None
                if self.media_blocked is not None and code in (403, 404):
                    raise MediaHTTPError(code) from None
                self.last_error = f'媒体服务器返回 HTTP {code}'
                if code in (403, 429):
                    self.last_error += '，可能是地址过期、访问限制或请求过多，请稍后重试并检查Cookie'
                self.log.warning(f"Media GET HTTP {code}")
                self.console.warning(
                    _(
                        "如果 TikTok 平台作品下载功能异常，请检查配置文件中 browser_info_tiktok 的 device_id 参数！"
                    ),
                )
                return False
            except (RequestException, *getattr(self, "egress_network_errors", ())) as e:
                self.last_error = f'媒体网络连接失败（{type(e).__name__}）'
                self.log.warning(self.last_error)
                return False
            except CacheError as e:
                self.last_error = '媒体续传校验失败，请重试'
                try:
                    if partial is not None:
                        await partial.truncate(0)
                    else:
                        self.delete(temp)
                except OSError as error:
                    return self._write_failed(error)
                self.log.error(str(e))
                return False
            except OSError as e:
                return self._write_failed(e)
            except Exception as e:
                return self._write_failed(e)
            finally:
                pending = exc_info()[1]
                try:
                    await partial_stack.aclose()
                except OSError as e:
                    if not isinstance(pending, (CancelledError, *self.disk_low_errors)):
                        self._write_failed(e)
                        raise

    def _write_failed(self, error):
        if isinstance(error, OSError) and self.disk_space_error is not None:
            self.disk_space_error(error)
        self.last_error = f'媒体写入失败（{type(error).__name__}），请检查磁盘空间和目录权限'
        self.log.error(self.last_error)
        return False

    async def _write_block(self, file, buffer):
        if self.disk_guard is not None:
            await to_thread(self.disk_guard, len(buffer))
        if await file.write(buffer) != len(buffer):
            raise OSError("Incomplete media write")

    @staticmethod
    def _entity_key(url, response):
        etag = response.headers.get("ETag", "")
        if re.fullmatch(r'"[^"\r\n]{1,512}"', etag):
            return sha256(repr((url, response.url, etag)).encode()).hexdigest()
        return None

    @staticmethod
    def _part_id(info):
        return f"{info.st_dev}:{info.st_ino}"

    def _read_checkpoint(self, path, info):
        try:
            with open_file(path, "rb", opener=self.partial_opener) as marker:
                record = marker.read(320).split(b":")
        except FileNotFoundError:
            return None, 0
        try:
            device, inode, size, total, key, checksum = record
            position, length = int(size), int(total)
            if (device + b":" + inode == self._part_id(info).encode()
                    and 0 < position < length and position <= info.st_size
                    and sha256(b":".join(record[:-1])).hexdigest().encode() == checksum
                    and re.fullmatch(rb"[0-9a-f]{64}", key)):
                return (position, length, key.decode("ascii")), position
        except ValueError:
            pass
        return (), 0

    def _write_checkpoint(self, path, info, length=0, key=None):
        with open_file(path, "wb", opener=self.partial_opener) as marker:
            if key is not None:
                payload = f"{self._part_id(info)}:{info.st_size}:{length}:{key}".encode()
                marker.write(payload + b":" + sha256(payload).hexdigest().encode())
            marker.flush()
            os.fsync(marker.fileno())

    async def _checkpoint_prefix(self, file, path, info, length, key):
        if key is not None and 0 < info.st_size < length:
            await self._finish_io(os.fsync, file.fileno())
            await self._finish_io(self._write_checkpoint, path, info, length, key)

    @staticmethod
    async def _finish_io(function, *args):
        # Do not let cancellation release a descriptor or lease while its I/O is running.
        task = create_task(to_thread(function, *args))
        try:
            return await shield(task)
        except CancelledError:
            while not task.done():
                try:
                    await shield(task)
                except CancelledError:
                    continue
                except Exception:
                    break
            task.exception()
            raise

    async def download_file(
        self,
        cache: Path,
        actual: Path,
        show: str,
        id_: str,
        response: Response,
        content: int,
        position: int,
        count: SimpleNamespace,
        progress: Progress,
        *,
        partial=None,
        checkpoint=None,
    ) -> bool:
        task_id = progress.add_task(
            beautify_string(show, self.truncate),
            total=content or None,
            completed=position,
        )
        try:
            buffer = bytearray()
            async with (nullcontext(partial) if partial is not None else open(cache, "ab" if position else "wb")) as f:
                if checkpoint is not None:
                    marker, entity, had_marker = checkpoint
                    if not position and had_marker:
                        # Never leave a durable checkpoint pointing at a new entity's bytes.
                        await self._finish_io(self._write_checkpoint, marker, None)
                    if fstat(f.fileno()).st_size != position:
                        await f.truncate(position)
                elif partial is not None and not position:
                    await f.truncate(0)
                async for chunk in response.aiter_content(self.chunk):
                    buffer.extend(chunk)
                    if len(buffer) >= self.WRITE_BUFFER_SIZE:
                        await self._write_block(f, buffer)
                        buffer.clear()
                        if checkpoint is not None and entity is not None:
                            await f.flush()
                            await self._checkpoint_prefix(f, marker, fstat(f.fileno()), content, entity)
                    progress.update(task_id, advance=len(chunk))
                if buffer:
                    await self._write_block(f, buffer)
                await f.flush()
                info = fstat(f.fileno())
                if content <= 0 or info.st_size != content:
                    if checkpoint is not None:
                        await self._checkpoint_prefix(f, marker, info, content, entity)
                    self.last_error = '媒体长度不完整或服务器未提供可核对长度，保留断点文件'
                    self.log.warning("下载文件长度不匹配或无法确认，保留临时文件以便重试")
                    await self.recorder.delete_id(id_)
                    return False
                await self._finish_io(os.fsync, f.fileno())
        except (RequestException, *getattr(self, "egress_network_errors", ())) as e:
            self.last_error = f'传输中断（{type(e).__name__}），保留断点文件，可稍后重试'
            self.log.warning(
                _("{show} 下载中断，错误信息：{error}").format(show=show, error=type(e).__name__)
            )
            # self.delete_file(cache)
            await self.recorder.delete_id(id_)
            return False
        finally:
            progress.remove_task(task_id)
        if partial is None:
            self.save_file(cache, actual)
        else:
            await partial.close()
            await self._finish_io(self.save_file, cache, actual, info)
        self.log.info(_("{show} 文件下载成功").format(show=show))
        self.log.info(f"文件路径 {actual.resolve()}", False)
        await self.recorder.update_id(id_)
        self.add_count(show, id_, count)
        return True

    def __adapter_headers(
        self,
        headers: dict,
        tiktok: bool,
        *args,
        **kwargs,
    ) -> dict:
        return (headers if headers is not None else (self.headers_tiktok if tiktok else self.headers)).copy()

    @staticmethod
    def add_count(show: str, id_: str, count: SimpleNamespace):
        if show.startswith(f"【{_('图集')}】"):
            count.downloaded_image.add(id_)
        elif show.startswith(f"【{_('视频')}】"):
            count.downloaded_video.add(id_)
        elif show.startswith(f"【{_('实况')}】"):
            count.downloaded_live.add(id_)

    @staticmethod
    def data_classification(
        mode: str = "",
        mark: str = "",
        user_id: str = "",
        user_name: str = "",
        mix_id: str = "",
        mix_title: str = "",
        collect_id: str = "",
        collect_name: str = "",
    ) -> tuple[str, str]:
        match mode:
            case "post" | "favorite" | "collection":
                return user_id, mark or user_name
            case "mix":
                return mix_id, mark or mix_title
            case "collects":
                return collect_id, mark or collect_name
            case _:
                raise DownloaderError

    def storage_folder(
        self,
        mode: str = "",
        id_: str = "",
        name: str = "",
    ) -> Path:
        match mode:
            case "post":
                folder_name = _("UID{id_}_{name}_发布作品").format(id_=id_, name=name)
            case "favorite":
                folder_name = _("UID{id_}_{name}_喜欢作品").format(id_=id_, name=name)
            case "mix":
                folder_name = _("MID{id_}_{name}_合集作品").format(id_=id_, name=name)
            case "collection":
                folder_name = _("UID{id_}_{name}_收藏作品").format(id_=id_, name=name)
            case "collects":
                folder_name = _("CID{id_}_{name}_收藏夹作品").format(id_=id_, name=name)
            case "detail":
                folder_name = self.folder_name
            case _:
                raise DownloaderError
        folder = self.root.joinpath(folder_name)
        if self.partial_opener is None:
            folder.mkdir(exist_ok=True)
        return folder

    def generate_detail_name(self, data: dict) -> str:
        """生成作品文件名称"""
        return beautify_string(
            self.cleaner.filter_name(
                self.split.join(data[i] for i in self.name_format),
                data["id"],
            ),
            length=self.name_length,
        )

    def generate_music_name(self, data: dict) -> str:
        """生成音乐文件名称"""
        return beautify_string(
            self.cleaner.filter_name(
                self.split.join(
                    data[i]
                    for i in (
                        "author",
                        "title",
                        "id",
                    )
                ),
                default=str(time())[:10],
            ),
            length=self.name_length,
        )

    @staticmethod
    def create_detail_folder(
        root: Path,
        name: str,
        folder_mode=False,
    ) -> Path:
        return root.joinpath(name) if folder_mode else root

    @staticmethod
    def delete(
        temp: "Path",
    ):
        if temp.is_file():
            temp.unlink()

    @staticmethod
    def save_file(cache: Path, actual: Path):
        cache.replace(actual)

    def delete_file(self, path: Path):
        path.unlink()
        self.log.info(_("{file_name} 文件已删除").format(file_name=path.name))

    def statistics_count(self, count: SimpleNamespace):
        self.log.info(
            _("下载视频作品 {downloaded_video_count} 个").format(
                downloaded_video_count=len(count.downloaded_video)
            ),
        )
        self.log.info(
            _("跳过视频作品 {skipped_count} 个").format(
                skipped_count=len(count.skipped_video)
            )
        )
        self.log.info(
            _("下载图集作品 {downloaded_image_count} 个").format(
                downloaded_image_count=len(count.downloaded_image)
            ),
        )
        self.log.info(
            _("跳过图集作品 {skipped_count} 个").format(
                skipped_count=len(count.skipped_image)
            )
        )
        self.log.info(
            _("下载实况作品 {downloaded_image_count} 个").format(
                downloaded_image_count=len(count.downloaded_live)
            ),
        )
        self.log.info(
            _("跳过实况作品 {skipped_count} 个").format(
                skipped_count=len(count.skipped_live)
            )
        )

    def _record_response(
        self,
        response: Response,
        show: str,
        length: int,
    ) -> None:
        self.log.info(f"{show} Response Code: {response.status_code}", False)
        self.log.info(
            f"{show} 文件大小 {format_size(length)}",
            False,
        )

    async def __head_file(
        self,
        client: "AsyncSession",
        url: str,
        headers: dict,
        suffix: str,
    ) -> tuple[int, str]:
        if getattr(self, "egress_gateway", None) is not None:
            response = await self.egress_gateway.request(
                self.egress_purposes.MEDIA, "HEAD", url, headers=headers, timeout=self.timeout)
        else:
            response = await client.head(url, headers=headers)
        if response.status_code == 405:
            return 0, suffix
        response.raise_for_status()
        return self._extract_content(
            response.headers,
            suffix,
        )

    def _extract_content(
        self,
        headers: dict,
        suffix: str,
    ) -> tuple[int, str]:
        suffix = (
            self.__extract_type(
                headers.get("Content-Type"),
            )
            or suffix
        )
        length = headers.get(
            "Content-Length",
            0,
        )
        return int(length), suffix

    @staticmethod
    def __get_resume_byte_position(file: Path) -> int:
        return file.stat().st_size if file.is_file() else 0

    def __update_headers_range(
        self,
        headers: dict,
        file: Path,
        length: int = 0,
    ) -> int:
        position = self.__get_resume_byte_position(file)
        # if length and position >= length:
        #     self.delete(file)
        #     position = 0
        headers["Range"] = f"bytes={position}-"
        return position

    def __extract_type(self, content: str) -> str:
        if not (s := self.CONTENT_TYPE_MAP.get(content)):
            return self.__unknown_type(content)
        return s

    def __unknown_type(self, content: str) -> str:
        self.log.warning(_("未收录的文件类型：{content}").format(content=content))
        return ""

    def _download_initial_check(
        self,
        length: int,
        unknown_size: bool,
        show: str,
    ) -> int:
        if not length and not unknown_size:  # 响应内容大小判断
            self.log.warning(_("{show} 响应内容为空").format(show=show))
            return -1  # 执行重试
        if all(
            (
                self.max_size,
                length,
                length > self.max_size,
            )
        ):  # 文件下载跳过判断
            self.log.info(_("{show} 文件大小超出限制，跳过下载").format(show=show))
            return 0  # 跳过下载
        return 1  # 继续下载
