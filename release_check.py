"""Validate a tag and optionally smoke-test the exact two archives used by the updater."""

import argparse
import subprocess
import tempfile
from pathlib import Path

from update_install import PRODUCTS, _unpack
from updates import version_key
from version import VERSION


def check_tag(tag):
    # GitHub normalizes some asset filename characters, including '+' in build metadata.
    version_key(tag)
    if tag.removeprefix("v") != VERSION or "+" in tag or VERSION.startswith("v"):
        raise ValueError(f"Expected a release tag matching {VERSION} without build metadata")


def check_packages(root):
    for product in PRODUCTS:
        archive = root / f"{product}-{VERSION}-Windows-x64.zip"
        checksum = archive.with_suffix(".zip.sha256").read_text("ascii")
        digest = checksum[:64]
        if checksum != f"{digest}  {archive.name}\n":
            raise ValueError(f"Unexpected checksum format for {archive.name}")
        with tempfile.TemporaryDirectory(prefix="PaperBridge test ") as temp:
            stage = Path(temp).resolve()
            _unpack(archive, stage, product, VERSION, digest)
            subprocess.run([stage / f"{product}.exe", "--self-test"], cwd=stage, timeout=180, check=True)
        print(f"Verified {archive.name}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tag")
    parser.add_argument("--packages", action="store_true")
    args = parser.parse_args()
    check_tag(args.tag)
    if args.packages:
        check_packages(Path(__file__).resolve().parent)
