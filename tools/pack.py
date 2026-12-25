"""Build the portable Windows package from one executable and an explicit source allowlist."""

import hashlib
import io
import json
import sys
import tempfile
from importlib.metadata import PackageNotFoundError, distribution
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from version import VERSION

BASE = ROOT
SYNC_VERSION = "v2.2.0"
SYNC_ZIP = BASE / "vendor" / f"syncthing-windows-amd64-{SYNC_VERSION}.zip"
SYNC_ZIP_HASH = "b1d231de3656f3f0160f0cac88c6652da8e568827971a7b418b2c07de3184315"
SYNC_EXE_HASH = "e844a794eb7698dd2b9e315117cb3bdf90f79bdd8126badb77d6dd0e1a047ce8"
SYNC_EXE = "sync/syncthing.exe"
SYNC_NOTICE = f"""Syncthing {SYNC_VERSION} for Windows amd64

PaperBridge embeds the unmodified syncthing.exe.
License: Mozilla Public License 2.0 (see LICENSE.txt)
Contributors: AUTHORS.txt
Project: https://syncthing.net/
Official release: https://github.com/syncthing/syncthing/releases/tag/{SYNC_VERSION}
Binary: https://github.com/syncthing/syncthing/releases/download/{SYNC_VERSION}/{SYNC_ZIP.name}
Source: https://github.com/syncthing/syncthing/tree/{SYNC_VERSION}
Source archive: https://github.com/syncthing/syncthing/archive/refs/tags/{SYNC_VERSION}.zip

For rebuilding, run tools\\fetch-sync.ps1 from the source directory.
SHA-256
{SYNC_ZIP_HASH}  {SYNC_ZIP.name}
{SYNC_EXE_HASH}  {SYNC_EXE}
"""
SOURCES = (
    "README.md",
    "LICENSE",
    "desktop.py",
    "link_cli.py",
    "paperbridge.py",
    "version.py",
    "acquisition/__init__.py",
    "acquisition/attachments.py",
    "acquisition/browser_fallback.py",
    "acquisition/collector.py",
    "acquisition/pacing.py",
    "acquisition/paper_versions.py",
    "acquisition/pdf_identity.py",
    "acquisition/screening.py",
    "acquisition/sources.py",
    "bridge/__init__.py",
    "bridge/cli.py",
    "bridge/connections.py",
    "bridge/core.py",
    "bridge/details.py",
    "bridge/key.py",
    "bridge/payload.py",
    "bridge/sync.py",
    "bridge/view.py",
    "bridge/wire.py",
    "ui/__init__.py",
    "ui/desktop.py",
    "ui/handoff.py",
    "ui/link_desktop.py",
    "ui/log_panel.py",
    "ui/unified.py",
    "ui/update_ui.py",
    "safety/__init__.py",
    "safety/diagnostics.py",
    "safety/inbound.py",
    "safety/quarantine.py",
    "updater/__init__.py",
    "updater/install.py",
    "updater/updates.py",
    "tests/__init__.py",
    "tests/test_browser_fallback.py",
    "tests/test_campus_sync.py",
    "tests/test_diagnostics.py",
    "tests/test_handoff.py",
    "tests/test_inbound.py",
    "tests/test_layout.py",
    "tests/test_link_connections.py",
    "tests/test_link_core.py",
    "tests/test_link_details.py",
    "tests/test_link_key.py",
    "tests/test_link_payload.py",
    "tests/test_link_receipts.py",
    "tests/test_link_sync.py",
    "tests/test_paper_versions.py",
    "tests/test_paperbridge.py",
    "tests/test_quarantine.py",
    "tests/test_rc4_identity.py",
    "tests/test_rc4_recheck.py",
    "tests/test_rc4_status.py",
    "tests/test_screening.py",
    "tests/test_security_flow.py",
    "tests/test_unified.py",
    "tests/test_update_install.py",
    "tests/test_update_ui.py",
    "tests/test_updates.py",
    "tests/test_upgrade.py",
    "tools/__init__.py",
    "tools/build.ps1",
    "tools/fetch-sync.ps1",
    "tools/pack.py",
    "tools/release_check.py",
    "docs/START_HERE.txt",
    "docs/LINK_GUIDE.txt",
    "docs/AGENT_GUIDE.md",
    "docs/DEVELOPMENT.md",
    "samples/sample.txt",
    "samples/offline-demo.csv",
    "requirements.txt",
)
REQUIRED = (
    "cryptography",
    "cffi",
    "pycparser",
    "openpyxl",
    "et_xmlfile",
    "beautifulsoup4",
    "soupsieve",
    "requests",
    "PyInstaller",
    "pypdfium2",
    "urllib3",
    "charset-normalizer",
    "certifi",
    "idna",
    "websocket-client",
)
OPTIONAL = (
    "typing-extensions",
    "PySocks",
    "h2",
    "hpack",
    "hyperframe",
    "brotli",
    "zstandard",
    "html5lib",
    "six",
    "webencodings",
    "pyinstaller-hooks-contrib",
    "altgraph",
    "packaging",
    "pefile",
    "pywin32-ctypes",
)


def syncthing_files():
    """Check the exact bytes before opening the ZIP. Never read an unpacked sync directory."""
    if not SYNC_ZIP.is_file() or SYNC_ZIP.resolve() != SYNC_ZIP:
        raise ValueError(f"Missing or redirected Syncthing release: {SYNC_ZIP.name}")
    data = SYNC_ZIP.read_bytes()
    if hashlib.sha256(data).hexdigest() != SYNC_ZIP_HASH:
        raise ValueError("Unexpected Syncthing release SHA-256")
    files = {}
    with ZipFile(io.BytesIO(data)) as source:
        for member in source.infolist():
            if member.is_dir():
                continue
            root, _, rel = member.filename.partition("/")
            if (
                root != SYNC_ZIP.stem
                or "\\" in rel
                or ":" in rel
                or any(p in ("", ".", "..") for p in rel.split("/"))
                or "sync/" + rel in files
            ):
                raise ValueError("Unexpected path in Syncthing release")
            files["sync/" + rel] = source.read(member)
    if hashlib.sha256(files[SYNC_EXE]).hexdigest() != SYNC_EXE_HASH:
        raise ValueError("Unexpected Syncthing binary SHA-256")
    return files


def licenses(z):
    components = [
        "Build environment and runtime components",
        "PaperBridge " + VERSION,
        "Python " + sys.version.split()[0],
        f"Syncthing {SYNC_VERSION} (see Syncthing/UPSTREAM.txt)",
    ]
    for name in REQUIRED + OPTIONAL:
        try:
            dist = distribution(name)
        except PackageNotFoundError:
            if name not in OPTIONAL:
                raise
            continue
        components.append(name + " " + dist.version)
        for f in dist.files or ():
            _, marker, rel = f.as_posix().partition(".dist-info/")
            if not marker or f.is_absolute() or ".." in f.parts or ":" in rel:
                continue
            if not any(
                tag in rel.lower()
                for tag in ("license", "licence", "copyright", "copying", "notice")
            ):
                continue
            path = Path(dist.locate_file(f))
            if path.is_file() and not path.is_symlink():
                z.write(path, "licenses/" + name + "/" + rel)
    z.writestr("licenses/components.txt", "\n".join(components) + "\n")
    for name in ("LICENSE.txt", "tcl/tk8.6/license.terms", "tcl/tcl8.6/license.terms"):
        path = Path(sys.base_prefix) / name
        if path.is_file():
            z.write(path, "licenses/Python/" + name)


def self_test(exe):
    return (
        "@echo off\r\nsetlocal\r\n"
        f'"%~dp0{exe}.exe" --self-test\r\n'
        'set "rc=%errorlevel%"\r\n'
        f'if "%rc%"=="0" (echo PASS - {exe} offline check) else (echo FAIL - exit code %rc%)\r\n'
        'if /i not "%~1"=="--quiet" pause\r\n'
        "exit /b %rc%\r\n"
    ).encode("ascii")


def build_archive(name, extras):
    exe = BASE / "release" / "PaperBridge.exe"
    entry = name + ".exe"
    dest = BASE / f"{name}-{VERSION}-Windows-x64.zip"
    docs = {
        "LICENSE": "LICENSE",
        "README.md": "README.md",
        "START_HERE.txt": "docs/START_HERE.txt",
        "sample.txt": "samples/sample.txt",
        "offline-demo.csv": "samples/offline-demo.csv",
    }
    files = {entry: exe}
    files.update({doc: BASE / path for doc, path in docs.items()})
    files.update({"source/" + f: BASE / f for f in SOURCES})
    for p in files.values():
        if p.is_symlink() or not p.is_file() or p.resolve() != p:
            raise ValueError(f"Missing or redirected build input: {p.name}")
    binary_hash = hashlib.sha256(exe.read_bytes()).hexdigest()
    extra_files = dict(extras)
    # The outer README sits one level above the complete source tree.
    extra_files["README.md"] = files.pop("README.md").read_bytes().replace(
        b"](docs/", b"](source/docs/"
    )
    extra_files["self-test.cmd"] = self_test(name)
    extra_files["SHA256.txt"] = f"{binary_hash}  {entry}\n".encode("ascii")

    with tempfile.TemporaryDirectory(dir=BASE) as temp:
        archive = Path(temp) / dest.name
        with ZipFile(archive, "w", compression=ZIP_DEFLATED) as z:
            for key, path in files.items():
                z.write(path, key)
            for key, data in extra_files.items():
                z.writestr(key, data)
            licenses(z)
        with ZipFile(archive, "a", compression=ZIP_DEFLATED) as z:
            manifest = {
                "format": 1,
                "product": name,
                "version": VERSION,
                "files": {key: hashlib.sha256(z.read(key)).hexdigest() for key in z.namelist()},
            }
            extra_files["release.json"] = json.dumps(manifest, sort_keys=True).encode("utf-8")
            z.writestr("release.json", extra_files["release.json"])
        with ZipFile(archive) as z:
            names = z.namelist()
            expected = set(files) | set(extra_files)
            actual = {n for n in names if not n.startswith("licenses/")}
            if len(set(names)) != len(names) or actual != {
                n for n in expected if not n.startswith("licenses/")
            }:
                raise ValueError("Unexpected package contents")
            if (
                z.testzip()
                or hashlib.sha256(z.read(entry)).hexdigest() != binary_hash
                or any(z.read(key) != data for key, data in extra_files.items())
            ):
                raise ValueError("Archive integrity check failed")
            for part in ("cryptography", "cffi", "pycparser", "Syncthing"):
                if not any(n.startswith("licenses/" + part + "/") for n in names):
                    raise ValueError(f"Missing notices for {part}")
        digest = hashlib.sha256(archive.read_bytes()).hexdigest()
        checksum = archive.with_suffix(".zip.sha256")
        checksum.write_text(f"{digest}  {dest.name}\n", encoding="ascii", newline="\n")
        archive.replace(dest)
        checksum.replace(dest.with_suffix(".zip.sha256"))
    print(len(names), dest, dest.stat().st_size, digest)


def main():
    sync = syncthing_files()
    notices = {
        "licenses/Syncthing/UPSTREAM.txt": SYNC_NOTICE.encode("utf-8"),
        **{
            "licenses/Syncthing/" + name: sync["sync/" + name]
            for name in ("LICENSE.txt", "AUTHORS.txt", "README.txt")
        },
    }
    build_archive("PaperBridge", notices)


if __name__ == "__main__":
    main()
