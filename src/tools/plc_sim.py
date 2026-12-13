"""西门子 S7-200 SMART 仿真器（Modbus TCP 从站）。

按住寄存器和上位软件约定的映射，模拟 PLC 侧的写行为：
心跳自增、打印请求序号递增、运行位、累加控制字。

单独运行：python src/tools/plc_sim.py     （带界面，点“来一根”即可触发打印）
"""

from __future__ import annotations

import socket
import socketserver
import struct
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from laserbridge import registers as R  # noqa: E402

DEFAULT_PORT = 15020


class PlcSimState:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.regs = [0] * R.REG_COUNT

    # ------------------------------------------------------------ 界面动作
    def joint_pulse(self) -> int:
        """接头信号：换料时输出一次（S1+1，S2 归 1）。"""
        with self.lock:
            seq = R.to_dint(self.regs, R.OFF_JOINT_SEQ) + 1
            hi, lo = R.from_dint(seq)
            self.regs[R.OFF_JOINT_SEQ] = hi
            self.regs[R.OFF_JOINT_SEQ + 1] = lo
            return seq

    def print_pulse(self, times: int = 1) -> int:
        """打印信号：每完成一次打标输出一次（S2+1）。"""
        with self.lock:
            seq = R.to_dint(self.regs, R.OFF_PRINT_SEQ) + times
            hi, lo = R.from_dint(seq)
            self.regs[R.OFF_PRINT_SEQ] = hi
            self.regs[R.OFF_PRINT_SEQ + 1] = lo
            return seq

    def heartbeat_loop(self) -> None:
        while True:
            time.sleep(0.3)
            with self.lock:
                self.regs[R.OFF_PLC_HEARTBEAT] = (self.regs[R.OFF_PLC_HEARTBEAT] + 1) & 0xFFFF

    def request_reset(self) -> None:
        """复位请求：电平式，把 VD1014 置 1，上位机处理完会清回 0。"""
        with self.lock:
            self.regs[R.OFF_RESET_REQ] = 0
            self.regs[R.OFF_RESET_REQ + 1] = 1

    # ------------------------------------------------------------ 快照
    def snapshot(self) -> dict:
        with self.lock:
            return {
                "joint": R.to_dint(self.regs, R.OFF_JOINT_SEQ),
                "print": R.to_dint(self.regs, R.OFF_PRINT_SEQ),
                "reset": R.to_dint(self.regs, R.OFF_RESET_REQ),
                "s1": R.to_dint(self.regs, R.OFF_CUR_S1),
                "s2": R.to_dint(self.regs, R.OFF_CUR_S2),
                "interval": R.to_dint(self.regs, R.OFF_PARAM_INTERVAL),
                "compensation": R.to_dint(self.regs, R.OFF_PARAM_COMPENSATION),
                "err": self.regs[R.OFF_ERRCODE],
                "status": self.regs[R.OFF_STATUS],
                "sw_hb": self.regs[R.OFF_SW_HEARTBEAT],
            }


class _ModbusHandler(socketserver.BaseRequestHandler):
    def _recv(self, count: int) -> bytes:
        buf = b""
        while len(buf) < count:
            chunk = self.request.recv(count - len(buf))
            if not chunk:
                raise ConnectionError("closed")
            buf += chunk
        return buf

    def handle(self) -> None:
        state: PlcSimState = self.server.state  # type: ignore[attr-defined]
        while True:
            try:
                head = self._recv(7)
            except (ConnectionError, OSError):
                return
            tid, pid, length, unit = struct.unpack(">HHHB", head)
            try:
                body = self._recv(max(0, length - 1))
            except (ConnectionError, OSError):
                return
            func = body[0]
            try:
                if func == 0x03:
                    addr, qty = struct.unpack(">HH", body[1:5])
                    with state.lock:
                        data = state.regs[addr : addr + qty]
                    payload = struct.pack(">BB", 0x03, len(data) * 2) + struct.pack(
                        ">" + "H" * len(data), *data
                    )
                elif func == 0x06:
                    addr, val = struct.unpack(">HH", body[1:5])
                    with state.lock:
                        state.regs[addr] = val
                    payload = struct.pack(">BHH", 0x06, addr, val)
                elif func == 0x10:
                    addr, qty, bc = struct.unpack(">HHB", body[1:6])
                    vals = struct.unpack(">" + "H" * qty, body[6 : 6 + bc])
                    with state.lock:
                        for i, v in enumerate(vals):
                            state.regs[addr + i] = v
                    payload = struct.pack(">BHH", 0x10, addr, qty)
                else:
                    payload = struct.pack(">BB", func | 0x80, 0x01)
            except Exception:  # noqa: BLE001
                payload = struct.pack(">BB", func | 0x80, 0x04)

            resp = struct.pack(">HHHB", tid, pid, len(payload) + 1, unit) + payload
            try:
                self.request.sendall(resp)
            except OSError:
                return


class SimServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, port: int, state: PlcSimState) -> None:
        super().__init__(("127.0.0.1", port), _ModbusHandler)
        self.state = state


def serve_in_thread(port: int = DEFAULT_PORT, state: PlcSimState | None = None):
    state = state or PlcSimState()
    server = SimServer(port, state)
    threading.Thread(target=server.serve_forever, name="plc-sim", daemon=True).start()
    threading.Thread(target=state.heartbeat_loop, daemon=True).start()
    return server, state


# ---------------------------------------------------------------- 界面
def run_gui(port: int = DEFAULT_PORT) -> None:
    import tkinter as tk
    from tkinter import ttk

    server, state = serve_in_thread(port)
    state.set_run(True)

    root = tk.Tk()
    root.title(f"PLC 仿真器  (S7-200 SMART / Modbus TCP {port})")
    root.geometry("560x300")

    top = ttk.Frame(root, padding=8)
    top.pack(fill="x")

    lbl = ttk.Label(top, text="", font=("Consolas", 10))
    lbl.pack(anchor="w")

    btns = ttk.Frame(root, padding=8)
    btns.pack(fill="x")

    ttk.Button(
        btns, text="接头信号（换料）", command=lambda: state.joint_pulse()
    ).pack(side="left", padx=4)
    ttk.Button(
        btns, text="打印信号 ×1", command=lambda: state.print_pulse(1)
    ).pack(side="left", padx=4)
    ttk.Button(
        btns, text="打印信号 ×10", command=lambda: state.print_pulse(10)
    ).pack(side="left", padx=4)
    ttk.Button(
        btns, text="复位请求", command=lambda: state.request_reset()
    ).pack(side="left", padx=4)

    tip = ttk.Label(
        root,
        text="接头信号 → S1+1、S2 归 0001\n打印信号 → S2+1，S1 不变\n"
             "复位请求 → S1、S2 同时归 0001（置 1，上位机处理完自动清 0）\n\n"
             "上位机只监听这三个计数器并下发变量，不控制激光机打印。",
        justify="left",
        padding=8,
    )
    tip.pack(anchor="w")

    def poll() -> None:
        snap = state.snapshot()
        lbl.config(
            text=(
                f"接头 {snap['joint']:>5}   打印 {snap['print']:>5}   复位请求 {snap['reset']}\n"
                f"软件回写 S1={snap['s1']:>6}  S2={snap['s2']:>6}   错误 {snap['err']}   "
                f"心跳 {snap['sw_hb']}  状态 {snap['status']:#06x}\n"
                f"收到参数：打码间隔 {snap['interval']}  棒号补偿 {snap['compensation']}"
            )
        )
        root.after(200, poll)

    root.after(200, poll)
    root.mainloop()
    server.shutdown()


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_PORT
    run_gui(port)
