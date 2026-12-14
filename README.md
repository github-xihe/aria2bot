# ariabot

aria2 telegram bot

### 特点

1. 基于电报机器人控制aria2，自行设置下载完成后是否上传telegram
2. ~~多用户，每个用户只能看到自己的任务~~，单用户现在，多用户没什么用
3. 支持 `批量` 添加 http、磁力、种子下载
4. 支持自定义目录下载,使用 /path 命令设置
5. 自己实现 `aria2c` `jsonrpc` 调用 增加断开重连功能
6. 命令 /web 获取在线 ariaNg web控制地址，方便跳转
7. 下载实时进度、上传实时进度显示

### 缺点

1. 由于电报单个文件2G限制,超过2g文件将上传失败,可以使用手机号登陆方式去实现会员最大4g文件上传

### 如何安装

1.重命名 db/config.example.yml 为 config.yml

设置参数
```yaml
API_ID: xxxx
API_HASH: xxxxxxxx
BOT_TOKEN: xxxx:xxxxxxxxxxxx
ADMIN_ID: 管理员ID
FORWARD_ID: 文件转发目标id
#默认是否上传到电报 true 或者 false
UP_TELEGRAM: true
#aria2c 设置
RPC_SECRET: xxxxxxx
RPC_URL: xxxxxx:6800/jsonrpc
#AriaNg 前端地址（/web 命令生成深链用）；留空回退 http://127.0.0.1:6880
ARIANG_BASE: http://192.168.1.10:6880
#/web 是否下发内嵌 base64(RPC_SECRET) 的深链，默认 false（只给地址+脱敏密钥，需手动填写）
ARIANG_SHARE_SECRET: false

#代理ip 不需要留空,目前代理只支持代理bot，aria2c 连接不支持代理目前
PROXY_IP: 
PROXY_PORT:
```

2.启动

安装 docker

```
curl -fsSL get.docker.com -o get-docker.sh&&sh get-docker.sh &&systemctl enable docker&&systemctl start docker
```

下载库到本地

```bash
git clone https://github.com/github-xihe/aria2bot.git
```

删除容器（如果容器存在）

```
docker compose down
```

后台启动

```yaml
docker compose up -d --build
```

查看日志

```yaml
docker compose logs -f --tail=4000
```

### 镜像说明（2026-10 安全基线升级）

- 预构建镜像：`ghcr.io/github-xihe/aria2bot:latest`（linux/amd64）
- 基础镜像：`python:3.13-alpine`（Alpine 3.24），替换已 EOL 的 `python:3.11.3-slim-buster`；镜像约 65MB
- 依赖升级并锁定：`aiohttp 3.14.5` / `telethon 1.46.0` / `websockets 17.4` / `PyYAML 6.0.4` / `python-socks 3.2.2`（移除未使用的 `websocket-client`、`async_timeout` 及不再维护的 `ffmpy3`）
- 容器内以非 root 用户 `aria2bot`（uid/gid 1000）运行，支持 `SIGINT` 优雅退出
- 不内置 ffmpeg（Debian 版会额外拖入 mesa/LLVM 等 400MB+ 依赖）：mp4 上传时若系统无 ffmpeg，自动降级为无缩略图发送；需要缩略图可自行在镜像里加 ffmpeg 或在宿主机挂载静态版
- 构建采用多阶段 + venv；运行镜像已剔除 pip/setuptools/wheel 与 .pyc，不含编译工具链

非 root 运行要求 `./db` 与挂载的下载目录对该用户可写（Telegram 会话文件会写成 `db/bot.session`）：

```bash
mkdir -p ./db ./downloads
sudo chown -R 1000:1000 ./db ./downloads
```

如需匹配宿主机其他用户，构建时指定 uid/gid：

```bash
docker build \
  --build-arg APP_UID=$(id -u) \
  --build-arg APP_GID=$(id -g) \
  -t your-name/aria2bot:latest .
```

### 安全与稳定性说明（2026-11 ~ 2026-12 加固）

- **回调与菜单鉴权**：所有命令、inline 按钮回调与控制键盘均校验 `ADMIN_ID`；非管理员发送 `/start` 仅回显自身 ID 以便初始化配置，不会下发控制键盘。
- **/web 默认不下发密钥**：默认只返回 AriaNg 地址、RPC 地址和脱敏后的密钥提示；需要一键深链时显式设置 `ARIANG_SHARE_SECRET: true`，此时密钥（base64）会留在 Telegram 聊天记录里，请自行评估。
- **日志脱敏与消息转义**：RPC 日志不输出 `token:<RPC_SECRET>`；所有进入 `parse_mode='html'` 的文件名、路径与错误信息均做 HTML 转义，防止标签注入。
- **路径目录树保护与清空二次确认**：`/path` 与 `❌ ❌ 清空已完成/停止` 会拦截 `/`、`/etc/*`、`/var/*`、`/usr/*`、`/app/*`（含 `/app/db`）、家目录及隐藏配置目录，并支持通过 `ALLOWED_DOWNLOAD_DIRS` 配置下载根目录白名单；存在正在下载/等待中的任务时拒绝清空，清空时仅删除目录子项而不破坏 Docker 挂载点本身。
- **配置与连接健壮性**：`config.yml` 使用 `yaml.safe_load` 并支持同名环境变量覆盖；Aria2 主动 RPC 统一复用 `aiohttp` 连接池，WebSocket 采用指数退避重连与非阻塞事件分发，大文件上传支持并发限流。
- **CI 供应链与质量门禁**：GitHub Actions 全部固定到 commit SHA，`build` 绑定 `ruff` 静态检查与单元测试前置通过，并启用 Dependabot 跟踪 pip / actions / docker 更新。
- 单元测试：`python -m unittest discover -s tests -v`（`util.py` 仅依赖标准库，完整套件覆盖 `util`、`configer`、`async_aria2_client` 与 `app`）。

### 自行安装aria2

aria2 一键安装脚本

```yaml
https://github.com/P3TERX/aria2.sh
```

### 应用截图

/help 查看帮助

<img alt="img.png" height="400" src="./img.png" />

### 灵感来自

https://github.com/HouCoder/tele-aria2

多平台构建参考: https://cloud.tencent.com/developer/article/1543689

