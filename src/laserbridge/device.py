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

from . import protocol, registers, vj7320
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
        # 连接校验与退避：串口能打开 ≠ 激光机在线，必须“问一句、有应答”才算连上
        self._probe_timeout = float(cfg.get("probe_timeout_ms", 700)) / 1000.0
        self._reconnect_s = float(cfg.get("reconnect_s", 5.0))
        self._next_connect_at = 0.0
        self.consecutive_failures = 0
        self.last_ok_at = 0.0
        # 激光机2 固定为 7320 老机型协议（配置里可用 "protocol" 覆盖，界面不暴露）
        self.protocol = str(cfg.get("protocol") or ("vj7320" if index == 1 else "ultimate"))
        self.is_legacy = self.protocol == "vj7320"
        self.last_vars: tuple[str, str] | None = None   # 7320 探活要重发这组值
        self._health_interval = 5.0 if self.is_legacy else 2.0
        # 7320 连续下发时可能只回一条 VOK（甚至不回），但变量其实已经写进去了。
        # 所以默认“不等应答”：写完即成功，避免误判断线；需要时可用 legacy_ack 打开。
        self.requires_legacy_ack = bool(cfg.get("legacy_ack", False))
        self._legacy_gap_s = float(cfg.get("legacy_gap_ms", 30)) / 1000.0
        self._legacy_last_write = 0.0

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
        self._probe_timeout = float(cfg.get("probe_timeout_ms", 700)) / 1000.0
        self._reconnect_s = float(cfg.get("reconnect_s", 5.0))
        self._next_connect_at = 0.0
        self.consecutive_failures = 0
        self.last_error = ""
        self.protocol = str(self.cfg.get("protocol") or ("vj7320" if self.index == 1 else "ultimate"))
        self.is_legacy = self.protocol == "vj7320"
        self._health_interval = 5.0 if self.is_legacy else 2.0
        # 7320 连续下发时可能只回一条 VOK（甚至不回），但变量其实已经写进去了。
        # 所以默认“不等应答”：写完即成功，避免误判断线；需要时可用 legacy_ack 打开。
        self.requires_legacy_ack = bool(cfg.get("legacy_ack", False))
        self._legacy_gap_s = float(cfg.get("legacy_gap_ms", 30)) / 1000.0
        self._legacy_last_write = 0.0
        self.state = DeviceState.OFFLINE
        self._emit_state("参数已更新")
        self.start()

    # ------------------------------------------------------------ 状态广播
    def diag_text(self) -> str:
        parts = [f"连续失败 {self.consecutive_failures} 次"]
        if self.last_ok_at:
            parts.append("最后成功 " + time.strftime("%H:%M:%S", time.localtime(self.last_ok_at)))
        return " · ".join(parts)

    def _emit_state(self, detail: str = "") -> None:
        try:
            self.bus.device_state.emit(self.index, self.state, detail or self.last_error)
            self.bus.device_diag.emit(self.index, self.diag_text())
        except Exception:  # noqa: BLE001
            pass

    def _fail(self, message: str) -> None:
        """连接失败：计数 + 退避，状态停在“故障”并保留原因，不要立刻重试刷屏。"""
        self.consecutive_failures += 1
        self.last_error = message
        self._next_connect_at = time.monotonic() + self._reconnect_s
        self._set_state(DeviceState.ERROR, message)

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
                wait_left = self._next_connect_at - time.monotonic()
                if wait_left > 0:
                    self._stop.wait(min(0.2, wait_left))
                    continue
                if not self._try_connect():
                    continue
                idle_check = time.monotonic()

            try:
                job, fut, deadline = self._queue.get(timeout=0.2)
            except queue.Empty:
                # 空闲时做一次轻量健康检查，避免“假在线”
                if time.monotonic() - idle_check > self._health_interval:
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
        if self.is_legacy:
            self._legacy_health_check()
            return
        try:
            r = self._send("GetStatusCode")
        except Exception as exc:  # noqa: BLE001  关停/链路抖动时静默重连
            self._close(silent=True)
            self._fail(f"通讯中断：{exc}")
            return
        if r.ok:
            if r.args and r.args[0] == "-1":
                self._set_state(DeviceState.ERROR, "激光机报警/故障")
            else:
                self._set_state(DeviceState.READY)

    def _drain_pending(self, budget: float) -> None:
        """把串口里已经到达的行读掉，最多花 budget 秒，不等待、不判定。"""
        transport = self._transport
        if transport is None:
            return
        deadline = time.monotonic() + budget
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            try:
                transport.read_frame(remaining)
            except TimeoutError:
                return
            except Exception:  # noqa: BLE001
                return

    def _legacy_health_check(self) -> None:
        """7320 没有 GetStatusCode，探活就是"把当前变量再下发一次"（幂等，收到 VOK 即在）。

        变量重发不会触发打标 —— 7320 的打标由它自己的硬件触发，设变量只是改内容。
        """
        if not self.requires_legacy_ack:
            return                       # 无应答模式：不主动探活，避免误判断线
        if self.last_vars is None:
            return                       # 还没下发过，等协调器补发
        try:
            self._send("SetVars", ["S1", self.last_vars[0], "S2", self.last_vars[1]], retries=0)
        except Exception as exc:  # noqa: BLE001
            self._close(silent=True)
            self._fail(f"VJ7320 通讯中断：{exc}")
            return
        self._set_state(DeviceState.READY)

    def _try_connect(self) -> bool:
        self._set_state(DeviceState.CONNECTING)
        try:
            transport = build_transport(self.cfg)
            transport.open()
        except TransportError as exc:
            hint = ""
            text = str(exc)
            if "PermissionError" in text or "拒绝访问" in text:
                hint = ("；Windows 对“端口不存在”和“端口被占用”都报拒绝访问，"
                        "请先在设备管理器确认该 COM 口存在，并关掉其它占用它的软件")
            self._fail(f"串口打不开：{exc}{hint}")
            return False

        # 关键：端口打开成功不代表对面是激光机，必须发一条命令并收到合法应答
        self._transport = transport

        if self.is_legacy:
            # 7320 没有 GetVersion / 状态查询：串口打开即视为链路可用，
            # 真正的在线确认由“下发变量收到 VOK”完成（协调器就绪后会立刻补发一次）
            self.consecutive_failures = 0
            self.last_error = ""
            self.last_vars = None
            self.last_ok_at = time.time()
            self._set_state(DeviceState.READY, f"{transport.name}  VJ7320（无版本查询，等待下发确认）")
            self.log.info("[%s] 串口已打开（VJ7320 老机型协议），版本/状态不可查询", self.name)
            return True
        try:
            r = self._send("GetVersion", retries=0, timeout=self._probe_timeout)
            ver = " / ".join(r.args) if r.ok else f"有应答({r.code})"
        except TransportError as exc:
            self._close(silent=True)
            self._fail(
                f"{transport.name} 已打开，但激光机无应答（{exc}；一个字节都没收到）——"
                f"重点查：波特率 {self.cfg.get('baudrate', 19200)} 是否与激光机一致、"
                f"RS232 交叉线（2/3 对调）、激光机是否处于 Remote 模式"
                + transport.warning()
            )
            return False

        self.consecutive_failures = 0
        self.last_error = ""
        self.last_ok_at = time.time()
        self._set_state(DeviceState.READY, f"{transport.name}  版本 {ver}")
        self.log.info("[%s] 已连接 %s，版本 %s", self.name, transport.name, ver)
        try:
            self.marking_counter = int(self._send("GetMarkingCounter").args[0])
        except Exception:  # noqa: BLE001
            self.marking_counter = None
        return True

    def _close(self, silent: bool = False) -> None:
        if self._transport is not None:
            self._transport.close()
            self._transport = None
            if not silent:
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
        if self.is_legacy:
            return self._send_legacy(cmd, args, timeout, retries)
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

    def _send_legacy(self, cmd: str, args=(), timeout: float | None = None,
                     retries: int | None = None) -> Result:
        """7320 老机型：只支持下发变量（VV + S1(4) + S2(4)），等 VOK。

        这台机器没有 GetVersion / GetStatusCode / Start / Stop，
        所以除 SetVars 之外的命令一律直接拒绝，避免发出它不认识的东西。
        """
        if cmd != "SetVars":
            raise TransportError(f"VJ7320 协议不支持命令 {cmd}")

        transport = self._transport
        if transport is None:
            raise TransportError("链路未建立")
        timeout = timeout or self._cmd_timeout
        attempts = (self._retries if retries is None else retries) + 1
        s1 = str(args[1]) if len(args) > 1 else "0001"
        s2 = str(args[3]) if len(args) > 3 else "0001"
        frame = vj7320.encode_vars(s1, s2)

        if not self.requires_legacy_ack:
            # 无应答模式：只保证“写进串口”，不回读判定。
            # 7320 是纯接收方，变量写进去就生效，打标由硬件触发，不需要回执。
            gap = self._legacy_gap_s - (time.monotonic() - self._legacy_last_write)
            if gap > 0:
                time.sleep(min(gap, 0.2))      # 给它的解析器留一行间隔，避免两条粘一起
            transport.write(frame)
            self._legacy_last_write = time.monotonic()
            self.last_vars = (vj7320.to_field(s1), vj7320.to_field(s2))
            self.last_ok_at = time.time()
            self._drain_pending(0.02)          # 迟到的 VOK 读掉，别留给下一条误判
            return Result(True, code="NOACK", args=list(self.last_vars))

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
                ok, text = vj7320.parse_reply(line)
                if ok:
                    self.last_vars = (vj7320.to_field(s1), vj7320.to_field(s2))
                    self.last_ok_at = time.time()
                    return Result(True, code=text, args=list(self.last_vars))
                self.log.debug("[%s] 忽略非预期应答：%s", self.name, text)
        raise TransportError(f"VV 下发无 VOK 应答（S1={s1} S2={s2}）")

    # ------------------------------------------------------------ 业务动作（在工作线程里被 job 调用）
    def _err_base(self) -> int:
        return registers.ERR_DEV1_COMM if self.index == 0 else registers.ERR_DEV2_COMM

    def _err_nak(self) -> int:
        return registers.ERR_DEV1_NAK if self.index == 0 else registers.ERR_DEV2_NAK

    def _err_send(self) -> int:
        return registers.registers.ERR_DEV1_SEND if self.index == 0 else registers.ERR_DEV2_SEND
