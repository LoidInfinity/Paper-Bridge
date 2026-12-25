"""Run the local collector or import its public entry points."""

from acquisition.collector import (
    HOME,
    LIB,
    STATUS,
    VERSION,
    Collector,
    Problem,
    cached,
    cli,
    inspect_pdf,
    record,
    save,
    sha,
    slug,
    write_json,
)

__all__ = [
    "HOME",
    "LIB",
    "STATUS",
    "VERSION",
    "Collector",
    "Problem",
    "cached",
    "cli",
    "inspect_pdf",
    "record",
    "save",
    "sha",
    "slug",
    "write_json",
]


if __name__ == "__main__":
    raise SystemExit(cli())
