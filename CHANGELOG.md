# Changelog

All notable changes to this project are documented here. The format follows [Keep a Changelog](https://keepachangelog.com/), and versions follow [Semantic Versioning](https://semver.org/).

## [0.1.0] - unreleased

First release, a rewrite of an earlier prototype.

### Added
- Status bot messages use Telegram formatting (bold headings, quoted message text); text from watched chats is escaped, and a message Telegram cannot parse is resent as plain text. Owners get a command menu when they type `/`; nobody else sees it.
- Tested live against real Telegram, including the status bot; see `docs/smoke-test.md`.
- Read-only listener for chosen Telegram chats, including private chats by id; updates from every other chat are dropped immediately.
- `list-ids` with kind, public/private, a monitored marker, search and JSON output; `t.me/c/...` links accepted as chat ids.
- Event queue with a signal lifecycle: `signal`, `update` and `delete` events, superseding of unclaimed events, and expiry of unclaimed signals.
- Agent commands with JSON output: `next` (atomic claim, optional wait), `ack`, `fail`, `show`, `events`, `pause` / `resume`.
- Encrypted Telegram session (AES-256-GCM, scrypt), strict permission checks, and secrets read from files, systemd credentials or the environment.
- `logout` and `passphrase` commands.
- `config show/get/set/unset/set-api-hash/path/edit` to manage settings; every change, including one made in `$EDITOR`, is validated before it is saved.
- Status bot: health alerts, expired, failed and stuck alerts, optional signal notices, `/status`, `/pending`, `/last` (`/recent`), `/stuck`, `/pause`, `/resume`. Off unless a bot token and an owner id are set; it never replies to anyone else. Runs on its own (`signaltap bot`) or inside the listener (`bot.in_listener`). `signaltap bot --whoami` finds the owner id.
- Heartbeat started before the catch-up, systemd `Type=notify` and watchdog support.
- Docker image (non-root, read-only), compose file, hardened systemd units, CI, Dependabot.
- MCP server (`signaltap mcp serve`, optional extra `signaltap[mcp]`): `next_signal`, `ack`, `fail`, `get_event`, `list_events`, `status`, and `pause` / `resume` with `--allow-control`. It opens only the queue, never the Telegram session. It refuses to start until the prompt-injection warning is accepted with `signaltap mcp enable`, and marks message text as untrusted in every result.
- Release workflow: tested images published to `ghcr.io` on every push to main and every `v*` tag; `signaltap-update` switches automatic updates of a Docker server on or off, sets how often it checks, or updates at once.
