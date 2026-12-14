import asyncio
import base64
import contextlib
import json
import logging
import os
import tempfile
import time
import uuid
from pathlib import Path
from pprint import pprint
from typing import Any

import aiohttp
import websockets
from telethon.errors import RPCError as TelegramRpcError
from websockets.exceptions import WebSocketException

from configer import ADMIN_ID, FORWARD_ID, RPC_SECRET, RPC_URL, UP_TELEGRAM
from util import (
    byte2_readable,
    escape_html,
    get_file_name,
    hum_convert,
    imgCoverFromFile,
    normalize_rpc_endpoints,
    progress,
)

log = logging.getLogger('aria2')


class Aria2RpcError(RuntimeError):
    """aria2 JSON-RPC 返回业务错误。"""

    def __init__(self, code: Any, message: str):
        super().__init__(f'Aria2 RPC error ({code}): {message}')
        self.code = code
        self.rpc_message = message


_WS_ERRORS = (WebSocketException, OSError, TimeoutError)
_PROGRESS_ERRORS = (Aria2RpcError, aiohttp.ClientError, TelegramRpcError, OSError, TimeoutError, ValueError)


class AsyncAria2Client:
    def __init__(
        self,
        rpc_secret: str,
        rpc_url: str,
        bot=None,
        *,
        admin_id: int | None = ADMIN_ID,
        up_telegram: bool = UP_TELEGRAM,
        forward_id: int | None = FORWARD_ID,
        request_timeout: float = 15.0,
        max_concurrent_uploads: int = 2,
    ):
        self.rpc_secret = rpc_secret or ''
        self.http_url, self.ws_url = normalize_rpc_endpoints(rpc_url)
        self.websocket = None
        self.reconnect = True
        self.bot = bot
        self.admin_id = admin_id
        self.up_telegram = up_telegram
        self.forward_id = forward_id
        self._timeout = aiohttp.ClientTimeout(total=request_timeout)
        self._session: aiohttp.ClientSession | None = None
        self._listen_task: asyncio.Task | None = None
        self._bg_tasks: set[asyncio.Task] = set()
        self._progress_tasks: dict[str, asyncio.Task] = {}
        self._upload_semaphore = asyncio.Semaphore(max_concurrent_uploads)

    def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=self._timeout)
        return self._session

    def _spawn_task(self, coro) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        return task

    async def connect(self) -> None:
        """启动后台 WebSocket 事件监听循环（非递归，自带指数退避重连）。"""
        self.reconnect = True
        if self._listen_task is None or self._listen_task.done():
            self._listen_task = asyncio.create_task(self._ws_loop())

    async def close(self) -> None:
        """优雅关闭 WebSocket、后台进度任务与 HTTP 连接池。"""
        self.reconnect = False

        for task in list(self._progress_tasks.values()):
            task.cancel()
        self._progress_tasks.clear()

        if self._listen_task and not self._listen_task.done():
            self._listen_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._listen_task

        if self.websocket is not None:
            with contextlib.suppress(*_WS_ERRORS):
                await self.websocket.close()
            self.websocket = None

        for task in list(self._bg_tasks):
            task.cancel()
        if self._bg_tasks:
            await asyncio.gather(*self._bg_tasks, return_exceptions=True)
        self._bg_tasks.clear()

        if self._session and not self._session.closed:
            await self._session.close()
        self._session = None

    async def _ws_loop(self) -> None:
        backoff = 2.0
        while self.reconnect:
            try:
                async with websockets.connect(
                    self.ws_url,
                    ping_interval=30,
                    ping_timeout=20,
                ) as ws:
                    self.websocket = ws
                    backoff = 2.0
                    log.info('Aria2 WebSocket 连接成功: %s', self.ws_url)
                    await self._consume_ws_messages(ws)
            except asyncio.CancelledError:
                break
            except _WS_ERRORS as exc:
                log.warning('Aria2 WebSocket 连接断开 (%s)，%.0f 秒后重连...', exc, backoff)
            finally:
                self.websocket = None

            if not self.reconnect:
                break
            try:
                await asyncio.sleep(backoff)
            except asyncio.CancelledError:
                break
            backoff = min(backoff * 2, 60.0)

    async def _consume_ws_messages(self, ws) -> None:
        async for message in ws:
            try:
                result = json.loads(message)
            except json.JSONDecodeError:
                log.warning('收到无法解析的 WebSocket 消息')
                continue

            if 'id' in result and result['id'] is None:
                continue

            if 'error' in result:
                err = result.get('error') or {}
                log.error('Aria2 WebSocket 错误 (%s): %s', err.get('code'), err.get('message'))
                continue

            method_name = result.get('method')
            if not method_name:
                continue

            log.debug('收到 Aria2 事件: %s', method_name)
            # 独立后台任务分发事件，防止大文件上传阻塞 WebSocket 心跳与后续事件接收
            if method_name == 'aria2.onDownloadStart':
                self._spawn_task(self._safe_event_call(self.on_download_start, result))
            elif method_name == 'aria2.onDownloadComplete':
                self._spawn_task(self._safe_event_call(self.on_download_complete, result))
            elif method_name == 'aria2.onDownloadError':
                self._spawn_task(self._safe_event_call(self.on_download_error, result))
            elif method_name == 'aria2.onDownloadPause':
                self._spawn_task(self._safe_event_call(self.on_download_pause, result))

    async def _safe_event_call(self, handler, payload: dict) -> None:
        try:
            await handler(payload)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception('处理 Aria2 事件回调失败: %s', getattr(handler, '__name__', handler))

    def get_rpc_body(self, method: str, params: list[Any] | None = None) -> dict[str, Any]:
        rpc_params: list[Any] = []
        if self.rpc_secret:
            rpc_params.append(f'token:{self.rpc_secret}')
        if params:
            rpc_params.extend(params)
        return {
            'jsonrpc': '2.0',
            'id': str(uuid.uuid4()),
            'method': method,
            'params': rpc_params,
        }

    async def post_body(self, rpc_body: dict[str, Any]) -> dict[str, Any]:
        # 日志绝不打印包含 token:<RPC_SECRET> 的完整 params
        log.debug('调用 Aria2 RPC: method=%s id=%s', rpc_body.get('method'), rpc_body.get('id'))
        session = self._get_session()
        async with session.post(self.http_url, json=rpc_body) as response:
            data = await response.json(content_type=None)
            if not isinstance(data, dict):
                raise Aria2RpcError(response.status, f'非预期 RPC 响应: {data!r}')
            return data

    async def _rpc_result(self, method: str, params: list[Any] | None = None) -> Any:
        data = await self.post_body(self.get_rpc_body(method, params))
        if 'error' in data:
            err = data.get('error') or {}
            raise Aria2RpcError(err.get('code'), str(err.get('message') or '未知错误'))
        return data.get('result')

    async def add_uri(self, uris: list[str], options: dict[str, Any] | None = None) -> dict[str, Any]:
        params: list[Any] = [uris]
        if options:
            params.append(options)
        return await self.post_body(self.get_rpc_body('aria2.addUri', params))

    async def add_torrent(
        self,
        path: str,
        uris: list[str] | None = None,
        options: dict[str, Any] | None = None,
        position: int | None = None,
    ) -> dict[str, Any]:
        """调用 aria2.addTorrent([secret, ]torrent[, uris[, options[, position]]])。"""
        raw_bytes = await asyncio.to_thread(Path(path).read_bytes)
        base64_content = base64.b64encode(raw_bytes).decode('utf-8')

        params: list[Any] = [base64_content]
        if position is not None:
            params.extend([uris or [], options or {}, int(position)])
        elif options is not None:
            params.extend([uris or [], options])
        elif uris is not None:
            params.append(uris)

        return await self.post_body(self.get_rpc_body('aria2.addTorrent', params))

    async def tell_status(self, gid: str) -> dict[str, Any]:
        return await self._rpc_result('aria2.tellStatus', [gid])

    async def tell_stopped(self, offset: int, num: int) -> list[dict[str, Any]]:
        return await self._rpc_result('aria2.tellStopped', [offset, num])

    async def tell_waiting(self, offset: int, num: int) -> list[dict[str, Any]]:
        return await self._rpc_result('aria2.tellWaiting', [offset, num])

    async def tell_active(self) -> list[dict[str, Any]]:
        return await self._rpc_result('aria2.tellActive')

    async def pause(self, gid: str) -> dict[str, Any]:
        return await self.post_body(self.get_rpc_body('aria2.pause', [gid]))

    async def unpause(self, gid: str) -> dict[str, Any]:
        return await self.post_body(self.get_rpc_body('aria2.unpause', [gid]))

    async def remove(self, gid: str) -> dict[str, Any]:
        return await self.post_body(self.get_rpc_body('aria2.remove', [gid]))

    async def remove_download_result(self, gid: str) -> dict[str, Any]:
        return await self.post_body(self.get_rpc_body('aria2.removeDownloadResult', [gid]))

    async def change_global_option(self, params: list[dict[str, Any]]) -> dict[str, Any]:
        return await self.post_body(self.get_rpc_body('aria2.changeGlobalOption', params))

    async def get_global_option(self) -> dict[str, Any]:
        return await self._rpc_result('aria2.getGlobalOption')

    async def on_download_start(self, result: dict) -> None:
        gid = result['params'][0]['gid']
        log.info('下载开始: gid=%s', gid)
        status_info = await self.tell_status(gid)
        file_name = get_file_name(status_info) or gid
        download_dir = status_info.get('dir', '')

        if self.bot and self.admin_id:
            msg = await self.bot.send_message(
                self.admin_id,
                f'<b>{escape_html(file_name)}</b> 任务已经开始下载...\n'
                f'对应路径: <code>{escape_html(download_dir)}</code>',
                parse_mode='html',
            )
            prev_task = self._progress_tasks.pop(gid, None)
            if prev_task and not prev_task.done():
                prev_task.cancel()
            self._progress_tasks[gid] = self._spawn_task(self.check_download_progress(gid, msg))

    async def check_download_progress(self, gid: str, msg) -> None:
        last_text = ''
        try:
            while self.reconnect:
                await asyncio.sleep(4)
                task = await self.tell_status(gid)
                status = task.get('status', '')
                # 仅在 active 状态继续刷新；paused / complete / error / removed / waiting 立即结束轮询
                if status != 'active':
                    return

                file_name = get_file_name(task)
                if not file_name:
                    continue

                completed_length = int(task.get('completedLength') or 0)
                total_length = int(task.get('totalLength') or 0)
                download_speed = int(task.get('downloadSpeed') or 0)
                download_dir = task.get('dir', '')

                size = byte2_readable(total_length)
                speed = hum_convert(download_speed)
                prog = progress(total_length, completed_length)

                new_text = (
                    f'<b>{escape_html(file_name)}</b> 下载中...\n'
                    f'对应路径: <code>{escape_html(download_dir)}</code>\n'
                    f'进度: {prog}\n'
                    f'大小: {size}\n'
                    f'速度: {speed}/s'
                )
                if new_text == last_text:
                    continue

                try:
                    msg = await self.bot.edit_message(msg, new_text, parse_mode='html')
                    last_text = new_text
                except TelegramRpcError as edit_exc:
                    wait_seconds = getattr(edit_exc, 'seconds', None)
                    if isinstance(wait_seconds, (int, float)) and wait_seconds > 0:
                        log.warning('触发 Telegram 限流，等待 %s 秒', wait_seconds)
                        await asyncio.sleep(wait_seconds)
                    elif 'MessageNotModified' in type(edit_exc).__name__:
                        last_text = new_text
                    else:
                        raise
        except asyncio.CancelledError:
            raise
        except _PROGRESS_ERRORS as exc:
            log.warning('轮询任务进度结束 (gid=%s): %s', gid, exc)
        finally:
            self._progress_tasks.pop(gid, None)

    async def on_download_complete(self, result: dict) -> None:
        gid = result['params'][0]['gid']
        log.info('下载完成: gid=%s', gid)
        status_info = await self.tell_status(gid)

        # 磁力链接元数据下载完成会自动派生后续真实 BT 任务（followedBy），无需当作普通文件上传
        if status_info.get('followedBy'):
            log.info('磁力元数据解析完成 (gid=%s)，等待后续任务下载', gid)
            return

        files = status_info.get('files') or []
        for file_item in files:
            if str(file_item.get('selected', 'true')).lower() == 'false':
                continue
            path = str(file_item.get('path') or '').strip()
            if not path:
                continue
            if os.path.basename(path).startswith('[METADATA]'):
                if os.path.isfile(path):
                    with contextlib.suppress(OSError):
                        os.unlink(path)
                continue

            if not (self.bot and self.admin_id):
                continue

            await self.bot.send_message(
                self.admin_id,
                f'下载完成 ===> {escape_html(path)}',
                parse_mode='html',
            )
            if self.up_telegram:
                await self._upload_single_file(path)

    async def _upload_single_file(self, path: str) -> None:
        async with self._upload_semaphore:
            if not os.path.isfile(path):
                await self.bot.send_message(
                    self.admin_id,
                    f'上传跳过（容器内未找到该文件，请检查下载目录挂载）:\n<code>{escape_html(path)}</code>',
                    parse_mode='html',
                )
                return

            log.info('开始上传文件到 Telegram: %s', path)
            msg = await self.bot.send_message(
                self.admin_id,
                f'上传中 ===> <code>{escape_html(path)}</code>',
                parse_mode='html',
            )

            last_progress = 0.0
            last_edit_ts = 0.0

            async def progress_callback(current: int, total: int) -> None:
                nonlocal last_progress, last_edit_ts
                if total <= 0:
                    return
                new_progress = current / total
                now = time.monotonic()
                if abs(new_progress - last_progress) >= 0.05 and (now - last_edit_ts) >= 2.0:
                    last_progress = new_progress
                    last_edit_ts = now
                    with contextlib.suppress(TelegramRpcError, OSError):
                        await self.bot.edit_message(
                            msg,
                            f'<code>{escape_html(path)}</code>\n上传中: {new_progress:.2%}',
                            parse_mode='html',
                        )

            thumb_path: str | None = None
            try:
                is_mp4 = path.lower().endswith('.mp4')
                if is_mp4:
                    # 使用系统临时文件存放封面，避免污染下载目录；无 ffmpeg 时自动降级
                    fd, tmp_jpg = tempfile.mkstemp(prefix='aria2bot_thumb_', suffix='.jpg')
                    os.close(fd)
                    try:
                        await imgCoverFromFile(path, tmp_jpg)
                        if os.path.isfile(tmp_jpg) and os.path.getsize(tmp_jpg) > 0:
                            thumb_path = tmp_jpg
                        else:
                            os.unlink(tmp_jpg)
                    except (OSError, RuntimeError, TimeoutError) as thumb_exc:
                        log.info('生成缩略图失败（已降级为无缩略图发送）: %s', thumb_exc)
                        if os.path.exists(tmp_jpg):
                            os.unlink(tmp_jpg)

                sent_msg = await self.bot.send_file(
                    self.admin_id,
                    path,
                    thumb=thumb_path,
                    supports_streaming=is_mp4,
                    progress_callback=progress_callback,
                )
                if self.forward_id:
                    await sent_msg.forward_to(int(self.forward_id))

                with contextlib.suppress(TelegramRpcError, OSError):
                    await msg.delete()
                try:
                    os.unlink(path)
                except OSError as unlink_exc:
                    log.warning('上传后删除本地文件失败 (%s): %s', path, unlink_exc)
            except (TelegramRpcError, OSError, ValueError, RuntimeError) as exc:
                log.exception('上传文件到 Telegram 失败: %s', path)
                err_text = (
                    f'上传失败: <code>{escape_html(path)}</code>\n'
                    f'原因: {escape_html(str(exc))}'
                )
                try:
                    await self.bot.edit_message(msg, err_text, parse_mode='html')
                except (TelegramRpcError, OSError):
                    await self.bot.send_message(self.admin_id, err_text, parse_mode='html')
            finally:
                if thumb_path and os.path.exists(thumb_path):
                    with contextlib.suppress(OSError):
                        os.unlink(thumb_path)

    async def on_download_pause(self, result: dict) -> None:
        gid = result['params'][0]['gid']
        log.info('下载暂停: gid=%s', gid)
        status_info = await self.tell_status(gid)
        filename = get_file_name(status_info) or gid
        if self.bot and self.admin_id:
            await self.bot.send_message(
                self.admin_id,
                f'<b>{escape_html(filename)}</b> 任务已经成功暂停',
                parse_mode='html',
            )

    async def on_download_error(self, result: dict) -> None:
        gid = result['params'][0]['gid']
        status_info = await self.tell_status(gid)
        error_code = status_info.get('errorCode', '')
        error_message = status_info.get('errorMessage', '未知下载错误')
        log.error('下载错误: gid=%s code=%s msg=%s', gid, error_code, error_message)
        if self.bot and self.admin_id:
            if str(error_code) == '12':
                await self.bot.send_message(self.admin_id, '任务已经在下载，可以删除任务后重新添加')
            else:
                await self.bot.send_message(
                    self.admin_id,
                    f'下载失败 (错误码 {escape_html(error_code)}): {escape_html(error_message)}',
                    parse_mode='html',
                )


async def _debug_main() -> None:
    client = AsyncAria2Client(RPC_SECRET, RPC_URL, None)
    try:
        await client.connect()
        result = await client.get_global_option()
        pprint(result)
    finally:
        await client.close()


if __name__ == '__main__':
    asyncio.run(_debug_main())
