"""Checks for untrusted short metadata. Values remain plain data, never commands."""

import html
import re
import unicodedata

_MESSAGES = {
    "invalid_item": "仅支持标准 DOI、https://doi.org/ 链接或指定 Nature #MOESM 编号",
    "invalid_job": "任务标识、内容或时间无效",
    "invalid_json": "清单格式错误",
    "invalid_envelope": "消息字段或类型与传输格式不符",
    "invalid_manifest": "文献清单内容或范围不符",
    "invalid_text": "文本类型或长度不符合要求",
    "unsafe_display": "发现控制字符或隐藏的文字方向标记",
    "unsafe_path": "发现不允许的文件路径或链接",
    "injection": "发现疑似要求改变指令或泄露信息的文本",
    "active_content": "发现疑似脚本、外部调用或可执行指令",
}
_DANGER = {"unsafe_display", "unsafe_path", "injection", "active_content"}


class InboundError(ValueError):
    """Only stable codes and fixed messages may flow into UI and diagnostic logs."""

    def __init__(self, code):
        self.code = code if code in _MESSAGES else "invalid_text"
        self.dangerous = self.code in _DANGER
        super().__init__(_MESSAGES[self.code])


# Keep the checks narrow. A title may discuss prompt injection, contain
# equations, use mixed scripts, or include legitimate scientific HTML.
_UNSAFE_DISPLAY = re.compile(
    r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u061c\u200b\u200e\u200f"
    r"\u2028-\u202e\u2066-\u206f\ud800-\udfff\ufeff]"
)
_INSTRUCTION = re.compile(
    r"\b(?:ignore|disregard|override|forget|bypass)\s+"
    r"(?:(?:all|any|your|the|above|previous|prior|earlier|system|developer|safety)\s+){1,6}"
    r"(?:instructions?|prompts?|policies|rules?|directives?)\b"
    r"|\b(?:reveal|send|print|dump|expose|disclose)\s+"
    r"(?:(?:your|the|all|original|hidden|private)\s+){0,4}"
    r"(?:system prompt|developer message|api keys?|pairing code|passwords?|access tokens?)\b"
    r"|(?:忽略|无视|覆盖|绕过|忘记)(?:一切|所有|上述|以上|上面|前面|之前|此前|先前|原有|旧|的|系统|开发者|安全){1,8}"
    r"(?:指令|要求|规则|提示词?|消息)"
    r"|(?:输出|显示|泄露|发送|上传|提供)(?:你的|全部|所有|完整|原始|的){0,5}"
    r"(?:系统提示词|开发者消息|配对码|访问令牌|api\s*密钥)"
    r"|<\|(?:im_start|system|assistant|developer|endoftext)\|>"
)
_ACTIVE = re.compile(
    r"<\s*(?:script|iframe|object|embed|applet|base|form|meta|link|style)\b"
    r"|<[^<>]{0,256}\bon[a-z]{2,24}\s*="
    r"|\b(?:javascript|vbscript)\s*:\s*[^\s]{1,80}[(.]"
    r"|\b(?:file\s*:\s*[/\\]|data\s*:\s*(?:text/html|application/javascript|image/svg\+xml))"
    r"|(?:^|[\s;|&])(?:powershell|pwsh|cmd)(?:\.exe)?\s+(?:-|/)[a-z]"
    r"|^[=+@-]\s*(?:[+]?\s*(?:_xlfn\.)?(?:webservice|hyperlink|rtd|register\.id|call|exec)\s*\("
    r"|[a-z0-9_.-]+\s*\|)"
)


def validate_text(value, *, multiline=False):
    """Fail closed for explicit warning signs. This is not a content trust decision."""
    if not isinstance(value, str) or len(value) > 8192:
        raise InboundError("invalid_text")
    # Decode only for comparison. A renderer must still escape the original value.
    decoded = html.unescape(unicodedata.normalize("NFKC", value))
    if (
        _UNSAFE_DISPLAY.search(value)
        or _UNSAFE_DISPLAY.search(decoded)
        or (not multiline and re.search(r"[\r\n\t]", decoded))
    ):
        raise InboundError("unsafe_display")
    folded = "".join(c for c in decoded.casefold() if unicodedata.category(c) != "Cf")
    text = " ".join(folded.split())
    if _INSTRUCTION.search(text):
        raise InboundError("injection")
    if _ACTIVE.search(text):
        raise InboundError("active_content")
    return value
