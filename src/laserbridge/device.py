"""单台激光机的会话层：链路维护 + 命令队列 + 时序执行。

每台设备一个独立线程，互不影响 —— 这保证了两台同时打印时不会互相等待。
外部只通过 submit(job) 投递任务，用 Future 拿结果。
"""

from __future__ import annotations

import queue
import threading
import time
from concurrent.futures import Future
from dataclasses import dataclass
from typing import Callable

from . import protocol, registers
from .protocol import Result
from .transport import Transport, TransportError, build_transport


class DeviceState:
    OFFLINE = "离线"
    CONNECTING = "连接中"
    READY = "就绪"
    BUSY = "打标中"
    ERROR = "故障"


@dataclass
class JobResult:
    ok: bool
    message: str = ""
    errcode: int = registers.ERR_NONE


class LaserDevice:
    def __init__(self, index: int, name: str, cfg: dict, bus, logger) -> None:
        self.index = index
        self.name = name
        self.cfg = dict(cfg)
        self.bus = bus
        self.log = logger

        self.enabled = bool(cfg.get("enabled", True))
        self.state = DeviceState.OFFLINE
        self.last_error = ""
        self.marking_counter: int | None = None
        self.marking_total = 0

        self._transport: Transport | None = None
        self._queue: queue.Queue = queue.Queue()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, name=f"dev{index}", daemon=True)
        self._cmd_timeout = float(cfg.get("timeout_ms", 800)) / 1000.0
        self._retries = int(cfg.get("retries", 2))

    # ------------------------------------------------------------ 生命周期
    def start(self) -> None:
        if not self._thread.is_alive():
            self._stop.clear()
            self._thread = threading.Thread(target=self._loop, name=f"dev{self.index}", daemon=True)
            self._thread.start()

    def shutdown(self) -> None:
        self._stop.set()
        self._close()
        if self._thread.is_alive():
            self._thread.join(timeout=2.0)

    def reconfigure(self, cfg: dict) -> None:
        """改串口参数后调用，把设备重启一次。"""
        self.shutdown()
        self.cfg = dict(cfg)
        self.enabled = bool(cfg.get("enabled", True))
        self._cmd_timeout = float(cfg.get("timeout_ms", 800)) / 1000.0
        self._retries = int(cfg.get("retries", 2))
        self.state = DeviceState.OFFLINE
        self._emit_state("参数已更新")
        self.start()

    # ------------------------------------------------------------ 状态广播
    def _emit_state(self, detail: str = "") -> None:
        try:
            self.bus.device_state.emit(self.index, self.state, detail or self.last_error)
        except Exception:  # noqa: BLE001
            pass

    def _set_state(self, state: str, detail: str = "") -> None:
        if state != self.state or detail:
            self.state = state
            self._emit_state(detail)

    # ------------------------------------------------------------ 任务投递
    def submit(self, job: Callable[["LaserDevice"], JobResult], ttl: float = 15.0) -> Future:
        """投递任务。ttl 表示过期时间 —— 链路恢复后不执行早已过期的旧任务，避免重复打码。"""
        fut: Future = Future()
        self._queue.put((job, fut, time.monotonic() + ttl))
        return fut

    # ------------------------------------------------------------ 工作线程
    def _loop(self) -> None:
        idle_check = 0.0
        while not self._stop.is_set():
            if self._transport is None:
                if not self._try_connect():
                    time.sleep(1.0)
                    continue
                idle_check = time.monotonic()

            try:
                job, fut, deadline = self._queue.get(timeout=0.2)
            except queue.Empty:
                # 空闲时做一次轻量健康检查，避免“假在线”
                if time.monotonic() - idle_check > 2.0:
                    idle_check = time.monotonic()
                    self._idle_health_check()
                continue

            if time.monotonic() > deadline:
                self.log.warning("[%s] 丢弃过期任务", self.name)
                if not fut.done():
                    fut.set_result(JobResult(False, "任务已过期被丢弃"))
                continue

            try:
                self._set_state(DeviceState.BUSY)
                result = job(self)
            except TransportError as exc:
                self._close()
                result = JobResult(False, f"链路异常：{exc}", registers.ERR_DEV1_COMM if self.index == 0 else registers.ERR_DEV2_COMM)
            except Exception as exc:  # noqa: BLE001
                result = JobResult(False, f"执行异常：{exc}", registers.registers.ERR_DEV1_SEND if self.index == 0 else registers.ERR_DEV2_SEND)

            if result.ok:
                self._set_state(DeviceState.READY)
            else:
                self.last_error = result.message
                self._set_state(DeviceState.ERROR, result.message)
            if not fut.done():
                fut.set_result(result)

    def _idle_health_check(self) -> None:
        if self._stop.is_set():
            return
        try:
            r = self._send("GetStatusCode")
        except Exception:  # noqa: BLE001  关停/链路抖动时静默重连
            self._close()
            return
        if r.ok:
            if r.args and r.args[0] == "-1":
                self._set_state(DeviceState.ERROR, "激光机报警/故障")
            else:
                self._set_state(DeviceState.READY)

    def _try_connect(self) -> bool:
        self._set_state(DeviceState.CONNECTING)
        try:
            transport = build_transport(self.cfg)
            transport.open()
        except TransportError as exc:
            self.last_error = str(exc)
            self._set_state(DeviceState.OFFLINE, str(exc))
            return False

        self._transport = transport
        try:
            r = self._send("GetVersion")
            ver = " / ".join(r.args) if r.ok else "?"
        except Exception:  # noqa: BLE001
            ver = "?"
        self.last_error = ""
        self._set_state(DeviceState.READY, f"{transport.name}  版本 {ver}")
        self.log.info("[%s] 已连接 %s，版本 %s", self.name, transport.name, ver)
        try:
            self.marking_counter = int(self._send("GetMarkingCounter").args[0])
        except Exception:  # noqa: BLE001
            self.marking_counter = None
        return True

    def _close(self) -> None:
        if self._transport is not None:
            self._transport.close()
            self._transport = None
            self.log.warning("[%s] 链路断开", self.name)
            self._set_state(DeviceState.OFFLINE, self.last_error or "链路断开")

    # ------------------------------------------------------------ 发命令（仅工作线程可调）
    def _send(self, cmd: str, args=(), timeout: float | None = None, retries: int | None = None) -> Result:
        """发一条命令并等应答。

        retries 默认用配置值；对 Start 这类非幂等命令应传 0，避免“其实打完了但应答丢了”
        导致重复打码。
        """
        if self._transport is None:
            raise TransportError("链路未建立")
        transport = self._transport      # 取本地引用，避免 shutdown 期间被置空
        timeout = timeout or self._cmd_timeout
        attempts = (self._retries if retries is None else retries) + 1
        frame = protocol.encode(cmd, list(args))

        for _ in range(attempts):
            transport.write(frame)
            deadline = time.monotonic() + timeout
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                try:
                    line = transport.read_frame(remaining)
                except TimeoutError:
                    break
                try:
                    return protocol.parse(line)
                except protocol.ProtocolError:
                    continue  # 噪声或事件帧，继续等真正的应答
        raise TransportError(f"{cmd} 无应答")

    # ------------------------------------------------------------ 业务动作（在工作线程里被 job 调用）
    def _err_base(self) -> int:
        return registers.ERR_DEV1_COMM if self.index == 0 else registers.ERR_DEV2_COMM

    def _err_nak(self) -> int:
        return registers.ERR_DEV1_NAK if self.index == 0 else registers.ERR_DEV2_NAK

    def _err_send(self) -> int:
        return registers.registers.ERR_DEV1_SEND if self.index == 0 else registers.ERR_DEV2_SEND
