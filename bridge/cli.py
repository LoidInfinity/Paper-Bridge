"""Local client entry point shared with the Windows desktop. Keys never appear in CLI arguments."""

import argparse
import json
import os
import time
from pathlib import Path

from acquisition.collector import record, write_json
from bridge.core import STAGES, Bridge
from bridge.details import format_details
from bridge.key import decode_code, protect, unprotect
from bridge.view import elapsed, items, phase
from version import VERSION


def app_folder():
    return Path(os.environ["LOCALAPPDATA"]) / "PaperBridgeLink"


def settings(home):
    p = home / "settings.json"
    if not p.exists():
        return {}
    config = record(p)
    if config.get("role") not in ("client", "campus"):
        raise ValueError("本机配置格式有误，请重新配对")
    return dict(
        role=config["role"],
        exchange=config["exchange"],
        library=config["library"],
        code=unprotect(config["protected"]),
        share=config.get("share") is True,
        oa=config.get("oa") is True,
        peer=config.get("peer", ""),
    )


def configure(home, config):
    saved = {k: config[k] for k in ("role", "exchange", "library", "share", "oa")}
    saved["protected"] = protect(config["code"])
    saved["peer"] = config.get("peer", "")
    write_json(home / "settings.json", saved)


def connect(home, config, **callbacks):
    if not config:
        raise ValueError("请先打开 PaperBridge Link，选择角色、交换目录和配对码并启动一次")
    if not config.get("library") or not config.get("exchange"):
        raise ValueError("请选择私有交换目录和本地存放目录")
    return Bridge(
        config["role"],
        config["exchange"],
        home,
        config["library"],
        decode_code(config["code"]),
        share=config["share"],
        oa=config["oa"],
        **callbacks,
    )


def public_rows(bridge, ids):
    out = []
    for row in bridge.rows():
        if ids and row["id"] not in ids:
            continue
        item = {k: row[k] for k in ("id", "item", "stage", "when", "rev")}
        item["status"] = row.get("summary") if row["stage"] == "done" else STAGES[row["stage"]]
        item.update(
            phase=phase(row, bridge.role),
            risk=row.get("risk") or None,
            elapsed_seconds=elapsed(row),
            progress=row.get("transfer"),
            issue=row.get("issue") or None,
        )
        if row.get("result"):
            m = row["result"]
            item.update(
                title=m["title"], state=m["state"], file_transfer=m["files"], files=items(m)
            )
            if m.get("main") and row.get("publication"):
                item["publication"] = row["publication"]
            if row.get("supplement_pages"):
                item["supplement_pages"] = row["supplement_pages"]
        if row.get("details"):
            item.update(details=row["details"], explanation=format_details(row["details"]))
        if row.get("dest"):
            item["folder"] = str(Path(row.get("local_root", bridge.library)) / row["dest"])
        out.append(item)
    return out


def main():
    parser = argparse.ArgumentParser(
        description="PaperBridge Link · 本机发起端，用图形界面配对后运行"
    )
    parser.add_argument("--version", action="version", version=VERSION)
    parser.add_argument("action", choices=("send", "ping", "pull", "status"))
    parser.add_argument("items", nargs="*", help="send 后填写 DOI；pull 或 status 后可填任务 ID")
    parser.add_argument("--wait", type=int, default=0, help="最多等待多少秒收取结果")
    args = parser.parse_args()
    home = app_folder()
    config = settings(home)
    if config.get("role") != "client":
        raise ValueError("请先在本机图形界面选择发起端，配对并启动一次")
    bridge = connect(home, config)
    ids = args.items
    if args.action == "ping":
        ids = bridge.submit()
    elif args.action == "send":
        ids = bridge.submit(args.items)
    end = time.monotonic() + args.wait
    while True:
        if args.action != "status":
            bridge.tick()
        rows = public_rows(bridge, ids)
        if (
            args.action == "status"
            or time.monotonic() >= end
            or (
                rows
                and (not ids or len(rows) == len(set(ids)))
                and all(r["stage"] in ("done", "expired", "quarantined") for r in rows)
            )
        ):
            break
        time.sleep(min(8, max(end - time.monotonic(), 0)))
    print(json.dumps(rows, ensure_ascii=False, indent=2))
    if args.wait and (
        not rows or (ids and len(rows) != len(set(ids))) or any(r["stage"] != "done" for r in rows)
    ):
        raise SystemExit(2)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError, KeyError) as e:
        raise SystemExit(str(e)) from None
