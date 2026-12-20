import hashlib
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from coc_bot.control import game_updates as updates


class UpdateTests(unittest.TestCase):
    def test_redirects_only_allow_source_and_download_cdn_over_https(self):
        for url in (updates.SOURCE, "https://data.winudf.com/APK/file"):
            updates.allowed_url(url)
        for url in ("http://data.winudf.com/file", "https://data.winudf.com.evil.test/file",
                    "https://127.0.0.1/file", "https://user@data.winudf.com/file",
                    "https://data.winudf.com:444/file"):
            with self.assertRaises(ValueError):
                updates.allowed_url(url)

    def test_apk_metadata_rejects_other_apps_and_split_apks(self):
        for package, suffix in (("evil.package", ""), (updates.PACKAGE, " split='config.arm64'")):
            result = SimpleNamespace(returncode=0, stdout=f"package: name='{package}' versionCode='2' versionName='2.0'{suffix}\n")
            with patch.object(updates.subprocess, "run", return_value=result):
                with self.assertRaises(ValueError):
                    updates.inspect_apk(Path("candidate.apk"))

    def test_invalid_signatures_rejected_even_with_certificate_output(self):
        result = SimpleNamespace(returncode=1, stdout="Signer #1 certificate SHA-256 digest: " + "a"*64)
        with patch.object(updates.subprocess, "run", return_value=result):
            with self.assertRaises(ValueError):
                updates.signer(Path("bad.apk"))

    def test_incomplete_download_rejected(self):
        opener = MagicMock()
        response = opener.open.return_value.__enter__.return_value
        response.headers = {"Content-Length": "4"}
        response.geturl.return_value = "https://data.winudf.com/file"
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder)/"file.apk"
            def run(*args, **kwargs):
                target.write_bytes(b"abc")
                return SimpleNamespace(returncode=0, stdout="200")
            with patch.object(updates, "run_process", side_effect=run), self.assertRaises(ValueError):
                updates.download(opener, target, lambda _: None, lambda: None)

    def test_redirect_is_checked_before_a_second_network_request(self):
        response = SimpleNamespace(returncode=0, stdout="HTTP/2 302\r\nLocation: http://127.0.0.1/private\r\n\r\n")
        with patch.object(updates, "run_process", return_value=response) as run:
            with self.assertRaises(ValueError), updates.CurlSource().open(updates.Request(updates.SOURCE)):
                pass
        self.assertEqual(run.call_count, 1)

    def client(self):
        client = MagicMock()
        client.run_shell.side_effect = [SimpleNamespace(stdout="package:/data/app/trusted/base.apk\n"),
                                       SimpleNamespace(stdout="versionCode=1 versionName=1.0\n")]
        return client

    def opener(self):
        opener = MagicMock()
        response = opener.open.return_value.__enter__.return_value
        response.headers = {}
        response.geturl.return_value = "https://data.winudf.com/file"
        return opener

    def test_certificate_mismatch_never_installs(self):
        client = self.client()
        with tempfile.TemporaryDirectory() as folder, \
                patch.object(updates, "build_opener", return_value=self.opener()), \
                patch.object(updates, "download"), \
                patch.object(updates, "inspect_apk", return_value=(2, "2.0")), \
                patch.object(updates, "signer", side_effect=[{"a"}, {"b"}]), \
                patch.object(updates.shutil, "disk_usage", return_value=SimpleNamespace(free=10**10)):
            with self.assertRaisesRegex(ValueError, "signer"):
                updates.update_game(client, Path(folder), lambda _: None, lambda: None)
        self.assertTrue(all(call.args[0][0] != "install" for call in client.run.call_args_list))

    def test_older_versions_never_install(self):
        client = self.client()
        with tempfile.TemporaryDirectory() as folder, \
                patch.object(updates, "build_opener", return_value=self.opener()), \
                patch.object(updates, "download"), \
                patch.object(updates, "inspect_apk", return_value=(1, "1.0")), \
                patch.object(updates.shutil, "disk_usage", return_value=SimpleNamespace(free=10**10)):
            result = updates.update_game(client, Path(folder), lambda _: None, lambda: None)
        self.assertIn("no downgrade", result)
        client.run.assert_not_called()

    def test_matching_latest_version_skips_large_download(self):
        client = self.client()
        opener = self.opener()
        opener.open.return_value.__enter__.return_value.headers = {
            "Content-Disposition": 'attachment; filename="Clash+of+Clans_1.0_APKPure.apk"'}
        with patch.object(updates, "build_opener", return_value=opener), patch.object(updates, "download") as download:
            self.assertIn("up to date", updates.update_game(client, Path("unused"), lambda _: None, lambda: None))
            with self.assertRaisesRegex(RuntimeError, 'not yet available'):
                updates.update_game(self.client(), Path("unused"), lambda _: None, lambda: None, before_install=MagicMock())
        download.assert_not_called()
        client.run.assert_not_called()

    def test_verified_update_backs_up_then_installs_without_uninstalling(self):
        self.verified_update()

    def test_committed_update_is_confirmed_when_installer_response_times_out(self):
        self.verified_update(timeout=True)

    def test_unattended_install_confirms_exact_bytes_after_android_unlocks(self):
        self.verified_update(timeout=True, mandatory=True)

    def test_unattended_install_refuses_mismatched_installed_bytes(self):
        self.verified_update(mandatory=True, mismatch=True)

    def test_installed_path_must_be_a_single_valid_base_apk(self):
        for listing in ('package:/data/app/one/base.apk\npackage:/data/app/one/split.apk',
                        'package:/data/app/one/other.apk', 'package:/data/app/one/base;echo.apk'):
            client = MagicMock()
            client.run_shell.return_value.stdout = listing
            with self.assertRaises((RuntimeError, ValueError)):
                updates.verify_installed_apk(client, None, lambda: None)
            client.run_shell.assert_called_once_with('pm path ' + updates.PACKAGE)

    def test_failed_install_keeps_backup_and_is_not_reported_as_updated(self):
        self.verified_update(timeout=True, committed=False)

    def test_android_can_publish_the_version_before_releasing_the_package(self):
        client = MagicMock()
        frozen = SimpleNamespace(stdout="Frozen packages:\n  package=com.supercell.clashofclans, refCounts=1\nLoaded volumes:")
        client.run_shell.side_effect = [frozen, frozen, SimpleNamespace(stdout="Loaded volumes:")]
        report, cancel = MagicMock(), MagicMock()
        with patch.object(updates.time, 'sleep'):
            updates.wait_for_package(client, report, cancel)
        self.assertEqual(client.run_shell.call_count, 3)
        report.assert_called_once()
        client.run_shell.side_effect = [frozen, SimpleNamespace(stdout="")]
        with self.assertRaisesRegex(RuntimeError, 'locked'):
            updates.wait_for_package(client, report, cancel, timeout=0)
        with self.assertRaisesRegex(RuntimeError, 'did not confirm'):
            updates.wait_for_package(client, report, cancel)
        with self.assertRaisesRegex(RuntimeError, 'Stop'):
            updates.wait_for_package(client, report, MagicMock(side_effect=RuntimeError('Stop')))

    def verified_update(self, timeout=False, committed=True, mandatory=False, mismatch=False):
        client = self.client()
        digest = hashlib.sha256(b"other-apk" if mismatch else b"new-apk").hexdigest()
        check = MagicMock()
        client.run_shell.side_effect = [SimpleNamespace(stdout="package:/data/app/trusted/base.apk\n"),
            SimpleNamespace(stdout="versionCode=1 versionName=1.0\n"),
            SimpleNamespace(stdout="Loaded volumes:"),
            SimpleNamespace(stdout="versionCode=2 versionName=2.0\n" if committed else
                            "versionCode=1 versionName=1.0\n"),
            SimpleNamespace(stdout="package:/data/app/replaced/base.apk\n"),
            SimpleNamespace(stdout=f"{digest}  /data/app/replaced/base.apk\n")]
        calls = []
        def run(args, **kwargs):
            calls.append(args[0])
            if args[0] == "pull":
                Path(args[2]).write_bytes(b"old-apk")
            if args[0] == "install":
                self.assertEqual(check.call_count, int(mandatory))
                self.assertEqual(args[1:3], ["--no-streaming", "-r"])
                self.assertTrue((root / "game-update-backup/part-00.apk").exists())
                self.assertTrue(backup.called)
                if timeout:
                    raise TimeoutError("installer response timed out")
            return SimpleNamespace(stdout="Success", returncode=0)
        client.run.side_effect = run
        backup = MagicMock()
        def download(opener, destination, *args):
            destination.write_bytes(b"new-apk")
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "calibrated.yaml").write_text("unchanged")
            with patch.object(updates, "build_opener", return_value=self.opener()), \
                    patch.object(updates, "download", side_effect=download), \
                    patch.object(updates, "inspect_apk", return_value=(2, "2.0")), \
                    patch.object(updates, "signer", return_value={"a"}), \
                    patch.object(updates.shutil, "disk_usage", return_value=SimpleNamespace(free=10**10)), \
                    patch.dict("sys.modules", {"coc_bot.control.backups": SimpleNamespace(create_backup=backup)}):
                def install():
                    return updates.update_game(client, root, lambda _: None, lambda: None,
                                               before_install=check if mandatory else None)
                if mismatch:
                    with self.assertRaisesRegex(RuntimeError, "does not match"):
                        install()
                elif committed:
                    self.assertIn("Updated Clash to 2.0", install())
                else:
                    with self.assertRaises(TimeoutError):
                        install()
                if mandatory:
                    client.run_shell.assert_called_with('sha256sum /data/app/replaced/base.apk', timeout=120)
            self.assertEqual((root / "calibrated.yaml").read_text(), "unchanged")
        self.assertEqual(calls, ["pull", "pull", "install"])
