# Install StupidBot

You need Git and a Discord account that can install apps on your server.

| Run with | Install on your computer | Music and profile cards |
| --- | --- | --- |
| [Docker Compose](#docker-compose) | Docker with Compose and Linux containers | Lavalink and Inkscape included |
| [Python with uv](#python-with-uv) | [uv](https://docs.astral.sh/uv/getting-started/installation/) on Windows or Linux | Install Lavalink and Inkscape separately |

**Keeping an existing database?** [Update Compose](#updating-an-existing-compose-installation)
· [Move to Docker](#importing-a-native-database)
· [Update a Python installation](docs/storage/README.md#update-an-existing-installation)

## Create the Discord app

1. Create an application in the [Discord Developer Portal](https://discord.com/developers/applications).
2. On the **Bot** page, copy the token. Keep it private.
3. Enable all three [privileged intents](https://docs.discord.com/developers/events/gateway#privileged-intents)
   requested by the bot — **Presence**, **Server Members** and **Message Content**.
4. Under **Installation**, use **Guild Install** with the `bot` and
   `applications.commands` scopes. Give the bot **View Channels**, **Send Messages**
   and **Embed Links**. Open the install link and select your server.

<details>
<summary>Additional permissions by feature</summary>

| Feature | Bot permissions |
| --- | --- |
| Replies in threads | Send Messages in Threads |
| Profile cards and plots | Attach Files |
| Deleting a message by ID | Read Message History, plus Manage Messages for other users’ messages |
| Music | View Channel, Connect and Speak in the voice channel |
| Birthday roles and role restoration | Manage Roles, with the bot's role above the roles it manages |

Check channel overrides if a command works in only some channels. Members need
permission to use application commands. For `/settings-server`, the member also
needs Manage Server. The bot does not need Administrator.

</details>

## Get the code

```sh
git clone https://github.com/ArtiArtem8/stupid-bot-discord.git
cd stupid-bot-discord
```

## Configure your instance

Stay in `stupid-bot-discord`. If you already have `.env`, skip the copy.
Otherwise, use the command for your shell.

**PowerShell**

```powershell
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
```

**Bash or zsh**

```sh
(umask 077; set -C; cat .env.example > .env)
```

Edit `.env` and save it before starting the bot.

| Setting | Value |
| --- | --- |
| `DISCORD_BOT_TOKEN` | Token from the **Bot** page |
| `LAVALINK_PASSWORD` | For Compose, replace the example with a long random password. Both services read it. |
| `VOICE_PROFILE_TIMEZONE` | Fallback timezone for profiles and birthdays, e.g. `Europe/Moscow` |

Voice history is on by default. Set `VOICE_PROBE_ENABLED=false` to opt out.
Message content logging is off by default.

<details>
<summary>Owner commands, logging and optional services</summary>

- Set `DISCORD_BOT_OWNER_ID` to choose who can run owner commands such as
  `/health`. Otherwise the bot uses the Discord application owner.
- `MESSAGE_LOG_ENABLED=true` logs incoming messages, edits, `/ask` questions
  and answers, and Wolfram queries including context-menu text. Command activity,
  user IDs, warnings and errors are logged either way. This setting does not
  affect the question history in SQLite.
- For `/solve` and `/plot`, set a [WolframAlpha App ID](#wolframalpha).
- In Compose, enable Yandex Music or VK Music only after setting the corresponding
  token. See `YANDEX_MUSIC_ENABLED` and `VK_MUSIC_ENABLED` in [.env.example](.env.example).

Environment variables override `.env`. Apply edits with `docker compose up -d`
or restart the Python process.

</details>

Choose **[Docker Compose](#docker-compose)** or **[Python with uv](#python-with-uv)**.
Run one command at a time and stop if it fails.

## Docker Compose

For a new installation, [configure `.env`](#configure-your-instance) and check
`docker compose version`. For an existing database, use [Compose maintenance](#compose-maintenance).

```sh
docker compose build
docker compose run --rm --no-deps bot -m stupidbot.storage --database /app/data/app.sqlite migrate
docker compose run --rm --no-deps bot -m stupidbot.storage --database /app/data/app.sqlite check
docker compose up -d
docker compose logs -f bot lavalink
```

[Verify the bot](#verify-the-bot). **Ctrl+C** closes the log viewer.
Use `docker compose stop` to stop the services and `docker compose up -d` to restart them.

> [!WARNING]
> `docker compose down -v` deletes the database, logs and renderer cache.
> Use `docker compose down` to keep the volumes.

## Python with uv

For a new installation, [configure `.env`](#configure-your-instance) and check
`uv --version`. Already have a database? Follow the [upgrade guide](docs/storage/README.md#update-an-existing-installation).

```sh
uv python install 3.12
uv sync --locked --no-dev
uv run --locked --no-dev python -c "from pathlib import Path; Path('data').mkdir(exist_ok=True)"
uv run --locked --no-dev python -m stupidbot.storage --database data/app.sqlite migrate
uv run --locked --no-dev python -m stupidbot.storage --database data/app.sqlite check
uv run --locked --no-dev main.py
```

[Verify the bot](#verify-the-bot). To stop it, press **Ctrl+C** once and wait for
`Bot stopped.` On later starts, run only `uv run --locked --no-dev main.py`.

<details>
<summary>Use a different SQLite file or an interactive launcher</summary>

To use a different prepared database, pass its path:

```sh
uv run --locked --no-dev main.py --database /path/to/app.sqlite
```

On Windows, a path such as `"D:\StupidBot\data\app.sqlite"` works too. Run only
one bot process against a database.

The included `.\runstupidbot.bat` and `./runstupidbot.sh` are interactive
launchers with a restart prompt. Use the Python entry point directly for a
background service.

</details>

## Verify the bot

Look for `Application commands synced` and `Bot is ready` in the logs.
Try `/customize-me` in Discord. The owner can run `/health` to check SQLite,
voice collection and background tasks. Lavalink connects in the background.

[Music](#music) · [Voice profiles](#voice-profiles) · [Linux service](#run-the-python-installation-with-systemd) · [Troubleshooting](#when-something-does-not-work)

## Optional setup

### Custom emoji

The example sets `CUSTOM_EMOJIS_ENABLED=false`, so buttons work with standard
Unicode emoji. Custom artwork is optional:

1. Upload the PNG files from
   [the emoji assets directory](stupidbot/discord_ui/assets/emojis/) to your
   application's emoji page in the Developer Portal.
2. Replace the numeric IDs beside the matching names in
   [emojis.py](stupidbot/discord_ui/emojis.py) with your uploaded IDs.
3. Set `CUSTOM_EMOJIS_ENABLED=true` in `.env` and restart. For Compose, rebuild
   the bot with `docker compose up -d --build bot` after editing the IDs.

`CUSTOM_EMOJIS_ENABLED` defaults to `true` when omitted. Keep the example's `false`
until the IDs in `emojis.py` belong to your application.

### Music

Compose users can skip the server installation and [test playback](#test-playback).
The bundled service is reachable at `lavalink:2333` inside Compose only.

<details>
<summary>Set up Lavalink for a Python installation</summary>

Music requires a stable Lavalink 4.x release starting with **4.2.0** for Discord
DAVE support. If you already run Lavalink, check its version before upgrading
the bot. Upgrade any older server to a supported 4.x release first.

For a new server, follow the [Lavalink setup instructions](https://lavalink.dev/getting-started/)
and use the Java version required by that release. Lavalink runs separately
from the Python bot. `uv sync` does not install it.

Set `LAVALINK_HOST`, `LAVALINK_PORT`, `LAVALINK_PASSWORD` and `LAVALINK_SECURE` in
`.env` to match that server. `localhost:2333` assumes both processes run on the
same host. In a container, `localhost` refers to that container, so use an address
reachable from the bot instead.

The example password is a placeholder; choose a password and use the same value
on both sides. Enable TLS only when your Lavalink endpoint serves HTTPS/WSS.
Install and configure the source plugins your chosen Lavalink version needs.
A successful node connection alone does not establish that YouTube, SoundCloud
or another source can load tracks.

</details>

#### Test playback

With Lavalink running, join a voice channel and try `/play` with a track from a configured
source. Check pause, resume and skip. If Lavalink is offline, the bot retries the
connection while other features remain usable.

Playback controls normally require the bot's voice channel. A track's requester
can skip that currently playing track remotely. Manage Server permits remote
`/leave` and `/reconnect`; it does not bypass other playback controls.

For a repeatable node/API check, the project also has an
[opt-in Lavalink test](CONTRIBUTING.md#optional-integration-checks).

### Voice profiles

Compose includes the renderer. Try `/voice-profile` after joining and leaving a
voice channel.

<details>
<summary>Set up Inkscape for a Python installation</summary>

For a native installation, install [Inkscape](https://inkscape.org/release/) and check `inkscape --version`
using the account that runs the bot. Keep the bundled fonts in
`stupidbot/assets/fonts/`; no separate FFmpeg installation is needed.

If Inkscape is installed outside PATH, set `INKSCAPE_BIN` to its executable.
On Windows this can be
`C:\Program Files\Inkscape\bin\inkscape.exe`. Restart the bot, join and leave a voice
channel, then try `/voice-profile`.

For font locations, service-account cache permissions and the native rendering
check, see [renderer setup](docs/voice/profile-card.md#setup).

</details>

Voice history is kept indefinitely in SQLite; disabling the collector stops new
observations without deleting existing history.

### WolframAlpha

Obtain an App ID from the [WolframAlpha developer site](https://developer.wolframalpha.com/),
set `WOLFRAM_APP_ID`, and restart. Try `/solve` with `2+2` and `/plot` with `sin(x)`.
An empty App ID leaves those commands unavailable.

## Compose maintenance

Use a POSIX shell for these commands. On Windows, use a Linux shell with
access to the Docker engine for the file transfers below.
Skip fresh initialization when importing an existing database.
Compose reads `/app/data/app.sqlite` from the `bot_data` volume.
Logs and the renderer cache live in `bot_runtime` at `/var/lib/stupidbot`.
Startup checks the schema. Run migrations explicitly.

### Updating an existing Compose installation

From the same Compose project directory, rebuild with `docker compose build`.
Stop the bot, back up the volume database to a new file and check that copy:

```sh
docker compose stop bot && \
docker compose run --rm --no-deps bot -m stupidbot.storage --database /app/data/app.sqlite backup /app/data/app-backup.sqlite && \
docker compose run --rm --no-deps bot -m stupidbot.storage --database /app/data/app-backup.sqlite check
```

Choose a new file name for every copy: maintenance never overwrites an existing
file. If the check passes, [start the service](#checking-and-starting-the-service).
If it reports an older schema, migrate and verify a new copy, then
switch the checked copy in and keep the previous database. For any other
check failure, stop and investigate before continuing:

```sh
docker compose run --rm --no-deps bot -m stupidbot.storage --database /app/data/app-backup.sqlite backup /app/data/app-upgraded.sqlite && \
docker compose run --rm --no-deps bot -m stupidbot.storage --database /app/data/app-upgraded.sqlite migrate && \
docker compose run --rm --no-deps bot -m stupidbot.storage --database /app/data/app-upgraded.sqlite check && \
docker compose run --rm --no-deps --entrypoint sh bot -c 'set -e; cd /app/data; d=$(mktemp -d before-upgrade.XXXXXX); for f in app.sqlite app.sqlite-wal app.sqlite-shm; do if [ -e "$f" ]; then mv "$f" "$d/"; fi; done; mv app-upgraded.sqlite app.sqlite'
```

Continue with [checking and starting the service](#checking-and-starting-the-service).

### Importing a native database

On the destination host, [get the code](#get-the-code), [configure the bot](#configure-your-instance),
set a shared `LAVALINK_PASSWORD` in `.env` and run `docker compose build`.
Leave both services stopped.

On the original host with uv, stop the native bot and create a consistent SQLite
backup. A plain file copy can omit committed WAL contents:

```sh
umask 077 && \
uv run --locked --no-dev python -m stupidbot.storage --database data/app.sqlite backup data/app-native-backup.sqlite && \
uv run --locked --no-dev python -m stupidbot.storage --database data/app-native-backup.sqlite check
```

If changing hosts, transfer the checked backup privately to
`data/app-native-backup.sqlite` in the destination checkout.
Keep the native bot stopped. If the destination volume already contains a
database, stop the Compose bot and check a backup before replacing it.
Skip this block for an empty volume:

```sh
docker compose stop bot && \
docker compose run --rm --no-deps bot -m stupidbot.storage --database /app/data/app.sqlite backup /app/data/app-volume-backup.sqlite && \
docker compose run --rm --no-deps bot -m stupidbot.storage --database /app/data/app-volume-backup.sqlite check
```

Stream the backup to a new file as UID 10001. Check it inside the volume
before moving the old database and its WAL sidecars aside. If the transfer
or check fails, choose a fresh staging name before retrying:

```sh
docker compose run -T --rm --no-deps --entrypoint sh bot -c 'set -C; umask 077; cat > /app/data/app-import.sqlite' < data/app-native-backup.sqlite && \
docker compose run --rm --no-deps bot -m stupidbot.storage --database /app/data/app-import.sqlite check && \
docker compose run --rm --no-deps --entrypoint sh bot -c 'set -e; cd /app/data; d=$(mktemp -d before-import.XXXXXX); for f in app.sqlite app.sqlite-wal app.sqlite-shm; do if [ -e "$f" ]; then mv "$f" "$d/"; fi; done; mv app-import.sqlite app.sqlite'
```

### Checking and starting the service

Keep `/app/data` writable by UID 10001. The bot
opens the database with `mode=rw`. Check the selected database and start the
service only after that check passes:

```sh
docker compose run --rm --no-deps bot -m stupidbot.storage --database /app/data/app.sqlite check && \
docker compose up -d && \
docker compose logs -f bot lavalink
```

The general [SQLite backup and upgrade procedure](docs/storage/README.md#backup-restore-and-upgrades)
covers the same operations on host paths.

### Bundled images

<details>
<summary>Lavalink checksums and image contents</summary>

The repository ships a two-service Compose setup: the bot and Lavalink v4.
The Lavalink image installs the bundled `docker/lavalink/Lavalink.jar` and the
plugin JARs from `docker/lavalink/plugins/`. Those plugin files contain local
fixes, so do not replace them with downloaded releases. Both CI and the image
build compare the bundled JARs against `docker/lavalink/SHA256SUMS`. To refresh
the manifest after reviewing a deliberate change, run
`LC_ALL=C sha256sum Lavalink.jar plugins/*.jar > SHA256SUMS` in
`docker/lavalink` using a POSIX shell.

The bot image contains Python 3.12, its uv-built virtual
environment, Inkscape and fallback system fonts. The services share a Compose
network; the bot reaches Lavalink at `lavalink:2333`, and no Lavalink port is
published on the host.

</details>

## Run the Python installation with systemd

<details>
<summary>Install and manage stupidbot.service</summary>

First run the bot as the service account and verify that it starts.
The example uses `stupidbot` and `/home/stupidbot/stupid-bot-discord`.
Adjust `User` and both paths for your host.

Save this as `/etc/systemd/system/stupidbot.service`:

```ini
[Unit]
Description=StupidBot Discord bot
Wants=network-online.target
After=network-online.target

[Service]
Type=simple
User=stupidbot
WorkingDirectory=/home/stupidbot/stupid-bot-discord
ExecStart=/home/stupidbot/stupid-bot-discord/.venv/bin/python main.py --database /home/stupidbot/stupid-bot-discord/data/app.sqlite
Restart=on-failure
RestartSec=10s
KillSignal=SIGTERM
KillMode=mixed
TimeoutStopSec=90s

[Install]
WantedBy=multi-user.target
```

The bot reads `.env` from the project. Its account needs write access to `data/`,
the log files, temporary files and the renderer's font cache.
[`KillMode=mixed`](https://www.freedesktop.org/software/systemd/man/latest/systemd.kill.html#KillMode=)
sends the initial shutdown signal to the bot, allowing it to close its Inkscape
worker itself. The [systemd stop timeout](https://www.freedesktop.org/software/systemd/man/latest/systemd.service.html#TimeoutStopSec=)
allows up to 90 seconds for shutdown before terminating remaining processes.

```sh
sudo systemctl daemon-reload
sudo systemctl enable --now stupidbot
sudo systemctl status stupidbot
journalctl -u stupidbot -f
```

Stop with `sudo systemctl stop stupidbot`. Wait for it to exit before maintenance
or starting another instance. For an update, stop the service, follow the
[backup and upgrade procedure](docs/storage/README.md#backup-restore-and-upgrades),
then start it again.

</details>

## When something does not work

| Symptom | Check |
| --- | --- |
| Missing token or Discord login failure | Set the bot token in `.env`; check that a process environment value is not overriding it. Reset an exposed or invalid token in the portal. |
| Discord rejects privileged intents | Enable the intents listed above for this application. |
| Missing database or unsupported schema | Use the explicit preparation or upgrade procedure for the file selected by `--database`. Startup does not migrate it. |
| Bot is online but a command is absent | Look for `Application commands synced`; check the app was installed with application command scope and that the member can use commands in that channel. |
| Buttons fail or custom icons are missing | Set `CUSTOM_EMOJIS_ENABLED=false` for Unicode, or follow [custom emoji setup](#custom-emoji) for your application. Restart after changes. |
| Music unavailable | Compare both Lavalink configurations; check the node log, source plugin and voice-channel permissions. |
| Profile unavailable | Check Inkscape and bundled fonts under the actual bot account; see the renderer setup page. |
| `/health` is refused | Use the application owner account or the explicit `DISCORD_BOT_OWNER_ID`. |
| Role assignment fails | Check Manage Roles, role order and whether Discord manages the target role. |

Start with `/health` and `discord-bot.log`; `discord-bot-debug.log` has more
detail. Both logs rotate. Keep `.env`, databases and message-bearing logs out of
public issue attachments. Back up the database with the
[SQLite maintenance commands](docs/storage/README.md#backup-restore-and-upgrades),
not by copying the main file while it is in use.
