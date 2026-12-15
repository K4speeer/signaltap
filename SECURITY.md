# Security

## What needs protecting

| Secret | Gives | Where SignalTap keeps it |
|---|---|---|
| Telegram session | **full control of the reading account** | `session.enc`, encrypted (below) |
| Session passphrase | decrypts the session | never on disk in clear by SignalTap; a Docker secret, a systemd credential or typed in |
| `api_hash` | identifies your Telegram app | `config.yaml` (mode 600), or a credential |
| Bot token | control of the status bot | a Docker secret or systemd credential, never in the config |
| Queue database | the signals and your pipeline's activity | `queue.db` (mode 600) in the private home folder |

## How the session is protected

- Telethon keeps the session in memory (`StringSession`). SignalTap never writes a plain `.session` file.
- On disk, `session.enc` holds the session encrypted with **AES-256-GCM** under a key derived from your passphrase with **scrypt** (N=2^15, r=8, p=1, random 16-byte salt, random 12-byte nonce). A stolen file is useless without the passphrase, and any change to the file is detected.
- `session.enc`, `config.yaml` and the home folder must belong to the user running SignalTap and be closed to everyone else (600 for files, 700 for the folder). If they aren't, `run`, `list-ids` and `logout` refuse to start and print the `chmod` to fix it. SignalTap never loosens permissions, and it never silently changes those of an existing folder.
- Every file SignalTap writes (config, session, queue) is created with mode 600, and the config and session are written atomically.

## Where secrets are read from

For each secret `<name>` (`passphrase`, `bot_token`, `api_hash`), in this order:

1. `SIGNALTAP_<NAME>_FILE`: a file, such as a Docker secret. **Recommended for Docker.**
2. `$CREDENTIALS_DIRECTORY/<name>`: a systemd credential (`LoadCredentialEncrypted=`). **Recommended for systemd**; the credential is encrypted at rest with the host key or TPM.
3. `SIGNALTAP_<NAME>`: the value itself. It works, but the environment of a process can be read by the same user and appears in `docker inspect`, so SignalTap logs a warning.

Without any of these, the passphrase is asked in the terminal. Commands that run unattended fail with a clear message instead.

## What this does not protect against

- **root, or the same user, on a running machine.** Whoever can read the process's memory or the passphrase source can use the session. Encryption at rest protects copies of the file: backups, snapshots, a leaked volume, a stolen disk.
- **Prompt injection.** Message text is written by whoever can post in the watched chats. SignalTap stores and hands it out as it is; it cannot stop an AI agent from following instructions hidden in it. Read the warning in the README's MCP section before connecting an agent.
- **A weak passphrase.** scrypt slows down guessing; it can't make `password123` safe. Use 12 or more random characters (the minimum is enforced at login).

## Recommendations

- Use a **dedicated Telegram account** that does nothing but read the signal channels, and protect it with a Telegram 2FA password.
- If you suspect a leak, end the session right away: `signaltap logout`, or *Telegram > Settings > Devices* from any other device. The stolen file becomes useless even to someone who knows the passphrase.
- Change the passphrase with `signaltap passphrase`, then update the Docker secret or systemd credential.
- Keep the bot's `admin_ids` to yourself. The bot never replies to anyone else.

## Reporting a vulnerability

Please report security problems privately via GitHub's *Report a vulnerability* (Security tab of the repository) rather than in a public issue.
