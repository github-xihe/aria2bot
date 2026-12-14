"""configer.py、async_aria2_client.py 与 app.py 的集成与单元测试。"""
import base64
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from telethon import events

from app import Aria2BotApp, is_torrent_document
from async_aria2_client import Aria2RpcError, AsyncAria2Client
from configer import AppConfig, load_config


class TestConfiger(unittest.TestCase):
    def test_load_from_yaml_and_env_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_file = os.path.join(tmp, 'config.yml')
            with open(cfg_file, 'w', encoding='utf-8') as f:
                f.write(
                    'API_ID: 10001\n'
                    'API_HASH: hash_from_yaml\n'
                    'BOT_TOKEN: 123:abc\n'
                    'ADMIN_ID: "888888"\n'
                    'FORWARD_ID: 转发id\n'
                    'UP_TELEGRAM: true\n'
                    'RPC_SECRET: sec123\n'
                    'RPC_URL: 127.0.0.1:6800/jsonrpc\n'
                    'PROXY_IP: ""\n'
                    'PROXY_PORT:\n'
                )

            cfg = load_config(
                config_path=cfg_file,
                env={'ADMIN_ID': '999999', 'ALLOWED_DOWNLOAD_DIRS': '/downloads,/mnt/dl'},
            )
            self.assertEqual(cfg.api_id, 10001)
            self.assertEqual(cfg.admin_id, 999999)
            self.assertIsNone(cfg.forward_id)  # 模板占位符应被识别为未配置
            self.assertTrue(cfg.up_telegram)
            self.assertIsNone(cfg.proxy_ip)
            self.assertEqual(cfg.allowed_download_dirs, ['/downloads', '/mnt/dl'])
            self.assertEqual(cfg.validate(), [])

    def test_validate_rejects_template_placeholders(self):
        cfg = load_config(
            config_path='./db/config.example.yml',
            env={},
        )
        errors = cfg.validate()
        self.assertTrue(len(errors) >= 3)


class TestAsyncAria2Client(unittest.IsolatedAsyncioTestCase):
    async def test_get_rpc_body_secret_and_empty_secret(self):
        c_with_secret = AsyncAria2Client('s3cr3t', 'ws://127.0.0.1:6800/jsonrpc')
        self.assertEqual(c_with_secret.http_url, 'http://127.0.0.1:6800/jsonrpc')
        body = c_with_secret.get_rpc_body('aria2.tellActive')
        self.assertEqual(body['params'], ['token:s3cr3t'])

        c_no_secret = AsyncAria2Client('', '127.0.0.1:6800/jsonrpc')
        body2 = c_no_secret.get_rpc_body('aria2.tellActive')
        self.assertEqual(body2['params'], [])

    async def test_add_torrent_parameter_positions(self):
        client = AsyncAria2Client('sec', '127.0.0.1:6800/jsonrpc')
        client.post_body = AsyncMock(return_value={'result': 'gid123'})

        with tempfile.NamedTemporaryFile(suffix='.torrent') as tf:
            tf.write(b'd8:announce4:test4:infod4:name3:abcee')
            tf.flush()
            expected_b64 = base64.b64encode(b'd8:announce4:test4:infod4:name3:abcee').decode()

            await client.add_torrent(tf.name)
            sent_default = client.post_body.await_args_list[-1].args[0]
            self.assertEqual(sent_default['params'], ['token:sec', expected_b64])

            await client.add_torrent(tf.name, options={'dir': '/downloads'})
            sent_opts = client.post_body.await_args_list[-1].args[0]
            self.assertEqual(sent_opts['params'], ['token:sec', expected_b64, [], {'dir': '/downloads'}])

            await client.add_torrent(tf.name, uris=['https://seed/a'], options={'dir': '/dl'}, position=2)
            sent_pos = client.post_body.await_args_list[-1].args[0]
            self.assertEqual(
                sent_pos['params'],
                ['token:sec', expected_b64, ['https://seed/a'], {'dir': '/dl'}, 2],
            )

    async def test_rpc_error_raises_structured_exception(self):
        client = AsyncAria2Client('bad', '127.0.0.1:6800/jsonrpc')
        client.post_body = AsyncMock(return_value={'error': {'code': 1, 'message': 'Unauthorized'}})
        with self.assertRaises(Aria2RpcError) as ctx:
            await client.tell_active()
        self.assertEqual(ctx.exception.code, 1)
        self.assertIn('Unauthorized', ctx.exception.rpc_message)

    async def test_check_download_progress_renders_real_dir_and_stops_on_paused(self):
        bot = SimpleNamespace(edit_message=AsyncMock(side_effect=lambda msg, text, **kw: msg))
        client = AsyncAria2Client('sec', '127.0.0.1:6800/jsonrpc', bot=bot, admin_id=100)
        client.tell_status = AsyncMock(side_effect=[
            {
                'status': 'active',
                'dir': '/downloads',
                'completedLength': '512',
                'totalLength': '1024',
                'downloadSpeed': '1024',
                'files': [{'path': '/downloads/<movie>.mp4'}],
            },
            {
                'status': 'paused',
                'dir': '/downloads',
                'completedLength': '512',
                'totalLength': '1024',
                'downloadSpeed': '0',
                'files': [{'path': '/downloads/<movie>.mp4'}],
            },
        ])

        with patch('async_aria2_client.asyncio.sleep', new=AsyncMock()):
            await client.check_download_progress('gid1', 'msg_obj')

        self.assertEqual(bot.edit_message.await_count, 1)
        rendered_text = bot.edit_message.await_args.args[1]
        self.assertIn('/downloads', rendered_text)
        self.assertNotIn('built-in function dir', rendered_text)
        self.assertIn('&lt;movie&gt;.mp4', rendered_text)

    async def test_on_download_complete_skips_metadata_and_forwards_mp4(self):
        with tempfile.TemporaryDirectory() as tmp:
            mp4_file = os.path.join(tmp, 'clip.mp4')
            Path(mp4_file).write_bytes(b'fake-mp4-data')

            forwarded_msg = SimpleNamespace(forward_to=AsyncMock())
            status_msg = SimpleNamespace(delete=AsyncMock())
            bot = SimpleNamespace(
                send_message=AsyncMock(return_value=status_msg),
                send_file=AsyncMock(return_value=forwarded_msg),
                edit_message=AsyncMock(),
            )
            client = AsyncAria2Client(
                'sec',
                '127.0.0.1:6800/jsonrpc',
                bot=bot,
                admin_id=100,
                up_telegram=True,
                forward_id=200,
            )

            # 1) followedBy 磁力元数据阶段不应触发任何文件删除或上传
            client.tell_status = AsyncMock(return_value={
                'followedBy': ['gid_real'],
                'files': [{'path': '[METADATA]nonexistent'}],
            })
            await client.on_download_complete({'params': [{'gid': 'gid_meta'}]})
            bot.send_file.assert_not_awaited()

            # 2) 多文件 BT：跳过未勾选文件，上传 mp4 并同样执行 FORWARD_ID 转发
            client.tell_status = AsyncMock(return_value={
                'files': [
                    {'path': os.path.join(tmp, 'unselected.txt'), 'selected': 'false'},
                    {'path': mp4_file, 'selected': 'true'},
                ],
            })
            with patch('async_aria2_client.imgCoverFromFile', new=AsyncMock(side_effect=FileNotFoundError('no ffmpeg'))):
                await client.on_download_complete({'params': [{'gid': 'gid_bt'}]})

            bot.send_file.assert_awaited_once()
            forwarded_msg.forward_to.assert_awaited_once_with(200)
            self.assertFalse(os.path.exists(mp4_file))


class TestAria2BotApp(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.cfg = AppConfig(
            api_id=1,
            api_hash='h',
            bot_token='1:t',
            admin_id=12345,
            rpc_secret='sec',
            rpc_url='127.0.0.1:6800/jsonrpc',
        )
        self.bot = SimpleNamespace(
            add_event_handler=AsyncMock(),
            download_media=AsyncMock(),
            send_message=AsyncMock(),
        )
        self.client = SimpleNamespace(
            get_global_option=AsyncMock(return_value={
                'dir': '/downloads',
                'max-concurrent-downloads': '5',
                'allow-overwrite': 'false',
            }),
            change_global_option=AsyncMock(return_value={'result': 'OK'}),
            tell_active=AsyncMock(return_value=[]),
            tell_waiting=AsyncMock(return_value=[]),
            tell_stopped=AsyncMock(return_value=[]),
            add_uri=AsyncMock(return_value={'result': 'g1'}),
            add_torrent=AsyncMock(return_value={'result': 'g_tor'}),
            pause=AsyncMock(return_value={'result': 'g1'}),
            unpause=AsyncMock(return_value={'result': 'g1'}),
            remove=AsyncMock(return_value={'result': 'g1'}),
            remove_download_result=AsyncMock(return_value={'result': 'OK'}),
        )
        self.app = Aria2BotApp(self.cfg, self.bot, self.client)

    def _make_event(self, text='', sender_id=12345, pattern=None, data=b''):
        match = re.match(pattern, text) if pattern else None
        return SimpleNamespace(
            raw_text=text,
            sender_id=sender_id,
            chat_id=sender_id,
            pattern_match=match,
            media=None,
            message=None,
            data=data,
            reply=AsyncMock(),
            respond=AsyncMock(),
            answer=AsyncMock(),
        )

    async def test_start_hides_menu_from_non_admin(self):
        stranger_ev = self._make_event('/start', sender_id=99999)
        with self.assertRaises(events.StopPropagation):
            await self.app.handle_start(stranger_ev)
        self.assertNotIn('buttons', stranger_ev.reply.await_args.kwargs)

        admin_ev = self._make_event('/menu', sender_id=12345)
        with self.assertRaises(events.StopPropagation):
            await self.app.handle_start(admin_ev)
        self.assertIsNotNone(admin_ev.reply.await_args.kwargs.get('buttons'))

    async def test_info_parses_allow_overwrite_false_string(self):
        ev = self._make_event('/info')
        with self.assertRaises(events.StopPropagation):
            await self.app.handle_info(ev)
        reply_text = ev.respond.await_args.args[0]
        self.assertIn('允许覆盖: 否', reply_text)

    async def test_path_rejects_empty_and_system_dirs(self):
        pattern = r'^/path(?:@\w+)?(?:\s+(.*))?$'

        ev_empty = self._make_event('/path', pattern=pattern)
        with self.assertRaises(events.StopPropagation):
            await self.app.handle_path(ev_empty)
        self.client.change_global_option.assert_not_awaited()
        self.assertIn('用法', ev_empty.respond.await_args.args[0])

        ev_forbidden = self._make_event('/path /app/db', pattern=pattern)
        with self.assertRaises(events.StopPropagation):
            await self.app.handle_path(ev_forbidden)
        self.client.change_global_option.assert_not_awaited()
        self.assertIn('拒绝', ev_forbidden.respond.await_args.args[0])

        ev_ok = self._make_event('/path /downloads/movies', pattern=pattern)
        with self.assertRaises(events.StopPropagation):
            await self.app.handle_path(ev_ok)
        self.client.change_global_option.assert_awaited_once_with([{'dir': '/downloads/movies'}])

    async def test_remove_all_refuses_when_active_tasks_exist_and_preserves_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            dl_dir = os.path.join(tmp, 'downloads')
            os.makedirs(dl_dir)
            sample_file = os.path.join(dl_dir, 'done.zip')
            Path(sample_file).write_text('payload', encoding='utf-8')

            self.client.get_global_option = AsyncMock(return_value={'dir': dl_dir})
            self.client.tell_stopped = AsyncMock(return_value=[{'gid': 'stopped1'}])

            # 存在正在运行的任务时拒绝清空
            self.client.tell_active = AsyncMock(return_value=[{'gid': 'active1'}])
            ev_busy = self._make_event()
            await self.app.prompt_remove_all(ev_busy)
            self.assertIn('拒绝清空', ev_busy.respond.await_args.args[0])
            self.assertTrue(os.path.exists(sample_file))

            # 无在途任务时执行二次确认清空：删除文件但保留下载目录本身
            self.client.tell_active = AsyncMock(return_value=[])
            ev_confirm = self._make_event(data=b'clear-all.ok')
            await self.app.handle_callback(ev_confirm)
            self.client.remove_download_result.assert_awaited_once_with('stopped1')
            self.assertTrue(os.path.isdir(dl_dir))
            self.assertFalse(os.path.exists(sample_file))

    async def test_callback_blocks_non_admin(self):
        ev = self._make_event(sender_id=88888, data=b'del-task.gid1')
        await self.app.handle_callback(ev)
        ev.answer.assert_awaited_once_with('无权限', alert=True)
        self.client.remove.assert_not_awaited()

    async def test_torrent_upload_cleans_temp_file(self):
        captured_paths = []

        async def fake_download(_msg, file):
            Path(file).write_bytes(b'torrent-bytes')
            captured_paths.append(file)
            return file

        self.bot.download_media = AsyncMock(side_effect=fake_download)
        doc = SimpleNamespace(
            mime_type='application/octet-stream',
            attributes=[SimpleNamespace(file_name='ubuntu.torrent')],
        )
        self.assertTrue(is_torrent_document(doc))

        ev = self._make_event('')
        ev.media = SimpleNamespace(document=doc)
        await self.app.handle_admin_message(ev)

        self.client.add_torrent.assert_awaited_once()
        self.assertEqual(len(captured_paths), 1)
        self.assertFalse(os.path.exists(captured_paths[0]))


if __name__ == '__main__':
    unittest.main()
