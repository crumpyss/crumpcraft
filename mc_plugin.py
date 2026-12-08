#!/usr/bin/env python3
"""CrumpCraft plugin helper for auto-approved plugin requests.

It runs as the forced command of the `claude-ops-mc-plugin` SSH key on the Minecraft host, so
that key can do nothing else. It reads ONE action from SSH_ORIGINAL_COMMAND (or argv locally):

  list
  install modrinth <slug>
  install spigot <resource-id>
  update <plugin name>
  remove <plugin name>

Rules (see AGENTS.md "CrumpCraft plugins"):
  * Free plugins from Modrinth or SpigotMC only; downloads only from their own hosts, max 50 MB,
    Modrinth's sha512 must match.
  * Installs and updates are checked against the version the server is running RIGHT NOW
    (read from the live process / spigot-current.jar link, never from the request):
    Modrinth release must list that exact version for a loader this flavor runs; SpigotMC
    `testedVersions` must include it; plugin.yml api-version must not be newer.
  * update stages into plugins/<update-folder>/ after copying the old jar to backups/<stamp>/.
  * remove MOVES the jar to backups/<stamp>/removed/; nothing is deleted, data folders stay.
  * Never restarts the server, never touches worlds, the server jar or configs.

Exit codes: 0 done, 10 refused (the owner has to approve it instead), 1 error.
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import shutil
import sys
import tempfile
import urllib.error
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

APP_ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(APP_ROOT))  # python3 -I leaves the script dir off sys.path
import server as S  # noqa: E402

ARG_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
VERSION_RE = re.compile(r"^\d+\.\d+(\.\d+)?$")
MODRINTH_HOSTS = {"api.modrinth.com", "cdn.modrinth.com"}
SPIGET_HOSTS = {"api.spiget.org", "cdn.spiget.org"}  # api.spiget.org/.../download redirects to its CDN
MAX_BYTES = 50 << 20
# Modrinth loaders each server flavor can run.
FLAVOR_LOADERS = {
    "Paper": {"paper", "spigot", "bukkit"},
    "Purpur": {"paper", "spigot", "bukkit", "purpur"},
    "Spigot": {"spigot", "bukkit"},
}
EXIT_OK, EXIT_ERROR, EXIT_REFUSED = 0, 1, 10
LOG_FILE = Path(os.path.expanduser("~")) / "backups" / "mc-plugin.log"


class Refused(Exception):
    """Not allowed on the auto path: the owner has to approve it instead."""


# ---------- request parsing ----------

def parse_action(text: str) -> Tuple[str, ...]:
    """Validate one action line. Raises Refused for anything not exactly allowed."""
    parts = (text or "").split()
    if not parts or len(text) > 200:
        raise Refused("No valid action given.")
    if not all(ARG_RE.match(p) for p in parts):
        raise Refused("Arguments may only use letters, digits, '.', '_' and '-'.")
    verb = parts[0]
    if verb == "list" and len(parts) == 1:
        return ("list",)
    if verb == "install" and len(parts) == 3 and parts[1] in ("modrinth", "spigot"):
        if parts[1] == "spigot" and not parts[2].isdigit():
            raise Refused("A SpigotMC install needs the numeric resource id.")
        return ("install", parts[1], parts[2])
    if verb in ("update", "remove") and len(parts) == 2:
        return (verb, parts[1])
    raise Refused(f"Not an allowed action: {text.strip()[:80]!r}")


# ---------- config and live server ----------

def load_config() -> "S.DashboardConfig":
    """Dashboard config from MC_* lines of .env only (the file also holds a token we don't need)."""
    env = APP_ROOT / ".env"
    if env.is_file():
        for raw in env.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line.startswith("MC_") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
                value = value[1:-1]
            os.environ.setdefault(key.strip(), value)
    return S.DashboardConfig.from_env()


def live_server(cfg: "S.DashboardConfig") -> Dict[str, Any]:
    """Flavor and version of the server running now (or, if stopped, of the launch-jar link)."""
    proc = S.find_minecraft_process(cfg.mc_dir, cfg.mc_server_dir)
    running = proc.get("jar") or cfg.mc_launch_jar or ""
    if not running or not (cfg.mc_server_dir / Path(running).name).is_file():
        raise Refused("Can't tell which server jar is in use, so the plugin can't be version-checked.")
    info = S.detect_server_files(cfg, running)
    flavor, version = info.get("flavor", ""), info.get("version", "")
    if flavor not in FLAVOR_LOADERS or not VERSION_RE.match(version or ""):
        raise Refused(f"Couldn't work out the server's flavor and version (got {flavor!r} {version!r}).")
    return {"flavor": flavor, "version": version, "build": info.get("build"),
            "jar": info.get("server_jar", ""), "pid": proc.get("pid")}


def server_label(server: Dict[str, Any]) -> str:
    build = f"-{server['build']}" if server.get("build") else ""
    state = f"running, PID {server['pid']}" if server.get("pid") else "not running"
    return f"{server['flavor']} {server['version']}{build} ({state})"


# ---------- jar checks ----------

def plugin_yml_text(jar: Path) -> Tuple[str, bool]:
    """(plugin.yml or paper-plugin.yml text, True if it only has paper-plugin.yml)."""
    with zipfile.ZipFile(jar) as zf:
        names = set(zf.namelist())
        if "plugin.yml" in names:
            return zf.read("plugin.yml").decode("utf-8", errors="ignore"), False
        if "paper-plugin.yml" in names:
            return zf.read("paper-plugin.yml").decode("utf-8", errors="ignore"), True
    return "", False


def check_jar_for_server(jar: Path, meta: Dict[str, str], server: Dict[str, Any]) -> None:
    """api-version must not be newer than the server; paper-plugin.yml-only jars need Paper."""
    _, paper_only = plugin_yml_text(jar)
    if paper_only and server["flavor"] != "Paper":
        raise Refused(f"This plugin only has paper-plugin.yml, but the server is {server['flavor']}.")
    api = (meta.get("api-version") or "").strip()
    if api:
        a, b = S.parse_version_tuple(api), S.parse_version_tuple(server["version"])
        if not a:
            raise Refused(f"plugin.yml api-version {api!r} can't be read.")
        width = max(len(a), len(b))
        if a + (0,) * (width - len(a)) > b + (0,) * (width - len(b)):
            raise Refused(f"plugin.yml api-version {api} is newer than the server's {server['version']}.")


def depends_of(jar: Path) -> List[str]:
    """Hard `depend:` plugin names from plugin.yml (inline [a, b] or a block list)."""
    text, _ = plugin_yml_text(jar)
    lines = text.splitlines()
    for i, line in enumerate(lines):
        m = re.match(r"^depend:\s*(.*)$", line)
        if not m:
            continue
        value = m.group(1).split(" #", 1)[0].strip()
        if value.startswith("["):
            return [d.strip().strip("'\"") for d in value.strip("[]").split(",") if d.strip()]
        if value:
            return [value.strip("'\"")]
        out = []
        for nxt in lines[i + 1:]:
            item = re.match(r"^\s+-\s*(.+)$", nxt)
            if not item:
                break
            out.append(item.group(1).split(" #", 1)[0].strip().strip("'\""))
        return out
    return []


def safe_part(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", text or "").strip("._") or "plugin"


def installed(cfg: "S.DashboardConfig") -> List[Dict[str, Any]]:
    return S.scan_plugins(cfg.mc_plugins_dir)


def exact_plugin(cfg: "S.DashboardConfig", name: str) -> Dict[str, Any]:
    matches = [p for p in installed(cfg) if p["name"] == name]
    if len(matches) != 1:
        found = "isn't installed" if not matches else f"matches {len(matches)} jars"
        raise Refused(f"Plugin {name!r} {found} (names must match plugin.yml exactly; try `list`).")
    return matches[0]


def stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")


# ---------- source lookups (strict) ----------

def resolve_modrinth(slug_or_name: str, server: Dict[str, Any], by_slug: bool) -> Optional[Dict[str, Any]]:
    loaders = FLAVOR_LOADERS[server["flavor"]]
    try:
        info = S.lookup_modrinth_plugin(slug_or_name, server["version"], slug=slug_or_name if by_slug else None,
                                        strict=True, loaders=loaders)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        raise
    if info is None:
        return None
    if not info.get("jar_download_url") or not info.get("sha512"):
        raise Refused(f"Modrinth has no release build tagged for {server['flavor']} {server['version']} "
                      f"(loaders {', '.join(sorted(loaders))}).")
    if server["version"] not in (info.get("game_versions") or []):
        raise Refused("Modrinth's chosen build doesn't list this exact server version.")
    if info.get("size", 0) > MAX_BYTES:
        raise Refused("The Modrinth file is larger than 50 MB.")
    return {"url": info["jar_download_url"], "hosts": MODRINTH_HOSTS, "sha512": info["sha512"],
            "latest_version": info.get("latest_version", ""), "source": "Modrinth", "page": info.get("download_url", "")}


def resolve_spiget(info: Optional[Dict[str, Any]], server: Dict[str, Any]) -> Dict[str, Any]:
    if not info:
        raise Refused("Not found on SpigotMC.")
    if info.get("state_hint") == "paid":
        raise Refused("This is a premium (paid) SpigotMC plugin.")
    if info.get("external") or not info.get("jar_download_url"):
        raise Refused("This SpigotMC plugin is hosted on an external site, which isn't allowed.")
    tested = info.get("tested_versions") or []
    if server["version"] not in tested:
        shown = ", ".join(tested[-4:]) if tested else "none listed"
        raise Refused(f"SpigotMC's tested versions ({shown}) don't include {server['version']}.")
    return {"url": info["jar_download_url"], "hosts": SPIGET_HOSTS, "sha512": None,
            "latest_version": info.get("latest_version", ""), "source": "SpigotMC", "page": info.get("download_url", "")}


def spiget_by_id(res_id: int) -> Optional[Dict[str, Any]]:
    try:
        return S.lookup_spiget_plugin("", res_id=res_id)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        raise


# ---------- actions ----------

def do_list(cfg: "S.DashboardConfig", out: List[str]) -> Dict[str, Any]:
    try:
        server = live_server(cfg)
        out.append(f"Server: {server_label(server)}")
    except Refused as exc:
        server = {}
        out.append(f"Server: unknown ({exc})")
    for p in installed(cfg):
        out.append(f"  {p['name']} {p['version']} ({p['filename']})")
    update_dir = cfg.mc_update_dir
    staged = sorted(j.name for j in update_dir.glob("*.jar")) if update_dir.is_dir() else []
    out.append("Waiting for restart in plugins/" + update_dir.name + "/: " + (", ".join(staged) or "nothing"))
    return server


def do_install(cfg: "S.DashboardConfig", source: str, ident: str, out: List[str]) -> Dict[str, Any]:
    server = live_server(cfg)
    out.append(f"Server: {server_label(server)}")
    if source == "modrinth":
        src = resolve_modrinth(ident, server, by_slug=True)
        if src is None:
            raise Refused(f"No Modrinth project {ident!r}.")
    else:
        src = resolve_spiget(spiget_by_id(int(ident)), server)
    out.append(f"Found on {src['source']}: {src['latest_version']} {src['page']}")

    cfg.mc_backup_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".mc-plugin-", dir=cfg.mc_backup_dir) as tmp:
        tmp_jar = Path(tmp) / "download.jar"
        try:
            meta = S.download_verified_jar(src["url"], tmp_jar, expected_entry="plugin", allowed_hosts=src["hosts"],
                                           max_bytes=MAX_BYTES, expected_sha512=src["sha512"], tmp_dir=Path(tmp))
        except ValueError as exc:
            raise Refused(str(exc))
        name, version = meta.get("name", ""), meta.get("version", "")
        if not name:
            raise Refused("The jar's plugin.yml has no name.")
        check_jar_for_server(tmp_jar, meta, server)
        have = installed(cfg)
        if S.normalize_plugin_name(name) in {S.normalize_plugin_name(p["name"]) for p in have}:
            raise Refused(f"{name} is already installed; use `update {name}` instead.")
        dest = cfg.mc_plugins_dir / f"{safe_part(name)}-{safe_part(version)}.jar"
        if dest.exists():
            raise Refused(f"{dest.name} already exists in plugins/.")
        missing = [d for d in depends_of(tmp_jar)
                   if S.normalize_plugin_name(d) not in {S.normalize_plugin_name(p["name"]) for p in have}]
        shutil.move(str(tmp_jar), str(dest))
    out.append(f"Installed {name} {version} as plugins/{dest.name}. It loads at the next server restart.")
    out.append(f"Checked: {src['source']} build for {server['flavor']} {server['version']}; "
               f"api-version {meta.get('api-version') or 'not set'}"
               + ("; sha512 matches Modrinth's." if src["sha512"] else "."))
    if missing:
        out.append(f"Needs plugins that aren't installed: {', '.join(missing)}. It won't load without them.")
    return server


def do_update(cfg: "S.DashboardConfig", name: str, out: List[str]) -> Dict[str, Any]:
    server = live_server(cfg)
    out.append(f"Server: {server_label(server)}")
    plugin = exact_plugin(cfg, name)
    update_dir = cfg.mc_update_dir
    staged = update_dir / plugin["filename"]
    if staged.exists():
        raise Refused(f"{plugin['filename']} already has an update waiting for the next restart.")
    src = resolve_modrinth(name, server, by_slug=False)
    if src is None:
        try:
            info = S.lookup_spiget_plugin(name)
        except urllib.error.HTTPError as exc:
            if exc.code != 404:
                raise
            info = None
        src = resolve_spiget(info, server)
    if S.compare_versions(plugin["version"], src["latest_version"]) >= 0:
        raise Refused(f"{name} {plugin['version']} is not older than {src['source']}'s {src['latest_version']}.")
    out.append(f"Found on {src['source']}: {src['latest_version']} {src['page']}")

    backup_dir = cfg.mc_backup_dir / stamp()
    backup_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(cfg.mc_plugins_dir / plugin["filename"], backup_dir / plugin["filename"])
    with tempfile.TemporaryDirectory(prefix=".mc-plugin-", dir=cfg.mc_backup_dir) as tmp:
        tmp_jar = Path(tmp) / "download.jar"
        try:
            meta = S.download_verified_jar(src["url"], tmp_jar, expected_entry="plugin", expected_name=plugin["name"],
                                           installed_version=plugin["version"], allowed_hosts=src["hosts"],
                                           max_bytes=MAX_BYTES, expected_sha512=src["sha512"], tmp_dir=Path(tmp))
        except ValueError as exc:
            raise Refused(str(exc))
        check_jar_for_server(tmp_jar, meta, server)
        update_dir.mkdir(parents=True, exist_ok=True)
        shutil.move(str(tmp_jar), str(staged))
    out.append(f"Staged {name} {plugin['version']} -> {meta.get('version')} in plugins/{update_dir.name}/"
               f"{plugin['filename']}. It installs at the next server restart.")
    out.append(f"Old jar backed up to {backup_dir / plugin['filename']}.")
    return server


def do_remove(cfg: "S.DashboardConfig", name: str, out: List[str]) -> Dict[str, Any]:
    try:
        server = live_server(cfg)
        out.append(f"Server: {server_label(server)}")
    except Refused:
        server = {}
    plugin = exact_plugin(cfg, name)
    dest_dir = cfg.mc_backup_dir / stamp() / "removed"
    dest_dir.mkdir(parents=True, exist_ok=True)
    shutil.move(str(cfg.mc_plugins_dir / plugin["filename"]), str(dest_dir / plugin["filename"]))
    out.append(f"Moved plugins/{plugin['filename']} to {dest_dir / plugin['filename']} (nothing deleted; "
               f"its data folder stays). It unloads at the next server restart.")
    staged = cfg.mc_update_dir / plugin["filename"]
    if staged.is_file():
        shutil.move(str(staged), str(dest_dir / ("staged-" + plugin["filename"])))
        out.append(f"Also moved its waiting update to {dest_dir / ('staged-' + plugin['filename'])}.")
    return server


def run(text: str, cfg: Optional["S.DashboardConfig"] = None) -> Tuple[int, List[str], Dict[str, Any]]:
    out: List[str] = []
    server: Dict[str, Any] = {}
    try:
        action = parse_action(text)
        cfg = cfg or load_config()
        if action[0] == "list":
            server = do_list(cfg, out)
        elif action[0] == "install":
            server = do_install(cfg, action[1], action[2], out)
        elif action[0] == "update":
            server = do_update(cfg, action[1], out)
        else:
            server = do_remove(cfg, action[1], out)
        return EXIT_OK, out, server
    except Refused as exc:
        out.append(f"REFUSED: {exc}")
        return EXIT_REFUSED, out, server
    except Exception as exc:  # noqa: BLE001 - report, never crash silently
        out.append(f"ERROR: {type(exc).__name__}: {str(exc)[:300]}")
        return EXIT_ERROR, out, server


def write_log(text: str, code: int, out: List[str], server: Dict[str, Any]) -> None:
    try:
        LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        entry = {"time": datetime.now(timezone.utc).isoformat(timespec="seconds"), "action": (text or "")[:200],
                 "server": f"{server.get('flavor', '?')} {server.get('version', '?')}" if server else "?",
                 "result": {EXIT_OK: "ok", EXIT_REFUSED: "refused"}.get(code, "error"), "output": out}
        with LOG_FILE.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry) + "\n")
    except OSError:
        pass


def main() -> int:
    if "SSH_CONNECTION" in os.environ:  # forced command: only what the client asked for
        text = os.environ.get("SSH_ORIGINAL_COMMAND", "")
    else:
        text = " ".join(sys.argv[1:])
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    with open(LOG_FILE.parent / ".mc-plugin.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)  # one plugin change at a time
        code, out, server = run(text)
        write_log(text, code, out, server)
    print("\n".join(out))
    print("MC-PLUGIN-RESULT: " + {EXIT_OK: "ok", EXIT_REFUSED: "refused"}.get(code, "error"))
    return code


if __name__ == "__main__":
    sys.exit(main())
