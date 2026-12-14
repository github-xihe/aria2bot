import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

import yaml

_PLACEHOLDERS = {'xxxx', 'xxxxxxx', 'xxxxxxxx', 'xxxx:xxxxxxxxxxxx', '管理员id', '转发id', '文件转发目标id'}


def _parse_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in ('1', 'true', 'yes', 'on'):
        return True
    if text in ('0', 'false', 'no', 'off', ''):
        return False
    return default


def _parse_optional_int(value: Any) -> int | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text or text.lower() in _PLACEHOLDERS:
        return None
    try:
        return int(text)
    except ValueError:
        return None


def _parse_optional_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text or text.lower() in _PLACEHOLDERS:
        return None
    return text


def _parse_str_list(value: Any) -> list[str]:
    if not value:
        return []
    if isinstance(value, (list, tuple)):
        return [str(item).strip() for item in value if str(item).strip()]
    return [part.strip() for part in str(value).split(',') if part.strip()]


@dataclass(frozen=True)
class AppConfig:
    api_id: int | None = None
    api_hash: str | None = None
    bot_token: str | None = None
    admin_id: int | None = None
    forward_id: int | None = None
    up_telegram: bool = False
    rpc_secret: str = ''
    rpc_url: str = '127.0.0.1:6800/jsonrpc'
    ariang_base: str = 'http://127.0.0.1:6880'
    ariang_share_secret: bool = False
    proxy_ip: str | None = None
    proxy_port: int | None = None
    allowed_download_dirs: list[str] = field(default_factory=list)

    def validate(self) -> list[str]:
        """检查启动必填项，返回可读错误列表（为空表示校验通过）。"""
        errors: list[str] = []
        if not self.api_id:
            errors.append('API_ID 未配置或不是有效整数')
        if not self.api_hash:
            errors.append('API_HASH 未配置')
        if not self.bot_token:
            errors.append('BOT_TOKEN 未配置')
        if not self.admin_id:
            errors.append('ADMIN_ID 未配置或不是有效整数')
        if not self.rpc_url:
            errors.append('RPC_URL 未配置')
        if self.proxy_ip and not self.proxy_port:
            errors.append('配置了 PROXY_IP 但缺少有效的 PROXY_PORT')
        return errors


def load_config(
    config_path: str | None = None,
    env: Mapping[str, str] | None = None,
) -> AppConfig:
    """加载配置：支持 YAML 文件与环境变量覆盖；文件不存在时不抛异常，便于环境变量部署和单元测试。"""
    environ = os.environ if env is None else env
    path = config_path or environ.get('ARIA2BOT_CONFIG', './db/config.yml')

    raw: dict[str, Any] = {}
    if path and os.path.isfile(path):
        with open(path, 'r', encoding='utf-8') as f:
            # safe_load 而不是 FullLoader：配置文件是纯数据，不允许 Python 标签构造
            loaded = yaml.safe_load(f)
            if isinstance(loaded, dict):
                raw = loaded

    def pick(key: str, default: Any = None) -> Any:
        if key in environ and environ[key] != '':
            return environ[key]
        return raw.get(key, default)

    rpc_secret_raw = pick('RPC_SECRET', '')
    rpc_secret = '' if rpc_secret_raw is None else str(rpc_secret_raw).strip()

    rpc_url = _parse_optional_str(pick('RPC_URL')) or '127.0.0.1:6800/jsonrpc'
    ariang_base = _parse_optional_str(pick('ARIANG_BASE')) or 'http://127.0.0.1:6880'

    return AppConfig(
        api_id=_parse_optional_int(pick('API_ID')),
        api_hash=_parse_optional_str(pick('API_HASH')),
        bot_token=_parse_optional_str(pick('BOT_TOKEN')),
        admin_id=_parse_optional_int(pick('ADMIN_ID')),
        forward_id=_parse_optional_int(pick('FORWARD_ID')),
        up_telegram=_parse_bool(pick('UP_TELEGRAM'), default=False),
        rpc_secret=rpc_secret,
        rpc_url=rpc_url,
        ariang_base=ariang_base,
        ariang_share_secret=_parse_bool(pick('ARIANG_SHARE_SECRET'), default=False),
        proxy_ip=_parse_optional_str(pick('PROXY_IP')),
        proxy_port=_parse_optional_int(pick('PROXY_PORT')),
        allowed_download_dirs=_parse_str_list(pick('ALLOWED_DOWNLOAD_DIRS')),
    )


CONFIG = load_config()

API_ID = CONFIG.api_id
API_HASH = CONFIG.api_hash
BOT_TOKEN = CONFIG.bot_token
PROXY_IP = CONFIG.proxy_ip
PROXY_PORT = CONFIG.proxy_port
ADMIN_ID = CONFIG.admin_id
FORWARD_ID = CONFIG.forward_id
UP_TELEGRAM = CONFIG.up_telegram
RPC_SECRET = CONFIG.rpc_secret
RPC_URL = CONFIG.rpc_url
ARIANG_BASE = CONFIG.ariang_base
ARIANG_SHARE_SECRET = CONFIG.ariang_share_secret
ALLOWED_DOWNLOAD_DIRS = CONFIG.allowed_download_dirs
