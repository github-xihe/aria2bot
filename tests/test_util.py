"""util.py 辅助函数的单元测试（仅使用标准库 unittest，无需额外第三方依赖）。

运行：python -m unittest discover -s tests -v
"""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from util import (
    build_aria2_web_reply,
    byte2_readable,
    clear_directory_contents,
    escape_html,
    extract_download_uris,
    format_task_block,
    get_file_name,
    hum_convert,
    is_admin,
    is_safe_clean_path,
    is_safe_download_dir,
    mask_secret,
    normalize_rpc_endpoints,
    progress,
    split_message_chunks,
    truncate_label,
)


class TestEscapeHtml(unittest.TestCase):
    def test_escapes_tags_and_ampersand(self):
        self.assertEqual(escape_html('<b>x</b>&y'), '&lt;b&gt;x&lt;/b&gt;&amp;y')

    def test_keeps_plain_text(self):
        self.assertEqual(escape_html('我的电影 1080p.mkv'), '我的电影 1080p.mkv')

    def test_handles_none_and_numbers(self):
        self.assertEqual(escape_html(None), '')
        self.assertEqual(escape_html(42), '42')

    def test_blocks_injected_anchor(self):
        payload = '<a href="https://evil.example">点我</a>'
        escaped = escape_html(payload)
        self.assertNotIn('<a ', escaped)
        self.assertIn('&lt;a href=', escaped)


class TestIsAdmin(unittest.TestCase):
    def test_same_id_int_and_str(self):
        self.assertTrue(is_admin(123456, 123456))
        self.assertTrue(is_admin('123456', 123456))
        self.assertTrue(is_admin(123456, '123456'))

    def test_other_user(self):
        self.assertFalse(is_admin(999999, 123456))

    def test_garbage_input(self):
        self.assertFalse(is_admin(None, 123456))
        self.assertFalse(is_admin('abc', 123456))
        self.assertFalse(is_admin(123456, '管理员ID'))


class TestTruncateLabel(unittest.TestCase):
    def test_short_label_untouched(self):
        self.assertEqual(truncate_label('abc'), 'abc')

    def test_long_label_truncated_to_limit(self):
        label = truncate_label('x' * 200)
        self.assertEqual(len(label), 60)
        self.assertTrue(label.endswith('…'))

    def test_empty_label_gets_placeholder(self):
        self.assertEqual(truncate_label(''), '未命名')
        self.assertEqual(truncate_label(None), '未命名')


class TestMaskSecret(unittest.TestCase):
    def test_never_returns_plaintext(self):
        masked = mask_secret('super-secret-token')
        self.assertNotIn('super-secret-token', masked)
        self.assertIn('18', masked)

    def test_empty(self):
        self.assertEqual(mask_secret(''), '未配置')


class TestPathSafety(unittest.TestCase):
    def test_allows_real_download_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            ok, reason = is_safe_clean_path(os.path.join(tmp, 'downloads'))
            self.assertFalse(ok)
            self.assertIn('不存在', reason)

            target = os.path.join(tmp, 'downloads')
            os.makedirs(target)
            ok, reason = is_safe_clean_path(target)
            self.assertTrue(ok, reason)

    def test_rejects_root_system_and_subdirectories(self):
        for path in (
            '/', '', 'relative/path', '/etc', '/etc/ssl', '/usr', '/usr/local',
            '/var', '/var/lib', '/root', '/app', '/app/db',
        ):
            ok, _ = is_safe_clean_path(path)
            self.assertFalse(ok, f'{path!r} 不应通过清空检查')
            ok_dl, _ = is_safe_download_dir(path)
            self.assertFalse(ok_dl, f'{path!r} 不应允许设为下载目录')

    def test_rejects_home_dir_and_dotfiles_under_home(self):
        with tempfile.TemporaryDirectory() as fake_home:
            ok, reason = is_safe_clean_path(fake_home, home=fake_home)
            self.assertFalse(ok)
            self.assertIn('主目录', reason)

            ssh_dir = os.path.join(fake_home, '.ssh')
            os.makedirs(ssh_dir)
            ok_ssh, _ = is_safe_clean_path(ssh_dir, home=fake_home)
            self.assertFalse(ok_ssh)

            dl_dir = os.path.join(fake_home, 'downloads')
            os.makedirs(dl_dir)
            ok_dl, reason_dl = is_safe_clean_path(dl_dir, home=fake_home)
            self.assertTrue(ok_dl, reason_dl)

    def test_allowed_roots_whitelist(self):
        with tempfile.TemporaryDirectory() as tmp:
            allowed = os.path.join(tmp, 'allowed')
            outside = os.path.join(tmp, 'outside')
            os.makedirs(allowed)
            os.makedirs(outside)

            ok_in, reason_in = is_safe_clean_path(allowed, allowed_roots=[allowed])
            self.assertTrue(ok_in, reason_in)

            ok_out, reason_out = is_safe_clean_path(outside, allowed_roots=[allowed])
            self.assertFalse(ok_out)
            self.assertIn('白名单', reason_out)

    def test_rejects_symlink_to_system_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            link = os.path.join(tmp, 'link-to-etc')
            os.symlink('/etc', link)
            ok, _ = is_safe_clean_path(link)
            self.assertFalse(ok)

    def test_rejects_nul_byte(self):
        ok, _ = is_safe_clean_path('/tmp/bad\x00path')
        self.assertFalse(ok)

    def test_clear_directory_contents_preserves_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            file_a = os.path.join(tmp, 'a.txt')
            sub_dir = os.path.join(tmp, 'nested')
            os.makedirs(sub_dir)
            with open(file_a, 'w', encoding='utf-8') as f:
                f.write('hello')
            with open(os.path.join(sub_dir, 'b.txt'), 'w', encoding='utf-8') as f:
                f.write('world')

            removed, errors = clear_directory_contents(tmp)
            self.assertEqual(removed, 2)
            self.assertEqual(errors, [])
            self.assertTrue(os.path.isdir(tmp))
            self.assertEqual(os.listdir(tmp), [])


class TestUnitsAndTaskFormatting(unittest.TestCase):
    def test_hum_convert_and_byte2_readable(self):
        self.assertEqual(hum_convert(0), '0.00B')
        self.assertEqual(hum_convert(-10), '0.00B')
        self.assertEqual(byte2_readable(1536), '1.50KB')
        self.assertEqual(byte2_readable(1024 * 1024), '1.00MB')
        # 超大数值（>= EB）不能返回 None
        huge = hum_convert(1024 ** 7)
        self.assertIsInstance(huge, str)
        self.assertTrue(huge.endswith('EB'))

    def test_progress(self):
        self.assertEqual(progress(0, 0), '0.00%')
        self.assertEqual(progress(200, 50), '25.00%')

    def test_get_file_name_edge_cases(self):
        self.assertEqual(get_file_name({}), '')
        self.assertEqual(get_file_name({'files': []}), '')
        self.assertEqual(get_file_name({'files': [{'path': '', 'uris': []}]}), '')
        self.assertEqual(
            get_file_name({'bittorrent': {'info': {'name': 'Ubuntu.iso'}}, 'files': []}),
            'Ubuntu.iso',
        )
        self.assertEqual(
            get_file_name({'bittorrent': {}, 'files': [{'path': '[METADATA]abcd'}]}),
            '[METADATA]abcd',
        )
        self.assertEqual(
            get_file_name({'files': [{'path': '', 'uris': [{'uri': 'https://example.com/dl/pkg.tar.gz'}]}]}),
            'pkg.tar.gz',
        )

    def test_extract_download_uris(self):
        hex_magnet = 'magnet:?xt=urn:btih:' + 'a' * 40 + '&dn=test'
        b32_magnet = 'magnet:?xt=urn:btih:' + 'A' * 32 + '&dn=b32'
        text = f'\n  https://example.com/a.zip \n无关备注文字\n{hex_magnet}\n前缀 {b32_magnet}\n'
        uris = extract_download_uris(text)
        self.assertEqual(uris, ['https://example.com/a.zip', hex_magnet, b32_magnet])

    def test_format_and_chunk_messages(self):
        task = {
            'files': [{'path': '/downloads/<evil>.mkv'}],
            'completedLength': '512',
            'totalLength': '1024',
            'downloadSpeed': '2048',
        }
        block = format_task_block(task, bold_title=True)
        self.assertIn('<b>&lt;evil&gt;.mkv</b>', block)
        self.assertIn('50.00%', block)
        self.assertIn('2.00KB/s', block)

        chunks = split_message_chunks(['a' * 2000, 'b' * 2000, 'c' * 500], max_len=3800)
        self.assertEqual(len(chunks), 2)
        self.assertTrue(all(len(c) <= 3800 for c in chunks))


class TestBuildAria2WebReply(unittest.TestCase):
    RPC_URL = '127.0.0.1:6808/jsonrpc'
    ARIANG_BASE = 'http://192.168.1.10:6880'
    SECRET = 'my-super-rpc-secret'

    def test_default_reply_never_contains_secret(self):
        message, contains_secret = build_aria2_web_reply(
            self.RPC_URL, self.ARIANG_BASE, self.SECRET, share_secret=False)
        self.assertFalse(contains_secret)
        self.assertNotIn(self.SECRET, message)
        self.assertNotIn('bXktc3VwZXItcnBjLXNlY3JldA', message)
        self.assertIn('已隐藏', message)

    def test_default_reply_still_has_endpoint(self):
        message, _ = build_aria2_web_reply(self.RPC_URL, self.ARIANG_BASE, self.SECRET)
        self.assertIn('AriaNg: http://192.168.1.10:6880/', message)
        self.assertIn('ws://192.168.1.10:6808/jsonrpc', message)

    def test_share_secret_opt_in_embeds_base64(self):
        import base64
        message, contains_secret = build_aria2_web_reply(
            self.RPC_URL, self.ARIANG_BASE, self.SECRET, share_secret=True)
        self.assertTrue(contains_secret)
        expected = base64.b64encode(self.SECRET.encode()).decode()
        self.assertIn(expected, message)
        self.assertIn('请勿转发', message)

    def test_missing_port_falls_back_to_6808(self):
        message, _ = build_aria2_web_reply('127.0.0.1/jsonrpc', 'http://h:6880', 'x')
        self.assertIn('ws://h:6808/jsonrpc', message)

    def test_normalize_rpc_endpoints_tls_and_plain(self):
        self.assertEqual(
            normalize_rpc_endpoints('127.0.0.1:6800/jsonrpc'),
            ('http://127.0.0.1:6800/jsonrpc', 'ws://127.0.0.1:6800/jsonrpc'),
        )
        self.assertEqual(
            normalize_rpc_endpoints('https://aria2.example.com/jsonrpc'),
            ('https://aria2.example.com/jsonrpc', 'wss://aria2.example.com/jsonrpc'),
        )


if __name__ == '__main__':
    unittest.main()
