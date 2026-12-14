import asyncio
import base64
import html
import os
import re
import shutil
from collections.abc import Iterable
from pathlib import Path
from urllib.parse import urlparse

# 精确禁止直接清空或作为下载目录的顶层目录（其下的专用子目录如 /root/downloads、/mnt/disk1/dl 允许使用）
FORBIDDEN_EXACT_PATHS = {
    os.sep,
    '/home', '/media', '/mnt', '/opt', '/root', '/srv', '/tmp',
}

# 整棵目录树禁止访问的系统与应用目录（自身及任意层级子目录一律拒绝，如 /app/db、/etc/ssl、/var/lib）
FORBIDDEN_TREE_PATHS = (
    '/bin', '/boot', '/dev', '/etc', '/lib', '/lib64',
    '/proc', '/run', '/sbin', '/sys', '/usr', '/var', '/app',
)

_HTTP_FTP_URI_RE = re.compile(r'^(?:https?|s?ftp)://\S+$', re.IGNORECASE)
_MAGNET_URI_RE = re.compile(
    r'magnet:\?xt=urn:(?:btih:(?:[0-9a-fA-F]{40}|[A-Za-z2-7]{32})|btmh:[0-9a-fA-F]+)[^\s]*'
)


def escape_html(value) -> str:
    """转义不可信文本，用于 parse_mode='html' 的消息插值。

    aria2 里种子名/文件名完全由下载源决定，直接拼接会让对方有机会注入
    <a href>、<b> 之类的标签（钓鱼链接、伪造管理员消息样式）。
    """
    if value is None:
        return ''
    return html.escape(str(value), quote=False)


def is_admin(sender_id, admin_id) -> bool:
    """容错比较发送者 id 与 ADMIN_ID（配置里可能是 int 或 str）。"""
    try:
        return int(sender_id) == int(admin_id)
    except (TypeError, ValueError):
        return False


def truncate_label(text, limit: int = 60) -> str:
    """截断 inline 按钮文本：Telegram 限制 64 字符，超长会导致发送失败。"""
    label = str(text or '').strip() or '未命名'
    if len(label) <= limit:
        return label
    return label[:max(limit - 1, 1)] + '…'


def mask_secret(secret) -> str:
    """脱敏提示：只告诉长度，不回显任何明文字符。"""
    if not secret:
        return '未配置'
    return f'已隐藏（{len(str(secret))} 位）'


def _is_relative_to(path: Path, base: Path) -> bool:
    try:
        path.relative_to(base)
        return True
    except ValueError:
        return False


def _validate_target_dir(
    path,
    home: str | None = None,
    allowed_roots: Iterable[str] | None = None,
    must_exist: bool = True,
) -> tuple[bool, str]:
    """统一校验下载/清空目标目录的安全性。"""
    raw = str(path or '').strip()
    if not raw:
        return False, '目录为空'
    if '\x00' in raw:
        return False, '路径包含非法字符'
    if not os.path.isabs(raw):
        return False, '必须使用绝对路径'

    real = os.path.realpath(raw)
    real_path = Path(real)

    if real in FORBIDDEN_EXACT_PATHS:
        return False, '拒绝对系统顶层目录执行此操作'

    for tree in FORBIDDEN_TREE_PATHS:
        if _is_relative_to(real_path, Path(tree)):
            return False, '拒绝对系统或程序目录执行此操作'

    if len(real_path.parts) < 2:
        return False, '目录层级过浅'

    home_dir = os.path.realpath(home or os.path.expanduser('~'))
    home_path = Path(home_dir)
    if real == home_dir:
        return False, '拒绝操作用户主目录'

    # 禁止操作主目录下的隐藏配置目录（如 ~/.ssh、~/.config）
    if _is_relative_to(real_path, home_path):
        rel_parts = real_path.relative_to(home_path).parts
        if rel_parts and rel_parts[0].startswith('.'):
            return False, '拒绝操作主目录下的隐藏配置目录'

    roots = [str(r).strip() for r in (allowed_roots or ()) if str(r).strip()]
    if roots:
        resolved_roots = [Path(os.path.realpath(r)) for r in roots]
        if not any(_is_relative_to(real_path, root) for root in resolved_roots):
            return False, '目录不在允许的下载根目录白名单内'

    if must_exist and not os.path.isdir(real):
        return False, '目录不存在'
    if not must_exist and os.path.exists(real) and not os.path.isdir(real):
        return False, '目标路径已存在且不是目录'

    return True, ''


def is_safe_clean_path(
    path,
    home: str | None = None,
    allowed_roots: Iterable[str] | None = None,
) -> tuple[bool, str]:
    """清空下载目录前的白名单校验。

    返回 (ok, reason)。只有明确指向一个安全、真实存在的目录时才允许清空，
    同时拦截 /etc/xxx、/var/xxx、/app/db 等系统与程序子目录。
    """
    return _validate_target_dir(path, home=home, allowed_roots=allowed_roots, must_exist=True)


def is_safe_download_dir(
    path,
    home: str | None = None,
    allowed_roots: Iterable[str] | None = None,
) -> tuple[bool, str]:
    """/path 设置下载目录时的路径安全校验（允许尚不存在的新目录，由 aria2 自动创建）。"""
    return _validate_target_dir(path, home=home, allowed_roots=allowed_roots, must_exist=False)


def clear_directory_contents(target_dir: str) -> tuple[int, list[str]]:
    """清空目录内的所有子项，但保留目标目录（及挂载点本身）不被删除。"""
    removed = 0
    errors: list[str] = []
    with os.scandir(target_dir) as entries:
        for entry in entries:
            try:
                if entry.is_dir(follow_symlinks=False):
                    shutil.rmtree(entry.path)
                else:
                    os.unlink(entry.path)
                removed += 1
            except OSError as exc:
                errors.append(f'{entry.name}: {exc}')
    return removed, errors


async def imgCoverFromFile(input_path: str, output_path: str, timeout: float = 30.0) -> None:
    """调用系统 ffmpeg 提取视频首帧作为缩略图（纯标准库实现，无需 ffmpy3）。"""
    proc = await asyncio.create_subprocess_exec(
        'ffmpeg',
        '-y',
        '-i', str(input_path),
        '-vframes', '1',
        '-loglevel', 'error',
        str(output_path),
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        _, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        raise TimeoutError('ffmpeg 生成缩略图超时')

    if proc.returncode != 0:
        err_text = (stderr or b'').decode('utf-8', errors='replace').strip()
        raise RuntimeError(f'ffmpeg 退出码 {proc.returncode}: {err_text}')


def get_file_name(task: dict) -> str:
    """安全提取 aria2 任务展示名称，兼容磁力元数据、BT 与普通 HTTP 任务。"""
    if not isinstance(task, dict):
        return ''

    bt = task.get('bittorrent')
    if isinstance(bt, dict):
        info = bt.get('info')
        if isinstance(info, dict) and info.get('name'):
            return str(info['name'])
        files = task.get('files') or []
        if files and isinstance(files[0], dict):
            raw_path = str(files[0].get('path') or '')
            return os.path.basename(raw_path) or raw_path
        return ''

    files = task.get('files') or []
    if not files or not isinstance(files[0], dict):
        return ''

    first_file = files[0]
    raw_path = str(first_file.get('path') or '').rstrip('/')
    filename = os.path.basename(raw_path)
    if not filename:
        uris = first_file.get('uris') or []
        if uris and isinstance(uris[0], dict):
            uri = str(uris[0].get('uri') or '')
            if uri:
                pa = urlparse(uri)
                filename = os.path.basename(pa.path)
    return filename


def progress(total_length, completed_length) -> str:
    try:
        total = int(total_length)
        completed = int(completed_length)
    except (TypeError, ValueError):
        return '0.00%'
    if total > 0:
        return f'{completed / total * 100:.2f}%'
    return '0.00%'


def hum_convert(value) -> str:
    """将字节数格式化为人类可读的单位字符串（B ~ EB），始终返回合法字符串。"""
    try:
        num = float(value)
    except (TypeError, ValueError):
        return '0.00B'
    if num <= 0:
        return '0.00B'

    units = ('B', 'KB', 'MB', 'GB', 'TB', 'PB', 'EB')
    for unit in units[:-1]:
        if num < 1024.0:
            return f'{num:.2f}{unit}'
        num /= 1024.0
    return f'{num:.2f}{units[-1]}'


def byte2_readable(size) -> str:
    """兼容旧接口：统一使用准确的二进制单位换算。"""
    return hum_convert(size)


def extract_download_uris(text: str) -> list[str]:
    """从用户输入文本中提取合法的 HTTP(S)/FTP 下载链接与磁力链接（支持 40 位 Hex 与 32 位 Base32）。"""
    if not text:
        return []
    uris: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if _HTTP_FTP_URI_RE.match(line):
            uris.append(line)
            continue
        magnets = _MAGNET_URI_RE.findall(line)
        if magnets:
            uris.extend(magnets)
    return uris


def format_task_block(task: dict, bold_title: bool = False) -> str | None:
    """格式化单条任务详情文本（HTML 转义安全）。"""
    file_name = get_file_name(task)
    if not file_name:
        return None
    completed_length = int(task.get('completedLength') or 0)
    total_length = int(task.get('totalLength') or 0)
    download_speed = int(task.get('downloadSpeed') or 0)

    prog = progress(total_length, completed_length)
    size = byte2_readable(total_length)
    speed = hum_convert(download_speed)
    escaped_name = escape_html(file_name)
    title = f'<b>{escaped_name}</b>' if bold_title else escaped_name
    return (
        f'任务名称: {title}\n'
        f'进度: {prog}\n'
        f'大小: {size}\n'
        f'速度: {speed}/s\n\n'
    )


def split_message_chunks(blocks: Iterable[str], max_len: int = 3800) -> list[str]:
    """将多段文本按 Telegram 单条消息长度上限安全分片，避免 MessageTooLongError。"""
    chunks: list[str] = []
    current = ''
    for block in blocks:
        if not block:
            continue
        if len(block) > max_len:
            if current:
                chunks.append(current)
                current = ''
            for idx in range(0, len(block), max_len):
                chunks.append(block[idx:idx + max_len])
            continue
        if len(current) + len(block) > max_len:
            chunks.append(current)
            current = block
        else:
            current += block
    if current:
        chunks.append(current)
    return chunks


def normalize_rpc_endpoints(rpc_url: str) -> tuple[str, str]:
    """将配置中的 RPC_URL 规范化为 (http_url, ws_url)，支持带或不带协议头及 TLS。"""
    raw = str(rpc_url or '').strip()
    if not raw:
        return 'http://127.0.0.1:6800/jsonrpc', 'ws://127.0.0.1:6800/jsonrpc'

    if '://' in raw:
        parsed = urlparse(raw)
        scheme = parsed.scheme.lower()
        rest = raw.split('://', 1)[1]
        secure = scheme in ('https', 'wss')
    else:
        rest = raw
        secure = False

    http_scheme = 'https' if secure else 'http'
    ws_scheme = 'wss' if secure else 'ws'
    return f'{http_scheme}://{rest}', f'{ws_scheme}://{rest}'


def build_aria2_web_reply(rpc_url, ariang_base, rpc_secret, share_secret: bool = False) -> tuple[str, bool]:
    """生成 /web 的回复文本。

    默认（share_secret=False）只给地址和脱敏提示，绝不会把 RPC 密钥写进消息；
    显式开启后才生成内嵌 base64(密钥) 的 AriaNg 深链。返回 (文本, 是否含明文密钥)。
    """
    raw_rpc = str(rpc_url or '').strip()
    ws_proto = 'ws'
    if '://' in raw_rpc:
        parsed_rpc = urlparse(raw_rpc)
        if parsed_rpc.scheme.lower() in ('https', 'wss'):
            ws_proto = 'wss'
        raw_rpc = raw_rpc.split('://', 1)[1]

    host_port, _, rpc_path = raw_rpc.partition('/')
    rpc_port = host_port.partition(':')[2] or '6808'
    ws_host = urlparse(ariang_base or '').hostname or host_port.partition(':')[0]
    base = str(ariang_base or '').rstrip('/')

    if not share_secret:
        return (
            f'AriaNg: {base}/\n'
            f'RPC 地址: {ws_proto}://{ws_host}:{rpc_port}/{rpc_path}\n'
            f'RPC 密钥: {mask_secret(rpc_secret)}（请在 AriaNg 设置页手动填写）\n'
            '如需直接生成带密钥的深链，在 config.yml 里设置 ARIANG_SHARE_SECRET: true'
        ), False

    key = base64.b64encode(str(rpc_secret).encode('utf-8')).decode('utf-8')
    return (
        f'{base}/#!/settings/rpc/set/{ws_proto}/{ws_host}/{rpc_port}/{rpc_path}/{key}\n'
        '⚠️ 该链接内嵌 RPC 密钥（ARIANG_SHARE_SECRET=true），会留在聊天记录里，请勿转发或截图外发。'
    ), True
