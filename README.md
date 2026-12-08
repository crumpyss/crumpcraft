# CrumpCraft

A LAN dashboard for a self-hosted Spigot / Paper / Purpur Minecraft server, built for a family server: live status,
safe one-click plugin updates, and a request board where players ask for new plugins and features.

Python 3.12+ standard library only, no pip installs. Runs on the Minecraft host itself.

![CrumpCraft dashboard in demo mode](docs/screenshot.png)

## Features

- **Server monitor:** online/offline, MOTD, ping, players online (with names), JVM uptime and memory, host memory,
  free disk.
- **Update center:**
  - Finds `BuildTools.jar`, the running server jar and every plugin jar (reads `plugin.yml` / `paper-plugin.yml`).
  - Checks SpigotMC / PaperMC / Purpur and Modrinth / Spiget for newer versions.
  - **One-click plugin updates** (one, or all), each behind a plain-words confirm:
    - Only when the Modrinth slug/title or Spiget name **exactly** matches the plugin's `plugin.yml` name; otherwise
      it shows **Check manually** with a link. Modrinth builds must be releases for your Minecraft version and loader.
    - The old jar is backed up to `MC_BACKUP_DIR/<timestamp>/`. The new jar must have the same name and a newer
      version, or it's deleted and the job fails.
    - The new jar goes to `plugins/update/` and the server installs it **on the next restart**. The live jar is never
      replaced and nothing restarts.
  - **Server core updates are off** by default (`MC_SERVER_UPDATES=off`). A core update changes your worlds, so plan
    it with a world backup.
- **Player Request Board:** a Minecraft-styled form (Book & Quill) for players to ask for plugins, commands or fixes.
  Requests are saved in `data/requests.json` and, if you set a Forgejo/Gitea token, open an issue in your repo.
- **Demo mode:** open `public/index.html` directly, or add `?demo=1`, to try the UI with sample data.

## Install (on the Minecraft host, Linux)

```bash
sudo git clone https://github.com/crumpyss/crumpcraft.git /opt/minecraft-dashboard
sudo cp /opt/minecraft-dashboard/.env.example /opt/minecraft-dashboard/.env
sudo nano /opt/minecraft-dashboard/.env       # MC_DIR = your server folder, see below
sudo chmod 600 /opt/minecraft-dashboard/.env
sudo chown -R minecraft:minecraft /opt/minecraft-dashboard   # the user that runs your server
sudo cp /opt/minecraft-dashboard/minecraft-dashboard.service.example /etc/systemd/system/minecraft-dashboard.service
sudo systemctl daemon-reload && sudo systemctl enable --now minecraft-dashboard
```

Open `http://SERVER-IP:8085/`. **Keep it on your LAN** (or behind a reverse proxy with a login): it has no sign-in,
and it can stage plugin updates.

### Settings (`.env`)

| Setting | Default | Meaning |
|---|---|---|
| `MC_DIR` | `/opt/minecraft/buildtools` | Server folder (`MC_SERVER_DIR`, `MC_PLUGINS_DIR`, `MC_BACKUP_DIR` if they live elsewhere) |
| `MC_HOST`, `MC_PORT` | `127.0.0.1`, `25565` | Where to ping the server |
| `MC_SERVER_FLAVOR` | `auto` | `spigot`, `paper` or `purpur` if auto-detect guesses wrong |
| `MC_PLUGIN_UPDATE_MODE` | `update-folder` | The only supported mode |
| `MC_SERVER_UPDATES` | `off` | `on` re-enables BuildTools core updates + restart. Leave off unless planned |
| `MC_SERVICE` / `MC_RESTART_CMD` | empty | Only used by core updates |
| `DASHBOARD_HOST`, `DASHBOARD_PORT` | `0.0.0.0`, `8085` | Where the dashboard listens |
| `FORGEJO_URL`, `FORGEJO_REPO`, `FORGEJO_TOKEN` | empty | Optional: requests open issues in your repo |

### Undoing a plugin update

- Before the next restart: delete the jar from `plugins/update/`.
- After a restart: copy the old jar back from `MC_BACKUP_DIR/<timestamp>/` over the live one, then restart.

## Hands-off plugin installs for an AI operator (`mc_plugin.py`)

CrumpCraft can let an AI agent install, update or remove **free** plugins players ask for, **without** giving it a
shell on the server. It's the worked example of a "no approval needed" action in
[ai-homelab-team](https://github.com/crumpyss/ai-homelab-team).

`mc_plugin.py` is the **forced command** of one SSH key. On the Minecraft host, in the server user's
`~/.ssh/authorized_keys`:

```
restrict,command="/usr/bin/python3 -I /opt/minecraft-dashboard/mc_plugin.py" ssh-ed25519 AAAA... ai-mc-plugin
```

That key can run exactly one action, read from the SSH command:
`list`, `install modrinth <slug>`, `install spigot <resource-id>`, `update <plugin.yml name>`, `remove <plugin.yml name>`.

- Every install/update is checked against the version the server is running **right now** (never a version from
  the request): Modrinth releases must list that exact version for a loader your flavor runs; SpigotMC
  `testedVersions` must include it; `api-version` must not be newer; `paper-plugin.yml`-only jars need Paper.
- Downloads only from Modrinth's and Spiget's own hosts, 50 MB max, Modrinth sha512 verified. Premium and externally
  hosted SpigotMC plugins are refused.
- Install → `plugins/<Name>-<version>.jar`; update → `plugins/update/` with the old jar copied to
  `MC_BACKUP_DIR/<stamp>/`; remove → **moved** to `MC_BACKUP_DIR/<stamp>/removed/` (data folder kept).
- Never restarts the server, never touches worlds, configs or the server jar.
- Exit codes: 0 done, 10 refused (a human has to approve it instead), 1 error. Log: `~/backups/mc-plugin.log`.

To revoke it, delete that one line from `authorized_keys`.

## API

| Method | Path | What |
|---|---|---|
| GET | `/api/health` | Health check |
| GET | `/api/status` | Ping, uptime, host/disk stats, BuildTools info, cached plugin update info |
| POST | `/api/plugins/check-updates` | Fresh upstream version check |
| POST | `/api/update/plugin` | Stage a verified update for `{"filename": "..."}` (409 if one is already waiting) |
| POST | `/api/update/all` | Stage every exact-match plugin update; never touches the core, never restarts |
| POST | `/api/update/server` | 409 unless `MC_SERVER_UPDATES=on` |
| GET | `/api/jobs/<id>` | Update job status and log |
| GET / POST | `/api/requests` | List / create player requests |

## Development

```bash
python3 server.py                        # http://127.0.0.1:8085/?demo=1
python3 -m unittest test_server test_mc_plugin
```

## Licence

MIT, see [LICENSE](LICENSE). Not affiliated with Mojang or Microsoft. Minecraft is a trademark of Mojang Synergies AB.
