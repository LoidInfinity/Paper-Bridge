"""Apply a verified PaperBridge portable release without replacing user directories."""

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from zipfile import ZipFile

from updater.updates import UpdateError, version_key
from version import VERSION

PRODUCTS = {"PaperBridge": "START_HERE.txt", "PaperBridge-Link": "LINK_GUIDE.txt"}
MAX_EXPANDED = 384 * 1024 * 1024
MANIFEST = "release.json"
CHILD_ENV = "PAPERBRIDGE_UPDATE"
CACHE_NAME = re.compile(r"work-[a-z0-9_]{8}")


def state_dir(product):
    if product not in PRODUCTS:
        raise UpdateError("未知的应用。")
    return Path(os.environ["LOCALAPPDATA"]) / "PaperBridgeUpdates" / product


def log(product, message):
    try:
        base = state_dir(product)
        base.mkdir(parents=True, exist_ok=True)
        path = base / "update.log"
        if path.exists() and path.stat().st_size > 512 * 1024:
            path.replace(base / "update.previous.log")
        with path.open("a", encoding="utf-8") as f:
            f.write(f"{datetime.now().isoformat(timespec='seconds')} {VERSION} {message}\n")
    except (KeyError, OSError):
        pass


def _check(condition, message="更新包格式或内容与发布清单不符。"):
    if not condition:
        raise UpdateError(message)


def _hash(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _plain(path):
    return (
        not path.is_symlink()
        and not path.is_junction()
        and not (
            path.exists()
            and getattr(path.stat(), "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        )
    )


def _allowed(name, product):
    if not isinstance(name, str) or not name.isascii() or len(name) > 190:
        return False
    parts = name.split("/")
    for part in parts:
        if (
            not re.fullmatch(r"[A-Za-z0-9_@+-][A-Za-z0-9_@.+-]*", part)
            or part.endswith(".")
            or re.fullmatch(r"(?i:con|prn|aux|nul|com[0-9]|lpt[0-9])", part.split(".")[0])
        ):
            return False
    roots = {product + ".exe", "README.md", PRODUCTS[product], "LICENSE", "SHA256.txt", "self-test.cmd"}
    if product == "PaperBridge":
        roots.update({"sample.txt", "offline-demo.csv"})
    if len(parts) == 1:
        return name in roots
    if parts[0] == "source":
        return len(parts) in (2, 3) and (
            (len(parts) == 2 and parts[1] == "LICENSE")
            or name.endswith((".py", ".md", ".ps1", ".txt", ".csv"))
        )
    if parts[0] == "licenses":
        return not name.lower().endswith((".cmd", ".bat", ".exe", ".dll", ".ps1", ".com", ".lnk"))
    if parts[0] == "sync" and product == "PaperBridge-Link":
        return name in {
            "sync/syncthing.exe",
            "sync/LICENSE.txt",
            "sync/README.txt",
            "sync/AUTHORS.txt",
            "sync/metadata/release.sig",
        } or name.startswith("sync/etc/")
    return False


def _manifest(raw, product, version):
    _check(len(raw) < 256 * 1024 and product in PRODUCTS)
    data = json.loads(raw.decode("utf-8"))
    _check(isinstance(data, dict) and type(data.get("format")) is int and data["format"] == 1)
    _check(
        data.get("product") == product and data.get("version") == version,
        "产品或版本不匹配，已取消更新。",
    )
    files = data.get("files")
    _check(isinstance(files, dict) and 0 < len(files) <= 1024)
    needed = {
        product + ".exe",
        "SHA256.txt",
        "source/version.py",
        "README.md",
        "LICENSE",
        PRODUCTS[product],
    }
    if product == "PaperBridge-Link":
        needed.add("sync/syncthing.exe")
    _check(needed <= files.keys() and len({p.casefold() for p in files}) == len(files))
    for name, digest in files.items():
        _check(
            _allowed(name, product) and isinstance(digest, str) and re.fullmatch("[a-f0-9]{64}", digest)
        )
    return files


def _target(root, name):
    path = root
    for part in name.split("/"):
        path = path / part
        _check(_plain(path), "程序目录含链接或重定向，已停止更新。")
    _check(path.resolve().is_relative_to(root))
    if path.exists():
        _check(path.is_file() and path.stat().st_nlink == 1, "同名路径不是独立的普通文件。")
    return path


def _unpack(archive, stage, product, version, digest):
    with archive.open("rb") as stream:
        _check(hashlib.file_digest(stream, "sha256").hexdigest() == digest, "更新包 SHA-256 不匹配。")
        stream.seek(0)
        with ZipFile(stream) as z:
            members = z.infolist()
            _check(0 < len(members) <= 1025 and sum(i.file_size for i in members) <= MAX_EXPANDED)
            _check(len(set(z.namelist())) == len(members) and MANIFEST in z.namelist())
            for i in members:
                _check(i.orig_filename == i.filename and not i.is_dir() and not i.flag_bits & 1)
                _check(stat.S_IFMT(i.external_attr >> 16) in (0, stat.S_IFREG))
            _check(z.getinfo(MANIFEST).file_size < 256 * 1024)
            raw = z.read(MANIFEST)
            files = _manifest(raw, product, version)
            _check(set(z.namelist()) == set(files) | {MANIFEST})
            for name, expected in files.items():
                dst = stage / name
                dst.parent.mkdir(parents=True, exist_ok=True)
                with z.open(name) as src, dst.open("xb") as out:
                    shutil.copyfileobj(src, out, length=256 * 1024)
                _check(_hash(dst) == expected)
            exe = product + ".exe"
            _check((stage / "SHA256.txt").stat().st_size < 512)
            _check((stage / "SHA256.txt").read_text("ascii").split() == [files[exe], exe])
            (stage / MANIFEST).write_bytes(raw)
    return files


def _replace(source, target):
    # Windows may keep the old PyInstaller bootloader mapped briefly after its child exits.
    until = time.monotonic() + 12
    while True:
        try:
            os.replace(source, target)
            return
        except PermissionError:
            if time.monotonic() >= until:
                raise
            time.sleep(0.25)


@contextmanager
def _lock(root):
    path = root / ".pb-update.lock"
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_TEMPORARY", 0)
    try:
        fd = os.open(path, flags, 0o600)
    except FileExistsError:
        raise UpdateError("另一次更新尚未结束。") from None
    try:
        yield
    finally:
        os.close(fd)
        if not hasattr(os, "O_TEMPORARY"):
            path.unlink(missing_ok=True)


def apply_archive(root, archive, product, version, digest, verify, *, current=VERSION):
    """Stage and validate everything. Only replace package-owned, unmodified files."""
    root = root.resolve(strict=True)
    _check(product in PRODUCTS and version_key(version) > version_key(current), "不允许重复安装或降级。")
    with _lock(root):
        installed = _target(root, MANIFEST)
        _check(
            installed.is_file() and installed.stat().st_size < 256 * 1024, "请完整解压便携包后再更新。"
        )
        old = _manifest(installed.read_bytes(), product, current)
        job = Path(tempfile.mkdtemp(prefix=".pb-update-", dir=root))
        stage, backup = job / "new", job / "backup"
        changed = []
        keep = False
        try:
            new = _unpack(archive, stage, product, version, digest)
            exe = product + ".exe"
            order = sorted(set(new) - {exe}) + [exe, MANIFEST]
            plan = []
            for name in order:
                target = _target(root, name)
                if target.exists():
                    if name != MANIFEST:
                        actual = _hash(target)
                        if actual == new[name]:
                            continue
                        _check(
                            old.get(name) == actual, f"本地文件 {name} 已修改，请保存副本后手动升级。"
                        )
                    saved = backup / name
                    saved.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(target, saved)
                else:
                    saved = None
                plan.append((name, target, saved))
            for name, target, saved in plan:
                target.parent.mkdir(parents=True, exist_ok=True)
                _check(_target(root, name) == target)
                _check(
                    (_hash(target) == _hash(saved)) if saved else not target.exists(),
                    "程序文件在更新期间发生变动，已取消更新。",
                )
                _replace(stage / name, target)
                changed.append((target, saved))
            verify(root)
        except Exception:
            for target, saved in reversed(changed):
                try:
                    if saved:
                        _replace(saved, target)
                    else:
                        target.unlink(missing_ok=True)
                except OSError:
                    keep = True
            if keep:
                raise UpdateError(f"未能完全回退，请保留程序目录中的 {job.name} 并手动恢复。") from None
            raise
        finally:
            if not keep:
                shutil.rmtree(job, ignore_errors=True)


def _child_env():
    env = os.environ.copy()
    env.pop(CHILD_ENV, None)
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    return env


def _installed(root, product):
    manifest = _target(root, MANIFEST)
    _check(
        manifest.is_file() and manifest.stat().st_size < 256 * 1024,
        "请完整解压便携包，在可写目录中更新。",
    )
    files = _manifest(manifest.read_bytes(), product, VERSION)
    exe = _target(root, product + ".exe")
    _check(_hash(exe) == files[exe.name], "当前程序与原始清单不一致，请重新完整解压。")
    return exe


def launch_helper(product, version, archive, digest):
    _check(getattr(sys, "frozen", False), "源码模式请通过 Git 更新。")
    exe = Path(sys.executable).resolve()
    work = archive.parent.resolve()
    _check(work.parent == state_dir(product).resolve() and CACHE_NAME.fullmatch(work.name))
    _check(exe == _installed(exe.parent, product))
    _check(version_key(version) > version_key(VERSION) and _hash(archive) == digest)
    with _lock(exe.parent):
        pass
    archive.replace(work / "package.zip")
    helper = work / "update.exe"
    shutil.copyfile(exe, helper)
    env = _child_env()
    env[CHILD_ENV] = json.dumps([os.getpid(), str(exe.parent), version, digest])
    subprocess.Popen([str(helper), "--apply-update"], cwd=work, env=env, close_fds=True)


def _wait_for_exit(pid):
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel.OpenProcess(0x00100000, False, pid)
    if not handle:
        _check(ctypes.get_last_error() == 87, "无法确认原程序已经退出。")
        return
    try:
        _check(kernel.WaitForSingleObject(handle, 60000) == 0, "原程序尚未退出。")
    finally:
        kernel.CloseHandle(handle)


def _verify(root, product, version):
    env = _child_env()
    env["PAPERBRIDGE_EXPECT_VERSION"] = version
    result = subprocess.run(
        [str(root / (product + ".exe")), "--self-test"],
        cwd=root,
        env=env,
        timeout=120,
        check=False,
    )
    _check(result.returncode == 0, "新版本离线自检未通过。")


def run_helper(product):
    """Only the copied, currently installed app can act as its own local helper."""
    helper = Path(sys.executable).resolve()
    work = helper.parent
    if not (
        getattr(sys, "frozen", False)
        and helper.name == "update.exe"
        and os.environ.get(CHILD_ENV)
        and work.parent == state_dir(product).resolve()
        and CACHE_NAME.fullmatch(work.name)
    ):
        return 2
    exe = None
    restart = False
    try:
        pid, folder, version, digest = json.loads(os.environ.pop(CHILD_ENV))
        root = Path(folder).resolve(strict=True)
        exe = _installed(root, product)
        _check(_hash(helper) == _hash(exe))
        _wait_for_exit(pid)
        restart = True
        log(product, f"开始安装 {version}")
        apply_archive(
            root,
            work / "package.zip",
            product,
            version,
            digest,
            lambda path: _verify(path, product, version),
        )
        log(product, f"已安装并通过自检 {version}")
        outcome = "更新成功，已通过离线自检。"
        rc = 0
    except Exception as e:
        error = str(e) if isinstance(e, UpdateError) else "请检查磁盘空间、目录权限和文件占用。"
        outcome = "更新未完成。" + error
        log(product, f"{outcome} ({type(e).__name__})")
        rc = 1
    try:
        (work / "package.zip").unlink(missing_ok=True)
    except OSError:
        pass
    if restart and exe is not None:
        try:
            env = _child_env()
            env["PAPERBRIDGE_UPDATE_RESULT"] = outcome
            if rc != 0:
                _check(_hash(exe) == _hash(helper), "无法核对旧版本。")
            subprocess.Popen([str(exe)], cwd=exe.parent, env=env, close_fds=True)
            return rc
        except (OSError, UpdateError):
            outcome += " 请手动启动程序。"
    import ctypes

    ctypes.windll.user32.MessageBoxW(None, outcome, "PaperBridge 更新", 0x30)
    return 1


def cleanup(product, now=None):
    """Remove only recognised abandoned downloads and helper copies, never an install directory."""
    base = state_dir(product)
    now = time.time() if now is None else now
    if not base.is_dir() or not _plain(base):
        return
    for folder in base.glob("work-*"):
        try:
            if (
                CACHE_NAME.fullmatch(folder.name)
                and _plain(folder)
                and folder.is_dir()
                and now - folder.stat().st_mtime > 6 * 3600
            ):
                for file in folder.iterdir():
                    if (
                        _plain(file)
                        and file.is_file()
                        and (
                            file.name in {"package.zip", "update.exe"}
                            or (
                                file.name.startswith(product + "-")
                                and file.name.endswith((".zip", ".part", ".sha256"))
                            )
                        )
                    ):
                        file.unlink()
                folder.rmdir()
        except OSError:
            pass
