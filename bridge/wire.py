"""PaperBridge Link wire format. A sync directory is an untrusted mailbox, never the library."""

import json
import os
import re
import time
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from acquisition.collector import save, sha
from safety.inbound import InboundError, validate_text
from safety.quarantine import REASONS

DOI_RE = re.compile(r"10\.[0-9]{4,9}/[-._;()/:a-z0-9]+")
NATURE_RE = re.compile(
    r"https://www\.nature\.com/articles/([a-z0-9][a-z0-9.-]{2,99})#moesm([1-9][0-9]{0,3})"
)
ID = re.compile("[0-9a-f]{32}")
MAX_AGE = 7 * 86400
MAX_JSON = 512 * 1024
MAGIC = b"PBL1"
WIRE_NAME = re.compile(r"[0-9a-f]{32}\.(?:ask|seen|r[0-9]{4}(?:\.(?:[0-9]{3}|plan|ack))?)")


def canonical(value):
    if not isinstance(value, str) or len(value) > 320:
        raise InboundError("invalid_item")
    # Check before trimming or folding, including invisible padding or lookalikes.
    validate_text(value)
    if not value.isascii():
        raise InboundError("invalid_item")
    value = value.strip().lower()
    m = NATURE_RE.fullmatch(value)
    if m:
        return f"https://www.nature.com/articles/{m[1]}#MOESM{m[2]}"
    value = re.sub(r"^(?:doi:\s*|https://(?:dx\.)?doi\.org/)", "", value)
    if (
        "\\" in value
        or ".." in value.split("/")
        or re.search(r"(?:^|/)(?:file|javascript|vbscript|data|shell|powershell):", value)
    ):
        raise InboundError("unsafe_path")
    if (
        not DOI_RE.fullmatch(value)
        or len(value) > 256
        or any(s in ("", ".", "..") for s in value.split("/"))
        or not re.search("[a-z0-9]", value.partition("/")[2])
    ):
        raise InboundError("invalid_item")
    return value


def validate_job(j, jid, now=None):
    now = time.time() if now is None else now
    if (
        not isinstance(jid, str)
        or not ID.fullmatch(jid)
        or not isinstance(j, dict)
        or set(j) != {"id", "when", "item"}
        or j["id"] != jid
        or type(j["when"]) is not int
        or not now - MAX_AGE <= j["when"] <= now + 300
        or (j["item"] != "ping" and canonical(j["item"]) != j["item"])
    ):
        raise InboundError("invalid_job")


def _unique_object(pairs):
    # Reject ambiguity before the decoder can replace an earlier field.
    result = dict(pairs)
    if len(result) != len(pairs):
        raise InboundError("invalid_json")
    return result


def _invalid_number(_):
    # The protocol has only integer counts, timestamps, and sizes.
    raise InboundError("invalid_json")


def _envelope(name, packet):
    if not isinstance(packet, dict):
        raise InboundError("invalid_envelope")
    keys = set(packet)
    if name.endswith((".ask", ".seen")):
        valid = keys == {"id", "when", "item"}
    elif name.endswith(".plan"):
        valid = keys == {"job", "rev", "sizes"}
    elif name.endswith(".ack"):
        valid = keys == {"job", "rev", "receipt"}
    else:
        # Early senders omit receipt and details. Reject unknown extensions.
        valid = (
            keys - {"receipt", "details", "alert", "excluded"} == {"job", "rev", "notice", "result"}
            and isinstance(packet["notice"], str)
            and (
                "excluded" not in keys
                or (
                    isinstance(packet["excluded"], str)
                    and packet["excluded"] in REASONS
                    and not packet["notice"]
                    and isinstance(packet["result"], dict)
                )
            )
            and (
                "alert" not in keys
                or (
                    isinstance(packet["alert"], str)
                    and packet["alert"] in REASONS
                    and packet["notice"] == "error"
                    and packet["result"] is None
                )
            )
        )
    if not valid:
        raise InboundError("invalid_envelope")
    return packet


def broken_link(p):
    return p.is_symlink() or (hasattr(p, "is_junction") and p.is_junction())


def read_limited(path, limit):
    if broken_link(path):
        raise ValueError("拒绝链接文件")
    if not path.is_file():
        raise FileNotFoundError(path.name)
    if path.stat().st_size > limit:
        raise ValueError("文件超限")
    with path.open("rb") as f:
        data = f.read(limit + 1)
    if len(data) > limit:
        raise ValueError("文件超限")
    return data


def safe_sub(parent, name):
    directory = parent / name
    if broken_link(directory) or directory.resolve().parent != parent.resolve():
        raise ValueError("目录不能是链接或超出指定路径")
    directory.mkdir(exist_ok=True)
    return directory


def separate(root, *private):
    root = root.resolve()
    for p in private:
        p = p.resolve()
        if p.is_relative_to(root) or root.is_relative_to(p):
            raise ValueError("交换目录必须与程序、本地配置和文献库分开，不能互相包含")


class Mailbox:
    def __init__(self, root, key):
        self.root = Path(root).resolve(strict=True)
        if len(key) != 32:
            raise ValueError("配对码格式不对")
        self.tag = sha(b"PaperBridge Link 1" + key)[:16]
        self.cipher = AESGCM(key)
        self.box = safe_sub(self.root, "PBLink-" + self.tag)

    def path(self, name):
        if (
            not WIRE_NAME.fullmatch(name)
            or broken_link(self.box)
            or self.box.resolve().parent != self.root
        ):
            raise ValueError("无效的交换路径")
        p = self.box / name
        if broken_link(p):
            raise ValueError("拒绝链接文件")
        return p

    def put(self, name, data):
        p = self.path(name)
        nonce = os.urandom(12)
        save(p, MAGIC + nonce + self.cipher.encrypt(nonce, data, MAGIC + name.encode("ascii")))

    def get(self, name, limit):
        data = read_limited(self.path(name), limit + 32)
        if len(data) < 32 or not data.startswith(MAGIC):
            raise ValueError("数据包不完整")
        try:
            return self.cipher.decrypt(data[4:16], data[16:], MAGIC + name.encode("ascii"))
        except InvalidTag:
            raise ValueError("配对码或文件校验未通过") from None

    def send(self, name, payload):
        data = json.dumps(payload, allow_nan=False, ensure_ascii=False).encode()
        if len(data) > MAX_JSON:
            raise ValueError("清单超限")
        self.put(name, data)

    def receive(self, name, limit=MAX_JSON):
        data = self.get(name, limit)
        try:
            packet = json.loads(
                data.decode("utf-8"),
                object_pairs_hook=_unique_object,
                parse_constant=_invalid_number,
                parse_float=_invalid_number,
            )
        except (ValueError, RecursionError):
            raise InboundError("invalid_json") from None
        return _envelope(name, packet)

    def names(self):
        if broken_link(self.box) or self.box.resolve().parent != self.root:
            raise ValueError("交换目录不可用")
        return {p.name for p in self.box.iterdir() if WIRE_NAME.fullmatch(p.name)}
