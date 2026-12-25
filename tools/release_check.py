"""Validate the release tag and the Windows package for the unified app."""

import argparse
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from updater.install import _unpack
from updater.updates import version_key
from version import VERSION


def check_tag(tag):
    # GitHub normalizes some asset filename characters, including '+' in build metadata.
    version_key(tag)
    if tag != VERSION or tag.startswith("v") or "+" in tag:
        raise ValueError(f"Expected release tag {VERSION} without prefix or build metadata")


def check_packages(root):
    with tempfile.TemporaryDirectory(prefix="PaperBridge test ") as temp:
        product = "PaperBridge"
        archive = root / f"{product}-{VERSION}-Windows-x64.zip"
        checksum = archive.with_suffix(".zip.sha256").read_text("ascii")
        digest = checksum[:64]
        if checksum != f"{digest}  {archive.name}\n":
            raise ValueError(f"Unexpected checksum format for {archive.name}")
        stage = Path(temp).resolve() / product
        stage.mkdir()
        _unpack(archive, stage, product, VERSION, digest)
        exe = stage / f"{product}.exe"
        env = {**os.environ, "PAPERBRIDGE_EXPECT_VERSION": VERSION}
        subprocess.run([exe, "--self-test"], cwd=exe.parent, env=env, timeout=180, check=True)
        print(f"Verified {exe.name} {VERSION}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tag")
    parser.add_argument("--packages", action="store_true")
    args = parser.parse_args()
    check_tag(args.tag)
    if args.packages:
        check_packages(ROOT)
