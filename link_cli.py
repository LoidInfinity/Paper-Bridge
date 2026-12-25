"""Command line for an already paired default client."""

from bridge.cli import app_folder, configure, connect, main, public_rows, settings

__all__ = ["app_folder", "configure", "connect", "main", "public_rows", "settings"]


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError, KeyError) as exc:
        raise SystemExit(str(exc)) from None
