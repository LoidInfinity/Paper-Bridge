"""Package Link, explicit sources and notices, and one pinned upstream Syncthing release."""

import hashlib
import io
from zipfile import ZipFile

from pack import BASE, build_archive

SYNC_VERSION = "v2.2.0"
SYNC_ZIP = BASE / "vendor" / f"syncthing-windows-amd64-{SYNC_VERSION}.zip"
SYNC_ZIP_HASH = "b1d231de3656f3f0160f0cac88c6652da8e568827971a7b418b2c07de3184315"
SYNC_EXE_HASH = "e844a794eb7698dd2b9e315117cb3bdf90f79bdd8126badb77d6dd0e1a047ce8"
SYNC_EXE = "sync/syncthing.exe"
SYNC_NOTICE = f"""Syncthing {SYNC_VERSION} for Windows amd64

The original release files are distributed unchanged under sync/.
License: Mozilla Public License 2.0 (see sync/LICENSE.txt)
Contributors: sync/AUTHORS.txt
Project: https://syncthing.net/
Official release: https://github.com/syncthing/syncthing/releases/tag/{SYNC_VERSION}
Binary: https://github.com/syncthing/syncthing/releases/download/{SYNC_VERSION}/{SYNC_ZIP.name}
Source: https://github.com/syncthing/syncthing/tree/{SYNC_VERSION}
Source archive: https://github.com/syncthing/syncthing/archive/refs/tags/{SYNC_VERSION}.zip

For rebuilding, run fetch-sync.ps1 in the source directory.
SHA-256
{SYNC_ZIP_HASH}  {SYNC_ZIP.name}
{SYNC_EXE_HASH}  {SYNC_EXE}
"""
SOURCES = (
    "link_core.py",
    "link_details.py",
    "link_view.py",
    "link_payload.py",
    "link_key.py",
    "link_wire.py",
    "link_sync.py",
    "link_desktop.py",
    "link_cli.py",
    "test_link_core.py",
    "test_link_details.py",
    "test_link_receipts.py",
    "test_link_payload.py",
    "test_link_key.py",
    "test_link_sync.py",
    "fetch-sync.ps1",
    "build-link.ps1",
    "pack_link.py",
    "link-requirements.txt",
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


def main():
    extras = syncthing_files()
    extras["licenses/Syncthing/UPSTREAM.txt"] = SYNC_NOTICE.encode("utf-8")
    build_archive(
        "PaperBridge-Link",
        ("LINK_GUIDE.txt",),
        SOURCES,
        extras=extras,
        extra_deps=("cryptography", "cffi", "pycparser"),
        extra_components=(f"Syncthing {SYNC_VERSION} (see Syncthing/UPSTREAM.txt)",),
    )


if __name__ == "__main__":
    main()
