#!/usr/bin/env python3
"""Unit tests for the Minecraft Dashboard backend."""

import json
import os
import socket
import struct
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import zipfile
from unittest import mock
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Optional

import server
REAL_CHECK_SERVER_UPDATE = server.check_server_update


def make_fake_jar(path: Path, plugin_yml: Optional[str] = None) -> None:
    """Create a valid ZIP/JAR file, optionally with plugin.yml."""
    with zipfile.ZipFile(path, "w") as zf:
        if plugin_yml is not None:
            zf.writestr("plugin.yml", plugin_yml)
        else:
            zf.writestr("META-INF/MANIFEST.MF", "Manifest-Version: 1.0\n")


class TestMinecraftDashboard(unittest.TestCase):
    def test_compare_versions(self) -> None:
        self.assertEqual(server.compare_versions("1.21.3", "1.21.4"), -1)
        self.assertEqual(server.compare_versions("v2.20.1", "2.21.0"), -1)
        self.assertEqual(server.compare_versions("2.21.0-SNAPSHOT", "2.21.0"), -1)
        self.assertEqual(server.compare_versions("7.3.9", "7.3.9"), 0)
        self.assertEqual(server.compare_versions("5.4.150", "5.4.141"), 1)

    def test_extract_motd_text(self) -> None:
        self.assertEqual(server.extract_motd_text("§aCrumpCraft §fSurvival"), "CrumpCraft Survival")
        comp = {"text": "Hello ", "extra": [{"text": "§bPlayer"}, {"text": "!"}]}
        self.assertEqual(server.extract_motd_text(comp), "Hello Player!")

    def test_detect_server_and_plugins(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plugins_dir = root / "plugins"
            plugins_dir.mkdir()
            (root / "BuildTools.jar").write_bytes(b"fake")
            make_fake_jar(root / "spigot-1.21.3.jar")
            make_fake_jar(
                plugins_dir / "EssentialsX-2.20.1.jar",
                "name: EssentialsX\nversion: 2.20.1\ndescription: Core server commands\n",
            )

            cfg = server.DashboardConfig(
                mc_host="127.0.0.1",
                mc_port=25565,
                mc_dir=root,
                mc_server_dir=root,
                mc_plugins_dir=plugins_dir,
                mc_backup_dir=root / "backups",
                mc_buildtools_jar=root / "BuildTools.jar",
                mc_service="",
                mc_restart_cmd="",
                mc_flavor="auto",
                dashboard_host="127.0.0.1",
                dashboard_port=0,
                data_dir=root / "data",
                forgejo_url="",
                forgejo_repo="homelab/homelab",
                forgejo_token="",
            )
            detected = server.detect_server_files(cfg)
            self.assertEqual(detected["flavor"], "Spigot")
            self.assertEqual(detected["version"], "1.21.3")
            self.assertTrue(detected["buildtools_present"])

            plugins = server.scan_plugins(plugins_dir)
            self.assertEqual(len(plugins), 1)
            self.assertEqual(plugins[0]["name"], "EssentialsX")
            self.assertEqual(plugins[0]["version"], "2.20.1")

    def test_slp_ping_roundtrip(self) -> None:
        payload = json.dumps(
            {
                "version": {"name": "Spigot 1.21.3", "protocol": 768},
                "players": {"max": 20, "online": 1, "sample": [{"name": "Player", "id": "1"}]},
                "description": {"text": "§aCrumpCraft"},
            }
        ).encode("utf-8")

        srv_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv_sock.bind(("127.0.0.1", 0))
        srv_sock.listen(1)
        port = srv_sock.getsockname()[1]

        def handle_one() -> None:
            conn, _ = srv_sock.accept()
            with conn:
                _ = conn.recv(1024)
                body = server.pack_varint(0) + server.pack_varint(len(payload)) + payload
                conn.sendall(server.pack_varint(len(body)) + body)
                _ping = conn.recv(64)
                pong = server.pack_varint(1) + struct.pack(">q", 12345)
                conn.sendall(server.pack_varint(len(pong)) + pong)
            srv_sock.close()

        t = threading.Thread(target=handle_one, daemon=True)
        t.start()

        res = server.ping_minecraft_server("127.0.0.1", port, timeout=2.0)
        self.assertTrue(res["online"])
        self.assertEqual(res["motd"], "CrumpCraft")
        self.assertEqual(res["players"]["list"], ["Player"])

    def test_requests_api_and_static_serving(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = server.DashboardConfig(
                mc_host="127.0.0.1",
                mc_port=25565,
                mc_dir=root,
                mc_server_dir=root,
                mc_plugins_dir=root / "plugins",
                mc_backup_dir=root / "backups",
                mc_buildtools_jar=root / "BuildTools.jar",
                mc_service="",
                mc_restart_cmd="",
                mc_flavor="auto",
                dashboard_host="127.0.0.1",
                dashboard_port=0,
                data_dir=root / "data",
                forgejo_url="",
                forgejo_repo="homelab/homelab",
                forgejo_token="",
            )
            svc = server.MinecraftDashboardService(cfg)
            httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.make_handler(svc))
            port = httpd.server_address[1]
            t = threading.Thread(target=httpd.serve_forever, daemon=True)
            t.start()
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health") as r:
                    self.assertEqual(r.status, 200)

                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/requests",
                    data=json.dumps(
                        {
                            "title": "Graves plugin",
                            "category": "plugin",
                            "description": "Save items on death",
                            "author": "Player",
                        }
                    ).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req) as r:
                    self.assertEqual(r.status, 201)
                    created = json.loads(r.read().decode("utf-8"))["request"]
                    self.assertEqual(created["title"], "Graves plugin")

                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/requests") as r:
                    listed = json.loads(r.read().decode("utf-8"))["requests"]
                    self.assertEqual(len(listed), 1)
            finally:
                httpd.shutdown()
                httpd.server_close()


def make_cfg(root: Path, **overrides) -> "server.DashboardConfig":
    """Config pointing at a temp server dir with safe defaults."""
    values = dict(
        mc_host="127.0.0.1",
        mc_port=1,
        mc_dir=root,
        mc_server_dir=root,
        mc_plugins_dir=root / "plugins",
        mc_backup_dir=root / "backups",
        mc_buildtools_jar=root / "BuildTools.jar",
        mc_service="",
        mc_restart_cmd="",
        mc_flavor="auto",
        dashboard_host="127.0.0.1",
        dashboard_port=0,
        data_dir=root / "data",
        forgejo_url="",
        forgejo_repo="homelab/homelab",
        forgejo_token="",
    )
    values.update(overrides)
    return server.DashboardConfig(**values)


def wait_job(svc: "server.MinecraftDashboardService", job_id: str, timeout: float = 10.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        job = svc.jobs.get_job(job_id)
        if job and job["status"] != "running":
            return job
        time.sleep(0.05)
    raise AssertionError("job did not finish")


class TestUpdateSafety(unittest.TestCase):
    """Safety fixes: exact matches, verified jars, update folder, core updates off."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.plugins = self.root / "plugins"
        self.plugins.mkdir()
        make_fake_jar(self.root / "spigot-1.21.3.jar")
        (self.root / "bukkit.yml").write_text("settings:\n  update-folder: update\n", encoding="utf-8")
        self.live = self.plugins / "Foo-1.0.jar"
        make_fake_jar(self.live, "name: Foo\nversion: 1.0\n")
        self.live_bytes = self.live.read_bytes()
        self.dl_dir = self.root / "downloads"
        self.dl_dir.mkdir()
        self.patches = [
            mock.patch.object(server, "ping_minecraft_server", return_value={
                "online": True, "latency_ms": 1, "version_name": "Spigot 1.21.3", "motd": "",
                "players": {"online": 0, "max": 20, "list": []},
            }),
            mock.patch.object(server, "check_server_update", return_value={
                "latest_version": "1.21.4", "update_available": True, "check_error": "",
            }),
            mock.patch.object(server, "lookup_spiget_plugin", return_value=None),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self) -> None:
        for p in self.patches:
            p.stop()
        self._tmp.cleanup()

    def offer(self, plugin_yml: str, version: str = "2.0") -> None:
        """Make Modrinth 'offer' a download whose jar contains plugin_yml."""
        jar = self.dl_dir / f"offer-{len(list(self.dl_dir.iterdir()))}.jar"
        make_fake_jar(jar, plugin_yml)
        info = {
            "source": "modrinth", "latest_version": version, "download_url": "https://modrinth.com/plugin/foo",
            "jar_download_url": jar.as_uri(), "auto_updatable": True, "note": "",
        }
        patcher = mock.patch.object(server, "lookup_modrinth_plugin", return_value=info)
        patcher.start()
        self.patches.append(patcher)

    def service(self, **overrides) -> "server.MinecraftDashboardService":
        return server.MinecraftDashboardService(make_cfg(self.root, **overrides))

    def test_loose_search_match_gives_no_button(self) -> None:
        def fake_get(url, *a, **k):
            if "modrinth.com/v2/search" in url:
                return {"hits": [{"slug": "foobar-plus", "title": "FooBar Plus"}]}
            if "spiget.org" in url:
                return [{"id": 1, "name": "Foo Extreme Edition"}]
            raise AssertionError(f"unexpected fetch {url}")

        with mock.patch.object(server, "http_get_json", side_effect=fake_get):
            self.assertIsNone(server.lookup_modrinth_plugin("Foo", "1.21.3"))
            self.assertIsNone(server.lookup_spiget_plugin("Foo"))
            for p in self.patches:
                p.stop()
            self.patches = []
            res = server.check_plugin_update({"name": "Foo", "version": "1.0", "website": ""}, "1.21.3")
        self.assertEqual(res["match"], "manual")
        self.assertFalse(res["auto_updatable"])
        self.assertFalse(res["update_available"])
        self.assertEqual(res["jar_download_url"], "")
        self.assertEqual(res["state"], "nosource")

    def test_exact_match_normalizes_and_requires_compatible_release(self) -> None:
        versions = [
            {"version_number": "3.0", "version_type": "release", "loaders": ["fabric"], "game_versions": ["1.21.3"],
             "files": [{"filename": "a.jar", "url": "https://x/a.jar", "primary": True}]},
            {"version_number": "2.5-beta", "version_type": "beta", "loaders": ["paper"], "game_versions": ["1.21.3"],
             "files": [{"filename": "b.jar", "url": "https://x/b.jar", "primary": True}]},
            {"version_number": "2.0", "version_type": "release", "loaders": ["spigot"], "game_versions": ["1.21.3"],
             "files": [{"filename": "c.jar", "url": "https://x/c.jar", "primary": True}]},
        ]

        def fake_get(url, *a, **k):
            if "/search" in url:
                return {"hits": [{"slug": "my-plugin", "title": "My Plugin"}]}
            return versions

        with mock.patch.object(server, "http_get_json", side_effect=fake_get):
            info = server.lookup_modrinth_plugin("My_Plugin", "1.21.3")
            self.assertEqual(info["latest_version"], "2.0")
            self.assertEqual(info["jar_download_url"], "https://x/c.jar")
            self.assertTrue(info["auto_updatable"])
            # No build for this Minecraft version: no button.
            info = server.lookup_modrinth_plugin("My Plugin", "1.20.1")
            self.assertFalse(info["auto_updatable"])
            self.assertEqual(info["jar_download_url"], "")

    def test_uncomparable_versions_are_not_updates(self) -> None:
        self.assertEqual(server.compare_versions("abc", "def"), 0)
        self.assertEqual(server.compare_versions("unknown", "2.0"), 0)
        self.assertEqual(server.compare_versions("1.0", "latest"), 0)

    def test_update_goes_to_update_folder_with_backup(self) -> None:
        self.offer("name: Foo\nversion: 2.0\n")
        svc = self.service()
        status = svc.get_status(force_update_check=True)
        foo = status["plugins"][0]
        self.assertTrue(foo["update_available"] and foo["auto_updatable"])
        self.assertFalse(status["server"]["server_updates_enabled"])

        job = wait_job(svc, svc.start_plugin_update_job("Foo-1.0.jar")["job_id"])
        self.assertEqual(job["status"], "succeeded", job["logs"])
        staged = self.plugins / "update" / "Foo-1.0.jar"
        self.assertEqual(server.read_jar_plugin_meta(staged), {"name": "Foo", "version": "2.0"})
        self.assertEqual(self.live.read_bytes(), self.live_bytes)
        backups = list((self.root / "backups").glob("*/Foo-1.0.jar"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_bytes(), self.live_bytes)
        self.assertEqual(list((self.plugins / "update").iterdir()), [staged])  # no temp files left

        # Now pending: shown as such, and a second update is refused.
        foo = svc.get_status()["plugins"][0]
        self.assertTrue(foo["pending_restart"])
        self.assertEqual(foo["pending_version"], "2.0")
        self.assertFalse(foo["auto_updatable"])
        with self.assertRaises(RuntimeError):
            svc._update_single_plugin("Foo-1.0.jar", "x", lambda m: None)
        with self.assertRaises(RuntimeError):  # -> HTTP 409 before any job starts
            svc.start_plugin_update_job("Foo-1.0.jar")

    def test_wrong_name_jar_is_rejected(self) -> None:
        self.offer("name: SomethingElse\nversion: 9.0\n")
        svc = self.service()
        svc.get_status(force_update_check=True)
        job = wait_job(svc, svc.start_plugin_update_job("Foo-1.0.jar")["job_id"])
        self.assertEqual(job["status"], "failed")
        self.assertIn("not 'Foo'", job["logs"][-1])
        self.assertEqual(self.live.read_bytes(), self.live_bytes)
        self.assertEqual(list((self.plugins / "update").iterdir()), [])

    def test_older_version_jar_is_rejected(self) -> None:
        self.offer("name: Foo\nversion: 0.9\n", version="2.0")
        svc = self.service()
        svc.get_status(force_update_check=True)
        job = wait_job(svc, svc.start_plugin_update_job("Foo-1.0.jar")["job_id"])
        self.assertEqual(job["status"], "failed")
        self.assertIn("not newer", job["logs"][-1])
        self.assertEqual(self.live.read_bytes(), self.live_bytes)
        self.assertEqual(list((self.plugins / "update").iterdir()), [])

    def test_duplicate_jars_are_not_auto_updatable(self) -> None:
        self.offer("name: Foo\nversion: 2.0\n")
        make_fake_jar(self.plugins / "Foo-1.0 (1).jar", "name: Foo\nversion: 1.0\n")
        svc = self.service()
        plugins = svc.get_status(force_update_check=True)["plugins"]
        self.assertTrue(all(not p["auto_updatable"] for p in plugins))
        self.assertTrue(all(p["state"] == "duplicate" for p in plugins))

    def test_server_update_409_and_update_all_skips_core(self) -> None:
        self.offer("name: Foo\nversion: 2.0\n")
        svc = self.service()
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.make_handler(svc))
        port = httpd.server_address[1]
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        try:
            req = urllib.request.Request(f"http://127.0.0.1:{port}/api/update/server", data=b"{}", method="POST",
                                         headers={"Content-Type": "application/json"})
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(req)
            self.assertEqual(ctx.exception.code, 409)
        finally:
            httpd.shutdown()
            httpd.server_close()

        with mock.patch.object(svc, "_update_server_core", side_effect=AssertionError("core touched")) as core, \
                mock.patch.object(svc, "_restart_minecraft_service", side_effect=AssertionError("restart")) as rst:
            job = wait_job(svc, svc.start_update_all_job()["job_id"])
        self.assertEqual(job["status"], "succeeded", job["logs"])
        core.assert_not_called()
        rst.assert_not_called()
        self.assertTrue((self.plugins / "update" / "Foo-1.0.jar").is_file())
        self.assertEqual(self.live.read_bytes(), self.live_bytes)

    def test_running_jar_wins_over_old_jars(self) -> None:
        make_fake_jar(self.root / "Spigot-1.20.jar")
        make_fake_jar(self.root / "spigot-26.2.jar")
        cfg = make_cfg(self.root)
        self.assertEqual(server.detect_server_files(cfg, running_jar="spigot-26.2.jar")["version"], "26.2")
        self.assertEqual(server.detect_server_files(cfg, running_jar="missing.jar")["version"], "1.20")

    def test_spigot_update_uses_mojang_releases_confirmed_on_spigot_hub(self) -> None:
        for p in self.patches:
            p.stop()
        self.patches = []
        manifest = {"versions": [
            {"id": "26.4-rc-1", "type": "snapshot"}, {"id": "26.3.1", "type": "release"},
            {"id": "26.3", "type": "release"}, {"id": "26.2", "type": "release"}, {"id": "26.1", "type": "release"},
        ]}
        spigot_has = {"26.3", "26.2"}

        def fake_get(url, *a, **k):
            if url == server.MOJANG_MANIFEST_URL:
                return manifest
            ver = url.rsplit("/", 1)[1][:-5]
            if ver in spigot_has:
                return {"name": "4665", "refs": {"Spigot": "abc"}}
            raise urllib.error.HTTPError(url, 404, "nf", {}, None)

        with mock.patch.object(server, "http_get_json", side_effect=fake_get):
            res = server.check_server_update("Spigot", "26.2")
            self.assertEqual((res["latest_version"], res["update_available"]), ("26.3", True))
            res = server.check_server_update("Spigot", "26.3")
            self.assertEqual((res["latest_version"], res["update_available"]), ("26.3", False))
            self.assertIn("26.3.1", res["check_error"])
            spigot_has.add("26.3.1")
            self.assertEqual(server.check_server_update("Spigot", "26.3")["latest_version"], "26.3.1")
        with mock.patch.object(server, "http_get_json", return_value={"name": "4665"}):
            res = server.check_server_update("Spigot", "26.2")
        self.assertFalse(res["update_available"])

    def test_launch_symlink_reports_real_version(self) -> None:
        make_fake_jar(self.root / "spigot-26.2.jar")
        (self.root / "spigot-current.jar").symlink_to("spigot-26.2.jar")
        info = server.detect_server_files(make_cfg(self.root), running_jar="spigot-current.jar")
        self.assertEqual((info["version"], info["server_jar"]), ("26.2", "spigot-26.2.jar"))

    def test_motd_roundtrip_with_colour_codes_and_emoji(self) -> None:
        props = self.root / "server.properties"
        props.write_text("#Minecraft server properties\nmax-players=20\nmotd=A Minecraft Server\npvp=true\n", encoding="latin-1")
        svc = self.service()
        self.assertEqual(svc.read_motd(), "A Minecraft Server")
        saved = svc.set_motd("&aWelcome to CrumpCraft! \U0001f389\n&6Have fun")
        self.assertEqual(saved, "§aWelcome to CrumpCraft! \U0001f389\n§6Have fun")
        text = props.read_text(encoding="latin-1")
        self.assertIn("motd=\\u00a7aWelcome to CrumpCraft! \\ud83c\\udf89\\n\\u00a76Have fun\n", text)
        self.assertIn("max-players=20\n", text)
        self.assertIn("pvp=true\n", text)
        self.assertEqual(svc.read_motd(), saved)
        self.assertTrue(list((self.root / "backups").glob("motd-*/server.properties")))
        with self.assertRaises(ValueError):
            svc.set_motd("   ")
        with self.assertRaises(ValueError):
            svc.set_motd("x" * 151)

    def _screen_service(self, **overrides):
        svc = self.service(mc_screen_session="mcserver", mc_launch_jar="spigot-current.jar",
                           mc_server_updates=True, **overrides)
        svc._sleep = lambda s: None
        svc.RESTART_EXIT_TIMEOUT = svc.RESTART_START_TIMEOUT = svc.RESTART_ONLINE_TIMEOUT = 4
        return svc

    def test_restart_via_screen(self) -> None:
        svc = self._screen_service()
        procs = iter([{"pid": 999999901, "jar": "spigot-current.jar"}] + [{"pid": 999999902, "jar": "spigot-current.jar"}] * 5)
        sent = []
        with mock.patch.object(svc, "_find_process", side_effect=lambda: next(procs)), \
                mock.patch.object(svc, "_screen_session_exists", return_value=True), \
                mock.patch.object(svc, "_console", side_effect=sent.append):
            job = wait_job(svc, svc.start_restart_job()["job_id"])
        self.assertEqual(job["status"], "succeeded", job["logs"])
        self.assertEqual(sent[-1], "stop")
        self.assertTrue(sent[0].startswith("say "))

    def test_restart_refuses_when_server_not_running(self) -> None:
        svc = self._screen_service()
        with mock.patch.object(svc, "_find_process", return_value={"pid": None, "jar": None}):
            job = wait_job(svc, svc.start_restart_job()["job_id"])
        self.assertEqual(job["status"], "failed")
        self.assertIn("isn't running", job["logs"][-1])
        with self.assertRaises(RuntimeError):
            self.service().start_restart_job()  # no restart method configured

    def _core_setup(self):
        (self.root / "BuildTools.jar").write_bytes(b"bt")
        make_fake_jar(self.root / "spigot-26.2.jar")
        (self.root / "spigot-current.jar").symlink_to("spigot-26.2.jar")
        world = self.root / "world"
        world.mkdir()
        (world / "level.dat").write_bytes(b"lvl")
        svc = self._screen_service()
        svc.MIN_SERVER_JAR_BYTES = 10
        svc._mem_available_mb = lambda: None
        svc.MIN_FREE_GB = 0

        def fake_build(target, log):
            jar = self.root / f"spigot-{target}.jar"
            make_fake_jar(jar)
            return jar

        return svc, fake_build

    def test_core_update_blockers(self) -> None:
        svc, _ = self._core_setup()
        self.assertIn("One-time setup", svc.core_update_blocker("spigot-26.2.jar"))
        self.assertEqual(svc.core_update_blocker("spigot-current.jar"), "")
        self.assertIn("isn't running", svc.core_update_blocker(""))
        self.assertIn("turned off", self.service().core_update_blocker("spigot-current.jar"))

    def test_core_update_builds_backs_up_and_switches(self) -> None:
        svc, fake_build = self._core_setup()
        console = []
        with mock.patch.object(svc, "_find_process", return_value={"pid": 1, "jar": "spigot-current.jar"}), \
                mock.patch.object(server, "check_server_update", return_value={"latest_version": "26.3", "update_available": True}), \
                mock.patch.object(svc, "_run_buildtools", side_effect=fake_build), \
                mock.patch.object(svc, "_console", side_effect=console.append), \
                mock.patch.object(svc, "_restart_via_screen") as restart:
            job = wait_job(svc, svc.start_server_update_job()["job_id"])
        self.assertEqual(job["status"], "succeeded", job["logs"])
        self.assertEqual(os.readlink(self.root / "spigot-current.jar"), "spigot-26.3.jar")
        self.assertTrue(list((self.root / "backups").glob("*/worlds.tar.gz")))
        self.assertEqual(console, ["save-off", "save-all flush", "save-on"])
        restart.assert_called_once()

    def test_core_update_rolls_back_when_new_version_fails(self) -> None:
        svc, fake_build = self._core_setup()
        calls = []

        def restart(log, warn_seconds=15):
            calls.append(os.readlink(self.root / "spigot-current.jar"))
            if len(calls) == 1:
                raise RuntimeError("didn't come up")

        with mock.patch.object(svc, "_find_process", return_value={"pid": 1, "jar": "spigot-current.jar"}), \
                mock.patch.object(server, "check_server_update", return_value={"latest_version": "26.3", "update_available": True}), \
                mock.patch.object(svc, "_run_buildtools", side_effect=fake_build), \
                mock.patch.object(svc, "_console"), \
                mock.patch.object(svc, "_restart_via_screen", side_effect=restart):
            job = wait_job(svc, svc.start_server_update_job()["job_id"])
        self.assertEqual(job["status"], "failed")
        self.assertIn("rolled back", job["logs"][-1])
        self.assertEqual(calls, ["spigot-26.3.jar", "spigot-26.2.jar"])
        self.assertEqual(os.readlink(self.root / "spigot-current.jar"), "spigot-26.2.jar")

    def test_paper_update_check_uses_stable_builds(self) -> None:
        def fake_get(url, *a, **kw):
            if url.endswith("/projects/paper"):
                return {"versions": {"26.4": ["26.4-rc-1"], "26.3": ["26.3", "26.3-rc-3"], "26.2": ["26.2"]}}
            if "/versions/26.3/" in url:
                return {"id": 280, "channel": "STABLE", "downloads": {"server:default": {
                    "name": "paper-26.3-280.jar", "url": "https://x/paper-26.3-280.jar", "checksums": {"sha256": "ab" * 32}}}}
            raise AssertionError(url)
        with mock.patch.object(server, "http_get_json", side_effect=fake_get):
            newer = REAL_CHECK_SERVER_UPDATE("Paper", "26.3", 273)
            same = REAL_CHECK_SERVER_UPDATE("Paper", "26.3", 280)
        self.assertTrue(newer["update_available"], newer)
        self.assertEqual(newer["latest_version"], "26.3 (build 280)")
        self.assertFalse(same["update_available"])

    def test_paper_core_update_downloads_instead_of_buildtools(self) -> None:
        svc, _ = self._core_setup()
        (self.root / "spigot-current.jar").unlink()
        make_fake_jar(self.root / "paper-26.3-273.jar")
        (self.root / "spigot-current.jar").symlink_to("paper-26.3-273.jar")
        (self.root / "BuildTools.jar").unlink()
        info = {"version": "26.3", "build": 280, "name": "paper-26.3-280.jar", "url": "https://x", "sha256": "ab" * 32}

        def fake_dl(url, dest, expected_sha256=None, **kw):
            self.assertEqual(expected_sha256, info["sha256"])
            make_fake_jar(dest)
            return {}

        with mock.patch.object(svc, "_find_process", return_value={"pid": 1, "jar": "spigot-current.jar"}), \
                mock.patch.object(server, "check_server_update", return_value={
                    "latest_version": "26.3 (build 280)", "update_available": True, "paper": info}), \
                mock.patch.object(server, "download_verified_jar", side_effect=fake_dl), \
                mock.patch.object(svc, "_run_buildtools", side_effect=AssertionError("BuildTools used")), \
                mock.patch.object(svc, "_console"), \
                mock.patch.object(svc, "_restart_via_screen") as restart:
            self.assertEqual(svc.core_update_blocker("spigot-current.jar"), "")
            job = wait_job(svc, svc.start_server_update_job()["job_id"])
        self.assertEqual(job["status"], "succeeded", job["logs"])
        self.assertEqual(os.readlink(self.root / "spigot-current.jar"), "paper-26.3-280.jar")
        self.assertTrue(any("Paper" in line for line in job["logs"]))
        restart.assert_called_once()

    def test_restart_sigterms_a_paused_server(self) -> None:
        svc = self._screen_service()
        svc.STOP_COMMAND_GRACE = 2
        killed = []
        procs = iter([{"pid": 999999901, "jar": "spigot-current.jar"}] + [{"pid": 999999902, "jar": "spigot-current.jar"}] * 5)
        alive = {"v": True}
        real_exists = Path.exists

        def fake_exists(path):
            if str(path) == "/proc/999999901":
                return alive["v"]
            return real_exists(path)

        def fake_kill(pid, sig):
            killed.append((pid, sig))
            alive["v"] = False

        with mock.patch.object(svc, "_find_process", side_effect=lambda: next(procs)), \
                mock.patch.object(svc, "_screen_session_exists", return_value=True), \
                mock.patch.object(svc, "_console"), \
                mock.patch.object(server.Path, "exists", fake_exists), \
                mock.patch.object(server.os, "kill", side_effect=fake_kill), \
                mock.patch.object(server, "ping_minecraft_server", return_value={"online": True}):
            job = wait_job(svc, svc.start_restart_job()["job_id"])
        self.assertEqual(job["status"], "succeeded", job["logs"])
        self.assertEqual(killed, [(999999901, server.signal.SIGTERM)])

    def test_paper_load_errors_are_recognised(self) -> None:
        svc = self.service()
        logs = self.root / "logs"
        logs.mkdir(exist_ok=True)
        (logs / "latest.log").write_text(
            "[17:42:48] [Server thread/ERROR]: [ModernPluginLoadingStrategy] Could not load plugin 'MassiveCore.jar' in folder 'plugins'\n"
            "java.lang.VerifyError: bad\n"
            "[17:43:12] [Server thread/ERROR]: Error occurred while enabling Factions v2.14.0 (Is it up to date?)\n",
            encoding="utf-8")
        self.assertEqual(svc._plugins_not_loading(), {"MassiveCore.jar": "isn't compatible with this server version"})
        self.assertEqual(svc._plugins_failing_in_log(), {"MassiveCore.jar", "Factions"})

    def test_bukkit_update_folder_setting(self) -> None:
        (self.root / "bukkit.yml").write_text("settings:\n  update-folder: staged\n", encoding="utf-8")
        self.assertEqual(make_cfg(self.root).mc_update_dir, self.plugins / "staged")
        (self.root / "bukkit.yml").unlink()
        self.assertEqual(make_cfg(self.root).mc_update_dir, self.plugins / "update")

    def test_env_defaults_are_safe(self) -> None:
        with mock.patch.dict(os.environ, {"MC_DIR": str(self.root)}, clear=False):
            os.environ.pop("MC_SERVER_UPDATES", None)
            os.environ.pop("MC_PLUGIN_UPDATE_MODE", None)
            cfg = server.DashboardConfig.from_env()
        self.assertFalse(cfg.mc_server_updates)
        self.assertEqual(cfg.mc_plugin_update_mode, "update-folder")


class TestClickAndForget(unittest.TestCase):
    """Known sources, duplicate cleanup, restart-when-empty with rollback, busy state."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.plugins = self.root / "plugins"
        self.plugins.mkdir()
        (self.root / "logs").mkdir()
        (self.root / "bukkit.yml").write_text("settings:\n  update-folder: update\n", encoding="utf-8")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def svc(self, **overrides) -> "server.MinecraftDashboardService":
        return server.MinecraftDashboardService(make_cfg(self.root, **overrides))

    def test_version_labels_are_ignored(self) -> None:
        self.assertEqual(server.compare_versions("2.6.21", "bukkit-2.6.27"), -1)
        self.assertEqual(server.compare_versions("9.0.7", "CCTV 9.2.0"), -1)
        self.assertEqual(server.compare_versions("1.7.3-b131", "1.7.3"), 0)

    def test_release_line(self) -> None:
        self.assertTrue(server.same_release_line("26.1.2", "26.2"))
        self.assertFalse(server.same_release_line("26.3", "26.2"))
        self.assertFalse(server.same_release_line("25.4", "26.2"))
        self.assertTrue(server.same_release_line("1.21.3", "1.21.4"))
        self.assertFalse(server.same_release_line("1.8.9", "1.21.4"))
        self.assertFalse(server.same_release_line("26.2-pre1", "26.2"))

    def test_modrinth_uses_same_line_build_when_exact_missing(self) -> None:
        versions = [{"version_number": "2.22.0", "version_type": "release", "loaders": ["paper", "spigot"],
                     "game_versions": ["1.8.9", "26.1.2"], "files": [{"filename": "e.jar", "url": "https://x/e.jar", "primary": True}]}]
        with mock.patch.object(server, "http_get_json", return_value=versions):
            info = server.lookup_modrinth_plugin("EssentialsX", "26.2", slug="essentialsx")
        self.assertTrue(info["auto_updatable"])
        self.assertEqual(info["jar_download_url"], "https://x/e.jar")

    def test_states(self) -> None:
        base = {"name": "Essentials", "version": "2.21.1-dev+15", "filename": "EssentialsX.jar"}
        gh = {"source": "github", "latest_version": "2.22.0", "download_url": "u", "jar_download_url": "https://x/e.jar",
              "auto_updatable": True, "note": ""}
        with mock.patch.object(server, "lookup_known_source", return_value=gh):
            self.assertEqual(server.check_plugin_update(base, "26.2")["state"], "update")
        paid = dict(gh, jar_download_url="", auto_updatable=False, state_hint="paid")
        with mock.patch.object(server, "lookup_known_source", return_value=paid):
            res = server.check_plugin_update(base, "26.2")
        self.assertEqual(res["state"], "paid")
        self.assertFalse(res["auto_updatable"])
        with mock.patch.object(server, "lookup_known_source", return_value=dict(gh, latest_version="2.21.0")):
            self.assertEqual(server.check_plugin_update(base, "26.2")["state"], "uptodate")
        with mock.patch.object(server, "lookup_known_source", side_effect=OSError("down")):
            self.assertEqual(server.check_plugin_update(base, "26.2")["state"], "error")

    def test_geyser_compared_by_checksum(self) -> None:
        jar = self.plugins / "Geyser-Spigot.jar"
        make_fake_jar(jar, "name: Geyser-Spigot\nversion: 2.12.1-SNAPSHOT\n")
        plugin = {"name": "Geyser-Spigot", "version": "2.12.1-SNAPSHOT", "filename": jar.name}
        info = {"source": "geysermc", "latest_version": "2.12.1-b1318", "download_url": "u",
                "jar_download_url": "https://x/g.jar", "auto_updatable": True, "sha256": "0" * 64, "note": ""}
        with mock.patch.object(server, "lookup_known_source", return_value=info):
            res = server.check_plugin_update(plugin, "26.2", self.plugins)
        self.assertEqual(res["state"], "update")
        self.assertEqual(res["sha256"], "0" * 64)
        info["sha256"] = server.file_sha256(jar)
        with mock.patch.object(server, "lookup_known_source", return_value=info):
            self.assertEqual(server.check_plugin_update(plugin, "26.2", self.plugins)["state"], "uptodate")

    def test_tidy_keeps_newest_copy_and_moves_broken(self) -> None:
        make_fake_jar(self.plugins / "floodgate-spigot.jar", "name: floodgate\nversion: 2.2.5-SNAPSHOT (b131-869338c)\n")
        make_fake_jar(self.plugins / "Floodgate-spigot.jar", "name: floodgate\nversion: 2.2.5-SNAPSHOT (b141-81b65cc)\n")
        make_fake_jar(self.plugins / "Spawn-2.21.1.jar", "name: EssentialsSpawn\nversion: 2.21.1-dev+15\n")
        make_fake_jar(self.plugins / "Spawn-2.21.0.jar", "name: EssentialsSpawn\nversion: 2.21.0-dev+78\n")
        (self.plugins / "Geyser-{platform}.jar").write_bytes(b"")
        svc = self.svc()
        logs: list = []
        moved = svc._tidy_plugin_jars("stamp", logs.append)
        self.assertEqual(moved, 3)
        left = sorted(p.name for p in self.plugins.glob("*.jar"))
        self.assertEqual(left, ["Floodgate-spigot.jar", "Spawn-2.21.1.jar"])
        removed = sorted(p.name for p in (self.root / "backups" / "stamp-removed-plugins").iterdir())
        self.assertEqual(removed, ["Geyser-{platform}.jar", "Spawn-2.21.0.jar", "floodgate-spigot.jar"])
        self.assertTrue(svc.restart_wanted())

    def test_duplicates_shown_as_duplicate_state(self) -> None:
        plugins = [{"name": "X", "filename": "a.jar", "state": "update", "auto_updatable": True, "jar_download_url": "u"},
                   {"name": "X", "filename": "b.jar", "state": "uptodate"}]
        self.svc()._annotate_plugin_safety(plugins)
        self.assertEqual({p["state"] for p in plugins}, {"duplicate"})
        self.assertFalse(plugins[0]["auto_updatable"])

    def _ping(self, players: int) -> "mock._patch":
        return mock.patch.object(server, "ping_minecraft_server", return_value={
            "online": True, "players": {"online": players, "max": 20, "list": []}})

    def test_auto_restart_only_when_empty_and_wanted(self) -> None:
        svc = self.svc(mc_screen_session="mcserver", mc_auto_restart_when_empty=True)
        started = []
        with mock.patch.object(svc.jobs, "start_job", side_effect=lambda t, f: started.append(t) or {}):
            with self._ping(0):
                self.assertFalse(svc.maybe_auto_restart())  # nothing waiting
            svc.request_restart("plugin updates are waiting")
            with self._ping(2):
                self.assertFalse(svc.maybe_auto_restart())  # people online
            with self._ping(0):
                self.assertTrue(svc.maybe_auto_restart())
                self.assertFalse(svc.maybe_auto_restart())  # 30-minute gap
        self.assertEqual(len(started), 1)
        off = self.svc(mc_screen_session="mcserver")
        off.request_restart("x")
        with self._ping(0):
            self.assertFalse(off.maybe_auto_restart())

    def test_restart_rolls_back_plugin_that_newly_fails(self) -> None:
        svc = self.svc(mc_screen_session="mcserver", mc_auto_restart_when_empty=True)
        make_fake_jar(self.plugins / "Foo.jar", "name: Foo\nversion: 2.0\n")
        backup = self.root / "backups" / "s" / "Foo.jar"
        backup.parent.mkdir(parents=True)
        make_fake_jar(backup, "name: Foo\nversion: 1.0\n")
        svc._record_staged("Foo.jar", "Foo", str(backup), "2.0")
        svc._record_staged("Bar.jar", "Bar", str(backup), "3.0")
        log_path = self.root / "logs" / "latest.log"
        log_path.write_text("[Server thread/ERROR]: Error occurred while enabling Bar v2.0 (Is it up to date?)\n")
        restarts = []

        def fake_restart(log):
            restarts.append(1)
            if len(restarts) == 1:  # after the update: Foo newly fails, Bar failed before too
                log_path.write_text("Error occurred while enabling Foo v2.0 (Is it up to date?)\n"
                                    "Error occurred while enabling Bar v3.0 (Is it up to date?)\n")
        logs: list = []
        with mock.patch.object(svc, "_restart_minecraft_service", side_effect=fake_restart):
            svc._restart_and_verify(logs.append, warn_seconds=0)
        self.assertEqual(len(restarts), 2)
        rolled = self.plugins / "update" / "Foo.jar"
        self.assertTrue(rolled.is_file())
        self.assertEqual(server.read_jar_plugin_meta(rolled)["version"], "1.0")
        self.assertFalse((self.plugins / "update" / "Bar.jar").exists())
        self.assertEqual(svc._load_staged(), {})

    def test_plugins_that_dont_load_are_labelled_and_never_force_restarts(self) -> None:
        (self.root / "logs" / "latest.log").write_text(
            "[16:10:58] [Server thread/ERROR]: Could not load 'plugins/SkQuery.jar'\n"
            "org.bukkit.plugin.UnknownDependencyException: Unknown dependency Skript. Please download and install Skript\n"
            "[16:10:58] [Server thread/ERROR]: Could not load 'plugins/images-2.5.7.jar'\n"
            "Caused by: java.lang.UnsupportedOperationException: Version v26_2 is not supported.\n"
            "[16:10:58] [Server thread/ERROR]: Could not load 'plugins/Skript.jar'\n"
            "Caused by: java.lang.NoSuchMethodException: net.minecraft.server.dedicated.DedicatedServer.x()\n"
            "[16:10:59] [Server thread/ERROR]: Could not load 'plugins/Factions.jar'\n"
            "org.bukkit.plugin.UnknownDependencyException: Unknown dependency MassiveCore. Please download\n")
        update = self.plugins / "update"
        update.mkdir()
        make_fake_jar(update / "SkQuery.jar", "name: SkQuery\nversion: 4.4.0\n")
        svc = self.svc(mc_screen_session="mcserver", mc_auto_restart_when_empty=True)
        self.assertEqual(svc._plugins_not_loading(), {
            "SkQuery.jar": "needs Skript, which isn't loaded",
            "images-2.5.7.jar": "doesn't support this Minecraft version yet",
            "Skript.jar": "isn't compatible with this server version",
            "Factions.jar": "needs MassiveCore, which isn't loaded"})
        self.assertEqual(svc.restart_wanted(), "")  # a stuck download must not cause restart loops
        plugins = [{"name": "SkQuery", "filename": "SkQuery.jar", "state": "update", "auto_updatable": True}]
        svc._annotate_plugin_safety(plugins)
        self.assertEqual(plugins[0]["state"], "broken")
        self.assertFalse(plugins[0]["auto_updatable"])
        logs: list = []
        svc._unstage_stuck(logs.append)
        self.assertFalse((update / "SkQuery.jar").exists())
        make_fake_jar(update / "Other.jar", "name: Other\nversion: 2\n")
        self.assertEqual(svc.restart_wanted(), "plugin updates are waiting")

    def test_active_job_reported_while_running(self) -> None:
        svc = self.svc()
        gate = threading.Event()
        job = svc.jobs.start_job("Update All Plugins", lambda log: gate.wait(5))
        self.assertEqual(svc.jobs.active_job(), {"job_id": job["job_id"], "title": "Update All Plugins"})
        gate.set()
        wait_job(svc, job["job_id"])
        self.assertIsNone(svc.jobs.active_job())


class ClosedRequestTests(unittest.TestCase):
    def test_closed_issue_requests_drop_off_board(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = server.DashboardConfig(
                mc_host="127.0.0.1", mc_port=25565, mc_dir=root, mc_server_dir=root,
                mc_plugins_dir=root / "plugins", mc_backup_dir=root / "backups",
                mc_buildtools_jar=root / "BuildTools.jar", mc_service="", mc_restart_cmd="",
                mc_flavor="auto", dashboard_host="127.0.0.1", dashboard_port=0, data_dir=root / "data",
                forgejo_url="http://forgejo.invalid", forgejo_repo="homelab/homelab", forgejo_token="t",
            )
            svc = server.MinecraftDashboardService(cfg)
            for n in (1, 2, None):
                svc.requests.add_request({"id": str(n), "title": f"r{n}", "forgejo_issue_number": n})
            states = {1: "closed", 2: "open"}
            orig = server.fetch_forgejo_issue_state
            try:
                server.fetch_forgejo_issue_state = lambda _cfg, n: states[n]
                self.assertEqual(sorted(str(r["id"]) for r in svc.open_requests()), ["2", "None"])
                self.assertEqual(len(svc.requests.list_requests()), 3)  # kept on disk
                # Forgejo unreachable: nothing new gets hidden.
                svc._issue_states.clear()

                def boom(_cfg, _n):
                    raise OSError("down")
                server.fetch_forgejo_issue_state = boom
                self.assertEqual(len(svc.open_requests()), 3)
            finally:
                server.fetch_forgejo_issue_state = orig


if __name__ == "__main__":
    unittest.main()
