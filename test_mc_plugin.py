"""Tests for mc_plugin.py: strict version checks, sources, size cap, move-not-delete."""
from __future__ import annotations

import hashlib
import io
import os
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

import mc_plugin as M
import server as S


def make_jar(path: Path, name: str, version: str, api: str = "", paper_only: bool = False, depend: str = "") -> bytes:
    lines = [f"name: {name}", f"version: '{version}'", "main: x.Main"]
    if api:
        lines.append(f"api-version: '{api}'")
    if depend:
        lines.append(f"depend: {depend}")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("paper-plugin.yml" if paper_only else "plugin.yml", "\n".join(lines) + "\n")
    data = buf.getvalue()
    if path:
        path.write_bytes(data)
    return data


class FakeResp(io.BytesIO):
    def __init__(self, data: bytes, url: str) -> None:
        super().__init__(data)
        self._url = url

    def geturl(self) -> str:
        return self._url

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


def fake_opener(data: bytes, final_url: str):
    opener = mock.Mock()
    opener.open = lambda req, timeout=0: FakeResp(data, final_url)
    return mock.patch.object(S.urllib.request, "build_opener", return_value=opener)


def modrinth_version(num: str, games, loaders, data: bytes, vtype: str = "release", size=None):
    return {"version_number": num, "version_type": vtype, "game_versions": games, "loaders": loaders,
            "files": [{"filename": f"x-{num}.jar", "primary": True,
                       "url": f"https://cdn.modrinth.com/data/abc/versions/{num}/x.jar",
                       "size": len(data) if size is None else size,
                       "hashes": {"sha512": hashlib.sha512(data).hexdigest()}}]}


class Base(unittest.TestCase):
    flavor_jar = "paper-26.3-273.jar"

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.root = root
        (root / "plugins" / "update").mkdir(parents=True)
        (root / "backups").mkdir()
        (root / "bukkit.yml").write_text("settings:\n  update-folder: update\n")
        (root / self.flavor_jar).write_bytes(b"x")
        (root / "spigot-current.jar").symlink_to(root / self.flavor_jar)
        env = {"MC_DIR": str(root), "MC_LAUNCH_JAR": "spigot-current.jar", "MC_SERVER_FLAVOR": "auto"}
        with mock.patch.dict(os.environ, env, clear=False):
            self.cfg = S.DashboardConfig.from_env()
        self.cfg.mc_buildtools_jar = root / "BuildTools.jar"
        p = mock.patch.object(S, "find_minecraft_process", return_value={"pid": 4242, "jar": "spigot-current.jar"})
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(self.tmp.cleanup)

    def run_action(self, text):
        return M.run(text, cfg=self.cfg)


class TestParse(unittest.TestCase):
    def test_allowed(self):
        self.assertEqual(M.parse_action("list"), ("list",))
        self.assertEqual(M.parse_action("install modrinth luckperms"), ("install", "modrinth", "luckperms"))
        self.assertEqual(M.parse_action("install spigot 28140"), ("install", "spigot", "28140"))
        self.assertEqual(M.parse_action("update LuckPerms"), ("update", "LuckPerms"))
        self.assertEqual(M.parse_action("remove Some_Plugin-2"), ("remove", "Some_Plugin-2"))

    def test_malformed(self):
        for bad in ["", "id", "list x", "install github foo", "install spigot abc", "install modrinth a;id",
                    "remove ../../x", "update a b", "remove $(id)", "install modrinth " + "a" * 65,
                    "remove a/b", "restart", "install modrinth luckperms extra"]:
            with self.assertRaises(M.Refused, msg=bad):
                M.parse_action(bad)

    def test_run_refuses_bad_args(self):
        code, out, _ = M.run("bash -i")
        self.assertEqual(code, M.EXIT_REFUSED)


class TestLiveVersion(Base):
    def test_detects_paper_through_link(self):
        server = M.live_server(self.cfg)
        self.assertEqual((server["flavor"], server["version"], server["build"]), ("Paper", "26.3", 273))

    def test_stopped_server_uses_link(self):
        with mock.patch.object(S, "find_minecraft_process", return_value={"pid": None, "jar": None}):
            self.assertEqual(M.live_server(self.cfg)["version"], "26.3")

    def test_unknown_version_refused(self):
        (self.root / "spigot-current.jar").unlink()
        (self.root / "weird.jar").write_bytes(b"x")
        (self.root / "spigot-current.jar").symlink_to(self.root / "weird.jar")
        with self.assertRaises(M.Refused):
            M.live_server(self.cfg)

    def test_no_jar_refused(self):
        with mock.patch.object(S, "find_minecraft_process", return_value={"pid": None, "jar": None}):
            self.cfg.mc_launch_jar = ""
            with self.assertRaises(M.Refused):
                M.live_server(self.cfg)


class TestModrinthInstall(Base):
    def fake_get(self, versions):
        return mock.patch.object(S, "http_get_json", return_value=versions)

    def test_exact_match_installs(self):
        data = make_jar(None, "Foo", "1.2.0", api="1.21")
        with self.fake_get([modrinth_version("1.2.0", ["26.2", "26.3"], ["paper"], data)]), \
                fake_opener(data, "https://cdn.modrinth.com/data/abc/x.jar"):
            code, out, server = self.run_action("install modrinth foo")
        self.assertEqual(code, M.EXIT_OK, out)
        self.assertTrue((self.root / "plugins" / "Foo-1.2.0.jar").is_file())
        self.assertEqual(server["version"], "26.3")
        self.assertEqual(list((self.root / "backups").iterdir()), [])  # temp folder cleaned up

    def test_same_line_older_build_refused(self):
        data = make_jar(None, "Foo", "1.2.0")
        with self.fake_get([modrinth_version("1.2.0", ["26.1.2"], ["paper"], data)]):
            code, out, _ = self.run_action("install modrinth foo")
        self.assertEqual(code, M.EXIT_REFUSED)
        self.assertFalse(any((self.root / "plugins").glob("*.jar")))

    def test_newer_only_refused(self):
        data = make_jar(None, "Foo", "1.2.0")
        with self.fake_get([modrinth_version("1.2.0", ["26.4"], ["paper"], data)]):
            self.assertEqual(self.run_action("install modrinth foo")[0], M.EXIT_REFUSED)

    def test_beta_refused(self):
        data = make_jar(None, "Foo", "1.2.0")
        with self.fake_get([modrinth_version("1.2.0", ["26.3"], ["paper"], data, vtype="beta")]):
            self.assertEqual(self.run_action("install modrinth foo")[0], M.EXIT_REFUSED)

    def test_loader_rules_by_flavor(self):
        data = make_jar(None, "Foo", "1.2.0")
        for loaders in (["purpur"], ["fabric"], ["neoforge"]):
            with self.fake_get([modrinth_version("1.2.0", ["26.3"], loaders, data)]):
                self.assertEqual(self.run_action("install modrinth foo")[0], M.EXIT_REFUSED, loaders)
        self.assertEqual(M.FLAVOR_LOADERS["Spigot"], {"spigot", "bukkit"})
        self.assertIn("purpur", M.FLAVOR_LOADERS["Purpur"])

    def test_api_version_too_new_refused(self):
        data = make_jar(None, "Foo", "1.2.0", api="26.4")
        with self.fake_get([modrinth_version("1.2.0", ["26.3"], ["paper"], data)]), \
                fake_opener(data, "https://cdn.modrinth.com/x.jar"):
            code, out, _ = self.run_action("install modrinth foo")
        self.assertEqual(code, M.EXIT_REFUSED, out)
        self.assertFalse(any((self.root / "plugins").glob("*.jar")))
        self.assertEqual(list((self.root / "backups").iterdir()), [])  # rejected jar deleted from temp

    def test_checksum_mismatch_refused(self):
        data = make_jar(None, "Foo", "1.2.0")
        other = make_jar(None, "Foo", "6.6.6")
        with self.fake_get([modrinth_version("1.2.0", ["26.3"], ["paper"], data)]), \
                fake_opener(other, "https://cdn.modrinth.com/x.jar"):
            self.assertEqual(self.run_action("install modrinth foo")[0], M.EXIT_REFUSED)

    def test_size_cap(self):
        data = make_jar(None, "Foo", "1.2.0")
        with self.fake_get([modrinth_version("1.2.0", ["26.3"], ["paper"], data, size=M.MAX_BYTES + 1)]):
            self.assertEqual(self.run_action("install modrinth foo")[0], M.EXIT_REFUSED)
        with mock.patch.object(M, "MAX_BYTES", 10), \
                self.fake_get([modrinth_version("1.2.0", ["26.3"], ["paper"], data)]), \
                fake_opener(data, "https://cdn.modrinth.com/x.jar"):
            code, out, _ = self.run_action("install modrinth foo")
        self.assertEqual(code, M.EXIT_REFUSED)
        self.assertIn("larger than", "\n".join(out))

    def test_redirect_off_allowlist_refused(self):
        data = make_jar(None, "Foo", "1.2.0")
        with self.fake_get([modrinth_version("1.2.0", ["26.3"], ["paper"], data)]), \
                fake_opener(data, "https://evil.example.com/x.jar"):
            self.assertEqual(self.run_action("install modrinth foo")[0], M.EXIT_REFUSED)

    def test_already_installed_refused(self):
        make_jar(self.root / "plugins" / "Foo.jar", "Foo", "1.0")
        data = make_jar(None, "Foo", "1.2.0")
        with self.fake_get([modrinth_version("1.2.0", ["26.3"], ["paper"], data)]), \
                fake_opener(data, "https://cdn.modrinth.com/x.jar"):
            self.assertEqual(self.run_action("install modrinth foo")[0], M.EXIT_REFUSED)

    def test_missing_depends_reported(self):
        data = make_jar(None, "Foo", "1.2.0", depend="[Vault, ProtocolLib]")
        make_jar(self.root / "plugins" / "Vault.jar", "Vault", "1.7")
        with self.fake_get([modrinth_version("1.2.0", ["26.3"], ["paper"], data)]), \
                fake_opener(data, "https://cdn.modrinth.com/x.jar"):
            code, out, _ = self.run_action("install modrinth foo")
        self.assertEqual(code, M.EXIT_OK)
        text = "\n".join(out)
        self.assertIn("ProtocolLib", text)
        self.assertNotIn("Vault,", text)


class TestSpigotOnlyServer(Base):
    flavor_jar = "spigot-26.3.jar"

    def test_paper_plugin_yml_only_refused_on_spigot(self):
        data = make_jar(None, "Foo", "1.2.0", paper_only=True)
        with mock.patch.object(S, "http_get_json", return_value=[modrinth_version("1.2.0", ["26.3"], ["spigot"], data)]), \
                fake_opener(data, "https://cdn.modrinth.com/x.jar"):
            code, out, _ = self.run_action("install modrinth foo")
        self.assertEqual(code, M.EXIT_REFUSED, out)

    def test_paper_loader_refused_on_spigot(self):
        data = make_jar(None, "Foo", "1.2.0")
        with mock.patch.object(S, "http_get_json", return_value=[modrinth_version("1.2.0", ["26.3"], ["paper"], data)]):
            self.assertEqual(self.run_action("install modrinth foo")[0], M.EXIT_REFUSED)


class TestPaperOnlyJarOnPaper(Base):
    def test_paper_plugin_yml_only_ok_on_paper(self):
        data = make_jar(None, "Foo", "1.2.0", paper_only=True)
        with mock.patch.object(S, "http_get_json", return_value=[modrinth_version("1.2.0", ["26.3"], ["paper"], data)]), \
                fake_opener(data, "https://cdn.modrinth.com/x.jar"):
            self.assertEqual(self.run_action("install modrinth foo")[0], M.EXIT_OK)


class TestSpiget(Base):
    def spiget(self, premium=False, external=False, tested=("26.2", "26.3")):
        def fake_get(url, *a, **k):
            if "/versions/latest" in url:
                return {"name": "2.0"}
            return {"id": 123, "name": "Bar", "premium": premium, "external": external, "testedVersions": list(tested)}
        return mock.patch.object(S, "http_get_json", side_effect=fake_get)

    def test_tested_version_installs(self):
        data = make_jar(None, "Bar", "2.0")
        with self.spiget(), fake_opener(data, "https://cdn.spiget.org/file/spiget-resources/123.jar"):
            code, out, _ = self.run_action("install spigot 123")
        self.assertEqual(code, M.EXIT_OK, out)

    def test_untested_or_empty_refused(self):
        for tested in (("26.2",), ()):
            with self.spiget(tested=tested):
                self.assertEqual(self.run_action("install spigot 123")[0], M.EXIT_REFUSED, tested)

    def test_premium_and_external_refused(self):
        with self.spiget(premium=True):
            self.assertEqual(self.run_action("install spigot 123")[0], M.EXIT_REFUSED)
        with self.spiget(external=True):
            self.assertEqual(self.run_action("install spigot 123")[0], M.EXIT_REFUSED)

    def test_download_host_allowlist(self):
        S.check_download_host("https://api.spiget.org/v2/resources/1/download", M.SPIGET_HOSTS)
        for bad in ("http://api.spiget.org/x", "https://github.com/x.jar", "https://api.spiget.org:8443/x",
                    "https://cdn.modrinth.com/x.jar"):
            with self.assertRaises(ValueError, msg=bad):
                S.check_download_host(bad, M.SPIGET_HOSTS)
        handler = S._AllowedHostRedirect(M.SPIGET_HOSTS)
        with self.assertRaises(ValueError):
            handler.redirect_request(mock.Mock(), None, 302, "", {}, "https://evil.example.com/x.jar")


class TestUpdateRemove(Base):
    def test_update_stages_and_backs_up(self):
        make_jar(self.root / "plugins" / "Foo.jar", "Foo", "1.0")
        data = make_jar(None, "Foo", "1.2.0")

        def fake_get(url, *a, **k):
            if "/search" in url:
                return {"hits": [{"slug": "foo", "title": "Foo"}]}
            return [modrinth_version("1.2.0", ["26.3"], ["paper"], data)]
        with mock.patch.object(S, "http_get_json", side_effect=fake_get), \
                fake_opener(data, "https://cdn.modrinth.com/x.jar"):
            code, out, _ = self.run_action("update Foo")
        self.assertEqual(code, M.EXIT_OK, out)
        self.assertTrue((self.root / "plugins" / "update" / "Foo.jar").is_file())
        self.assertEqual(S.read_jar_plugin_meta(self.root / "plugins" / "Foo.jar")["version"], "1.0")
        backups = list((self.root / "backups").glob("*/Foo.jar"))
        self.assertEqual(len(backups), 1)

    def test_update_not_newer_refused(self):
        make_jar(self.root / "plugins" / "Foo.jar", "Foo", "1.2.0")
        data = make_jar(None, "Foo", "1.2.0")

        def fake_get(url, *a, **k):
            if "/search" in url:
                return {"hits": [{"slug": "foo", "title": "Foo"}]}
            return [modrinth_version("1.2.0", ["26.3"], ["paper"], data)]
        with mock.patch.object(S, "http_get_json", side_effect=fake_get):
            self.assertEqual(self.run_action("update Foo")[0], M.EXIT_REFUSED)

    def test_update_needs_exact_name(self):
        make_jar(self.root / "plugins" / "Foo.jar", "Foo", "1.0")
        self.assertEqual(self.run_action("update foo")[0], M.EXIT_REFUSED)

    def test_remove_moves_never_deletes(self):
        make_jar(self.root / "plugins" / "Foo.jar", "Foo", "1.0")
        (self.root / "plugins" / "Foo").mkdir()
        (self.root / "plugins" / "Foo" / "config.yml").write_text("a: 1\n")
        before = (self.root / "plugins" / "Foo.jar").read_bytes()
        code, out, _ = self.run_action("remove Foo")
        self.assertEqual(code, M.EXIT_OK, out)
        self.assertFalse((self.root / "plugins" / "Foo.jar").exists())
        moved = list((self.root / "backups").glob("*/removed/Foo.jar"))
        self.assertEqual(len(moved), 1)
        self.assertEqual(moved[0].read_bytes(), before)
        self.assertTrue((self.root / "plugins" / "Foo" / "config.yml").is_file())

    def test_remove_unknown_refused(self):
        self.assertEqual(self.run_action("remove Nope")[0], M.EXIT_REFUSED)

    def test_list(self):
        make_jar(self.root / "plugins" / "Foo.jar", "Foo", "1.0")
        code, out, _ = self.run_action("list")
        self.assertEqual(code, M.EXIT_OK)
        self.assertIn("Paper 26.3-273", out[0])


if __name__ == "__main__":
    unittest.main()
