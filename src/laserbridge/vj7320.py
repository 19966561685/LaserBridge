"""Videojet 7320 老机型串口协议（按现场机型固定写死，不走 Ultimate Protocol）。

依据现场导出的输入解析配置（参考资料/HX2.dbf，实为 CTextString 脚本）：

    if (left(2)=="VV") then
        V["S1"]=MID(3,4)
        V["S2"]=MID(7,4)
        send ("VOK")
    endif

也就是说这棵机器只做两件事：
  1. 收到以 ``VV`` 开头的一条消息，把第 3~6 位当 S1、第 7~10 位当 S2，回 ``VOK``；
  2. 其余前缀（SM / GETM / GETV / STAT / STOP / TRIG）各管各的，**没有 GetVersion、没有状态查询**。

因此这里只管一件事：把 S1/S2 拼成固定 10 字节 + 行结束符发出去，然后等 ``VOK``。
本模块不含 Start / Stop / Trigger —— 上位机不控制这台机器打标。
"""

from __future__ import annotations

CRLF = b"\r\n"
PREFIX = "VV"
FIELD_LEN = 4                 # 机器上写死 MID(3,4) 与 MID(7,4)
MAX_VALUE = 10 ** FIELD_LEN - 1   # 9999
OK_REPLIES = ("VOK", "MOK")


def to_field(value: int | str) -> str:
    """转成 4 位定长。超过 4 位会被截断（机器帧长固定 10 字节，不能变长）。"""
    text = str(int(value))
    if len(text) > FIELD_LEN:
        text = text[-FIELD_LEN:]
    return text.zfill(FIELD_LEN)


def encode_vars(s1: int | str, s2: int | str) -> bytes:
    """下发帧：``VV`` + S1(4) + S2(4) + CRLF，共 12 字节。"""
    return f"{PREFIX}{to_field(s1)}{to_field(s2)}".encode("ascii") + CRLF


def parse_reply(line: bytes) -> tuple[bool, str]:
    """判断应答。7320 只回裸串 ``VOK`` / ``MOK``，没有 0x06 帧头。"""
    text = line.decode("ascii", "replace").strip().strip("\x00")
    if text in OK_REPLIES:
        return True, text
    if not text:
        return False, "空应答"
    return False, f"非预期应答 {text!r}"


def is_legacy_frame(data: bytes) -> bool:
    """报文监视里判断这一行是不是 7320 的 VV 帧。"""
    return data.startswith(b"VV")
