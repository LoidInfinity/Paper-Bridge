"""Saved bridge connections. Each non-legacy connection owns an isolated profile home."""

import shutil
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from acquisition.collector import record, write_json
from bridge.wire import broken_link, safe_sub

MAX_ACTIVE = {"client": 5, "campus": 10}


def connection_limit_reached(windows, role, exclude=None):
    if role not in MAX_ACTIVE:
        return False
    running = sum(
        1
        for window in windows
        if window is not exclude
        and window.worker is not None
        and window.role.get() == role
    )
    return running >= MAX_ACTIVE[role]


@dataclass(frozen=True)
class Connection:
    key: str
    label: str
    home: Path
    legacy: bool = False
    role: str = ""


class ConnectionStore:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.links = self.root / "links"

    def default(self):
        return Connection("default", "默认连接", self.root, True)

    def list(self):
        items = [self.default()]
        if not self.links.is_dir() or broken_link(self.links):
            return items
        for folder in sorted(self.links.iterdir(), key=lambda item: item.name):
            if folder.name.endswith("-Exchange") or not folder.is_dir() or broken_link(folder):
                continue
            meta = folder / "connection.json"
            if broken_link(meta) or not meta.is_file():
                continue
            try:
                saved = record(meta)
            except (OSError, ValueError, RuntimeError):
                continue
            if not isinstance(saved, dict):
                continue
            label = str(saved.get("name") or "").strip()[:80] or "未命名连接"
            role = saved.get("role") if saved.get("role") in ("client", "campus") else ""
            items.append(Connection(folder.name, label, folder.resolve(), role=role))
        return items

    def add(self, label, role):
        if role not in ("client", "campus"):
            raise ValueError("请选择发起端或校内端")
        label = str(label or "").strip()[:80] or "新连接"
        labels = {item.label for item in self.list()}
        base = label
        number = 2
        while label in labels:
            suffix = f" ({number})"
            label = base[: 80 - len(suffix)] + suffix
            number += 1
        self.root.mkdir(parents=True, exist_ok=True)
        safe_sub(self.root, "links")
        if self.links.is_symlink() or not self.links.is_dir():
            raise ValueError("连接目录无效")
        for _ in range(20):
            key = uuid.uuid4().hex[:12]
            home = self.links / key
            if not home.exists():
                break
        else:
            raise RuntimeError("无法生成新的连接编号")
        home = safe_sub(self.links, key)
        write_json(
            home / "connection.json",
            {"name": label, "role": role, "created": int(time.time())},
        )
        return Connection(key, label, home.resolve(), role=role)

    def remove(self, item):
        if item.legacy:
            raise ValueError("默认连接不能移除")
        home = item.home.resolve()
        if home.parent != self.links.resolve() or broken_link(item.home):
            raise ValueError("连接目录无效")
        if home.exists():
            shutil.rmtree(home)

    def update_role(self, item, role):
        if item.legacy or role not in MAX_ACTIVE:
            return
        meta = item.home / "connection.json"
        saved = record(meta)
        if not isinstance(saved, dict):
            saved = {}
        saved["role"] = role
        write_json(meta, saved)
