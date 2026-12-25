# Banner 下载机器人

[English](README.md) | **简体中文**

向这个 Telegram 机器人发送兼容 Bannergress 的链接，它就会下载 Banner 的任务说明和图片，打包成 ZIP 文件并发回 Telegram。机器人支持私聊、已授权的群组和频道，也可以启用内联模式（Inline）。

## 环境要求

- Python 3.12（代码要求 Python 3.11 或更高版本）
- Telegram 机器人 Token
- 运行机器人的主机能访问 Bannergress
- `python-telegram-bot` 22.8 和 `requests` 2.32.3（详见 `requirements.txt`）

## 安装

```sh
python3.12 -m venv .venv
. .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
cp config.example.json config.json
chmod 600 config.json
```

编辑 `config.json` 中的 Telegram ID 和运行限制。Token 不写入 JSON；将它放入仅运行用户可读的 `runtime/telegram_bot_token`（权限 `0600`），或设置 `TELEGRAM_BOT_TOKEN`。机器人启动时会读取 secret 文件。管理员修改白名单时，机器人会以原子方式保存更改。

首次运行时，可在前台启动机器人，检查它能否正常运行。

```sh
.venv/bin/python bot.py
```

生产环境使用唯一的 Docker 容器 `banner-bot`：先准备 `runtime/` 数据目录和 secret，再运行 `docker compose up -d --build`。Compose 使用非 root 用户、只读镜像根目录、`/data` 持久挂载和轮询心跳健康检查；不要同时运行 systemd 版本。请勿将 `config.json`、SQLite 数据库、日志、secret 和备份放入源代码仓库。

## 配置项

| 配置项 | 用途 |
| --- | --- |
| `TELEGRAM_BOT_TOKEN_FILE` | 仅运行用户可读的 token 文件路径，默认 `/run/secrets/telegram_bot_token`。 |
| `admin_user_ids` | 机器人管理员的 Telegram 用户 ID。 |
| `allowed_user_ids` | 可以在私聊和已授权群组中下载文件的用户 ID。 |
| `allowed_group_ids` | 已授权的群组或超级群组 ID。 |
| `allowed_channel_ids` | 已授权的频道 ID。 |
| `inline_storage_chat_id` | 用于暂存内联结果的私有频道 ID。省略此项或设为 `null` 可关闭内联发送功能。 |
| `download_concurrency` | 同时运行的下载任务数，默认为 `3`。 |
| `download_queue_limit` | 排队和运行中的任务总数上限，默认为 `15`。并发数和任务上限须满足 `1 <= concurrency <= limit <= 100`。 |

请参阅 [`config.example.json`](config.example.json)。切勿提交真实的 `config.json` 或机器人 Token。

## 历史记录与 Telegram 文件缓存

每个机器人都有独立的 SQLite 数据库，文件名为 `usage_history-<bot_id>.sqlite3`，与 `bot.py` 位于同一目录。数据库保存用户请求记录和 Telegram 文档的 `file_id`，服务器**不保留 ZIP 文件内容**。

下载成功且内容完整的 ZIP 文件可通过 Telegram 文件缓存重新发送。缓存有效期最长为 7 天，最多保留 512 条 Banner 记录。未完成的下载不会进入缓存。如果缓存不可用，或 Telegram 明确拒绝缓存中的文件 ID，机器人会重新下载并上传文件。

在私聊中发送 `/history`，或在主面板点击“我的下载记录”。点击相应记录旁的“再次获取”或“重试”，机器人就会把文件发送到当前私聊。

每个机器人的历史记录和缓存相互独立。历史记录不会自动过期。删除数据库会同时清除历史记录和缓存中的文件引用。确认要清除这两类数据后，请先停止容器，再删除数据库。

## 检查

发布前，请在安装机器人时使用的 Python 环境中运行以下检查。

```sh
TELEGRAM_BOT_TOKEN=fake python3 -m unittest discover -s tests -v
python3 -B -c "from pathlib import Path; [compile(p.read_text(), str(p), 'exec') for p in Path('.').glob('*.py')]"
```

## 安全与发布说明

- `.gitignore` 已排除 `config.json`、访问权限和申请状态文件、身份缓存、SQLite 数据库以及 Python 字节码。
- 创建 SQLite 数据库时，只有文件所有者拥有访问权限。请限制对机器人运行账户的访问。如需保留历史记录，请将数据库纳入私有备份。
- 本项目采用 [MIT 许可证](LICENSE)。
