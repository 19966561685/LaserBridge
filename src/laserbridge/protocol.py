"""Videojet Ultimate Protocol 帧编解码。

命令：  `Command;Arg1;Arg2;<CR><LF>`
应答：  `0x06 ;0000;Arg1;Arg2;<CR><LF>`   (ACK)
        `0x15 ;code;<CR><LF>`             (NAK)
事件：  `Event;StatusChanged;...;<CR><LF>`（串口模式下通常不会出现，解析时容错忽略）

分隔符为分号，参数内含分号需用 \\; 转义；本项目的 S1/S2 为纯数字，无需转义。
"""

from __future__ import annotations

from dataclasses import dataclass, field

ACK_BYTE = 0x06
NAK_BYTE = 0x15
CRLF = b"\r\n"


class ProtocolError(Exception):
    """帧格式无法解析。"""


@dataclass
class Result:
    ok: bool
    code: str = ""
    args: list[str] = field(default_factory=list)
    raw: bytes = b""
    error: str = ""

    def __str__(self) -> str:
        if self.ok:
            return f"ACK {self.code} {self.args}"
        return f"FAIL {self.code or '-'} {self.error}"


def encode(cmd: str, args: list[str] | tuple[str, ...] = ()) -> bytes:
    """拼命令帧。Start; -> b'Start;\\r\\n'，SetVars;S1;1;-> b'SetVars;S1;1;\\r\\n'"""
    parts = [cmd]
    parts.extend(str(a) for a in args)
    return (";".join(parts) + ";" + "\r\n").encode("utf-8")


def _split_fields(text: str) -> list[str]:
    """按分号切分并去掉首尾产生的空字段。"""
    fields = text.split(";")
    while fields and fields[0] == "":
        fields.pop(0)
    while fields and fields[-1] == "":
        fields.pop()
    return fields


def parse(line: bytes) -> Result:
    """解析一行（不含 CRLF）应答。"""
    if not line:
        raise ProtocolError("空帧")

    if line.startswith(b"<ACK>"):
        rest = line[5:].decode("utf-8", "replace")
        fields = _split_fields(rest)
        code = fields[0] if fields else ""
        return Result(ok=True, code=code, args=fields[1:], raw=line)

    if line.startswith(b"<NAK>"):
        rest = line[5:].decode("utf-8", "replace")
        fields = _split_fields(rest)
        code = fields[0] if fields else ""
        return Result(ok=False, code=code, args=fields[1:], raw=line, error="NAK")

    head = line[0]
    if head == ACK_BYTE:
        rest = line[1:].decode("utf-8", "replace")
        fields = _split_fields(rest)
        code = fields[0] if fields else ""
        return Result(ok=True, code=code, args=fields[1:], raw=line)

    if head == NAK_BYTE:
        rest = line[1:].decode("utf-8", "replace")
        fields = _split_fields(rest)
        code = fields[0] if fields else ""
        return Result(ok=False, code=code, args=fields[1:], raw=line, error="NAK")

    if line.startswith(b"Event"):
        raise ProtocolError("事件帧，忽略")

    raise ProtocolError(f"未知帧头: {line[:24]!r}")


def error_name(code: str) -> str:
    """把手册里的错误码翻译成中文提示。"""
    table = {
        "0001": "OK",
        "0002": "接口忙",
        "41001": "命令动作错误 (A029)",
        "41002": "命令位置错误 (A02A)",
        "41003": "命令元素错误 (A02B)",
        "41007": "激光打标中，命令被拒绝 (A02F)",
        "41013": "当前激光状态下命令无效 (A035)",
        "41015": "节点内容无效 (A037)",
        "41019": "数值超范围 (A03B)",
        "40001": "未知命令",
        "40002": "未连接激光机",
        "40016": "激光状态切换错误",
    }
    return table.get(code, f"未知错误码 {code}")
