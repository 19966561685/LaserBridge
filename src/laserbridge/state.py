"""全局状态与 Qt 信号总线。"""

from __future__ import annotations

import threading
from dataclasses import asdict, dataclass, field

from PySide6.QtCore import QObject, Signal


@dataclass
class MachineState:
    # 打印变量（界面可手动修改；信号到来后由软件按规则自动改变）
    s1: int = 1
    s2: int = 1
    # 下发使能（暂停时继续计算但不发给激光机）
    sending: bool = True
    # 与 PLC 的交互：两个信号计数器 + 复位信号
    joint_seq: int = 0
    print_seq: int = 0
    reset_req: int = 0        # 复位请求电平（0/1），处理完由软件清 0
    enable_mask: int = 3      # 激光机启用状态回写：0/1/2/3
    # 诊断
    errcode: int = 0
    plc_online: bool = False
    plc_heartbeat_ok: bool = False
    plc_heartbeat: int = 0


class StateStore:
    """线程安全的共享状态。"""

    def __init__(self, initial: MachineState | None = None) -> None:
        self._lock = threading.RLock()
        self._state = initial or MachineState()

    def snapshot(self) -> MachineState:
        with self._lock:
            return MachineState(**asdict(self._state))

    def update(self, **kwargs) -> MachineState:
        with self._lock:
            for key, value in kwargs.items():
                if hasattr(self._state, key):
                    setattr(self._state, key, value)
            return MachineState(**asdict(self._state))


class Bus(QObject):
    """跨线程事件总线；Qt 会自动把信号排队到界面线程。"""

    log = Signal(str, str)                    # level, text
    device_state = Signal(int, str, str)      # index, state, detail
    device_diag = Signal(int, str)            # index, 失败次数/最后成功（常驻显示）
    device_raw = Signal(int, str)             # index, 收发报文（十六进制，需开启监视）
    plc_state = Signal(object)                # MachineState
    machine_state = Signal(object)            # MachineState
