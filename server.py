#!/usr/bin/env python3
"""Minecraft Server Monitor, BuildTools/Plugin Updater, and Request Board backend."""

from __future__ import annotations

import hashlib
import json
import os
import signal
import re
import shutil
import socket
import struct
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


APP_ROOT = Path(__file__).resolve().parent
PUBLIC_DIR = APP_ROOT / "public"
DEFAULT_DATA_DIR = APP_ROOT / "data"
USER_AGENT = "CrumpCraft-Dashboard/1.0 (LAN Monitor)"


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def load_dotenv(env_path: Path) -> None:
    """Load KEY=VALUE pairs from a .env file without overriding existing env vars."""
    if not env_path.is_file():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
            value = value[1:-1]
        if key and key not in os.environ:
            os.environ[key] = value


@dataclass
class DashboardConfig:
    """Runtime configuration loaded from environment variables."""

    mc_host: str
    mc_port: int
    mc_dir: Path
    mc_server_dir: Path
    mc_plugins_dir: Path
    mc_backup_dir: Path
    mc_buildtools_jar: Path
    mc_service: str
    mc_restart_cmd: str
    mc_flavor: str
    dashboard_host: str
    dashboard_port: int
    data_dir: Path
    forgejo_url: str
    forgejo_repo: str
    forgejo_token: str
    # Safety defaults: core updates off; plugin updates go to plugins/<update-folder>/.
    mc_server_updates: bool = False
    mc_plugin_update_mode: str = "update-folder"
    # Restart without root: send "stop" to this screen session; systemd (Restart=always) starts it again.
    mc_screen_session: str = ""
    # Jar name the service launches (a symlink the core update repoints), e.g. spigot-current.jar.
    mc_launch_jar: str = ""
    # Java used for BuildTools (newer Minecraft needs a newer JDK than the system default).
    mc_java: str = "java"
    # Restart by itself when updates are waiting and nobody is online (needs a restart method).
    mc_auto_restart_when_empty: bool = False

    @property
    def mc_update_dir(self) -> Path:
        """Spigot's update folder (bukkit.yml settings.update-folder, default 'update')."""
        return self.mc_plugins_dir / read_bukkit_update_folder(self.mc_server_dir)

    @classmethod
    def from_env(cls) -> "DashboardConfig":
        mc_dir = Path(os.environ.get("MC_DIR", "/opt/minecraft/buildtools"))
        mc_server_dir = Path(os.environ.get("MC_SERVER_DIR", str(mc_dir)))
        if not (mc_server_dir / "plugins").is_dir() and (mc_dir / "server" / "plugins").is_dir():
            mc_server_dir = mc_dir / "server"
        plugins_dir = Path(os.environ.get("MC_PLUGINS_DIR", str(mc_server_dir / "plugins")))
        backup_dir = Path(os.environ.get("MC_BACKUP_DIR", str(mc_server_dir / "backups")))
        buildtools_jar = Path(os.environ.get("MC_BUILDTOOLS_JAR", str(mc_dir / "BuildTools.jar")))
        data_dir = Path(os.environ.get("DATA_DIR", str(DEFAULT_DATA_DIR)))
        return cls(
            mc_host=os.environ.get("MC_HOST", "127.0.0.1"),
            mc_port=int(os.environ.get("MC_PORT", "25565")),
            mc_dir=mc_dir,
            mc_server_dir=mc_server_dir,
            mc_plugins_dir=plugins_dir,
            mc_backup_dir=backup_dir,
            mc_buildtools_jar=buildtools_jar,
            mc_service=os.environ.get("MC_SERVICE", "").strip(),
            mc_restart_cmd=os.environ.get("MC_RESTART_CMD", "").strip(),
            mc_flavor=os.environ.get("MC_SERVER_FLAVOR", "auto").strip().lower(),
            dashboard_host=os.environ.get("DASHBOARD_HOST", "0.0.0.0"),
            dashboard_port=int(os.environ.get("DASHBOARD_PORT", "8085")),
            data_dir=data_dir,
            forgejo_url=os.environ.get("FORGEJO_URL", "").strip().rstrip("/"),
            forgejo_repo=os.environ.get("FORGEJO_REPO", "homelab/homelab").strip(),
            forgejo_token=os.environ.get("FORGEJO_TOKEN", "").strip(),
            mc_server_updates=os.environ.get("MC_SERVER_UPDATES", "off").strip().lower() in {"on", "1", "true", "yes"},
            mc_plugin_update_mode=os.environ.get("MC_PLUGIN_UPDATE_MODE", "update-folder").strip().lower() or "update-folder",
            mc_screen_session=os.environ.get("MC_SCREEN_SESSION", "").strip(),
            mc_launch_jar=os.environ.get("MC_LAUNCH_JAR", "").strip(),
            mc_java=os.environ.get("MC_JAVA", "java").strip() or "java",
            mc_auto_restart_when_empty=os.environ.get("MC_AUTO_RESTART_WHEN_EMPTY", "off").strip().lower()
            in {"on", "1", "true", "yes"},
        )


def read_bukkit_update_folder(server_dir: Path) -> str:
    """Return settings.update-folder from bukkit.yml, or 'update' if unset/unreadable."""
    bukkit = server_dir / "bukkit.yml"
    try:
        for line in bukkit.read_text(encoding="utf-8", errors="ignore").splitlines():
            m = re.match(r"^\s+update-folder:\s*['\"]?([^'\"#\s/\\]+)", line)
            if m and m.group(1) not in {".", ".."}:
                return m.group(1)
    except OSError:
        pass
    return "update"


def normalize_plugin_name(name: str) -> str:
    """Lowercase and drop spaces, '-' and '_' for exact-name comparisons."""
    return re.sub(r"[\s\-_]+", "", (name or "").lower())


def read_jar_plugin_meta(jar_path: Path) -> Dict[str, str]:
    """Return top-level plugin.yml / paper-plugin.yml fields from a JAR ({} if none)."""
    try:
        with zipfile.ZipFile(jar_path, "r") as zf:
            names = set(zf.namelist())
            for candidate in ("plugin.yml", "paper-plugin.yml", "bungee.yml"):
                if candidate in names:
                    return parse_simple_yaml(zf.read(candidate).decode("utf-8", errors="ignore"))
    except (OSError, zipfile.BadZipFile):
        pass
    return {}


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


# ---------- HTTP JSON / Download Helpers ----------

def http_get_json(url: str, timeout: float = 8.0, headers: Optional[Dict[str, str]] = None) -> Any:
    """Fetch JSON from an HTTP/HTTPS endpoint."""
    req_headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, headers=req_headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def http_post_json(
    url: str,
    payload: Dict[str, Any],
    timeout: float = 10.0,
    headers: Optional[Dict[str, str]] = None,
) -> Any:
    """Send a JSON POST request and decode the JSON response."""
    req_headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/json",
        "Content-Type": "application/json",
    }
    if headers:
        req_headers.update(headers)
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers=req_headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8")
        return json.loads(raw) if raw else {}


def check_download_host(url: str, allowed_hosts: set) -> None:
    """Raise ValueError unless url is https on one of allowed_hosts."""
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https" or (parts.hostname or "").lower() not in allowed_hosts or parts.port not in (None, 443):
        raise ValueError(f"Download host not allowed: {parts.scheme}://{parts.hostname}. Rejected.")


class _AllowedHostRedirect(urllib.request.HTTPRedirectHandler):
    def __init__(self, allowed_hosts: set) -> None:
        super().__init__()
        self.allowed_hosts = allowed_hosts

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        check_download_host(newurl, self.allowed_hosts)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def download_verified_jar(
    url: str,
    dest_path: Path,
    expected_entry: Optional[str] = None,
    expected_name: Optional[str] = None,
    installed_version: Optional[str] = None,
    expected_sha256: Optional[str] = None,
    allowed_hosts: Optional[set] = None,
    max_bytes: Optional[int] = None,
    expected_sha512: Optional[str] = None,
    tmp_dir: Optional[Path] = None,
) -> Dict[str, str]:
    """Download a JAR atomically to dest_path after verifying it.

    With expected_entry="plugin", the JAR must contain plugin.yml/paper-plugin.yml. With
    expected_name, its plugin name must equal expected_name exactly, and with installed_version
    its version must be strictly newer. On any failure the download is deleted and dest_path is
    left untouched. Returns the downloaded plugin's metadata (empty for non-plugin JARs).

    allowed_hosts (https only, checked on every redirect), max_bytes, expected_sha512 and
    tmp_dir are used by mc_plugin.py; the dashboard leaves them unset.
    """
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = (tmp_dir or dest_path.parent) / f".{dest_path.name}.download"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        if allowed_hosts is None:
            opener_open = urllib.request.urlopen
        else:
            check_download_host(url, allowed_hosts)
            opener_open = urllib.request.build_opener(_AllowedHostRedirect(allowed_hosts)).open
        with opener_open(req, timeout=45.0) as resp, tmp_path.open("wb") as out:
            if allowed_hosts is not None:
                check_download_host(resp.geturl(), allowed_hosts)
            if max_bytes is None:
                shutil.copyfileobj(resp, out)
            else:
                total = 0
                for chunk in iter(lambda: resp.read(1 << 16), b""):
                    total += len(chunk)
                    if total > max_bytes:
                        raise ValueError(f"Download is larger than {max_bytes // (1 << 20)} MB. Rejected.")
                    out.write(chunk)

        if expected_sha256 and file_sha256(tmp_path) != expected_sha256.lower():
            raise ValueError("Downloaded file's checksum doesn't match the publisher's. Rejected.")
        if expected_sha512:
            h = hashlib.sha512()
            with tmp_path.open("rb") as fh:
                for chunk in iter(lambda: fh.read(1 << 20), b""):
                    h.update(chunk)
            if h.hexdigest() != expected_sha512.lower():
                raise ValueError("Downloaded file's checksum doesn't match the publisher's. Rejected.")
        if not zipfile.is_zipfile(tmp_path):
            raise ValueError("Downloaded file is not a valid JAR/ZIP archive.")

        meta: Dict[str, str] = {}
        if expected_entry == "plugin" or expected_name or installed_version:
            with zipfile.ZipFile(tmp_path, "r") as zf:
                names = set(zf.namelist())
            if not ({"plugin.yml", "paper-plugin.yml"} & names):
                raise ValueError("Downloaded JAR does not contain plugin.yml or paper-plugin.yml.")
            meta = read_jar_plugin_meta(tmp_path)
            new_name = meta.get("name", "")
            new_version = meta.get("version", "")
            if expected_name is not None and new_name != expected_name:
                raise ValueError(
                    f"Downloaded plugin is named '{new_name or '?'}', not '{expected_name}'. Rejected."
                )
            if installed_version is not None and compare_versions(installed_version, new_version) >= 0:
                raise ValueError(
                    f"Downloaded version '{new_version or '?'}' is not newer than installed '{installed_version}'. Rejected."
                )

        os.replace(tmp_path, dest_path)
        return meta
    finally:
        tmp_path.unlink(missing_ok=True)


# ---------- Minecraft SLP 1.7+ Ping ----------

def pack_varint(value: int) -> bytes:
    """Encode a signed 32-bit integer as a Minecraft VarInt."""
    value &= 0xFFFFFFFF
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value != 0:
            byte |= 0x80
        out.append(byte)
        if value == 0:
            return bytes(out)


def pack_mc_string(text: str) -> bytes:
    """Encode a UTF-8 string prefixed by its VarInt byte length."""
    encoded = text.encode("utf-8")
    return pack_varint(len(encoded)) + encoded


def read_varint_from_socket(sock: socket.socket) -> int:
    """Read a VarInt from a connected TCP socket."""
    num_read = 0
    result = 0
    while True:
        chunk = sock.recv(1)
        if not chunk:
            raise ConnectionError("Unexpected EOF while reading VarInt")
        byte = chunk[0]
        result |= (byte & 0x7F) << (7 * num_read)
        num_read += 1
        if num_read > 5:
            raise ValueError("VarInt exceeds 5 bytes")
        if (byte & 0x80) == 0:
            return result


def read_exact(sock: socket.socket, length: int) -> bytes:
    """Read an exact number of bytes from a TCP socket."""
    buf = bytearray()
    while len(buf) < length:
        chunk = sock.recv(length - len(buf))
        if not chunk:
            raise ConnectionError("Unexpected EOF while reading packet payload")
        buf.extend(chunk)
    return bytes(buf)


def strip_mc_formatting(text: str) -> str:
    """Strip legacy § color/formatting codes from Minecraft text."""
    return re.sub(r"§.", "", text).strip()


def extract_motd_text(description: Any) -> str:
    """Recursively extract plain MOTD text from a Minecraft chat component or string."""
    if description is None:
        return ""
    if isinstance(description, str):
        return strip_mc_formatting(description)
    if isinstance(description, dict):
        parts = [str(description.get("text", ""))]
        for extra in description.get("extra", []) or []:
            parts.append(extract_motd_text(extra))
        return strip_mc_formatting("".join(parts))
    if isinstance(description, list):
        return strip_mc_formatting("".join(extract_motd_text(item) for item in description))
    return strip_mc_formatting(str(description))


def ping_minecraft_server(host: str, port: int, timeout: float = 3.0) -> Dict[str, Any]:
    """Query a Minecraft Java server via Server List Ping (SLP 1.7+)."""
    try:
        with socket.create_connection((host, port), timeout=timeout) as sock:
            sock.settimeout(timeout)
            handshake_data = (
                pack_varint(0x00)
                + pack_varint(765)
                + pack_mc_string(host)
                + struct.pack(">H", port)
                + pack_varint(1)
            )
            sock.sendall(pack_varint(len(handshake_data)) + handshake_data)
            sock.sendall(b"\x01\x00")  # Status request packet

            _packet_len = read_varint_from_socket(sock)
            packet_id = read_varint_from_socket(sock)
            if packet_id != 0x00:
                raise ValueError(f"Unexpected status packet id: {packet_id}")
            json_len = read_varint_from_socket(sock)
            raw_json = read_exact(sock, json_len).decode("utf-8")
            status = json.loads(raw_json)

            # Latency ping packet
            ping_ts = int(time.time() * 1000)
            t0 = time.monotonic()
            sock.sendall(b"\x09\x01" + struct.pack(">q", ping_ts))
            _pong_len = read_varint_from_socket(sock)
            _pong_id = read_varint_from_socket(sock)
            _pong_payload = read_exact(sock, 8)
            latency_ms = max(0, round((time.monotonic() - t0) * 1000))

        players_raw = status.get("players") or {}
        sample = [
            p.get("name", "")
            for p in (players_raw.get("sample") or [])
            if isinstance(p, dict) and p.get("name")
        ]
        version_raw = status.get("version") or {}
        return {
            "online": True,
            "latency_ms": latency_ms,
            "version_name": str(version_raw.get("name", "")),
            "protocol": version_raw.get("protocol"),
            "motd": extract_motd_text(status.get("description")),
            "players": {
                "online": int(players_raw.get("online", 0)),
                "max": int(players_raw.get("max", 20)),
                "list": sample,
            },
        }
    except (OSError, ValueError, json.JSONDecodeError, ConnectionError) as exc:
        return {
            "online": False,
            "error": str(exc),
            "latency_ms": None,
            "version_name": "",
            "motd": "",
            "players": {"online": 0, "max": 20, "list": []},
        }


# ---------- Process, Memory & Disk Stats ----------

def find_minecraft_process(mc_dir: Path, mc_server_dir: Path) -> Dict[str, Any]:
    """Find running Minecraft Java process via /proc and return uptime and RSS memory."""
    proc_root = Path("/proc")
    uptime_file = proc_root / "uptime"
    if not proc_root.is_dir() or not uptime_file.is_file():
        return {"pid": None, "uptime_seconds": None, "started_at": None, "jvm_mb": None}

    try:
        sys_uptime = float(uptime_file.read_text(encoding="utf-8").split()[0])
        clk_tck = os.sysconf("SC_CLK_TCK")
    except (OSError, ValueError):
        return {"pid": None, "uptime_seconds": None, "started_at": None, "jvm_mb": None}

    dir_markers = {str(mc_dir), str(mc_server_dir)}
    jar_pattern = re.compile(r"(spigot|paper|purpur|craftbukkit|server).*\.jar", re.IGNORECASE)

    for entry in proc_root.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            cmdline = (entry / "cmdline").read_bytes().replace(b"\x00", b" ").decode("utf-8", errors="ignore")
            if "java" not in cmdline.lower():
                continue
            if Path(cmdline.split(" ", 1)[0]).name.lower() == "screen":
                continue  # the screen wrapper's command line names java too; we want the JVM itself
            cwd = ""
            try:
                cwd = os.readlink(entry / "cwd")
            except OSError:
                pass
            matches_dir = any(marker and (marker in cmdline or cwd.startswith(marker)) for marker in dir_markers)
            matches_jar = bool(jar_pattern.search(cmdline)) and "BuildTools.jar" not in cmdline
            if not (matches_dir or matches_jar):
                continue

            stat_raw = (entry / "stat").read_text(encoding="utf-8")
            rparen = stat_raw.rfind(")")
            fields = stat_raw[rparen + 2 :].split()
            start_ticks = int(fields[19])
            proc_uptime = max(0, int(sys_uptime - (start_ticks / clk_tck)))
            started_ts = time.time() - proc_uptime
            started_at = datetime.fromtimestamp(started_ts, tz=timezone.utc).isoformat().replace("+00:00", "Z")

            jvm_mb = None
            status_text = (entry / "status").read_text(encoding="utf-8", errors="ignore")
            for line in status_text.splitlines():
                if line.startswith("VmRSS:"):
                    kb = int(line.split()[1])
                    jvm_mb = round(kb / 1024)
                    break

            jar_match = re.search(r"-jar\s+(\S+\.jar)", cmdline)
            return {
                "pid": int(entry.name),
                "uptime_seconds": proc_uptime,
                "started_at": started_at,
                "jvm_mb": jvm_mb,
                "jar": Path(jar_match.group(1)).name if jar_match else None,
            }
        except (OSError, ValueError, IndexError):
            continue

    return {"pid": None, "uptime_seconds": None, "started_at": None, "jvm_mb": None, "jar": None}


def get_host_memory_mb() -> Dict[str, Optional[int]]:
    """Read host total and used RAM in MB from /proc/meminfo."""
    meminfo = Path("/proc/meminfo")
    if not meminfo.is_file():
        return {"host_used_mb": None, "host_total_mb": None}
    values: Dict[str, int] = {}
    for line in meminfo.read_text(encoding="utf-8", errors="ignore").splitlines():
        if ":" not in line:
            continue
        k, rest = line.split(":", 1)
        parts = rest.strip().split()
        if parts and parts[0].isdigit():
            values[k] = int(parts[0])
    total_kb = values.get("MemTotal")
    avail_kb = values.get("MemAvailable", values.get("MemFree"))
    if not total_kb or avail_kb is None:
        return {"host_used_mb": None, "host_total_mb": None}
    return {
        "host_total_mb": round(total_kb / 1024),
        "host_used_mb": round((total_kb - avail_kb) / 1024),
    }


def get_disk_stats_gb(path: Path) -> Dict[str, Optional[float]]:
    """Return free and total GB on the filesystem holding path."""
    target = path if path.exists() else Path("/")
    try:
        usage = shutil.disk_usage(target)
        gb = 1024 ** 3
        return {
            "free_gb": round(usage.free / gb, 1),
            "total_gb": round(usage.total / gb, 1),
        }
    except OSError:
        return {"free_gb": None, "total_gb": None}


# ---------- BuildTools & Plugin Inspection ----------

def parse_simple_yaml(yaml_text: str) -> Dict[str, str]:
    """Parse top-level scalar fields from plugin.yml / paper-plugin.yml without PyYAML."""
    result: Dict[str, str] = {}
    for raw_line in yaml_text.splitlines():
        if not raw_line.strip() or raw_line.lstrip().startswith("#"):
            continue
        if raw_line[0].isspace():
            continue
        if ":" not in raw_line:
            continue
        key, value = raw_line.split(":", 1)
        key = key.strip()
        value = value.strip()
        if " #" in value:
            value = value.split(" #", 1)[0].strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
            value = value[1:-1]
        if key:
            result[key] = value
    return result


def escape_properties_value(value: str) -> str:
    """Escape a value for a Java .properties file (ISO-8859-1, so non-ASCII becomes \\uXXXX)."""
    out = []
    for i, ch in enumerate(value):
        if ch == "\\":
            out.append("\\\\")
        elif ch == "\n":
            out.append("\\n")
        elif ch == " " and i == 0:
            out.append("\\ ")
        elif ord(ch) < 0x20 or ord(ch) > 0x7E:
            units = ch.encode("utf-16-be")  # emoji become a surrogate pair, as Java expects
            out.append("".join(f"\\u{int.from_bytes(units[j:j + 2], 'big'):04x}" for j in range(0, len(units), 2)))
        else:
            out.append(ch)
    return "".join(out)


def unescape_properties_value(raw: str) -> str:
    """Reverse escape_properties_value (handles \\uXXXX, \\n, \\t and escaped characters)."""
    out = []
    i = 0
    while i < len(raw):
        ch = raw[i]
        if ch == "\\" and i + 1 < len(raw):
            nxt = raw[i + 1]
            if nxt == "u" and re.fullmatch(r"[0-9a-fA-F]{4}", raw[i + 2:i + 6] or ""):
                out.append(chr(int(raw[i + 2:i + 6], 16)))
                i += 6
                continue
            out.append({"n": "\n", "t": "\t", "r": "\r", "f": "\f"}.get(nxt, nxt))
            i += 2
            continue
        out.append(ch)
        i += 1
    return "".join(out).encode("utf-16", "surrogatepass").decode("utf-16")


def detect_server_files(cfg: DashboardConfig, running_jar: Optional[str] = None) -> Dict[str, Any]:
    """Inspect MC_DIR / MC_SERVER_DIR for server JAR, BuildTools.jar, and version.

    running_jar (the -jar argument of the live server process) wins over guessing from the
    jars lying around, since old server jars are often kept next to the current one.
    """
    buildtools_present = cfg.mc_buildtools_jar.is_file()
    buildtools_updated_at = (
        datetime.fromtimestamp(cfg.mc_buildtools_jar.stat().st_mtime, tz=timezone.utc).isoformat().replace("+00:00", "Z")
        if buildtools_present
        else None
    )

    candidates: List[Path] = []
    if cfg.mc_server_dir.is_dir():
        for jar in sorted(cfg.mc_server_dir.glob("*.jar")):
            if jar.name.lower() == "buildtools.jar":
                continue
            candidates.append(jar)

    preferred_prefixes = ("paper-", "purpur-", "spigot-", "craftbukkit-", "server")
    server_jar: Optional[Path] = None
    if running_jar and (cfg.mc_server_dir / Path(running_jar).name).is_file():
        server_jar = cfg.mc_server_dir / Path(running_jar).name
        if server_jar.is_symlink():  # e.g. spigot-current.jar -> spigot-26.3.jar: report the real jar
            server_jar = server_jar.resolve()
    for prefix in preferred_prefixes if server_jar is None else ():
        for jar in candidates:
            if jar.name.lower().startswith(prefix):
                server_jar = jar
                break
        if server_jar is not None:
            break
    if server_jar is None and candidates:
        server_jar = candidates[0]

    flavor = cfg.mc_flavor
    jar_name = server_jar.name if server_jar else ""
    if flavor == "auto":
        lower_name = jar_name.lower()
        if "paper" in lower_name:
            flavor = "Paper"
        elif "purpur" in lower_name:
            flavor = "Purpur"
        elif "craftbukkit" in lower_name:
            flavor = "CraftBukkit"
        elif "spigot" in lower_name or buildtools_present:
            flavor = "Spigot"
        else:
            flavor = "Minecraft"
    else:
        flavor = flavor.capitalize()

    version = ""
    if jar_name:
        match = re.search(r"(\d+\.\d+(?:\.\d+)?)", jar_name)
        if match:
            version = match.group(1)

    version_history = cfg.mc_server_dir / "version_history.json"
    if not version and version_history.is_file():
        try:
            vh = json.loads(version_history.read_text(encoding="utf-8"))
            cur = str(vh.get("currentVersion", ""))
            m = re.search(r"(\d+\.\d+(?:\.\d+)?)", cur)
            if m:
                version = m.group(1)
        except (OSError, json.JSONDecodeError):
            pass

    build_match = re.search(r"^(?:paper|purpur)-[\d.]+-(\d+)\.jar$", jar_name, re.IGNORECASE)
    return {
        "flavor": flavor,
        "build": int(build_match.group(1)) if build_match else None,
        "server_jar": jar_name,
        "server_jar_path": str(server_jar) if server_jar else "",
        "version": version,
        "buildtools_present": buildtools_present,
        "buildtools_updated_at": buildtools_updated_at,
        "build_method": "BuildTools.jar" if buildtools_present else f"{flavor} JAR",
    }


def scan_plugins(plugins_dir: Path) -> List[Dict[str, Any]]:
    """Read plugin metadata from every .jar inside plugins_dir."""
    if not plugins_dir.is_dir():
        return []

    plugins: List[Dict[str, Any]] = []
    for jar_path in sorted(plugins_dir.glob("*.jar"), key=lambda p: p.name.lower()):
        meta: Dict[str, str] = {}
        try:
            with zipfile.ZipFile(jar_path, "r") as zf:
                for candidate in ("plugin.yml", "paper-plugin.yml", "bungee.yml"):
                    if candidate in zf.namelist():
                        text = zf.read(candidate).decode("utf-8", errors="ignore")
                        meta = parse_simple_yaml(text)
                        break
        except (OSError, zipfile.BadZipFile):
            meta = {}

        name = meta.get("name") or re.sub(r"[-_]\d.*$", "", jar_path.stem)
        version = meta.get("version") or ""
        if not version:
            m = re.search(r"[-_](\d+\.\d+(?:\.\d+)*)", jar_path.stem)
            if m:
                version = m.group(1)

        plugins.append(
            {
                "name": name,
                "filename": jar_path.name,
                "version": version or "unknown",
                "description": meta.get("description", ""),
                "website": meta.get("website", ""),
                "latest_version": None,
                "update_available": False,
                "auto_updatable": False,
                "source": "local",
                "download_url": "",
                "jar_download_url": "",
                "match": None,
                "note": "",
                "pending_restart": False,
                "pending_version": "",
                "state": "",
                "sha256": "",
            }
        )
    return plugins


# ---------- Version Comparison & Update Checkers ----------

def parse_version_tuple(version_str: str) -> Tuple[int, ...]:
    """Extract numeric version tuple for ordering (e.g. 'v2.20.1-SNAPSHOT' -> (2, 20, 1))."""
    # Drop any leading label: 'v2.1', 'bukkit-2.6.27', 'CCTV 9.2.0' -> '2.1', '2.6.27', '9.2.0'.
    cleaned = re.sub(r"^[^\d]*", "", (version_str or "").strip())
    core = re.split(r"[-+ ]", cleaned, maxsplit=1)[0]
    nums = [int(part) for part in re.findall(r"\d+", core)]
    return tuple(nums)


def compare_versions(installed: str, latest: str) -> int:
    """Return -1 if installed < latest, 0 if equal or not comparable, 1 if installed > latest.

    Versions without numbers can't be ordered; they count as "unknown" (0), never as an update.
    """
    if not installed or installed == "unknown" or not latest:
        return 0
    a = parse_version_tuple(installed)
    b = parse_version_tuple(latest)
    if a and b:
        max_len = max(len(a), len(b))
        a_pad = a + (0,) * (max_len - len(a))
        b_pad = b + (0,) * (max_len - len(b))
        if a_pad < b_pad:
            return -1
        if a_pad > b_pad:
            return 1
        # Same numeric version: SNAPSHOT is older than release
        inst_snap = "snapshot" in installed.lower()
        lat_snap = "snapshot" in latest.lower()
        if inst_snap and not lat_snap:
            return -1
        if not inst_snap and lat_snap:
            return 1
        return 0
    return 0


MOJANG_MANIFEST_URL = "https://piston-meta.mojang.com/mc/game/version_manifest_v2.json"
SPIGOT_VERSION_URL = "https://hub.spigotmc.org/versions/{}.json"


def spigot_has_version(version: str) -> bool:
    """True when BuildTools can build this Minecraft version (hub.spigotmc.org/versions/<v>.json exists)."""
    try:
        data = http_get_json(SPIGOT_VERSION_URL.format(urllib.parse.quote(version)))
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return False
        raise
    return isinstance(data, dict) and bool(data.get("refs"))


def check_spigot_update(installed_version: str) -> Dict[str, Any]:
    """Newest Minecraft release (from Mojang) that Spigot already supports and is newer than installed.

    Spigot's latest.json only gives a Jenkins build number, so the release list comes from Mojang
    and each candidate is confirmed on hub.spigotmc.org before it's offered.
    """
    data = http_get_json(MOJANG_MANIFEST_URL)
    releases = [str(v.get("id")) for v in (data.get("versions") or []) if isinstance(v, dict) and v.get("type") == "release"]
    if not releases:
        return {"latest_version": None, "update_available": False, "check_error": "Mojang's version list was empty."}
    if not installed_version:
        return {"latest_version": None, "update_available": False, "check_error": "Installed server version is unknown."}
    newer = [r for r in releases if compare_versions(installed_version, r) < 0]
    for candidate in newer[:6]:  # newest first
        if spigot_has_version(candidate):
            return {"latest_version": candidate, "update_available": True, "check_error": ""}
    note = f"Minecraft {newer[0]} is out, but Spigot doesn't support it yet." if newer else ""
    return {"latest_version": installed_version, "update_available": False, "check_error": note}


PAPER_API = "https://fill.papermc.io/v3/projects/paper"


def paper_latest_stable(max_versions: int = 6) -> Dict[str, Any]:
    """Newest Paper release that has a STABLE build: {version, build, name, url, sha256}."""
    data = http_get_json(PAPER_API)
    groups = data.get("versions") or {}
    releases = [v for vs in groups.values() for v in vs if re.fullmatch(r"\d+(?:\.\d+)+", str(v))]
    releases.sort(key=parse_version_tuple, reverse=True)
    for ver in releases[:max_versions]:
        try:
            build = http_get_json(f"{PAPER_API}/versions/{ver}/builds/latest")
        except (OSError, ValueError, urllib.error.URLError, json.JSONDecodeError):
            continue
        dl = (build.get("downloads") or {}).get("server:default") or {}
        sha = (dl.get("checksums") or {}).get("sha256", "")
        if str(build.get("channel", "")).upper() == "STABLE" and dl.get("url") and sha:
            return {"version": ver, "build": int(build.get("id") or 0), "name": dl.get("name", ""),
                    "url": dl["url"], "sha256": sha}
    raise ValueError("PaperMC has no stable build for a recent Minecraft version.")


def check_server_update(flavor: str, installed_version: str, installed_build: Optional[int] = None) -> Dict[str, Any]:
    """Check upstream SpigotMC/PaperMC/Purpur API for the latest Minecraft server version."""
    try:
        lower = flavor.lower()
        if lower == "paper":
            latest_paper = paper_latest_stable()
            cmp = compare_versions(installed_version, latest_paper["version"]) if installed_version else -1
            newer_build = cmp == 0 and installed_build is not None and latest_paper["build"] > installed_build
            return {
                "latest_version": f"{latest_paper['version']} (build {latest_paper['build']})",
                "latest_mc_version": latest_paper["version"],
                "update_available": cmp < 0 or newer_build,
                "check_error": "",
                "paper": latest_paper,
            }
        elif lower == "purpur":
            data = http_get_json("https://api.purpurmc.org/v1/purpur")
            versions = data.get("versions") or []
            latest = versions[-1] if versions else ""
        else:
            return check_spigot_update(installed_version)

        if latest and not re.search(r"\d+\.\d+", latest):
            # e.g. Spigot's latest.json "name" is a Jenkins build number, not a Minecraft version.
            return {
                "latest_version": None,
                "update_available": False,
                "check_error": f"Upstream only reports build '{latest}', not a Minecraft version; check manually.",
            }

        has_update = bool(latest and installed_version and compare_versions(installed_version, latest) < 0)
        return {
            "latest_version": latest,
            "update_available": has_update,
            "check_error": "",
        }
    except (OSError, ValueError, urllib.error.URLError, json.JSONDecodeError) as exc:
        return {
            "latest_version": None,
            "update_available": False,
            "check_error": str(exc),
        }


def same_release_line(game_version: str, mc_version: str) -> bool:
    """True for an older-or-equal release in the same line (e.g. 26.1.2 for a 26.2 server)."""
    a, b = parse_version_tuple(game_version), parse_version_tuple(mc_version)
    if not (a and b and re.fullmatch(r"\d+(\.\d+)*", game_version or "")):
        return False
    # Old scheme 1.21.x: the line is "1.21". New scheme 26.x: the line is the year, "26".
    width = 2 if b[0] == 1 else 1
    return a[:width] == b[:width] and compare_versions(game_version, mc_version) <= 0


def lookup_modrinth_plugin(name: str, mc_version: str, slug: Optional[str] = None, strict: bool = False,
                           loaders: Optional[set] = None) -> Optional[Dict[str, Any]]:
    """Query Modrinth for a matching Bukkit/Spigot/Paper plugin and its latest JAR.

    strict=True (mc_plugin.py): only a release that names mc_version exactly; no same-line
    or beta fallback. loaders limits which Modrinth loaders count (default: any server loader).
    """
    if not slug:
        query = urllib.parse.quote(name)
        facets = urllib.parse.quote('[["project_type:plugin"]]')
        search = http_get_json(f"https://api.modrinth.com/v2/search?query={query}&facets={facets}&limit=5")
        hits = search.get("hits") or []
        wanted = normalize_plugin_name(name)
        # Exact match only (slug or title); never fall back to the first search hit.
        target = next(
            (
                hit
                for hit in hits
                if wanted
                and wanted in {normalize_plugin_name(str(hit.get("slug", ""))), normalize_plugin_name(str(hit.get("title", "")))}
            ),
            None,
        )
        if target is None:
            return None
        slug = target.get("slug") or target.get("project_id")
    versions = http_get_json(f"https://api.modrinth.com/v2/project/{urllib.parse.quote(str(slug))}/version")
    if not isinstance(versions, list) or not versions:
        return None

    server_loaders = set(loaders) if loaders else {"paper", "spigot", "bukkit", "purpur"}
    for_server = [v for v in versions if server_loaders & {str(x).lower() for x in (v.get("loaders") or [])}]
    exact = [v for v in for_server if mc_version and mc_version in (v.get("game_versions") or [])]
    # Authors often tag only the previous drop (26.1.2) for a while; builds for the same
    # release line still run, so use the newest of those when nothing names this exact version.
    line = [] if strict else [v for v in for_server
                              if mc_version and any(same_release_line(g, mc_version) for g in (v.get("game_versions") or []))]
    compatible = exact or line
    releases = [ver for ver in compatible if str(ver.get("version_type", "release")).lower() == "release"]
    chosen = (releases or ([] if strict else compatible) or [None])[0]

    page = f"https://modrinth.com/plugin/{slug}"
    if chosen is None:
        # Plugin found, but no build for this server's Minecraft version and loader: no button.
        return {
            "source": "modrinth",
            "latest_version": str((for_server or versions)[0].get("version_number", "")),
            "download_url": page,
            "jar_download_url": "",
            "auto_updatable": False,
            "state_hint": "waiting",
            "note": f"Waiting for a build for Minecraft {mc_version or '?'}; it updates once the author posts one.",
        }

    files = [f for f in (chosen.get("files") or []) if str(f.get("filename", "")).endswith(".jar")]
    jar_file = next((f for f in files if f.get("primary")), files[0] if files else None)
    is_release = str(chosen.get("version_type", "release")).lower() == "release"
    return {
        "source": "modrinth",
        "latest_version": str(chosen.get("version_number", "")),
        "download_url": page,
        "jar_download_url": str(jar_file.get("url", "")) if jar_file and is_release else "",
        "auto_updatable": bool(jar_file and jar_file.get("url") and is_release),
        "note": "" if is_release else "Only a beta/alpha build is available",
        "sha512": str(((jar_file or {}).get("hashes") or {}).get("sha512", "")).lower(),
        "size": int((jar_file or {}).get("size") or 0),
        "game_versions": list(chosen.get("game_versions") or []),
        "loaders": list(chosen.get("loaders") or []),
    }


def lookup_spiget_plugin(name: str, res_id: Optional[int] = None, external_jar_url: str = "",
                         version_only: bool = False) -> Optional[Dict[str, Any]]:
    """Query Spiget (SpigotMC) for a plugin resource: by exact name, or by a known resource id."""
    if res_id:
        match = http_get_json(f"https://api.spiget.org/v2/resources/{int(res_id)}?fields=id,name,premium,external,testedVersions")
    else:
        query = urllib.parse.quote(name)
        results = http_get_json(f"https://api.spiget.org/v2/search/resources/{query}?size=5")
        if not isinstance(results, list) or not results:
            return None
        wanted = normalize_plugin_name(name)
        # Exact name match only; never fall back to the first search hit.
        match = next((r for r in results if wanted and normalize_plugin_name(str(r.get("name", ""))) == wanted), None)
        if match is None:
            return None
    res_id = match.get("id")
    if not res_id:
        return None
    ver_info = http_get_json(f"https://api.spiget.org/v2/resources/{res_id}/versions/latest")
    latest = str(ver_info.get("name", ""))
    page = f"https://www.spigotmc.org/resources/{res_id}/"
    if match.get("premium"):
        return {
            "source": "spigotmc",
            "latest_version": latest,
            "download_url": page,
            "jar_download_url": "",
            "auto_updatable": False,
            "state_hint": "paid",
            "note": "Paid plugin: SpigotMC only lets the buyer's account download it.",
        }
    external = bool(match.get("external"))
    jar_url = "" if version_only else external_jar_url if external else f"https://api.spiget.org/v2/resources/{res_id}/download"
    return {
        "source": "spiget",
        "id": int(res_id),
        "name": str(match.get("name", "")),
        "external": external,
        "tested_versions": [str(v) for v in (match.get("testedVersions") or [])],
        "latest_version": latest,
        "download_url": page,
        "jar_download_url": jar_url,
        "auto_updatable": bool(jar_url),
        "state_hint": "" if jar_url else "nosource",
        "note": "" if jar_url else "Only the version is listed online; there's no download to automate.",
    }


_GITHUB_CACHE: Dict[str, Tuple[float, Any]] = {}
_GITHUB_CACHE_LOCK = threading.Lock()
GITHUB_CACHE_SECONDS = 1800  # GitHub allows 60 anonymous calls an hour; EssentialsX alone is 5 jars


def _github_latest_release(repo: str) -> Any:
    with _GITHUB_CACHE_LOCK:
        hit = _GITHUB_CACHE.get(repo)
        if hit and time.time() - hit[0] < GITHUB_CACHE_SECONDS:
            return hit[1]
    rel = http_get_json(f"https://api.github.com/repos/{repo}/releases/latest",
                        headers={"Accept": "application/vnd.github+json"})
    with _GITHUB_CACHE_LOCK:
        _GITHUB_CACHE[repo] = (time.time(), rel)
    return rel


def lookup_github_plugin(repo: str, asset_prefix: str) -> Optional[Dict[str, Any]]:
    """Latest GitHub release of repo, using the .jar asset whose name starts with asset_prefix."""
    rel = _github_latest_release(repo)
    asset = next(
        (a for a in (rel.get("assets") or [])
         if str(a.get("name", "")).startswith(asset_prefix) and str(a.get("name", "")).endswith(".jar")),
        None,
    )
    return {
        "source": "github",
        "latest_version": str(rel.get("tag_name", "")).lstrip("v"),
        "download_url": str(rel.get("html_url", f"https://github.com/{repo}/releases")),
        "jar_download_url": str(asset.get("browser_download_url", "")) if asset else "",
        "auto_updatable": bool(asset),
        "note": "" if asset else f"The latest {repo} release has no {asset_prefix}*.jar.",
    }


def lookup_geysermc_plugin(project: str, platform: str = "spigot") -> Optional[Dict[str, Any]]:
    """GeyserMC's download API. Its jars keep the same version string between builds, so the
    installed jar is compared by checksum instead (see check_plugin_update)."""
    base = f"https://download.geysermc.org/v2/projects/{project}/versions/latest/builds/latest"
    build = http_get_json(base)
    dl = (build.get("downloads") or {}).get(platform) or {}
    if not dl.get("sha256"):
        return None
    return {
        "source": "geysermc",
        "latest_version": f"{build.get('version', '')}-b{build.get('build', '')}",
        "download_url": f"https://geysermc.org/download?project={project}",
        "jar_download_url": f"{base}/downloads/{platform}",
        "auto_updatable": True,
        "sha256": str(dl["sha256"]).lower(),
        "note": "",
    }


# Plugins whose name doesn't match their listing exactly, keyed by normalize_plugin_name(name).
# Every entry was checked by hand against the listing (2026-12-04).
_EX = ("github", "EssentialsX/Essentials")
KNOWN_PLUGIN_SOURCES: Dict[str, Dict[str, Any]] = {
    "essentials": {"type": "github", "repo": _EX[1], "asset": "EssentialsX-"},
    "essentialsantibuild": {"type": "github", "repo": _EX[1], "asset": "EssentialsXAntiBuild-"},
    "essentialschat": {"type": "github", "repo": _EX[1], "asset": "EssentialsXChat-"},
    "essentialsdiscord": {"type": "github", "repo": _EX[1], "asset": "EssentialsXDiscord-"},
    "essentialsdiscordlink": {"type": "github", "repo": _EX[1], "asset": "EssentialsXDiscordLink-"},
    "essentialsgeoip": {"type": "github", "repo": _EX[1], "asset": "EssentialsXGeoIP-"},
    "essentialsprotect": {"type": "github", "repo": _EX[1], "asset": "EssentialsXProtect-"},
    "essentialsspawn": {"type": "github", "repo": _EX[1], "asset": "EssentialsXSpawn-"},
    "essentialsxmpp": {"type": "github", "repo": _EX[1], "asset": "EssentialsXXMPP-"},
    "skquery": {"type": "github", "repo": "SkQuery/SkQuery", "asset": "SkQuery-"},
    "vault": {"type": "github", "repo": "MilkBowl/Vault", "asset": "Vault"},
    "voicechat": {"type": "modrinth", "slug": "simple-voice-chat"},
    "geyserspigot": {"type": "geysermc", "project": "geyser"},
    "floodgate": {"type": "geysermc", "project": "floodgate"},
    "cctv": {"type": "spiget", "id": 60310},
    "dicefurniture": {"type": "spiget", "id": 6006},
    "cuffem": {"type": "spiget", "id": 61773},
    "keycard": {"type": "spiget", "id": 87850},
    "shopkeepers": {"type": "spiget", "id": 80756, "jar": "https://dev.bukkit.org/projects/shopkeepers/files/latest"},
    # Factions and MassiveCore ship together as a .zip, so only their version is checked.
    "factions": {"type": "spiget", "id": 1900, "version_only": True},
    "massivecore": {"type": "spiget", "id": 1900, "version_only": True},
    "advancedenchantments": {"type": "spiget", "id": 43058},
    "advancedcosmetics": {"type": "spiget", "id": 123056},
    "advanceditems": {"type": "spiget", "id": 110438},
    "advancedmodels": {"type": "spiget", "id": 120381},
}


def lookup_known_source(name: str, mc_version: str) -> Optional[Dict[str, Any]]:
    src = KNOWN_PLUGIN_SOURCES.get(normalize_plugin_name(name))
    if not src:
        return None
    kind = src["type"]
    if kind == "github":
        return lookup_github_plugin(src["repo"], src["asset"])
    if kind == "modrinth":
        return lookup_modrinth_plugin(name, mc_version, slug=src["slug"])
    if kind == "geysermc":
        return lookup_geysermc_plugin(src["project"])
    if kind == "spiget":
        return lookup_spiget_plugin(name, res_id=src["id"], external_jar_url=src.get("jar", ""),
                                    version_only=bool(src.get("version_only")))
    return None


def manual_search_url(name: str) -> str:
    """Modrinth search page for a plugin we could not match exactly."""
    return f"https://modrinth.com/plugins?q={urllib.parse.quote(name)}"


PLUGIN_LOOKUP_ERRORS = (OSError, ValueError, AttributeError, KeyError, TypeError, urllib.error.URLError, json.JSONDecodeError)


def check_plugin_update(plugin: Dict[str, Any], mc_version: str, plugins_dir: Optional[Path] = None) -> Dict[str, Any]:
    """Find an installed plugin's listing (known source, then exact Modrinth, then exact Spiget)
    and set its update fields plus a plain-English 'state':

    update   - a newer verified build can be installed automatically
    uptodate - nothing newer
    waiting  - newer exists but not for this Minecraft version yet (re-checked automatically)
    paid     - newer exists but only the buyer's SpigotMC account can download it
    nosource - not listed anywhere public, so it can't be checked
    """
    updated = dict(plugin)
    updated.update(match="manual", auto_updatable=False, update_available=False, jar_download_url="",
                   download_url="", state="nosource", sha256="",
                   note="Not listed on Modrinth, SpigotMC or GitHub, so it can't be checked automatically.")
    info: Optional[Dict[str, Any]] = None
    try:
        info = lookup_known_source(plugin["name"], mc_version)
        if info is None or not info.get("latest_version"):
            info = lookup_modrinth_plugin(plugin["name"], mc_version)
        if info is None or not info.get("latest_version"):
            info = lookup_spiget_plugin(plugin["name"])
    except PLUGIN_LOOKUP_ERRORS as exc:
        if isinstance(exc, urllib.error.HTTPError) and exc.code == 404:
            return updated  # not listed there: same as no match
        updated["state"] = "error"
        updated["note"] = f"Couldn't reach the plugin site this time ({str(exc)[:80]}); it retries on the next check."
        return updated
    if not info or not info.get("latest_version"):
        return updated

    if info.get("sha256"):
        # Same version string across builds (GeyserMC): newer means "a different build than ours".
        jar = (plugins_dir / plugin["filename"]) if plugins_dir else None
        try:
            newer = bool(jar and jar.is_file() and file_sha256(jar) != info["sha256"])
        except OSError:
            newer = False
        cmp = -1 if newer else 0
    else:
        cmp = compare_versions(plugin["version"], info["latest_version"])
    has_update = cmp < 0
    auto = bool(info.get("auto_updatable") and info.get("jar_download_url") and has_update)
    hint = info.get("state_hint", "")
    if not has_update:
        state, note = "uptodate", ""
    elif auto:
        state, note = "update", info.get("note", "")
    else:
        state, note = (hint or "waiting"), info.get("note", "")
    updated.update(
        match=info["source"],
        source=info["source"],
        latest_version=info["latest_version"],
        download_url=info.get("download_url", ""),
        update_available=has_update,
        auto_updatable=auto,
        jar_download_url=info["jar_download_url"] if auto else "",
        sha256=info.get("sha256", "") if auto else "",
        state=state,
        note=note,
    )
    return updated


# ---------- Persistent Request Store ----------

class RequestStore:
    """Thread-safe JSON store for a player's feature/plugin requests."""

    def __init__(self, file_path: Path) -> None:
        self.file_path = file_path
        self._lock = threading.Lock()

    def list_requests(self) -> List[Dict[str, Any]]:
        with self._lock:
            return self._read_unlocked()

    def add_request(self, item: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            items = self._read_unlocked()
            items.insert(0, item)
            self._write_unlocked(items)
            return item

    def _read_unlocked(self) -> List[Dict[str, Any]]:
        if not self.file_path.is_file():
            return []
        try:
            data = json.loads(self.file_path.read_text(encoding="utf-8"))
            return data if isinstance(data, list) else []
        except (OSError, json.JSONDecodeError):
            return []

    def _write_unlocked(self, items: List[Dict[str, Any]]) -> None:
        self.file_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.file_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(items, indent=2), encoding="utf-8")
        os.replace(tmp, self.file_path)


def submit_forgejo_issue(cfg: DashboardConfig, req_item: Dict[str, Any]) -> Tuple[Optional[int], str]:
    """Create a Forgejo triage issue for a player's request when FORGEJO_TOKEN is configured."""
    if not (cfg.forgejo_url and cfg.forgejo_repo and cfg.forgejo_token):
        return None, ""
    url = f"{cfg.forgejo_url}/api/v1/repos/{cfg.forgejo_repo}/issues"
    lines = [
        f"**Requested by:** {req_item['author']}",
        f"**Category:** {req_item['category']}",
        "",
        req_item["description"],
    ]
    if req_item.get("reference_url"):
        lines.extend(["", f"**Reference link:** {req_item['reference_url']}"])
    payload = {
        "title": f"[Player Request] {req_item['title']}",
        "body": "\n".join(lines),
    }
    headers = {"Authorization": f"token {cfg.forgejo_token}"}
    resp = http_post_json(url, payload, headers=headers)
    return resp.get("number"), str(resp.get("html_url", ""))


ISSUE_STATE_TTL = 60.0  # seconds to cache each Forgejo issue's open/closed state


def fetch_forgejo_issue_state(cfg: DashboardConfig, number: int) -> str:
    """Return 'open' or 'closed' for a Forgejo issue (raises on network/API errors)."""
    url = f"{cfg.forgejo_url}/api/v1/repos/{cfg.forgejo_repo}/issues/{int(number)}"
    data = http_get_json(url, timeout=5.0, headers={"Authorization": f"token {cfg.forgejo_token}"})
    return "closed" if str(data.get("state", "")).lower() == "closed" else "open"


# ---------- Background Update Job Runner ----------

class JobManager:
    """Runs one update job at a time with timestamped backups and live logs."""

    def __init__(self, cfg: DashboardConfig) -> None:
        self.cfg = cfg
        self._lock = threading.Lock()
        self._jobs: Dict[str, Dict[str, Any]] = {}
        self._active_job_id: Optional[str] = None

    def get_job(self, job_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            job = self._jobs.get(job_id)
            return dict(job, logs=list(job["logs"])) if job else None

    def active_job(self) -> Optional[Dict[str, str]]:
        """The running job's id and title (None when idle), so every viewer can grey out buttons."""
        with self._lock:
            job = self._jobs.get(self._active_job_id) if self._active_job_id else None
            if job and job["status"] == "running":
                return {"job_id": job["job_id"], "title": job["title"]}
        return None

    def start_job(self, title: str, worker_fn: Any) -> Dict[str, Any]:
        with self._lock:
            if self._active_job_id:
                active = self._jobs.get(self._active_job_id)
                if active and active["status"] == "running":
                    raise RuntimeError("An update job is already running.")

            job_id = uuid.uuid4().hex[:10]
            job = {
                "job_id": job_id,
                "title": title,
                "status": "running",
                "started_at": utc_now_iso(),
                "finished_at": None,
                "logs": [f"[job] Started: {title}"],
            }
            self._jobs[job_id] = job
            self._active_job_id = job_id

        def runner() -> None:
            def log(msg: str) -> None:
                with self._lock:
                    self._jobs[job_id]["logs"].append(msg)

            try:
                worker_fn(log)
                with self._lock:
                    self._jobs[job_id]["status"] = "succeeded"
                    self._jobs[job_id]["finished_at"] = utc_now_iso()
                    self._jobs[job_id]["logs"].append("[done] Completed successfully.")
            except Exception as exc:
                with self._lock:
                    self._jobs[job_id]["status"] = "failed"
                    self._jobs[job_id]["finished_at"] = utc_now_iso()
                    self._jobs[job_id]["logs"].append(f"[error] {exc}")
            finally:
                with self._lock:
                    if self._active_job_id == job_id:
                        self._active_job_id = None

        threading.Thread(target=runner, daemon=True).start()
        return self.get_job(job_id) or {}


# ---------- Application Service & HTTP Handler ----------

class MinecraftDashboardService:
    """Coordinates status polling, update caching, update execution, and requests."""

    def __init__(self, cfg: DashboardConfig) -> None:
        self.cfg = cfg
        self.requests = RequestStore(cfg.data_dir / "requests.json")
        self._issue_states: Dict[int, Tuple[float, str]] = {}
        self._issue_lock = threading.Lock()
        self.jobs = JobManager(cfg)
        self._cache_lock = threading.Lock()
        self._update_cache: Dict[str, Any] = {"checked_at": 0.0, "server": {}, "plugins": {}}
        self._restart_lock = threading.Lock()
        self._restart_reason = ""
        self._last_auto_restart = 0.0

    def get_status(self, force_update_check: bool = False) -> Dict[str, Any]:
        """Collect live server stats, BuildTools metadata, and plugin update states."""
        slp = ping_minecraft_server(self.cfg.mc_host, self.cfg.mc_port)
        proc = find_minecraft_process(self.cfg.mc_dir, self.cfg.mc_server_dir)
        mem = get_host_memory_mb()
        disk = get_disk_stats_gb(self.cfg.mc_server_dir)
        files = detect_server_files(self.cfg, running_jar=proc.get("jar"))
        plugins = scan_plugins(self.cfg.mc_plugins_dir)

        installed_version = files["version"]
        if not installed_version and slp["version_name"]:
            m = re.search(r"(\d+\.\d+(?:\.\d+)?)", slp["version_name"])
            if m:
                installed_version = m.group(1)

        with self._cache_lock:
            cache_age = time.time() - self._update_cache["checked_at"]
            need_check = force_update_check or cache_age > 600

        if need_check:
            srv_check = check_server_update(files["flavor"], installed_version, files.get("build"))
            with ThreadPoolExecutor(max_workers=8) as pool:
                checked_plugins = list(pool.map(
                    lambda p: check_plugin_update(p, installed_version, self.cfg.mc_plugins_dir), plugins))
            plugin_map = {p["filename"]: p for p in checked_plugins}
            with self._cache_lock:
                self._update_cache = {
                    "checked_at": time.time(),
                    "server": srv_check,
                    "plugins": plugin_map,
                }
        else:
            with self._cache_lock:
                srv_check = dict(self._update_cache["server"])
                plugin_map = dict(self._update_cache["plugins"])
            checked_plugins = []
            for p in plugins:
                cached = plugin_map.get(p["filename"])
                if cached:
                    merged = dict(p)
                    for key in ("latest_version", "update_available", "auto_updatable", "source", "download_url",
                                "jar_download_url", "match", "note", "state", "sha256"):
                        merged[key] = cached.get(key, merged.get(key))
                    checked_plugins.append(merged)
                else:
                    checked_plugins.append(p)

        checked_plugins = [dict(p) for p in checked_plugins]  # don't mutate the cache
        self._annotate_plugin_safety(checked_plugins)

        return {
            "checked_at": utc_now_iso(),
            "server": {
                "online": slp["online"],
                "host": self.cfg.mc_host,
                "port": self.cfg.mc_port,
                "flavor": files["flavor"],
                "version": installed_version or "Unknown",
                "latest_version": srv_check.get("latest_version"),
                "update_available": bool(srv_check.get("update_available")),
                "server_updates_enabled": self.cfg.mc_server_updates,
                "server_update_blocker": self.core_update_blocker(proc.get("jar")) if self.cfg.mc_server_updates else "",
                "update_check_note": srv_check.get("check_error", ""),
                "restart_available": bool(self.restart_method()),
                "restart_wanted": self.restart_wanted(),
                "auto_restart_when_empty": bool(self.cfg.mc_auto_restart_when_empty and self.restart_method()),
                "active_job": self.jobs.active_job(),
                "motd_config": self.read_motd(),
                "plugin_update_mode": self.cfg.mc_plugin_update_mode,
                "build_method": files["build_method"],
                "server_jar": files["server_jar"],
                "mc_dir": str(self.cfg.mc_dir),
                "buildtools_present": files["buildtools_present"],
                "buildtools_updated_at": files["buildtools_updated_at"],
                "motd": slp["motd"] or "Server offline or MOTD unavailable",
                "latency_ms": slp["latency_ms"],
                "uptime_seconds": proc["uptime_seconds"],
                "started_at": proc["started_at"],
                "players": slp["players"],
                "memory": {
                    "jvm_mb": proc["jvm_mb"],
                    "host_used_mb": mem["host_used_mb"],
                    "host_total_mb": mem["host_total_mb"],
                },
                "disk": disk,
            },
            "plugins": checked_plugins,
        }

    def _backup_target(self, src_path: Path, backup_stamp: str, log: Any) -> Path:
        backup_dir = self.cfg.mc_backup_dir / backup_stamp
        backup_dir.mkdir(parents=True, exist_ok=True)
        dest = backup_dir / src_path.name
        shutil.copy2(src_path, dest)
        log(f"[backup] Saved {src_path.name} -> {dest}")
        return dest

    # ---------- Restart (screen "stop"; systemd Restart=always brings it back) ----------

    _sleep = staticmethod(time.sleep)
    STOP_COMMAND_GRACE = 30  # seconds to wait for 'stop' before SIGTERM
    RESTART_EXIT_TIMEOUT = 120
    RESTART_START_TIMEOUT = 120
    RESTART_ONLINE_TIMEOUT = 300
    MIN_SERVER_JAR_BYTES = 5 * 1024 * 1024
    MIN_FREE_GB = 5.0

    def restart_method(self) -> str:
        if self.cfg.mc_restart_cmd:
            return "command"
        if self.cfg.mc_service:
            return "systemd"
        if self.cfg.mc_screen_session:
            return "screen"
        return ""

    def _screen_session_exists(self) -> bool:
        try:
            out = subprocess.run(["screen", "-ls"], capture_output=True, text=True, timeout=10).stdout
        except (OSError, subprocess.SubprocessError):
            return False
        return bool(re.search(rf"^\s*\d+\.{re.escape(self.cfg.mc_screen_session)}\s", out, re.M))

    def _console(self, command: str) -> None:
        """Type a command into the Minecraft console running in the screen session."""
        subprocess.run(
            ["screen", "-S", self.cfg.mc_screen_session, "-p", "0", "-X", "stuff", command + "\r"],
            check=True, timeout=10, capture_output=True,
        )

    def _find_process(self) -> Dict[str, Any]:
        return find_minecraft_process(self.cfg.mc_dir, self.cfg.mc_server_dir)

    def _wait_for(self, check: Any, timeout: float, step: float = 2.0) -> bool:
        waited = 0.0
        while waited < timeout:
            if check():
                return True
            self._sleep(step)
            waited += step
        return bool(check())

    def _restart_via_screen(self, log: Any, warn_seconds: int = 15) -> None:
        old = self._find_process()
        old_pid = old.get("pid")
        if not old_pid:
            raise RuntimeError("The Minecraft server isn't running, so there is nothing to restart.")
        if not self._screen_session_exists():
            raise RuntimeError(f"Can't find the '{self.cfg.mc_screen_session}' screen session the server runs in.")
        if warn_seconds > 5:
            self._console(f"say Server restarting in {warn_seconds} seconds!")
            log(f"[restart] Warned players: restarting in {warn_seconds} seconds.")
            self._sleep(warn_seconds - 5)
        self._console("say Server restarting in 5 seconds... back in about a minute!")
        self._sleep(5)
        self._console("stop")
        log("[restart] Sent 'stop' (the world is saved first).")
        if not self._wait_for(lambda: not Path(f"/proc/{old_pid}").exists(), self.STOP_COMMAND_GRACE):
            # An empty server pauses itself and then ignores console commands (pause-when-empty-seconds).
            log("[restart] The server didn't react to 'stop' (it pauses itself when empty). "
                "Asking Java to shut down instead; it still saves the world.")
            try:
                os.kill(int(old_pid), signal.SIGTERM)
            except ProcessLookupError:
                pass
        if not self._wait_for(lambda: not Path(f"/proc/{old_pid}").exists(), self.RESTART_EXIT_TIMEOUT):
            raise RuntimeError(f"The server (pid {old_pid}) didn't stop within {self.RESTART_EXIT_TIMEOUT} seconds.")
        log("[restart] Server stopped. Waiting for systemd to start it again...")
        if not self._wait_for(lambda: self._find_process().get("pid") not in (None, old_pid), self.RESTART_START_TIMEOUT):
            raise RuntimeError("The server stopped but didn't start again. Check minecraft.service.")
        new = self._find_process()
        log(f"[restart] Started again (pid {new.get('pid')}, {new.get('jar')}). Waiting for it to accept players...")
        if not self._wait_for(lambda: ping_minecraft_server(self.cfg.mc_host, self.cfg.mc_port).get("online"),
                              self.RESTART_ONLINE_TIMEOUT, step=5.0):
            raise RuntimeError(f"The server started but wasn't accepting players after {self.RESTART_ONLINE_TIMEOUT} seconds.")
        log("[restart] Server is back online.")

    def _restart_minecraft_service(self, log: Any) -> None:
        if self.cfg.mc_restart_cmd:
            log(f"[restart] Running configured restart command...")
            subprocess.run(self.cfg.mc_restart_cmd, shell=True, check=True)
            log("[restart] Restart command finished.")
        elif self.cfg.mc_service:
            log(f"[restart] Restarting systemd unit {self.cfg.mc_service}...")
            subprocess.run(["systemctl", "restart", self.cfg.mc_service], check=True)
            log("[restart] Service restarted.")
        elif self.cfg.mc_screen_session:
            self._restart_via_screen(log)
        else:
            log("[restart] No restart method configured; please restart Minecraft to load updates.")

    def start_restart_job(self) -> Dict[str, Any]:
        if not self.restart_method():
            raise RuntimeError("No restart method is configured on this dashboard (MC_SCREEN_SESSION).")
        return self.jobs.start_job("Restart Server", lambda log: self._restart_and_verify(log, warn_seconds=15))

    # ---------- Restart when empty, with automatic plugin rollback ----------

    AUTO_RESTART_CHECK_SECONDS = 60
    AUTO_RESTART_MIN_GAP_SECONDS = 1800  # never auto-restart more than every 30 minutes

    @property
    def _staged_file(self) -> Path:
        return self.cfg.data_dir / "staged_updates.json"

    def _load_staged(self) -> Dict[str, Dict[str, str]]:
        try:
            data = json.loads(self._staged_file.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    def _save_staged(self, data: Dict[str, Dict[str, str]]) -> None:
        self._staged_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._staged_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        os.replace(tmp, self._staged_file)

    def _record_staged(self, filename: str, name: str, backup: str, version: str) -> None:
        with self._restart_lock:
            data = self._load_staged()
            data[filename] = {"name": name, "backup": backup, "version": version}
            self._save_staged(data)

    def request_restart(self, reason: str) -> None:
        with self._restart_lock:
            self._restart_reason = reason

    def restart_wanted(self) -> str:
        """Why the server should restart ('' when it doesn't need to)."""
        with self._restart_lock:
            if self._restart_reason:
                return self._restart_reason
        update_dir = self.cfg.mc_update_dir
        if update_dir.is_dir():
            stuck = self._plugins_not_loading()
            if any(j.name not in stuck for j in update_dir.glob("*.jar")):
                return "plugin updates are waiting"
        return ""

    def _unstage_stuck(self, log: Any) -> None:
        """Move staged updates that can't install (their plugin doesn't load) to the backups folder."""
        stuck = self._plugins_not_loading()
        update_dir = self.cfg.mc_update_dir
        staged = [j for j in update_dir.glob("*.jar") if j.name in stuck] if update_dir.is_dir() else []
        if not staged:
            return
        dest = self.cfg.mc_backup_dir / (datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S") + "-not-installed")
        dest.mkdir(parents=True, exist_ok=True)
        record = self._load_staged()
        for jar in staged:
            shutil.move(str(jar), str(dest / jar.name))
            record.pop(jar.name, None)
            log(f"[skip] {jar.name}: can't install because the plugin {stuck[jar.name]}. Moved the download to {dest}.")
        self._save_staged(record)

    def _plugins_failing_in_log(self) -> set:
        """Plugin names the current server log says failed to load or enable."""
        try:
            text = (self.cfg.mc_server_dir / "logs" / "latest.log").read_text(encoding="utf-8", errors="ignore")
        except OSError:
            return set()
        names = set(re.findall(r"Error occurred while enabling (\S+) v", text))
        # Spigot: Could not load 'plugins/X.jar'   Paper: Could not load plugin 'X.jar' in folder 'plugins'
        for jar in re.findall(r"Could not load (?:plugin )?'(?:plugins/)?([^'/]+\.jar)'", text):
            names.add(read_jar_plugin_meta(self.cfg.mc_plugins_dir / jar).get("name") or jar)
        return names

    def _plugins_not_loading(self) -> Dict[str, str]:
        """{jar filename: plain reason} for jars the current server log says couldn't load at all.

        Spigot only installs a staged update while loading that jar, so these can't be updated
        by restarting; the dashboard labels them instead of offering an update.
        """
        try:
            lines = (self.cfg.mc_server_dir / "logs" / "latest.log").read_text(encoding="utf-8", errors="ignore").splitlines()
        except OSError:
            return {}
        out: Dict[str, str] = {}
        for i, line in enumerate(lines):
            m = re.search(r"Could not load (?:plugin )?'(?:plugins/)?([^'/]+\.jar)'", line)
            if not m:
                continue
            # This error's stack trace: lines up to the next timestamped log line.
            block: List[str] = []
            for nxt in lines[i + 1:i + 200]:
                if re.match(r"\[\d\d:\d\d:\d\d\]", nxt):
                    break
                block.append(nxt)
            detail = "\n".join(block)
            dep = re.search(r"Unknown dependency (\S+?)\.", detail)
            if dep:
                reason = f"needs {dep.group(1)}, which isn't loaded"
            elif re.search(r"Version \S+ is not supported", detail):
                reason = "doesn't support this Minecraft version yet"
            elif "NoSuchMethodException: net.minecraft" in detail or "VerifyError" in detail:
                reason = "isn't compatible with this server version"
            else:
                reason = "fails to start on this server (see the server log)"
            out[m.group(1)] = reason
        return out

    def _restart_and_verify(self, log: Any, warn_seconds: int = 15) -> None:
        """Tidy plugins, restart, then roll back any just-updated plugin that newly fails to load."""
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        failing_before = self._plugins_failing_in_log()
        staged = self._load_staged()
        if self.restart_method() == "screen":
            self._tidy_plugin_jars(stamp, log)
        self._restart_minecraft_service(log)
        with self._restart_lock:
            self._restart_reason = ""
        self._unstage_stuck(log)
        with self._restart_lock:
            self._save_staged({})
        with self._cache_lock:  # installed versions changed: re-check on the next status call
            self._update_cache["checked_at"] = 0.0
        if not staged or self.restart_method() != "screen":
            return
        failing_now = self._plugins_failing_in_log()
        broken = {f: s for f, s in staged.items() if s["name"] in failing_now and s["name"] not in failing_before}
        if not broken:
            log(f"[verify] All {len(staged)} updated plugin(s) loaded.")
            return
        for filename, info in broken.items():
            backup = Path(info["backup"])
            if backup.is_file():
                self.cfg.mc_update_dir.mkdir(parents=True, exist_ok=True)
                shutil.copy2(backup, self.cfg.mc_update_dir / filename)
                log(f"[rollback] {info['name']} v{info['version']} failed to load; putting the previous version back.")
            else:
                log(f"[error] {info['name']} failed to load and its backup {backup} is missing.")
        self._restart_minecraft_service(log)
        log(f"[rollback] Rolled back {', '.join(i['name'] for i in broken.values())}; they'll be retried when a newer build comes out.")

    def maybe_auto_restart(self) -> bool:
        """Start a restart when updates are waiting and nobody is online. True if one started."""
        if not self.cfg.mc_auto_restart_when_empty or not self.restart_method():
            return False
        reason = self.restart_wanted()
        if not reason or self.jobs.active_job():
            return False
        if time.time() - self._last_auto_restart < self.AUTO_RESTART_MIN_GAP_SECONDS:
            return False
        slp = ping_minecraft_server(self.cfg.mc_host, self.cfg.mc_port)
        if not slp.get("online") or int((slp.get("players") or {}).get("online", 0)) > 0:
            return False
        self._last_auto_restart = time.time()
        try:
            self.jobs.start_job(f"Auto-restart (nobody online; {reason})",
                                lambda log: self._restart_and_verify(log, warn_seconds=0))
        except RuntimeError:
            return False
        return True

    def start_background(self) -> None:
        def loop() -> None:
            try:  # warm the update cache so the first page load is quick
                self.get_status(force_update_check=True)
            except Exception as exc:  # noqa: BLE001
                print(f"[warmup] {exc}", flush=True)
            while True:
                time.sleep(self.AUTO_RESTART_CHECK_SECONDS)
                try:
                    self.maybe_auto_restart()
                except Exception as exc:  # noqa: BLE001 - keep the loop alive
                    print(f"[auto-restart] {exc}", flush=True)

        threading.Thread(target=loop, name="auto-restart", daemon=True).start()

    # ---------- MOTD (server.properties) ----------

    @property
    def _properties_path(self) -> Path:
        return self.cfg.mc_server_dir / "server.properties"

    def read_motd(self) -> str:
        path = self._properties_path
        if not path.is_file():
            return ""
        for line in path.read_text(encoding="latin-1").splitlines():
            if line.startswith("motd="):
                return unescape_properties_value(line[5:])
        return ""

    def set_motd(self, motd: str) -> str:
        motd = str(motd).replace("\r", "").strip()
        motd = re.sub(r"&([0-9a-fk-orA-FK-OR])", lambda m: "§" + m.group(1).lower(), motd)  # &a -> §a
        if "\n" in motd:
            # Minecraft shows two MOTD lines; the second line is written as \n.
            first, _, second = motd.partition("\n")
            motd = first.strip() + "\n" + second.replace("\n", " ").strip()
        if not motd:
            raise ValueError("The MOTD can't be empty.")
        if len(motd) > 150:
            raise ValueError("Keep the MOTD under 150 characters.")
        path = self._properties_path
        if not path.is_file():
            raise FileNotFoundError("server.properties not found.")
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        backup_dir = self.cfg.mc_backup_dir / f"motd-{stamp}"
        backup_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, backup_dir / "server.properties")
        lines = path.read_text(encoding="latin-1").splitlines()
        new_line = "motd=" + escape_properties_value(motd)
        for i, line in enumerate(lines):
            if line.startswith("motd="):
                lines[i] = new_line
                break
        else:
            lines.append(new_line)
        tmp = path.with_suffix(".properties.tmp")
        tmp.write_text("\n".join(lines) + "\n", encoding="latin-1")
        shutil.copymode(path, tmp)
        os.replace(tmp, path)
        return motd

    def _annotate_plugin_safety(self, plugins: List[Dict[str, Any]]) -> None:
        """Mark plugins already waiting in the update folder, and duplicate jars, as not updatable."""
        update_dir = self.cfg.mc_update_dir
        not_loading = self._plugins_not_loading()
        name_counts: Dict[str, int] = {}
        for p in plugins:
            name_counts[p["name"]] = name_counts.get(p["name"], 0) + 1
        for p in plugins:
            if p["filename"] in not_loading:
                # Spigot never installs updates for a jar it can't load, so don't offer one.
                p.update(auto_updatable=False, jar_download_url="", state="broken", pending_restart=False,
                         note=f"Doesn't load on this server: it {not_loading[p['filename']]}.")
                continue
            staged = update_dir / p["filename"]
            if staged.is_file():
                p["pending_restart"] = True
                p["pending_version"] = read_jar_plugin_meta(staged).get("version", "")
                p["auto_updatable"] = False
                p["jar_download_url"] = ""
                p["note"] = ""
                p["state"] = "pending"
            jar = self.cfg.mc_plugins_dir / p["filename"]
            try:
                broken = jar.stat().st_size == 0 or not zipfile.is_zipfile(jar)
            except OSError:
                broken = False
            if broken:
                p.update(auto_updatable=False, jar_download_url="", state="duplicate", latest_version=None,
                         note="This file is empty or not a real plugin. Update All moves it to the backups folder.")
                continue
            if name_counts.get(p["name"], 0) > 1:
                p["auto_updatable"] = False
                p["jar_download_url"] = ""
                p["state"] = "duplicate"
                p["note"] = (f"{name_counts[p['name']]} copies of {p['name']} are installed. "
                             "Update All keeps the newest and moves the extras to the backups folder.")

    # ---------- Duplicate / broken jar cleanup ----------

    @staticmethod
    def _jar_rank(plugin: Dict[str, Any], jar: Path) -> Tuple[Any, ...]:
        ver = str(plugin.get("version", ""))
        try:
            mtime = jar.stat().st_mtime
        except OSError:
            mtime = 0.0
        return (parse_version_tuple(ver), tuple(int(n) for n in re.findall(r"\d+", ver)), mtime)

    def _tidy_plugin_jars(self, stamp: str, log: Any) -> int:
        """Move duplicate copies (keeping the newest) and empty/broken jars out of plugins/.

        Nothing is deleted: they go to backups/<stamp>-removed-plugins/. The running server keeps
        what it already loaded until its next restart.
        """
        plugins_dir = self.cfg.mc_plugins_dir
        dest = self.cfg.mc_backup_dir / f"{stamp}-removed-plugins"
        moved = 0

        def move(jar: Path, why: str) -> None:
            nonlocal moved
            dest.mkdir(parents=True, exist_ok=True)
            shutil.move(str(jar), str(dest / jar.name))
            staged = self.cfg.mc_update_dir / jar.name
            if staged.is_file():
                shutil.move(str(staged), str(dest / f"update-{jar.name}"))
            log(f"[tidy] Moved {jar.name} to {dest} ({why}).")
            moved += 1

        for jar in sorted(plugins_dir.glob("*.jar")):
            try:
                broken = jar.stat().st_size == 0 or not zipfile.is_zipfile(jar)
            except OSError:
                continue
            if broken:
                move(jar, "empty or not a real jar")

        groups: Dict[str, List[Dict[str, Any]]] = {}
        for p in scan_plugins(plugins_dir):
            groups.setdefault(normalize_plugin_name(p["name"]), []).append(p)
        for copies in groups.values():
            if len(copies) < 2:
                continue
            ranked = sorted(copies, key=lambda p: self._jar_rank(p, plugins_dir / p["filename"]), reverse=True)
            keep = ranked[0]
            for extra in ranked[1:]:
                move(plugins_dir / extra["filename"],
                     f"older copy of {keep['name']}; kept {keep['filename']} v{keep['version']}")
        if moved:
            self.request_restart("duplicate plugin copies were removed")
        return moved

    def _update_single_plugin(self, filename: str, backup_stamp: str, log: Any) -> None:
        """Back up the live jar, then stage the verified new jar in the update folder.

        The live jar is never replaced and nothing is restarted: Spigot installs the staged
        jar the next time the server starts.
        """
        if self.cfg.mc_plugin_update_mode != "update-folder":
            raise RuntimeError(
                f"MC_PLUGIN_UPDATE_MODE={self.cfg.mc_plugin_update_mode!r} is not supported; only 'update-folder'."
            )
        if "/" in filename or "\\" in filename or ".." in filename:
            raise ValueError("Invalid plugin filename.")
        plugins_root = self.cfg.mc_plugins_dir.resolve()
        jar_path = (self.cfg.mc_plugins_dir / filename).resolve()
        if jar_path.parent != plugins_root or not jar_path.is_file():
            raise FileNotFoundError(f"Plugin JAR not found: {filename}")
        update_dir = self.cfg.mc_update_dir
        staged = update_dir / filename
        if staged.exists():
            raise RuntimeError(f"{filename} already has an update waiting for the next restart.")

        status = self.get_status(force_update_check=False)
        plugin_info = next((p for p in status["plugins"] if p["filename"] == filename), None)
        if not plugin_info:
            raise FileNotFoundError(f"Plugin JAR not found: {filename}")
        if plugin_info.get("pending_restart"):
            raise RuntimeError(f"{filename} already has an update waiting for the next restart.")
        if not (plugin_info.get("update_available") and plugin_info.get("auto_updatable") and plugin_info.get("jar_download_url")):
            raise ValueError(f"{plugin_info['name']} has no automatic update right now.")

        backup = self._backup_target(jar_path, backup_stamp, log)
        log(f"[download] Fetching {plugin_info['name']} v{plugin_info['latest_version']} ({plugin_info.get('source')})...")
        by_checksum = bool(plugin_info.get("sha256"))
        meta = download_verified_jar(
            plugin_info["jar_download_url"],
            staged,
            expected_entry="plugin",
            expected_name=plugin_info["name"],
            # Checksum-tracked builds (GeyserMC) keep the same version string, so verify the
            # publisher's checksum instead of "newer version".
            installed_version=None if by_checksum else plugin_info["version"],
            expected_sha256=plugin_info.get("sha256") or None,
        )
        self._record_staged(filename, plugin_info["name"], str(backup), meta.get("version", ""))
        self.request_restart("plugin updates are waiting")
        if by_checksum:
            log(f"[verify] plugin.yml says {meta.get('name')} v{meta.get('version')}; checksum matches the publisher's.")
        else:
            log(f"[verify] plugin.yml says {meta.get('name')} v{meta.get('version')}: name matches and version is newer.")
        log(f"[staged] Saved to {staged}. The live jar was not changed.")
        log("[restart] Nothing was restarted yet. It installs at the next restart.")

    def core_update_blocker(self, running_jar: Optional[str] = None) -> str:
        """Why a 1-click core update can't run right now ('' when it can)."""
        if not self.cfg.mc_server_updates:
            return "Server updates are turned off on this dashboard (MC_SERVER_UPDATES=off)."
        if self._server_flavor() != "paper" and not self.cfg.mc_buildtools_jar.is_file():
            return "BuildTools.jar is missing."
        if not self.cfg.mc_launch_jar:
            return "MC_LAUNCH_JAR isn't set."
        if not self.cfg.mc_screen_session or self.restart_method() != "screen":
            return "The update needs the screen restart method (MC_SCREEN_SESSION)."
        launch = self.cfg.mc_server_dir / self.cfg.mc_launch_jar
        if not launch.is_symlink():
            return f"{self.cfg.mc_launch_jar} must be a link to the server jar."
        if running_jar is None:
            running_jar = self._find_process().get("jar")
        if not running_jar:
            return "The server isn't running."
        if running_jar != self.cfg.mc_launch_jar:
            return (f"One-time setup needed: minecraft.service starts {running_jar}, "
                    f"so it must be changed to start {self.cfg.mc_launch_jar}.")
        return ""

    def _server_flavor(self) -> str:
        return str(detect_server_files(self.cfg, running_jar=self._find_process().get("jar")).get("flavor", "")).lower()

    def _download_paper(self, info: Dict[str, Any], log: Any) -> Path:
        name = info.get("name") or f"paper-{info['version']}-{info['build']}.jar"
        if not re.fullmatch(r"paper-[\w.\-]+\.jar", name):
            raise RuntimeError(f"Unexpected Paper file name {name!r}. Nothing was changed.")
        dest = self.cfg.mc_server_dir / name
        log(f"[paper] Downloading {name} from PaperMC and checking its sha256...")
        download_verified_jar(info["url"], dest, expected_sha256=info["sha256"])
        log(f"[paper] Downloaded {name}; checksum matches PaperMC's.")
        return dest

    @staticmethod
    def _mem_available_mb() -> Optional[int]:
        try:
            for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) // 1024
        except (OSError, ValueError, IndexError):
            pass
        return None

    def _run_buildtools(self, target_ver: str, log: Any) -> Path:
        """Build spigot-<target>.jar with BuildTools (the server keeps running meanwhile)."""
        cmd = ["nice", "-n", "10", self.cfg.mc_java, "-Xmx1536M", "-jar", str(self.cfg.mc_buildtools_jar), "--rev", target_ver]
        log(f"[buildtools] Building Spigot {target_ver}. This takes about 5 to 15 minutes; the server stays up meanwhile.")
        started = time.time()
        proc = subprocess.Popen(cmd, cwd=str(self.cfg.mc_dir), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        assert proc.stdout is not None
        shown = 0
        for line in proc.stdout:
            cleaned = line.rstrip()
            # BuildTools is chatty (git, maven); keep the log readable.
            if cleaned and (shown < 15 or re.search(r"error|fail|success|saved|built|exception", cleaned, re.I)):
                log(f"[buildtools] {cleaned[:300]}")
                shown += 1
        rc = proc.wait()
        if rc != 0:
            raise RuntimeError(f"BuildTools exited with status {rc}. Nothing was changed; the server is still on the old version.")
        built = self.cfg.mc_dir / f"spigot-{target_ver}.jar"
        if not built.is_file() or built.stat().st_mtime < started - 5:
            raise RuntimeError(f"BuildTools finished but spigot-{target_ver}.jar wasn't produced.")
        if built.parent != self.cfg.mc_server_dir:
            shutil.copy2(built, self.cfg.mc_server_dir / built.name)
            built = self.cfg.mc_server_dir / built.name
        log(f"[buildtools] Built {built.name} in {int(time.time() - started) // 60} min.")
        return built

    def _backup_worlds(self, backup_stamp: str, log: Any) -> Path:
        worlds = sorted(d.name for d in self.cfg.mc_server_dir.iterdir() if d.is_dir() and (d / "level.dat").is_file())
        if not worlds:
            raise RuntimeError("No world folders found to back up.")
        dest_dir = self.cfg.mc_backup_dir / backup_stamp
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / "worlds.tar.gz"
        log(f"[backup] Backing up worlds ({', '.join(worlds)}) to {dest}...")
        self._console("save-off")
        try:
            self._console("save-all flush")
            self._sleep(10)
            subprocess.run(["tar", "-czf", str(dest), "-C", str(self.cfg.mc_server_dir), *worlds], check=True,
                           capture_output=True, timeout=1800)
        finally:
            self._console("save-on")
        log(f"[backup] Worlds saved ({dest.stat().st_size // (1024 * 1024)} MB).")
        return dest

    def _point_launch_jar(self, jar_name: str) -> None:
        launch = self.cfg.mc_server_dir / self.cfg.mc_launch_jar
        tmp = launch.with_name(launch.name + ".new")
        if tmp.is_symlink() or tmp.exists():
            tmp.unlink()
        tmp.symlink_to(jar_name)
        os.replace(tmp, launch)

    def _update_server_core(self, backup_stamp: str, log: Any) -> None:
        proc = self._find_process()
        blocker = self.core_update_blocker(proc.get("jar"))
        if blocker:
            raise RuntimeError(blocker)
        files = detect_server_files(self.cfg, running_jar=proc.get("jar"))
        srv_check = check_server_update(files["flavor"], files["version"], files.get("build"))
        target_ver = srv_check.get("latest_version")
        if not srv_check.get("update_available") or not target_ver:
            raise RuntimeError(f"No server update available ({srv_check.get('check_error') or 'already up to date'}).")
        launch = self.cfg.mc_server_dir / self.cfg.mc_launch_jar
        old_target = os.readlink(launch)
        is_paper = files["flavor"].lower() == "paper"
        flavor_name = "Paper" if is_paper else "Spigot"
        current = f"{files['version']} (build {files['build']})" if is_paper and files.get("build") else files["version"]
        log(f"[server] Updating {flavor_name} {current} -> {target_ver}.")

        if is_paper:
            free_gb = shutil.disk_usage(self.cfg.mc_server_dir).free / 1024 ** 3
            if free_gb < self.MIN_FREE_GB:
                raise RuntimeError(f"Only {free_gb:.1f} GB of disk is free; the update needs {self.MIN_FREE_GB:.0f} GB. Nothing was changed.")
            built = self._download_paper(srv_check["paper"], log)
        else:
            built = self._build_spigot(target_ver, log)
        self._finish_core_update(built, old_target, flavor_name, target_ver, backup_stamp, log)

    def _build_spigot(self, target_ver: str, log: Any) -> Path:
        mem = self._mem_available_mb()
        if mem is not None and mem < 1800:
            raise RuntimeError(f"Only {mem} MB of memory is free; BuildTools needs about 2 GB. Nothing was changed.")
        free_gb = shutil.disk_usage(self.cfg.mc_server_dir).free / 1024 ** 3
        if free_gb < self.MIN_FREE_GB:
            raise RuntimeError(f"Only {free_gb:.1f} GB of disk is free; the update needs {self.MIN_FREE_GB:.0f} GB. Nothing was changed.")

        return self._run_buildtools(target_ver, log)

    def _finish_core_update(self, built: Path, old_target: str, flavor_name: str, target_ver: str,
                            backup_stamp: str, log: Any) -> None:
        if built.stat().st_size < self.MIN_SERVER_JAR_BYTES or not zipfile.is_zipfile(built):
            raise RuntimeError(f"{built.name} doesn't look like a valid server jar. Nothing was changed.")

        world_backup = self._backup_worlds(backup_stamp, log)
        self._point_launch_jar(built.name)
        log(f"[server] {self.cfg.mc_launch_jar} now points to {built.name} (was {old_target}).")
        try:
            self._restart_via_screen(log, warn_seconds=30)
        except Exception as exc:
            log(f"[error] {exc}")
            log(f"[rollback] Switching back to {old_target} and restarting...")
            self._point_launch_jar(old_target)
            try:
                self._restart_via_screen(log, warn_seconds=0)
                back = "The server is back on the old version."
            except Exception as exc2:  # noqa: BLE001
                back = f"The rollback restart also failed: {exc2}."
            raise RuntimeError(
                f"The update to {target_ver} didn't come up, so it was rolled back. {back} "
                f"If the world won't load, restore {world_backup}."
            ) from None
        log(f"[server] Updated to {flavor_name} {target_ver}. Old jar {old_target} and the world backup are kept.")
        log("[server] Some plugins may need updates for the new version; check the plugin list.")

    def start_plugin_update_job(self, filename: str) -> Dict[str, Any]:
        if "/" in filename or "\\" in filename or ".." in filename:
            raise ValueError("Invalid plugin filename.")
        if (self.cfg.mc_update_dir / filename).exists():
            raise RuntimeError(f"{filename} already has an update waiting for the next restart.")
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")

        def worker(log: Any) -> None:
            self._update_single_plugin(filename, stamp, log)

        return self.jobs.start_job(f"Update Plugin: {filename}", worker)

    def start_server_update_job(self) -> Dict[str, Any]:
        blocker = self.core_update_blocker()
        if blocker:
            raise RuntimeError(blocker)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")

        def worker(log: Any) -> None:
            self._update_server_core(stamp, log)
            with self._cache_lock:
                self._update_cache["checked_at"] = 0.0

        return self.jobs.start_job("Update Server Core", worker)

    def start_update_all_job(self) -> Dict[str, Any]:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")

        def worker(log: Any) -> None:
            if self.cfg.mc_plugin_update_mode == "update-folder":
                tidied = self._tidy_plugin_jars(stamp, log)
                if tidied:
                    log(f"[tidy] Removed {tidied} extra/broken jar(s); the newest copy of each plugin stays.")
            status = self.get_status(force_update_check=True)
            failures: List[str] = []
            staged = 0
            for plugin in status["plugins"]:
                if plugin.get("update_available") and plugin.get("auto_updatable") and not plugin.get("pending_restart"):
                    try:
                        self._update_single_plugin(plugin["filename"], stamp, log)
                        staged += 1
                    except Exception as exc:  # keep going; report every failure at the end
                        failures.append(plugin["filename"])
                        log(f"[error] {plugin['filename']}: {exc}")
            if status["server"].get("update_available"):
                log("[server] Server core update skipped: 'Update all' only does plugins.")
            if self.cfg.mc_auto_restart_when_empty and self.restart_method():
                log(f"[summary] {staged} plugin update(s) staged. The server restarts by itself to install them "
                    "the next time nobody is online, and rolls back any that fail to load.")
            else:
                log(f"[summary] {staged} plugin update(s) waiting for the next restart. Nothing was restarted.")
            if failures:
                raise RuntimeError(f"{len(failures)} plugin update(s) failed: {', '.join(failures)}")

        return self.jobs.start_job("Update All Plugins", worker)

    def _issue_state(self, number: int) -> str:
        """Cached open/closed state of a request's Forgejo issue; 'open' if Forgejo can't be reached."""
        now = time.time()
        with self._issue_lock:
            hit = self._issue_states.get(number)
            if hit and now - hit[0] < ISSUE_STATE_TTL:
                return hit[1]
        try:
            state = fetch_forgejo_issue_state(self.cfg, number)
        except Exception:  # noqa: BLE001 - never hide a request just because Forgejo is down
            state = hit[1] if hit else "open"
        with self._issue_lock:
            self._issue_states[number] = (now, state)
        return state

    def open_requests(self) -> List[Dict[str, Any]]:
        """Requests to show on the board: ones whose Forgejo issue is closed drop off (they stay in requests.json)."""
        items = self.requests.list_requests()
        if not (self.cfg.forgejo_url and self.cfg.forgejo_repo and self.cfg.forgejo_token):
            return items
        return [
            it for it in items
            if not it.get("forgejo_issue_number") or self._issue_state(int(it["forgejo_issue_number"])) != "closed"
        ]

    def create_request(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """Validate and save a player's plugin/feature request, forwarding to Forgejo if configured."""
        title = str(payload.get("title", "")).strip()[:120]
        description = str(payload.get("description", "")).strip()[:2000]
        category = str(payload.get("category", "plugin")).strip().lower()
        author = str(payload.get("author", "Player")).strip()[:40] or "Player"
        ref_url = str(payload.get("reference_url", "")).strip()

        if not title or not description:
            raise ValueError("Both title and description are required.")
        if category not in {"plugin", "feature", "command", "bugfix"}:
            category = "plugin"
        if ref_url:
            parsed = urllib.parse.urlparse(ref_url)
            if parsed.scheme not in {"http", "https"}:
                raise ValueError("Reference URL must start with http:// or https://")

        item: Dict[str, Any] = {
            "id": f"req-{uuid.uuid4().hex[:8]}",
            "title": title,
            "category": category,
            "description": description,
            "reference_url": ref_url,
            "author": author,
            "status": "queued",
            "created_at": utc_now_iso(),
            "forgejo_issue_number": None,
            "forgejo_issue_url": "",
        }

        try:
            issue_num, issue_url = submit_forgejo_issue(self.cfg, item)
            if issue_num:
                item["forgejo_issue_number"] = issue_num
                item["forgejo_issue_url"] = issue_url
                item["status"] = "submitted_to_agents"
        except (OSError, ValueError, urllib.error.URLError, json.JSONDecodeError):
            # Keep saved locally even if Forgejo is temporarily unreachable
            pass

        return self.requests.add_request(item)


def make_handler(service: MinecraftDashboardService) -> type:
    """Create a BaseHTTPRequestHandler bound to service."""
    content_types = {
        ".html": "text/html; charset=utf-8",
        ".css": "text/css; charset=utf-8",
        ".js": "application/javascript; charset=utf-8",
        ".json": "application/json; charset=utf-8",
        ".svg": "image/svg+xml",
    }

    class DashboardHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def _send_json(self, status: int, data: Any) -> None:
            body = json.dumps(data).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _read_json_body(self) -> Dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0") or 0)
            if length <= 0:
                return {}
            if length > 65536:
                raise ValueError("Request body too large.")
            raw = self.rfile.read(length).decode("utf-8")
            data = json.loads(raw) if raw else {}
            if not isinstance(data, dict):
                raise ValueError("JSON body must be an object.")
            return data

        def _serve_static(self, req_path: str) -> None:
            rel = "index.html" if req_path in ("/", "") else req_path.lstrip("/")
            public_root = PUBLIC_DIR.resolve()
            target = (public_root / rel).resolve()
            if public_root not in target.parents and target != public_root:
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "Forbidden"})
                return
            if not target.is_file():
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})
                return
            ctype = content_types.get(target.suffix.lower(), "application/octet-stream")
            data = target.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            if path == "/api/health":
                self._send_json(HTTPStatus.OK, {"ok": True, "time": utc_now_iso()})
            elif path == "/api/status":
                self._send_json(HTTPStatus.OK, service.get_status(force_update_check=False))
            elif path == "/api/requests":
                self._send_json(HTTPStatus.OK, {"requests": service.open_requests()})
            elif path == "/api/motd":
                self._send_json(HTTPStatus.OK, {"motd": service.read_motd()})
            elif path.startswith("/api/jobs/"):
                job_id = path.split("/api/jobs/", 1)[1]
                job = service.jobs.get_job(job_id)
                if job is None:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "Job not found"})
                else:
                    self._send_json(HTTPStatus.OK, job)
            elif path.startswith("/api/"):
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Unknown API endpoint"})
            else:
                self._serve_static(path)

        def do_POST(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            try:
                body = self._read_json_body()
                if path == "/api/plugins/check-updates":
                    self._send_json(HTTPStatus.OK, service.get_status(force_update_check=bool(body.get("force", True))))
                elif path == "/api/update/plugin":
                    filename = str(body.get("filename", "")).strip()
                    if not filename:
                        raise ValueError("filename is required.")
                    job = service.start_plugin_update_job(filename)
                    self._send_json(HTTPStatus.ACCEPTED, job)
                elif path == "/api/update/server":
                    job = service.start_server_update_job()
                    self._send_json(HTTPStatus.ACCEPTED, job)
                elif path == "/api/update/all":
                    job = service.start_update_all_job()
                    self._send_json(HTTPStatus.ACCEPTED, job)
                elif path == "/api/server/restart":
                    job = service.start_restart_job()
                    self._send_json(HTTPStatus.ACCEPTED, job)
                elif path == "/api/motd":
                    saved = service.set_motd(str(body.get("motd", "")))
                    result: Dict[str, Any] = {"motd": saved}
                    if body.get("restart"):
                        result["job"] = service.start_restart_job()
                    self._send_json(HTTPStatus.OK, result)
                elif path == "/api/requests":
                    created = service.create_request(body)
                    self._send_json(HTTPStatus.CREATED, {"request": created})
                else:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "Unknown API endpoint"})
            except RuntimeError as exc:
                self._send_json(HTTPStatus.CONFLICT, {"error": str(exc)})
            except (ValueError, json.JSONDecodeError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            except FileNotFoundError as exc:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": str(exc)})

    return DashboardHandler


def main() -> None:
    load_dotenv(APP_ROOT / ".env")
    cfg = DashboardConfig.from_env()
    service = MinecraftDashboardService(cfg)
    service.start_background()
    server =ThreadingHTTPServer((cfg.dashboard_host, cfg.dashboard_port), make_handler(service))
    print(f"CrumpCraft Dashboard listening on http://{cfg.dashboard_host}:{cfg.dashboard_port} (MC={cfg.mc_host}:{cfg.mc_port}, dir={cfg.mc_dir})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
