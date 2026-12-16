# Banner Downloader Bot

**English** | [Simplified Chinese](README.zh-CN.md)

Telegram Bot downloads Banner mission descriptions and images from Bannergress-compatible links, packages them into ZIP files, and delivers them in Telegram. The bot supports private chats, authorized groups/channels, and an optional Inline workflow.

## Requirements

- Python 3.12 (Python 3.11 or newer is required by the code)
- A Telegram bot token
- Bannergress network access
- `python-telegram-bot` 22.8 and `requests` (see `requirements.txt`)

## Install

```sh
python3.12 -m venv .venv
. .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
cp config.example.json config.json
chmod 600 config.json
```

Edit `config.json` and replace the example token and Telegram IDs. At least one administrator ID is needed to manage access. The bot reads this file at startup and updates the allowlists atomically when administrators change them.

Start in the foreground for an initial check:

```sh
.venv/bin/python bot.py
```

Run production deployments under a process supervisor such as systemd. Keep `config.json`, the SQLite database, logs, and backups outside public source control.

## Configuration

- `bot_token`: token from BotFather.
- `admin_user_ids`: Telegram user IDs that administer the bot.
- `allowed_user_ids`: users permitted to download in private chats and authorized group contexts.
- `allowed_group_ids`: group/supergroup chat IDs.
- `allowed_channel_ids`: channel chat IDs.
- `inline_storage_chat_id`: optional private channel ID used to stage Inline results; omit or set `null` to disable Inline delivery.
- `download_concurrency`: number of simultaneous download workers (default `3`).
- `download_queue_limit`: total queued and active jobs (default `15`). Must satisfy `1 <= concurrency <= limit <= 100`.

See [`config.example.json`](config.example.json). Never commit the real `config.json` or a bot token.

## History and Telegram file cache

The bot stores user request history and Telegram document `file_id` references in a per-bot SQLite file named `usage_history-<bot_id>.sqlite3` beside `bot.py`. ZIP contents are **not** retained on the server. Complete successful ZIP bundles can be resent from Telegram's file cache for up to seven days (up to 512 Banner entries); incomplete downloads are not cached. When the cache is unavailable or Telegram explicitly rejects a cached file ID, the bot falls back to downloading and uploading again.

In a private chat, send `/history` or open your download history from the start panel. Use the button next to an entry to get the ZIP again or retry the download. The bot sends the file to the current private chat.

Each bot has its own history and cache. History entries do not expire automatically. Delete the database only while the bot is stopped and only if you intend to erase both the history and the cached file references.

## Checks

Run the release checks with the same Python environment used to install the bot:

```sh
python -m unittest discover -s tests -v
python -m compileall -q .
```

## Security and release notes

- `config.json`, access/application state, identity cache, SQLite databases and Python bytecode are excluded by `.gitignore`.
- The SQLite database is created with owner-only permissions. Restrict access to the bot account and include the database in private backups if history retention is required.
- This project uses the [MIT License](LICENSE).
