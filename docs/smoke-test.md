# Manual smoke test against real Telegram

The unit tests run against a fake Telegram client. This checklist covers the parts only real Telegram can check: login, chat discovery, live messages, edits, deletions, a network outage, a restart and the status bot. Run it on a throwaway private channel before a release, or after upgrading Telethon.

It takes about 30 minutes.

## Last run

**2026-12-16**, SignalTap 0.1.0, Telethon 1.46.0, Python 3.13, Linux laptop on Wi-Fi, a private channel created for the test. **Every step passed.** The log lines below are from that run; the account name, account id and chat id are replaced with placeholders.

| Step | Result |
|---|---|
| 1. Login | pass |
| 2. `list-ids` | pass |
| 3. Message without a keyword | pass: stored, no event |
| 4. Message with a keyword | pass: `signal` event, claimed within the same second |
| 5. Edit of a claimed signal | pass: `update` event (rev 1) |
| 6. Delete of a claimed signal | pass: `delete` event with `previous` and `history` |
| 7. Network outage (~3 minutes, a message posted meanwhile) | pass: reconnected by itself, message recovered by the re-check |
| 8. Restart (a new message and an edit made while stopped) | pass: both recovered by the start-up catch-up |
| 9. Bot owner id with `bot --whoami` | pass, after a fix: `--wait` above ~50 s was cut short |
| 10. Bot commands and new-event alerts | pass |
| 11. `/pause` and `/resume` | pass: `next` returns `{"event": null, "paused": true}` |
| 12. Stuck-claim and expiry alerts | pass |
| 13. Listener down and back alerts | pass |
| 14. Bot inside the listener (`bot.in_listener`) | pass |

Fixed during the run: `bot --whoami --wait N` gave up after about 50 seconds (Telegram caps one long poll), and Ctrl-C on `signaltap bot` took up to a minute. The bot's messages were also given HTML formatting and an owner-only command menu.

## Setup

Use a separate home so the test never touches a real config or queue, and keep it out of the repository:

```bash
export SIGNALTAP_HOME=~/.config/signaltap-smoke
export SIGNALTAP_PASSPHRASE_FILE=$SIGNALTAP_HOME/passphrase
install -d -m 700 "$SIGNALTAP_HOME"
```

1. In Telegram, create a private channel, for example "SignalTap smoke", with the account you will log in with.
2. Get an API id and hash at [my.telegram.org](https://my.telegram.org).
3. Store the passphrase in a file (it is read without echo, and never appears in the shell history):

   ```bash
   read -rs P && printf %s "$P" > "$SIGNALTAP_PASSPHRASE_FILE" && chmod 600 "$SIGNALTAP_PASSPHRASE_FILE" && unset P
   ```

Pick a keyword that your phone's keyboard will not autocorrect. In the 2026-12-16 run, `smoketest` became "Smoke test" and correctly matched nothing; `buy` worked.

## Steps and expected log lines

### 1. Login

```bash
uv run signaltap setup     # API id, then the hash (hidden)
uv run signaltap login     # phone, code, 2FA password
uv run signaltap check
```

Expect `Logged in as ...`, and in `check`: `home: private ok`, `config: private ok`, `session: private ok`.

### 2. Find the channel

```bash
uv run signaltap list-ids
uv run signaltap channels add -100XXXXXXXXXX
uv run signaltap keywords add buy
uv run signaltap config set reconcile_interval 60   # faster re-check, for step 7
uv run signaltap run 2>&1 | tee -a "$SIGNALTAP_HOME/listener.log"
```

The test channel appears in `list-ids` as `channel private`, with a `*` once added. At start:

```
INFO signaltap.listener: connected as <account> (id <account id>)
INFO signaltap.listener: monitoring -100XXXXXXXXXX (SignalTap smoke)
INFO signaltap.listener: start-up catch-up stored 0 message(s)
```

A change made with `keywords add` while the listener runs is picked up within 30 seconds:

```
INFO signaltap.config: config reloaded: 1 chat(s), 2 keyword(s)
```

### 3 to 6. Message, edit, delete

In a second terminal, wait for a signal so it is claimed at once (an `update` or `delete` is only queued for a signal that was already taken):

```bash
uv run signaltap next --wait 900 --consumer smoke
```

In the channel, about 10 seconds apart: post `hello, no keyword here`; post `buy BTC at 100`; edit it to `buy BTC at 105`; delete it.

```
INFO signaltap.listener: queued event #1 signal (new) chat=-100XXXXXXXXXX msg=4 rev=0 source=live keywords=['buy'] text='Buy btc at 100'
INFO signaltap.listener: queued event #2 update (new) chat=-100XXXXXXXXXX msg=4 rev=1 source=edit keywords=['buy'] text='Buy btc at 105'
INFO signaltap.listener: queued event #3 delete
```

The message without a keyword logs nothing at INFO, but `signaltap messages` lists it. Because nobody claimed event #2 before the deletion, `signaltap events` shows it as `superseded`, and the next `next` returns the `delete` event (#3) with the edited text, `previous` set to the signal you took and `history` listing both earlier events. Acknowledge with `signaltap ack <id>`.

### 7. Network outage

Start `next --wait 900` again. Turn off the network for about 2 minutes, post `buy ETH during outage` from a phone on mobile data, then turn the network back on.

While offline, Telethon keeps retrying every 5 seconds and the listener stays up:

```
WARNING telethon.network.mtprotosender: Attempt 1 at connecting failed: TimeoutError:
WARNING telethon.network.mtprotosender: Attempt 1 at connecting failed: OSError: [Errno 101] Network is unreachable
...
```

Within `reconcile_interval` of the network coming back:

```
INFO signaltap.listener: queued event #4 signal (new) chat=-100XXXXXXXXXX msg=5 rev=0 source=reconcile keywords=['buy'] text='Buy eth during outage'
WARNING signaltap.listener: re-check found 1 message(s) the live feed missed
```

The event's `expires_at` counts from when the message was posted, not from when it was recovered.

### 8. Restart and catch-up

Stop the listener with Ctrl-C. `signaltap health` now exits 1 with `listener reports it is disconnected from Telegram`. While it is stopped, post `buy SOL while stopped` and edit the step 3 post to `Hello, now buy here`. Start it again:

```
INFO signaltap.listener: queued event #5 signal (new) chat=-100XXXXXXXXXX msg=2 rev=1 source=catchup keywords=['buy'] text='Hello, now buy here'
INFO signaltap.listener: queued event #6 signal (new) chat=-100XXXXXXXXXX msg=6 rev=0 source=catchup keywords=['buy'] text='Buy sol while stopped'
INFO signaltap.listener: start-up catch-up stored 2 message(s)
```

The edit becomes a `signal` because the message gained a keyword. Edits are only caught up for the latest `catchup_limit` messages of each chat.

### 9. Status bot: owner id

Create a test bot with [@BotFather](https://t.me/BotFather), press **Start** in its chat, and store the token in a file:

```bash
read -rs T && printf %s "$T" > "$SIGNALTAP_HOME/bot_token" && chmod 600 "$SIGNALTAP_HOME/bot_token" && unset T
export SIGNALTAP_BOT_TOKEN_FILE=$SIGNALTAP_HOME/bot_token
uv run signaltap bot --whoami --wait 300     # then send the bot any message
```

It prints `<your id>  private  <your name> @<username>`; this is the same id as the listener's `connected as` line when the same account owns the bot.

```bash
uv run signaltap config set bot.admin_ids <your id>
uv run signaltap config set bot.stuck_after 30      # faster alerts, for step 12
uv run signaltap bot 2>&1 | tee -a "$SIGNALTAP_HOME/bot.log"
```

```
INFO signaltap.bot: status bot @<bot username> started
```

### 10. Commands and alerts

With the listener and the bot running: typing `/` in the bot's chat shows the command menu. `/status` shows `🟢 Listener: ALIVE`. Post `buy something` in the channel: the bot posts `📥 Signal #N` with the text quoted and the keyword. `/last` and `/pending` list the events.

### 11. Pause and resume

Send `/pause`. The bot log shows `WARNING signaltap.bot: hand-out paused from Telegram by <your id>`, `signaltap status` shows `hand-out: PAUSED`, and `signaltap next` returns `{"event": null, "paused": true}` while events are waiting. `/resume` undoes it.

### 12. Stuck and expired events

Claim an event with `signaltap next` and do not acknowledge it: after `bot.stuck_after` the bot posts `⏳ #N stuck: claimed by <consumer> ... still not acknowledged`. Then `signaltap config set stale_after 30` and post a signal nobody claims: within a minute the listener logs `1 signal(s) expired without being claimed` and the bot posts `⌛ #N expired: nobody claimed it in time`.

### 13. Listener down and back

Stop the listener for 30 seconds, then start it: the bot posts `🔴 Listener problem` and then `🟢 Listener is back`.

### 14. Bot inside the listener

Stop the bot, `signaltap config set bot.in_listener true`, and start the listener with `SIGNALTAP_BOT_TOKEN_FILE` set. `signaltap bot` now refuses to start (`bot.in_listener is true, so 'signaltap run' already runs the bot`), and the listener logs:

```
INFO signaltap.listener: starting the status bot inside the listener (bot.in_listener)
INFO signaltap.bot: status bot @<bot username> started
```

`/status` still answers.

## Clean up

```bash
uv run signaltap logout                 # ends the session on Telegram's side
rm -rf ~/.config/signaltap-smoke
```

Then delete the test channel, and the test bot with `/deletebot` in @BotFather.
