# Deployment

Both options fit a small VPS (1 vCPU, a few GB of RAM): the listener uses well under 100 MB of RAM and is idle most of the time. Choose one.

|  | Docker compose | systemd |
|---|---|---|
| Isolation | container, read-only filesystem, no capabilities | systemd sandboxing (`ProtectSystem=strict`, ...) |
| Passphrase | Docker secret (a file only root and the container user can read) | systemd credential, encrypted at rest |
| Restart on failure | `restart: unless-stopped` + healthcheck | `Restart=always` + watchdog |
| Agent calls | `docker compose exec listener signaltap next` | `sudo -u signaltap signaltap next` |

Do the Telegram login on the server itself. Copying a session around only adds places where it can leak.

---

## Option A: Docker compose (recommended, updates itself)

The server needs no source code: it runs the image that GitHub builds on every push to main (see "Automatic updates" below), from a folder holding `compose.yaml`, `.env`, `data/` and `secrets/`.

```bash
sudo install -d -m 755 /opt/signaltap && cd /opt/signaltap
# The two files from the repo (or scp them from your machine)
gh api repos/K4speeer/signaltap/contents/compose.yaml -H 'Accept: application/vnd.github.raw' | sudo tee compose.yaml >/dev/null
gh api repos/K4speeer/signaltap/contents/deploy/docker/env.example -H 'Accept: application/vnd.github.raw' | sudo tee .env >/dev/null

# While the repo is private, the image is too: log in once with a GitHub token
# that has only the read:packages scope (github.com/settings/tokens).
sudo docker login ghcr.io -u K4speeer

# Folders for data and secrets, private to the container user (uid 10001)
mkdir -p data secrets && chmod 700 data secrets
( umask 077
  read -rsp 'Session passphrase (12+ characters): ' P; echo; printf '%s' "$P" > secrets/passphrase
  read -rsp 'Bot token (Enter for none): ' T; echo; printf '%s' "$T" > secrets/bot_token
  unset P T )
sudo chown -R 10001:10001 data secrets

sudo docker compose pull
docker compose run --rm listener setup        # API id and hash
docker compose run --rm listener login        # phone, code, 2FA; uses the passphrase secret
docker compose run --rm listener list-ids
docker compose run --rm listener channels add -1001234567890
docker compose run --rm listener keywords add buy
docker compose run --rm listener check

docker compose up -d                          # the listener (+ the bot if .env has COMPOSE_PROFILES=bot)
docker compose logs -f listener
```

The bot secret file must exist even if you don't run the bot (it may be empty). To run the bot inside the listener container instead of its own, set `bot.in_listener: true`, add `signaltap_bot_token` to the listener's `secrets` and `SIGNALTAP_BOT_TOKEN_FILE: /run/secrets/signaltap_bot_token` to its `environment`, and don't start the `bot` profile. Configuration changes made with `docker compose run --rm listener channels add ...` are picked up by the running listener within 30 seconds.

The agent claims events with `docker compose exec listener signaltap next` (and `ack` / `fail`). An MCP agent on the same server uses `docker compose exec -T listener signaltap mcp serve` as its command, after `docker compose exec listener signaltap mcp enable` (read the warning it shows). If the agent runs in a container of its own, mount `./data` and give it the same uid, or call the commands through `docker compose exec`.

Limits in `compose.yaml`: listener 256 MB / 0.5 CPU, bot 128 MB / 0.25 CPU. Logs rotate at 3 × 10 MB.

Run the `docker compose` commands as root or as a user in the `docker` group, from `/opt/signaltap`.

### Automatic updates

`.github/workflows/release.yml` runs the tests on every push to main and every `v*` tag, and only if they pass publishes the image to `ghcr.io/k4speeer/signaltap`. On the server, a timer checks for a new image and restarts only what changed. The data, session and config in `data/` are kept.

Auto-update is a setting in `.env` (`AUTO_UPDATE`, `AUTO_UPDATE_INTERVAL`), managed with the `signaltap-update` command. Install it once (fetch the three files from `deploy/docker/` with `gh api` like `compose.yaml` above):

```bash
sudo install -m 755 signaltap-update /usr/local/bin/
sudo cp signaltap-update.service signaltap-update.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo signaltap-update on            # switch auto-update on (starts the timer)
```

Then:

```bash
signaltap-update status             # on or off, interval, next and last check, running image
sudo signaltap-update off           # switch it off; the server stays on its current image
sudo signaltap-update on            # switch it back on
sudo signaltap-update interval 1h   # check every hour instead of every 15 minutes
sudo signaltap-update now           # update right now, even while auto-update is off
journalctl -u signaltap-update      # what each check did
```

`on` and `off` change both the `.env` setting and the timer. If you only edit `AUTO_UPDATE=off` in `.env`, the timer still fires but does nothing.

`SIGNALTAP_TAG` in `.env` decides what an update gets:

| Value | Updates to |
|---|---|
| `main` | every change merged to main; good while testing |
| `latest` | tagged releases only: bump `__version__`, then `git tag v0.1.1 && git push --tags` |
| `0.1.1` | nothing new; pinned to one release |

To go back after a bad update, set `SIGNALTAP_TAG` to the previous `sha-<commit>` or version and run `sudo signaltap-update now`. A restart is safe: the listener re-reads recent messages at start-up, and claimed events stay claimed.

---

## Option B: systemd (no Docker)

Tested with the hardening options of systemd 250+ (Ubuntu 24.04 ships 255).

```bash
# 1. A system user and its private state folder
sudo useradd --system --home-dir /var/lib/signaltap --shell /usr/sbin/nologin signaltap
sudo install -d -m 700 -o signaltap -g signaltap /var/lib/signaltap

# 2. uv, and SignalTap installed as a tool outside any home folder
curl -LsSf https://astral.sh/uv/install.sh | sudo env UV_INSTALL_DIR=/usr/local/bin sh
sudo env UV_TOOL_DIR=/opt/signaltap UV_TOOL_BIN_DIR=/usr/local/bin \
    UV_PYTHON_INSTALL_DIR=/opt/signaltap/python \
    uv tool install git+https://github.com/K4speeer/signaltap   # a private repo needs a token in the URL

# 3. Configure and log in as the service user (choose the passphrase here)
alias st='sudo -u signaltap env SIGNALTAP_HOME=/var/lib/signaltap signaltap'
st setup
st login
st list-ids
st channels add -1001234567890
st keywords add buy

# 4. Give the same passphrase to systemd, encrypted at rest
sudo install -d -m 700 /etc/credstore.encrypted
read -rsp 'Session passphrase: ' P; echo
printf '%s' "$P" | sudo systemd-creds encrypt --name=passphrase - \
    /etc/credstore.encrypted/signaltap-passphrase
unset P

# 5. Install and start the service
sudo cp deploy/systemd/signaltap.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now signaltap
journalctl -u signaltap -f
```

**Status bot:** encrypt the token the same way (`--name=bot_token`, file `/etc/credstore.encrypted/signaltap-bot-token`), find your id with `st bot --whoami` (it needs the token in `SIGNALTAP_BOT_TOKEN_FILE` for that one run), set it with `st config set bot.admin_ids <id>`, install `deploy/systemd/signaltap-bot.service`, and run `systemctl enable --now signaltap-bot`. To run the bot inside the listener instead, set `st config set bot.in_listener true`, uncomment the `bot_token` line in `signaltap.service`, and skip `signaltap-bot.service`.

**No `systemd-creds`?** (systemd older than 250) Put the passphrase in `/etc/signaltap/passphrase` (owner root, mode 600) and switch the unit to the commented `LoadCredential=` line.

**Agent access:** the queue lives in `/var/lib/signaltap` (mode 700). Run the agent's commands as the service user, e.g. `sudo -u signaltap env SIGNALTAP_HOME=/var/lib/signaltap signaltap next`, or run the agent itself as `signaltap`. A sudoers rule can limit another user to exactly `signaltap next`, `ack` and `fail`.

**Updating:** this option has no automatic updates (use Option A for that): `sudo env UV_TOOL_DIR=/opt/signaltap UV_TOOL_BIN_DIR=/usr/local/bin uv tool upgrade signaltap && sudo systemctl restart signaltap`.

`systemd-analyze security signaltap` rates the unit around 1.7 ("OK").

---

## Health and restarts

- The listener writes a heartbeat every 30 seconds. `signaltap health` (Docker healthcheck) fails if it is older than 90 seconds or Telegram is disconnected. Under systemd, the same heartbeat feeds `WatchdogSec`.
- When the connection to Telegram is lost for good, `run` exits with code 1 and is restarted. If the session was revoked, it exits with code 2 and tells you to log in again.
- Run as its own process (the default), the status bot notices a dead listener and tells you on Telegram. Run inside the listener (`bot.in_listener: true`), it goes down with it, so it cannot warn you about that.
