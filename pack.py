"""Build portable Windows archives from explicit source and component allowlists."""

import hashlib
import json
import sys
import tempfile
from importlib.metadata import PackageNotFoundError, distribution
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

from version import VERSION

BASE = Path(__file__).resolve().parent
CORE = (
    "version.py",
    "updates.py",
    "update_install.py",
    "update_ui.py",
    "test_updates.py",
    "test_update_install.py",
    "test_update_ui.py",
    "paperbridge.py",
    "sources.py",
    "attachments.py",
    "pacing.py",
    "screening.py",
    "requirements.txt",
    "pack.py",
)
REQUIRED = (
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


def licenses(z, extra_deps, extra_components):
    components = [
        "Build environment and runtime components",
        "PaperBridge " + VERSION,
        "Python " + sys.version.split()[0],
        *extra_components,
    ]
    for name in REQUIRED + extra_deps + OPTIONAL:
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
                tag in rel.lower() for tag in ("license", "licence", "copyright", "copying", "notice")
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


def build_archive(name, docs, sources, *, extras=None, extra_deps=(), extra_components=()):
    exe = BASE / "release" / (name + ".exe")
    dest = BASE / f"{name}-{VERSION}-Windows-x64.zip"
    shared = ("LICENSE", "README.md", *docs)
    files = {exe.name: exe}
    files.update({doc: BASE / doc for doc in shared})
    files.update({"source/" + f: BASE / f for f in CORE + sources + shared})
    for p in files.values():
        if p.is_symlink() or not p.is_file() or p.resolve() != p:
            raise ValueError(f"Missing or redirected build input: {p.name}")
    binary_hash = hashlib.sha256(exe.read_bytes()).hexdigest()
    extra_files = dict(extras or {})
    extra_files["self-test.cmd"] = self_test(name)
    extra_files["SHA256.txt"] = f"{binary_hash}  {exe.name}\n".encode("ascii")

    with tempfile.TemporaryDirectory(dir=BASE) as temp:
        archive = Path(temp) / dest.name
        with ZipFile(archive, "w", compression=ZIP_DEFLATED) as z:
            for key, path in files.items():
                z.write(path, key)
            for key, data in extra_files.items():
                z.writestr(key, data)
            licenses(z, extra_deps, extra_components)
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
                or hashlib.sha256(z.read(exe.name)).hexdigest() != binary_hash
                or any(z.read(key) != data for key, data in extra_files.items())
            ):
                raise ValueError("Archive integrity check failed")
            for part in extra_deps:
                if not any(n.startswith("licenses/" + part + "/") for n in names):
                    raise ValueError(f"Missing notices for {part}")
        digest = hashlib.sha256(archive.read_bytes()).hexdigest()
        checksum = archive.with_suffix(".zip.sha256")
        checksum.write_text(f"{digest}  {dest.name}\n", encoding="ascii", newline="\n")
        archive.replace(dest)
        checksum.replace(dest.with_suffix(".zip.sha256"))
    print(len(names), dest, dest.stat().st_size, digest)


if __name__ == "__main__":
    build_archive(
        "PaperBridge",
        ("sample.txt", "offline-demo.csv", "START_HERE.txt"),
        ("desktop.py", "test_upgrade.py", "test_screening.py", "test_paperbridge.py", "build.ps1"),
    )
