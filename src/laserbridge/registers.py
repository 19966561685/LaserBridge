"""Modbus 寄存器映射 —— 与 PLC 工程师约定的唯一契约（v2，信号式）。

PLC 侧 MBUS_SERVER 的 HoldStart 必须填写 &VB1000，
这样 Modbus 地址 40001 对应 VW1000，按字偏移（地址 +1 => V 区 +2 字节）。

v2 语义（相对 v1 的重要变化）：
  上位机**不再控制激光机启停**，只做两件事：
    1) 轮询监听两个信号计数器的变化；
    2) 按规则改变 S1/S2，把新值 SetVars 下发给激光机。
  激光机由硬件触发（光电/编码器）自行打码。

  S1 = 接头信号（原料走完、长度达到时 PLC 输出一次）
  S2 = 打印信号（每完成一次打标，PLC 输出一次短脉冲）

DINT 占两个连续寄存器，高字在前（大端），与 200 SMART 的 VD 存储顺序一致。
"""

from __future__ import annotations

# ---------------------------------------------------------------- 块定义
BASE_HOLDING = 0      # 40001 在 PDU 中的 0 基地址
REG_COUNT = 24        # 一次轮询读取 40001 ~ 40024（含参数区）

# ---------------------------------------------------------------- PLC -> 软件
OFF_PLC_HEARTBEAT = 0    # 40001  VW1000  PLC 心跳，每 200~500ms 自增
OFF_RES_1 = 1            # 40002  VW1002  预留
OFF_RES_2 = 2            # 40003  VW1004  预留
OFF_JOINT_SEQ = 3        # 40004~40005  VD1006  接头信号计数 DINT（换料时 +1）
OFF_PRINT_SEQ = 5        # 40006~40007  VD1010  打印信号计数 DINT（每打一件 +1）
OFF_RESET_REQ = 7        # 40008~40009  VD1014  复位请求 DINT（电平：PLC 置 1，软件处理完清 0）
OFF_STATION = 9          # 40010  VW1018  预留：工位号
OFF_RES_10 = 10          # 40011  VW1020  预留
OFF_RES_11 = 11          # 40012  VW1022  预留

# ---------------------------------------------------------------- 软件 -> PLC
OFF_SW_HEARTBEAT = 12    # 40013  VW1024  软件心跳
OFF_STATUS = 13          # 40014  VW1026  软件状态字
OFF_ERRCODE = 14         # 40015  VW1028  错误码
OFF_CUR_S1 = 15          # 40016~40017  VD1030  当前 S1 数值（回写，供 PLC/HMI 显示）
OFF_CUR_S2 = 17          # 40018~40019  VD1034  当前 S2 数值（回写）
OFF_DEV_ENABLE = 19      # 40020  VW1038  激光机启用状态：0=都不启用 1=仅1号 2=仅2号 3=都启用

# ---------------------------------------------------------------- 参数区（上位机写，PLC 读）
OFF_PARAM_INTERVAL = 20      # 40021~40022  VD1040  打码间隔脉冲 DINT
OFF_PARAM_COMPENSATION = 22  # 40023~40024  VD1044  棒号补偿脉冲 DINT
PARAM_FIRST = OFF_PARAM_INTERVAL          # 参数区起始偏移（一次 FC16 写完）
PARAM_COUNT = 4                           # 两个 DINT = 4 个字

# ---------------------------------------------------------------- 位定义
ST_SENDING = 0x0001      # 40014 bit0 软件处于下发使能状态
ST_DEV1_READY = 0x0002   # 40014 bit1 激光机1 在线且就绪
ST_DEV2_READY = 0x0004   # 40014 bit2 激光机2 在线且就绪
ST_COMM_OK = 0x0008      # 40014 bit3 与 PLC 通讯正常
ST_SEND_FAIL = 0x0010    # 40014 bit4 最近一次下发失败
ST_ALARM = 0x0020        # 40014 bit5 有未确认的激光机报警

# ---------------------------------------------------------------- 错误码
ERR_NONE = 0
ERR_PLC_COMM = 1
ERR_DEV1_COMM = 2
ERR_DEV2_COMM = 3
ERR_DEV1_NAK = 4
ERR_DEV2_NAK = 5
ERR_DEV1_SEND = 6
ERR_DEV2_SEND = 7
ERR_VAR_MISSING = 8
ERR_LASER_ALARM = 9

ERR_TEXT = {
    ERR_NONE: "正常",
    ERR_PLC_COMM: "PLC 通讯中断",
    ERR_DEV1_COMM: "激光机1 通讯异常",
    ERR_DEV2_COMM: "激光机2 通讯异常",
    ERR_DEV1_NAK: "激光机1 返回 NAK",
    ERR_DEV2_NAK: "激光机2 返回 NAK",
    ERR_DEV1_SEND: "激光机1 下发失败",
    ERR_DEV2_SEND: "激光机2 下发失败",
    ERR_VAR_MISSING: "模板中找不到变量 S1/S2",
    ERR_LASER_ALARM: "激光机处于报警/故障状态",
}


def to_dint(regs: list[int], offset: int) -> int:
    """从两个寄存器（高字在前）还原有符号 32 位整数。"""
    value = (regs[offset] << 16) | regs[offset + 1]
    if value >= 0x80000000:
        value -= 0x100000000
    return value


def from_dint(value: int) -> tuple[int, int]:
    """拆成（高字, 低字）。"""
    value &= 0xFFFFFFFF
    return (value >> 16) & 0xFFFF, value & 0xFFFF


def to_word(value: int) -> int:
    return value & 0xFFFF


def format_var(value: int, pad_width: int = 0) -> str:
    """发给激光机的变量文本。pad_width>0 时左侧补零，例如 1 -> '0001'。"""
    text = str(int(value))
    if pad_width and len(text) < pad_width:
        if text.startswith("-"):
            return "-" + text[1:].zfill(max(0, pad_width - 1))
        return text.zfill(pad_width)
    return text
