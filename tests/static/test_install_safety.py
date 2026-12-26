from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

from build_release_package import build_release_artifacts  # noqa: E402
from compare_release_artifacts import compare_release_directories  # noqa: E402
from install_skill import (  # noqa: E402
    SKILL_NAME, InstallError, download_release_assets, install_from_assets, validate_file_record,
)


class InstallSafetyTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.assets = root / "assets"
        self.home = root / "codex"
        self.skills = self.home / "skills"
        self.target = self.skills / SKILL_NAME
        self.built = build_release_artifacts(ROOT, self.assets, "b" * 40, verify_source=False)
        self.manifest = Path(self.built["manifest"])

    def install(self, **kwargs):
        return install_from_assets(self.assets, self.home, **kwargs)

    def test_remote_download_authenticates_every_asset_before_use(self):
        with patch("subprocess.run") as run:
            tag = "v" + self.built["version"]
            download_release_assets("example/repo", tag, self.assets)
            commands = [call.args[0] for call in run.call_args_list]
            self.assertEqual(["gh", "release", "download"], commands[0][:3])
            self.assertEqual(7, len(commands))
            self.assertEqual(set(self.assets.iterdir()), {Path(cmd[3]) for cmd in commands[1:]})
            for command in commands[1:]:
                self.assertEqual(["gh", "attestation", "verify"], command[:3])
                self.assertIn("refs/tags/" + tag, command)
                self.assertIn("example/repo/.github/workflows/validate.yml", command)
            run.side_effect = [None, subprocess.CalledProcessError(1, "verify")]
            with self.assertRaisesRegex(InstallError, "attestation verification"):
                download_release_assets("example/repo", tag, self.assets)

    def test_asset_publish_failure_restores_previous_build(self):
        original = {f.name: f.read_bytes() for f in self.assets.iterdir()}
        replace = os.replace

        def fail_publication(source, destination):
            if Path(destination) == self.assets and not Path(source).name.endswith(".previous"):
                raise OSError("busy")
            return replace(source, destination)

        with patch("os.replace", side_effect=fail_publication):
            with self.assertRaisesRegex(OSError, "busy"):
                build_release_artifacts(ROOT, self.assets, "c" * 40, verify_source=False)
        self.assertEqual(original, {f.name: f.read_bytes() for f in self.assets.iterdir()})

    def test_repeat_verifies_integrity_without_replacing_identical_install(self):
        self.install()
        original = (self.target / "SKILL.md").stat().st_ino
        result = self.install()
        self.assertEqual("unchanged", result["mode"])
        self.assertIsNone(result["backup"])
        self.assertEqual([self.target], list(self.skills.iterdir()))
        self.assertEqual(original, (self.target / "SKILL.md").stat().st_ino)
        Path(self.built["archive"]).write_bytes(b"damaged")
        with self.assertRaises(InstallError):
            self.install()

    def test_local_edits_are_preserved_even_when_version_is_equal(self):
        self.install()
        (self.target / "SKILL.md").write_text("Locally edited")
        result = self.install()
        self.assertEqual("installed", result["mode"])
        self.assertEqual("Locally edited", (Path(result["backup"]) / "SKILL.md").read_text())
        self.assertEqual("unchanged", self.install()["mode"])
        self.assertEqual(1, len(list(self.skills.glob(".beh-backup-*"))))

    def test_competing_installer_is_rejected_without_cleaning_its_work(self):
        self.skills.mkdir(parents=True)
        guard = self.skills / ".beh-install.lock"
        guard.mkdir()
        with self.assertRaisesRegex(InstallError, "in progress"):
            self.install()
        self.assertEqual([guard], list(self.skills.iterdir()))

    def test_rollback_never_deletes_newly_occupied_destination(self):
        self.target.mkdir(parents=True)
        (self.target / "old").write_text("previous")
        replace = os.replace

        def occupy_after_backup(src, dst):
            if Path(dst) == self.target and ".beh-stage-" in str(src):
                self.target.mkdir()
                (self.target / "new").write_text("concurrent")
                raise OSError("conflict")
            return replace(src, dst)

        with patch("os.replace", side_effect=occupy_after_backup):
            with self.assertRaisesRegex(InstallError, "backup"):
                self.install()
        self.assertEqual("concurrent", (self.target / "new").read_text())
        backup, = self.skills.glob(".beh-backup-*")
        self.assertEqual("previous", (backup / "old").read_text())
        self.assertFalse(list(self.skills.glob(".beh-stage-*")))

    def test_dry_run_and_real_install_reject_the_same_invalid_target(self):
        self.skills.mkdir(parents=True)
        self.target.write_text("protected")
        for dry in (True, False):
            with self.subTest(dry=dry), self.assertRaises(InstallError):
                self.install(dry_run=dry)
        self.assertEqual("protected", self.target.read_text())

    def test_manifest_path_aliases_and_invalid_sizes(self):
        for name in ("./item", "a//b", "a/./b", "a/b/", "name?.md", "tabs\there"):
            with self.subTest(name=name), self.assertRaises(InstallError):
                validate_file_record({"path": name, "sha256": "0" * 64, "size": 1})
        with self.assertRaises(InstallError):
            validate_file_record({"path": "ok", "sha256": "0" * 64, "size": True})

    def test_malformed_and_duplicate_fields_are_rejected_before_install(self):
        original = self.manifest.read_text()
        for record in ({"package.files": None}, {"source_commit": "unknown"},
                       {"package.file_count": 7.0}, {"schema_version": 2.0}):
            obj = json.loads(original)
            for key, value in record.items():
                if key.startswith("package."):
                    obj["package"][key.split(".")[1]] = value
                else:
                    obj[key] = value
            self.manifest.write_text(json.dumps(obj))
            with self.subTest(record=record), self.assertRaises(InstallError):
                self.install()
            self.assertFalse(self.home.exists())
        self.manifest.write_text(original.replace('  "schema_version"', '  "schema_version": 1, "schema_version"'))
        with self.assertRaises(InstallError):
            self.install()

    def test_dry_run_rejects_links_in_assets_and_destination(self):
        real = self.home.parent / "real"
        real.mkdir()
        self.home.mkdir()
        try:
            self.skills.symlink_to(real, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"Links unavailable on platform: {exc}")
        with self.assertRaises(InstallError):
            self.install(dry_run=True)
        self.skills.unlink()
        installer = self.assets / "install.sh"
        installer.rename(real / installer.name)
        installer.symlink_to(real / installer.name)
        with self.assertRaises(InstallError):
            self.install(dry_run=True)
        self.assertFalse(self.skills.exists())

    def test_package_inputs_and_comparisons_reject_leftovers(self):
        (self.assets / "stale").mkdir()
        with self.assertRaises(ValueError):
            compare_release_directories(ROOT, self.assets, self.assets)
        with self.assertRaises(ValueError):
            build_release_artifacts(ROOT, self.assets, "b" * 40, verify_source=False)
        self.assertTrue((self.assets / "stale").is_dir())

    def test_package_build_preserves_existing_assets_on_failure(self):
        originals = {f.name: f.read_bytes() for f in self.assets.iterdir()}
        with patch("zipfile.ZipFile.writestr", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                build_release_artifacts(ROOT, self.assets, "b" * 40, verify_source=False)
        self.assertEqual(originals, {f.name: f.read_bytes() for f in self.assets.iterdir()})

    def test_packaging_refuses_linked_output_assets_without_touching_target(self):
        victim = self.home.parent / "unrelated"
        victim.write_text("unchanged")
        item = self.assets / "install.sh"
        item.unlink()
        try:
            item.symlink_to(victim)
        except OSError as exc:
            self.skipTest(f"Links unavailable on platform: {exc}")
        with self.assertRaises(ValueError):
            build_release_artifacts(ROOT, self.assets, "b" * 40, verify_source=False)
        self.assertEqual("unchanged", victim.read_text())


if __name__ == "__main__":
    unittest.main()
