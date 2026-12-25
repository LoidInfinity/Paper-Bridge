"""Offline portable update tests. All EXEs, papers and pairing files are inert fixtures."""

import hashlib
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from zipfile import ZipFile, ZipInfo

from updater import install as installer

APP = "PaperBridge"
LINK = "PaperBridge-Link"
OLD = "0.1.0-rc.2"
NEW = "0.1.0-rc.3"
PERSONAL = {
    "library/example/main.pdf": b"synthetic paper",
    "library/example/metadata.json": b"{}",
    "received/data.csv": b"id,value\n1,2\n",
    "settings.json": b"local preferences",
    "PBLink-example/queued.ask": b"private queue",
    "source/notes.txt": b"local additions",
}


def sha(contents):
    return hashlib.sha256(contents).hexdigest()


def package(version=NEW, product=APP, extras=None):
    exe = product + ".exe"
    guide = "LINK_GUIDE.txt" if product == LINK else "START_HERE.txt"
    data = {
        exe: f"{product} {version}".encode(),
        "README.md": version.encode(),
        "LICENSE": b"unchanged",
        guide: f"guide {version}".encode(),
        "source/version.py": f'VERSION = "{version}"\n'.encode(),
    }
    if product == LINK:
        data["sync/syncthing.exe"] = f"sync {version}".encode()
    data["SHA256.txt"] = f"{sha(data[exe])}  {exe}\n".encode()
    data.update(extras or {})
    manifest = {
        "format": 1,
        "product": product,
        "version": version,
        "files": {name: sha(content) for name, content in data.items()},
    }
    data["release.json"] = json.dumps(manifest).encode()
    return data


def snapshot(root):
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}


class PortableUpdateTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.archive = self.base / "update.zip"
        self.install_fixture()

    def install_fixture(self, product=APP, version=OLD):
        self.root = self.base / ("便携 程序 " + product)
        for name, content in (package(version, product) | PERSONAL).items():
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)

    def write_zip(self, entries):
        with ZipFile(self.archive, "w") as archive:
            for name, content in entries.items():
                archive.writestr(name, content)

    def apply(self, entries, verify, *, product=APP, version=NEW, digest=None):
        self.write_zip(entries)
        installer.apply_archive(
            self.root,
            self.archive,
            product,
            version,
            digest or sha(self.archive.read_bytes()),
            verify,
            current=OLD,
        )

    def rejected(self, entries, **kwargs):
        before = snapshot(self.root)
        check = Mock()
        with self.assertRaises((RuntimeError, ValueError, OSError)):
            self.apply(entries, check, **kwargs)
        check.assert_not_called()
        self.assertEqual(snapshot(self.root), before)

    def test_both_products_update_in_place_without_touching_user_files(self):
        for product in (APP, LINK):
            with self.subTest(product=product):
                if product == LINK:
                    self.install_fixture(product)
                new = package(product=product, extras={"source/new.py": b"new module"})
                check = Mock()
                self.apply(new, check, product=product)
                check.assert_called_once_with(self.root)
                self.assertEqual(snapshot(self.root), new | PERSONAL)
                self.assertFalse(list(self.root.glob(".pb-update*")))

    def test_accepts_nested_source_layout(self):
        new = package(
            extras={
                "source/tests/test_layout.py": b"test module",
                "source/tools/build.ps1": b"build script",
                "source/docs/START_HERE.txt": b"guide",
                "source/samples/offline-demo.csv": b"a,b\n1,2\n",
            }
        )
        check = Mock()
        self.apply(new, check)
        self.assertEqual(snapshot(self.root), new | PERSONAL)

    def test_failed_self_test_restores_previous_files_and_removes_new_ones(self):
        self.install_fixture(LINK)
        before = snapshot(self.root)
        new = package(product=LINK, extras={"source/new.py": b"new module"})

        def fail(root):
            self.assertEqual((root / "sync/syncthing.exe").read_bytes(), new["sync/syncthing.exe"])
            self.assertEqual((root / "PaperBridge-Link.exe").read_bytes(), new["PaperBridge-Link.exe"])
            self.assertEqual((root / "source/new.py").read_bytes(), b"new module")
            raise RuntimeError("failed smoke test")

        with self.assertRaises(RuntimeError):
            self.apply(new, fail, product=LINK)
        self.assertEqual(snapshot(self.root), before)
        self.assertFalse(list(self.root.glob(".pb-update*")))

    def test_interrupted_install_rolls_back_all_prior_replacements(self):
        replace = os.replace
        attempts = []

        def interrupted(source, target):
            if Path(target) == self.root / "PaperBridge.exe":
                attempts.append((self.root / "README.md").read_bytes())
                raise OSError("simulated file in use")
            replace(source, target)

        with patch("updater.install.os.replace", side_effect=interrupted):
            self.rejected(package(extras={"source/new.py": b"new module"}))
        self.assertEqual(attempts, [NEW.encode()])

    def test_refuses_to_overwrite_an_edited_or_unmanaged_file(self):
        self.rejected(package(extras={"source/notes.txt": b"release notes"}))
        (self.root / "README.md").write_bytes(b"user edits")
        self.rejected(package())

    def test_does_not_override_an_existing_update_lock(self):
        (self.root / ".pb-update.lock").write_bytes(b"other updater")
        self.rejected(package())

    def test_version_and_product_must_match_installation_and_requested_release(self):
        self.rejected(package(product=LINK))
        self.rejected(package(product=LINK), product=LINK)
        self.rejected(package("0.1.0-rc.4"))
        for version in (OLD, "0.1.0-rc.1", "0.1.0-rc.2+build.3"):
            with self.subTest(version=version):
                self.rejected(package(version), version=version)

    def test_verifies_archive_manifest_and_file_integrity_before_installing(self):
        self.rejected(package(), digest="0" * 64)
        self.rejected(package() | {"PaperBridge.exe": b"changed after packing"})
        self.rejected(package() | {"source/not_in_manifest.py": b"orphan"})
        self.rejected(package(extras={"SHA256.txt": b"0" * 64 + b"  PaperBridge.exe\n"}))
        missing = package()
        del missing["source/version.py"]
        self.rejected(missing)

    def test_excludes_unsafe_and_non_program_paths_even_with_valid_hashes(self):
        for path in (
            "../escaped.txt",
            r"source\..\escaped.txt",
            "source/../escaped.txt",
            "source/AUX.txt",
            "source/version.py:stream.py",
            "source/VERSION.py",
            "library/example/main.pdf",
            "settings.json",
            "sync/syncthing.exe",
        ):
            with self.subTest(path=path):
                self.rejected(package(extras={path: b"unwanted"}))
                self.assertFalse((self.base / "escaped.txt").exists())

    def test_rejects_zip_symlinks(self):
        name = "source/helper.py"
        entries = package(extras={name: b"../PaperBridge.exe"})
        link = ZipInfo(name)
        link.create_system = 3
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        entries[link] = entries.pop(name)
        self.rejected(entries)

    def test_never_writes_through_hard_links(self):
        existing = self.root / "README.md"
        elsewhere = self.base / "shared.txt"
        try:
            os.link(existing, elsewhere)
        except OSError:
            self.skipTest("Hard links unavailable on this volume")
        self.rejected(package())
        self.assertEqual(elsewhere.read_bytes(), OLD.encode())

    def test_helper_waits_checks_and_restarts_without_passing_update_command_again(self):
        # Use the real build number for the helper, even after the next release.
        next_version = f"{installer.version_key(installer.VERSION)[0] + 1}.0.0"
        self.install_fixture(APP, installer.VERSION)
        original = snapshot(self.root)
        new = package(next_version)
        exe = self.root / "PaperBridge.exe"
        with (
            patch.dict(os.environ, {"LOCALAPPDATA": str(self.base)}),
            patch("updater.install.sys.frozen", True, create=True),
            patch("updater.install.sys.executable", str(exe)),
            patch("updater.install._wait_for_exit") as wait,
            patch("updater.install.subprocess.Popen") as spawn,
            patch("updater.install.subprocess.run") as check,
            patch("ctypes.windll", create=True),
        ):
            for status in (1, 0):
                with self.subTest(self_test_exit=status):
                    work = installer.state_dir(APP) / f"work-0000000{status}"
                    work.mkdir(parents=True)
                    self.archive = work / "download.zip"
                    self.write_zip(new)
                    installer.launch_helper(
                        APP, next_version, self.archive, sha(self.archive.read_bytes())
                    )
                    args, options = spawn.call_args
                    helper = work / "update.exe"
                    self.assertEqual(args[0], [str(helper), "--apply-update"])
                    self.assertEqual(helper.read_bytes(), exe.read_bytes())
                    self.assertEqual(snapshot(self.root), original)
                    os.environ[installer.CHILD_ENV] = options["env"][installer.CHILD_ENV]
                    check.return_value.returncode = status
                    with patch("updater.install.sys.executable", str(helper)):
                        self.assertEqual(installer.run_helper(APP), status)
                    wait.assert_called_with(os.getpid())
                    self.assertEqual(check.call_args.args[0], [str(exe), "--self-test"])
                    self.assertEqual(spawn.call_args.args[0], [str(exe)])
                    self.assertNotIn(installer.CHILD_ENV, spawn.call_args.kwargs["env"])
                    self.assertEqual(snapshot(self.root), original if status else new | PERSONAL)

    def test_cache_cleanup_limits_itself_to_old_downloads_in_its_own_folder(self):
        with patch.dict(os.environ, {"LOCALAPPDATA": str(self.base)}):
            base = installer.state_dir(APP)
            old, recent, other = (base / name for name in ("work-abc12345", "work-abc12346", "other"))
            for folder in (old, recent, other):
                folder.mkdir(parents=True)
                (folder / "package.zip").write_bytes(b"cached")
                (folder / "notes.txt").write_bytes(b"keep")
            now = recent.stat().st_mtime
            for path in (old, other):
                os.utime(path, (now - 86400, now - 86400))
            installer.cleanup(APP, now=now)
            self.assertEqual(snapshot(old), {"notes.txt": b"keep"})
            for path in (recent, other):
                self.assertEqual(snapshot(path), {"notes.txt": b"keep", "package.zip": b"cached"})
