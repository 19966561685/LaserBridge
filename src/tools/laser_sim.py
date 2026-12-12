"""激光机仿真器（Videojet Ultimate Protocol / TCP 版）。

用途：没有真机时验证上位软件。
真实设备走串口；仿真走 TCP，帧格式完全一致，软件里把链路改成 socket 即可。

单独运行：python src/tools/laser_sim.py        （带界面）
"""

from __future__ import annotations

import queue
import socket
import socketserver
import sys
import threading
import time

ACK = b"\x06"
NAK = b"\x15"
CRLF = b"\r\n"
DEFAULT_PORT = 7101


def _ack(args: list[str] | None = None) -> bytes:
    body = "0000" if not args else "0000;" + ";".join(args)
    return ACK + b";" + body.encode("utf-8") + b";" + CRLF


def _nak(code: str = "40001") -> bytes:
    return NAK + b";" + code.encode() + b";" + CRLF


class LaserSimState:
    def __init__(self, name: str = "SIM", mark_delay: float = 0.4) -> None:
        self.name = name
        self.mark_delay = mark_delay
        self.lock = threading.Lock()
        self.vars = {"S1": "0", "S2": "0"}
        self.status = "LaserStatusReady"
        self.counter = 0
        self.mark_count = 0
        self.events: queue.Queue = queue.Queue()

    # ------------------------------------------------------------ 状态
    def code(self) -> str:
        return "1" if self.status == "LaserStatusMarking" else "0"

    def begin_marking(self) -> bool:
        with self.lock:
            if self.status == "LaserStatusMarking":
                return False
            self.status = "LaserStatusMarking"
        timer = threading.Timer(self.mark_delay, self._finish)
        timer.daemon = True
        timer.start()
        self.events.put(("打标开始", self.snapshot()))
        return True

    def _finish(self) -> None:
        with self.lock:
            self.counter += 1
            self.mark_count += 1
            self.status = "LaserStatusReady"
        self.events.put(("打标完成", self.snapshot()))

    def snapshot(self) -> dict:
        with self.lock:
            return {
                "S1": self.vars.get("S1", ""),
                "S2": self.vars.get("S2", ""),
                "status": self.status,
                "counter": self.counter,
            }

    def stop(self) -> None:
        with self.lock:
            self.status = "LaserStatusReady"
        self.events.put(("收到停止", self.snapshot()))

    # ------------------------------------------------------------ 协议
    def handle_line(self, line: bytes) -> bytes:
        text = line.decode("utf-8", "replace").strip()
        if not text:
            return b""
        fields = [f for f in text.split(";")]
        while fields and fields[-1] == "":
            fields.pop()
        if not fields:
            return b""
        cmd = fields[0].strip().upper()
        args = fields[1:]

        self.events.put((f"← {text}", None))

        if cmd == "GETVERSION":
            return _ack(["Ultimate1.7", "LaserSim1.0"])
        if cmd == "START":
            ok = self.begin_marking()
            return _ack() if ok else _nak("41013")
        if cmd == "STOP":
            self.stop()
            return _ack()
        if cmd == "GETSTATUS":
            return _ack([self.status])
        if cmd == "GETSTATUSCODE":
            return _ack([self.code()])
        if cmd == "GETVARNAMES":
            return _ack(list(self.vars.keys()))
        if cmd == "GETVARS":
            names = args or list(self.vars.keys())
            return _ack([f"{n}={self.vars.get(n, n)}" for n in names])
        if cmd in ("SETVARS", "SETVARSASYNC"):
            if len(args) % 2 != 0:
                return _nak("41003")
            with self.lock:
                for i in range(0, len(args), 2):
                    self.vars[args[i]] = args[i + 1]
            return _ack()
        if cmd == "GETMARKINGCOUNTER":
            return _ack([str(self.counter)])
        if cmd in ("RESETSERIALNUMBER", "RESETMARKINGCOUNTER"):
            with self.lock:
                self.counter = 0
            return _ack()
        if cmd == "GETMACHINESTATUS":
            return _ack([self.status])
        return _nak("40001")


class _Handler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        state: LaserSimState = self.server.state  # type: ignore[attr-defined]
        buf = b""
        while True:
            try:
                chunk = self.request.recv(4096)
            except OSError:
                return
            if not chunk:
                return
            buf += chunk
            while b"\r\n" in buf:
                line, _, buf = buf.partition(b"\r\n")
                state.events.put((f"→ {line.decode('utf-8', 'replace')}", None))
                resp = state.handle_line(line)
                if resp:
                    try:
                        self.request.sendall(resp)
                    except OSError:
                        return


class SimServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, port: int, state: LaserSimState) -> None:
        super().__init__(("127.0.0.1", port), _Handler)
        self.state = state


def serve_in_thread(port: int = DEFAULT_PORT, state: LaserSimState | None = None) -> tuple[SimServer, LaserSimState]:
    state = state or LaserSimState()
    server = SimServer(port, state)
    threading.Thread(target=server.serve_forever, name="laser-sim", daemon=True).start()
    return server, state


# ---------------------------------------------------------------- 界面
def run_gui(port: int = DEFAULT_PORT) -> None:
    import tkinter as tk
    from tkinter import ttk

    server, state = serve_in_thread(port)

    root = tk.Tk()
    root.title(f"激光机仿真器  (Ultimate Protocol / TCP {port})")
    root.geometry("560x420")

    top = ttk.Frame(root, padding=8)
    top.pack(fill="x")

    lbl_vars = ttk.Label(top, text="S1=-  S2=-", font=("Consolas", 12, "bold"))
    lbl_vars.pack(anchor="w")
    lbl_status = ttk.Label(top, text="状态：LaserStatusReady  计数：0", font=("Microsoft YaHei UI", 9))
    lbl_status.pack(anchor="w", pady=4)

    log = tk.Text(root, height=18, font=("Consolas", 9))
    log.pack(fill="both", expand=True, padx=8, pady=8)

    def poll() -> None:
        snap = state.snapshot()
        lbl_vars.config(text=f"S1={snap['S1']}  S2={snap['S2']}")
        lbl_status.config(text=f"状态：{snap['status']}  计数：{snap['counter']}")
        while True:
            try:
                text, _ = state.events.get_nowait()
            except queue.Empty:
                break
            log.insert("end", f"{time.strftime('%H:%M:%S')}  {text}\n")
            log.see("end")
        root.after(150, poll)

    root.after(150, poll)
    root.mainloop()
    server.shutdown()


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_PORT
    run_gui(port)
