import asyncio
import logging
import os
import sys
import tempfile
from collections.abc import Iterable

import aiohttp
import coloredlogs
import python_socks
from telethon import Button, TelegramClient, events
from telethon.tl.functions.bots import SetBotCommandsRequest
from telethon.tl.types import (
    BotCommand,
    BotCommandScopeDefault,
    DocumentAttributeFilename,
)

from async_aria2_client import Aria2RpcError, AsyncAria2Client
from configer import AppConfig, load_config
from util import (
    build_aria2_web_reply,
    clear_directory_contents,
    escape_html,
    extract_download_uris,
    format_task_block,
    get_file_name,
    is_admin,
    is_safe_clean_path,
    is_safe_download_dir,
    split_message_chunks,
    truncate_label,
)

log = logging.getLogger('bot')

MAX_INLINE_TASKS = 90
RPC_CALL_ERRORS = (Aria2RpcError, aiohttp.ClientError, OSError, TimeoutError)


def get_menu() -> list[list[Button]]:
    return [
        [
            Button.text('⬇️正在下载', resize=True),
            Button.text('⌛️ 正在等待', resize=True),
            Button.text('✅ 已完成/停止', resize=True),
        ],
        [
            Button.text('⏸️暂停任务', resize=True),
            Button.text('▶️恢复任务', resize=True),
            Button.text('❌ 删除任务', resize=True),
        ],
        [
            Button.text('❌ ❌ 清空已完成/停止', resize=True),
            Button.text('关闭键盘', resize=True),
        ],
    ]


def is_torrent_document(document) -> bool:
    """判断 Telegram 文档是否为 .torrent 种子（兼容部分客户端以 application/octet-stream 发送）。"""
    if not document:
        return False
    if getattr(document, 'mime_type', '') == 'application/x-bittorrent':
        return True
    for attr in getattr(document, 'attributes', None) or ():
        if isinstance(attr, DocumentAttributeFilename) or hasattr(attr, 'file_name'):
            file_name = str(getattr(attr, 'file_name', '') or '').lower()
            if file_name.endswith('.torrent'):
                return True
    return False


class Aria2BotApp:
    """封装 Telegram 机器人事件路由与 Aria2 交互逻辑，支持依赖注入与单元测试。"""

    def __init__(self, config: AppConfig, bot, client: AsyncAria2Client):
        self.config = config
        self.bot = bot
        self.client = client

    def _check_admin(self, sender_id) -> bool:
        return is_admin(sender_id, self.config.admin_id)

    def register_handlers(self) -> None:
        self.bot.add_event_handler(
            self.handle_start,
            events.NewMessage(pattern=r'^/(?:start|menu)(?:@\w+)?(?:\s|$)'),
        )
        self.bot.add_event_handler(
            self.handle_close,
            events.NewMessage(pattern=r'^/close(?:@\w+)?(?:\s|$)'),
        )
        self.bot.add_event_handler(
            self.handle_help,
            events.NewMessage(pattern=r'^/help(?:@\w+)?(?:\s|$)'),
        )
        self.bot.add_event_handler(
            self.handle_web,
            events.NewMessage(pattern=r'^/web(?:@\w+)?(?:\s|$)'),
        )
        self.bot.add_event_handler(
            self.handle_info,
            events.NewMessage(pattern=r'^/info(?:@\w+)?(?:\s|$)'),
        )
        self.bot.add_event_handler(
            self.handle_path,
            events.NewMessage(pattern=r'^/path(?:@\w+)?(?:\s+(.*))?$'),
        )
        self.bot.add_event_handler(
            self.handle_admin_message,
            events.NewMessage(),
        )
        self.bot.add_event_handler(
            self.handle_callback,
            events.CallbackQuery(),
        )

    async def handle_start(self, event) -> None:
        uid = event.sender_id or event.chat_id
        if self._check_admin(event.sender_id):
            await event.reply(
                f'aria2 控制机器人已就绪，点击复制你的 ADMIN_ID: <code>{uid}</code>',
                parse_mode='html',
                buttons=get_menu(),
            )
        else:
            await event.reply(
                f'当前账号无控制权限。你的 Telegram ID: <code>{uid}</code>',
                parse_mode='html',
            )
        raise events.StopPropagation

    async def handle_close(self, event) -> None:
        if not self._check_admin(event.sender_id):
            raise events.StopPropagation
        await event.reply('键盘已关闭，发送 /menu 或 /start 开启键盘', buttons=Button.clear())
        raise events.StopPropagation

    async def handle_help(self, event) -> None:
        uid = event.sender_id or event.chat_id
        if not self._check_admin(event.sender_id):
            await event.reply(
                f'当前账号无控制权限。你的 Telegram ID: <code>{uid}</code>',
                parse_mode='html',
            )
            raise events.StopPropagation

        help_text = (
            '开启菜单: <code>/start</code> 或 <code>/menu</code>\n'
            '关闭菜单: <code>/close</code>\n'
            '系统信息: <code>/info</code>\n'
            'Web 面板: <code>/web</code>\n'
            '更换默认下载目录: <code>/path 绝对路径（如 /downloads）</code>\n'
            f'ADMIN_ID: <code>{uid}</code>'
        )
        await event.reply(
            help_text,
            parse_mode='html',
            buttons=[Button.url('更多帮助', 'https://github.com/github-xihe/aria2bot')],
        )
        raise events.StopPropagation

    async def handle_web(self, event) -> None:
        if not self._check_admin(event.sender_id):
            raise events.StopPropagation
        # 默认不下发密钥：深链里的 base64 密钥会永久留在 Telegram 云端聊天记录里
        message, _ = build_aria2_web_reply(
            self.config.rpc_url,
            self.config.ariang_base,
            self.config.rpc_secret,
            self.config.ariang_share_secret,
        )
        await event.respond(message)
        raise events.StopPropagation

    async def handle_info(self, event) -> None:
        if not self._check_admin(event.sender_id):
            raise events.StopPropagation
        try:
            result = await self.client.get_global_option()
        except RPC_CALL_ERRORS as exc:
            await event.respond(f'获取 Aria2 配置失败: {escape_html(exc)}', parse_mode='html')
            raise events.StopPropagation

        allow_overwrite = str(result.get('allow-overwrite', '')).lower() == 'true'
        await event.respond(
            f'下载目录: <code>{escape_html(result.get("dir", ""))}</code>\n'
            f'最大同时下载数: {escape_html(result.get("max-concurrent-downloads", ""))}\n'
            f'允许覆盖: {"是" if allow_overwrite else "否"}',
            parse_mode='html',
        )
        raise events.StopPropagation

    async def handle_path(self, event) -> None:
        if not self._check_admin(event.sender_id):
            raise events.StopPropagation

        match = getattr(event, 'pattern_match', None)
        raw_arg = (match.group(1) if match else '') or ''
        target_dir = raw_arg.strip()

        if not target_dir:
            await event.respond(
                '用法: <code>/path /downloads</code>（请提供合法的绝对路径）',
                parse_mode='html',
            )
            raise events.StopPropagation

        ok, reason = is_safe_download_dir(
            target_dir,
            allowed_roots=self.config.allowed_download_dirs,
        )
        if not ok:
            await event.respond(
                f'已拒绝修改下载目录（{escape_html(reason)}）: <code>{escape_html(target_dir)}</code>',
                parse_mode='html',
            )
            raise events.StopPropagation

        try:
            data = await self.client.change_global_option([{'dir': target_dir}])
        except RPC_CALL_ERRORS as exc:
            await event.respond(f'修改下载目录失败: {escape_html(exc)}', parse_mode='html')
            raise events.StopPropagation

        if data.get('result') == 'OK':
            await event.respond(
                f'默认路径设置成功: <code>{escape_html(target_dir)}</code>\n'
                '注意: Docker 启动时请确保已在 docker-compose.yml 中挂载该目录且具备读写权限。',
                parse_mode='html',
            )
        else:
            err_msg = (data.get('error') or {}).get('message', '未知错误')
            await event.respond(
                f'默认路径设置失败: <code>{escape_html(target_dir)}</code>（{escape_html(err_msg)}）',
                parse_mode='html',
            )
        raise events.StopPropagation

    async def handle_admin_message(self, event) -> None:
        if not self._check_admin(event.sender_id):
            return

        text = (event.raw_text or '').strip()
        if text:
            log.info('收到管理员指令/消息: %s', text.splitlines()[0][:80])

        menu_dispatch = {
            '⬇️正在下载': self.show_downloading,
            '⌛️ 正在等待': self.show_waiting,
            '✅ 已完成/停止': self.show_stopped,
            '⏸️暂停任务': self.prompt_pause_task,
            '▶️恢复任务': self.prompt_unpause_task,
            '❌ 删除任务': self.prompt_remove_task,
            '❌ ❌ 清空已完成/停止': self.prompt_remove_all,
        }

        if text in menu_dispatch:
            try:
                await menu_dispatch[text](event)
            except Exception as exc:
                log.exception('执行菜单操作失败: %s', text)
                await event.respond(f'操作失败: {escape_html(exc)}', parse_mode='html')
            return

        if text == '关闭键盘':
            await event.reply('键盘已关闭，发送 /menu 开启键盘', buttons=Button.clear())
            return

        # 处理 .torrent 种子文件（使用临时目录并在提交后立即清理，防止工作目录泄漏）
        document = getattr(getattr(event, 'media', None), 'document', None)
        if is_torrent_document(document):
            await self._handle_torrent_upload(event)
            return

        # 处理单条或批量 HTTP(S)/FTP 与磁力链接
        uris = extract_download_uris(text)
        if uris:
            await self._handle_add_uris(event, uris)

    async def _handle_torrent_upload(self, event) -> None:
        await event.reply('收到了种子文件，正在提交到 Aria2...')
        with tempfile.TemporaryDirectory(prefix='aria2bot_torrent_') as tmp_dir:
            target_file = os.path.join(tmp_dir, 'upload.torrent')
            downloaded_path = await self.bot.download_media(event.message, file=target_file)
            if not downloaded_path or not os.path.isfile(downloaded_path):
                await event.reply('种子文件下载失败，请重试')
                return
            try:
                data = await self.client.add_torrent(downloaded_path)
            except RPC_CALL_ERRORS as exc:
                await event.reply(f'添加种子任务失败: {escape_html(exc)}', parse_mode='html')
                return

        if 'error' in data:
            err_msg = (data.get('error') or {}).get('message', '未知错误')
            await event.reply(f'添加种子任务失败: {escape_html(err_msg)}', parse_mode='html')
        else:
            gid = data.get('result', '')
            await event.reply(f'种子任务已添加 (GID: <code>{escape_html(gid)}</code>)', parse_mode='html')

    async def _handle_add_uris(self, event, uris: list[str]) -> None:
        added = 0
        errors: list[str] = []
        for uri in uris:
            try:
                data = await self.client.add_uri(uris=[uri])
                if 'error' in data:
                    err_msg = (data.get('error') or {}).get('message', '未知错误')
                    errors.append(f'{uri[:50]}: {err_msg}')
                else:
                    added += 1
            except RPC_CALL_ERRORS as exc:
                errors.append(f'{uri[:50]}: {exc}')

        if errors:
            detail = '\n'.join(escape_html(item) for item in errors[:5])
            await event.reply(
                f'成功添加 {added}/{len(uris)} 个任务，部分失败:\n<code>{detail}</code>',
                parse_mode='html',
            )
        elif len(uris) > 1:
            await event.reply(f'已批量提交 {added} 个下载任务')

    async def _send_task_list(
        self,
        event,
        tasks: Iterable[dict],
        empty_msg: str,
        *,
        bold_title: bool = False,
        unrecognized_msg: str | None = None,
    ) -> None:
        task_list = list(tasks)
        if not task_list:
            await event.respond(empty_msg, parse_mode='html')
            return

        blocks = [
            block
            for task in task_list
            if (block := format_task_block(task, bold_title=bold_title)) is not None
        ]
        if not blocks:
            await event.respond(
                unrecognized_msg or '个别任务暂无法识别名称，请使用 AriaNg 查看',
                parse_mode='html',
            )
            return

        for chunk in split_message_chunks(blocks):
            await event.respond(chunk, parse_mode='html')

    async def show_downloading(self, event) -> None:
        tasks = await self.client.tell_active()
        await self._send_task_list(
            event,
            tasks,
            '没有正在运行的任务',
            bold_title=True,
            unrecognized_msg='个别任务无法识别名称，请使用 AriaNg 查看',
        )

    async def show_waiting(self, event) -> None:
        tasks = await self.client.tell_waiting(0, 30)
        await self._send_task_list(event, tasks, '没有正在等待的任务')

    async def show_stopped(self, event) -> None:
        tasks = await self.client.tell_stopped(0, 30)
        await self._send_task_list(event, list(reversed(tasks)), '没有已完成或停止的任务')

    def _build_task_buttons(self, tasks: list[dict], action_prefix: str) -> list[list[Button]]:
        buttons: list[list[Button]] = []
        for task in tasks[:MAX_INLINE_TASKS]:
            file_name = get_file_name(task)
            gid = task['gid']
            buttons.append([Button.inline(truncate_label(file_name), f'{action_prefix}.{gid}')])
        return buttons

    async def prompt_pause_task(self, event) -> None:
        tasks = await self.client.tell_active()
        if not tasks:
            await event.respond('没有正在运行的任务，无暂停选项，请先添加任务', parse_mode='html')
            return
        buttons = self._build_task_buttons(tasks, 'pause-task')
        await event.respond('请选择要暂停⏸️的任务', parse_mode='html', buttons=buttons)

    async def prompt_unpause_task(self, event) -> None:
        tasks = await self.client.tell_waiting(0, 50)
        if not tasks:
            await event.respond('没有已暂停的任务，无法恢复下载', parse_mode='html')
            return
        buttons = self._build_task_buttons(tasks, 'unpause-task')
        await event.respond('请选择要恢复▶️的任务', parse_mode='html', buttons=buttons)

    async def prompt_remove_task(self, event) -> None:
        active_tasks = await self.client.tell_active()
        waiting_tasks = await self.client.tell_waiting(0, 50)
        all_tasks = list(active_tasks) + list(waiting_tasks)
        if not all_tasks:
            await event.respond('没有正在运行或等待的任务，无删除选项', parse_mode='html')
            return
        buttons = self._build_task_buttons(all_tasks, 'del-task')
        await event.respond('请选择要删除❌的任务', parse_mode='html', buttons=buttons)

    async def prompt_remove_all(self, event) -> None:
        """清空已完成任务 + 清空下载目录内容：先检查在途任务与路径白名单，再让管理员二次确认。"""
        active_tasks = await self.client.tell_active()
        waiting_tasks = await self.client.tell_waiting(0, 1)
        if active_tasks or waiting_tasks:
            await event.respond(
                '已拒绝清空：当前仍有正在下载或等待中的任务，为避免误删在途文件，请先处理完进行中的任务。',
                parse_mode='html',
            )
            return

        tasks = await self.client.tell_stopped(0, 500)
        result = await self.client.get_global_option()
        target = result.get('dir', '')

        ok, reason = is_safe_clean_path(
            target,
            allowed_roots=self.config.allowed_download_dirs,
        )
        if not ok:
            await event.respond(
                f'已拒绝清空：下载目录 <code>{escape_html(target)}</code> 未通过安全检查（{escape_html(reason)}）。\n'
                '如确需清空，请先用 /path 把目录设为专用的下载目录。',
                parse_mode='html',
            )
            return

        await event.respond(
            f'将要移除 {len(tasks)} 条已完成/停止任务记录，并清空以下目录内的所有文件：\n'
            f'<code>{escape_html(target)}</code>\n'
            '该操作不可撤销（目录本身会保留）。',
            parse_mode='html',
            buttons=[
                [
                    Button.inline('确认清空', b'clear-all.ok'),
                    Button.inline('取消', b'clear-all.cancel'),
                ]
            ],
        )

    async def do_remove_all(self, event) -> None:
        """二次确认后的实际清空动作：再次检查在途任务与路径白名单，仅删除目录子项而不破坏挂载点。"""
        active_tasks = await self.client.tell_active()
        waiting_tasks = await self.client.tell_waiting(0, 1)
        if active_tasks or waiting_tasks:
            await event.respond('清空已中止：检测到有正在下载或等待中的任务。')
            return

        result = await self.client.get_global_option()
        target = result.get('dir', '')
        ok, reason = is_safe_clean_path(
            target,
            allowed_roots=self.config.allowed_download_dirs,
        )
        if not ok:
            await event.respond(f'清空已中止：{reason}')
            return

        tasks = await self.client.tell_stopped(0, 500)
        for task in tasks:
            await self.client.remove_download_result(task['gid'])

        removed_items, errors = clear_directory_contents(target)
        log.info('清空目录 %s：移除任务记录 %s 条，删除文件/子目录 %s 项', target, len(tasks), removed_items)

        if errors:
            err_preview = '\n'.join(escape_html(e) for e in errors[:5])
            await event.respond(
                f'已清理 {len(tasks)} 条任务记录、删除 {removed_items} 个文件项，但部分文件删除失败:\n'
                f'<code>{err_preview}</code>',
                parse_mode='html',
            )
        else:
            await event.respond(
                f'任务已清空（移除 {len(tasks)} 条记录，删除 {removed_items} 个文件/子目录）',
                parse_mode='html',
            )

    async def handle_callback(self, event) -> None:
        # inline 按钮的回调同样要鉴权：没有这一步，任何拿到按钮的人都能暂停/删除任务
        if not self._check_admin(event.sender_id):
            await event.answer('无权限', alert=True)
            log.warning('拒绝非管理员回调: sender_id=%s data=%r', event.sender_id, event.data)
            return

        try:
            raw_data = event.data.decode('utf-8') if isinstance(event.data, (bytes, bytearray)) else str(event.data)
            action, gid = raw_data.split('.', 1)
        except (ValueError, UnicodeDecodeError):
            await event.answer('无效的操作', alert=True)
            return

        await event.answer()

        try:
            if action == 'pause-task':
                data = await self.client.pause(gid)
                if 'error' in data:
                    await event.respond(f'暂停失败: {escape_html(data["error"].get("message", ""))}', parse_mode='html')
            elif action == 'unpause-task':
                data = await self.client.unpause(gid)
                if 'error' in data:
                    await event.respond(f'恢复失败: {escape_html(data["error"].get("message", ""))}', parse_mode='html')
            elif action == 'del-task':
                data = await self.client.remove(gid)
                if 'error' in data:
                    await event.respond(f'删除失败: {escape_html(data["error"].get("message", ""))}', parse_mode='html')
                else:
                    await event.respond('删除成功')
            elif action == 'clear-all':
                if gid == 'ok':
                    await self.do_remove_all(event)
                else:
                    await event.respond('已取消清空')
        except Aria2RpcError as rpc_exc:
            await event.respond(f'Aria2 RPC 错误: {escape_html(rpc_exc.rpc_message)}', parse_mode='html')
        except Exception as exc:
            log.exception('处理按钮回调异常: action=%s gid=%s', action, gid)
            await event.respond(f'操作失败: {escape_html(exc)}', parse_mode='html')


async def main() -> None:
    coloredlogs.install(level='INFO')
    cfg = load_config()
    config_errors = cfg.validate()
    if config_errors:
        for err in config_errors:
            log.error('配置错误: %s', err)
        sys.exit(1)

    os.makedirs('./db', exist_ok=True)
    proxy = (
        (python_socks.ProxyType.HTTP, cfg.proxy_ip, cfg.proxy_port)
        if cfg.proxy_ip and cfg.proxy_port
        else None
    )

    bot = TelegramClient('./db/bot', cfg.api_id, cfg.api_hash, proxy=proxy)
    await bot.start(bot_token=cfg.bot_token)

    client = AsyncAria2Client(
        cfg.rpc_secret,
        cfg.rpc_url,
        bot,
        admin_id=cfg.admin_id,
        up_telegram=cfg.up_telegram,
        forward_id=cfg.forward_id,
    )
    app = Aria2BotApp(cfg, bot, client)
    app.register_handlers()

    try:
        await client.connect()
        bot_me = await bot.get_me()
        commands = [
            BotCommand(command='start', description='开始使用 / 打开菜单'),
            BotCommand(command='menu', description='打开控制键盘'),
            BotCommand(command='close', description='关闭控制键盘'),
            BotCommand(command='help', description='查看帮助'),
            BotCommand(command='info', description='查看 Aria2 配置信息'),
            BotCommand(command='path', description='修改默认下载目录'),
            BotCommand(command='web', description='获取 AriaNg 在线地址'),
        ]
        await bot(
            SetBotCommandsRequest(
                scope=BotCommandScopeDefault(),
                lang_code='',
                commands=commands,
            )
        )
        log.info('%s bot 启动成功...', bot_me.username)
        await bot.run_until_disconnected()
    finally:
        await client.close()
        await bot.disconnect()


if __name__ == '__main__':
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
