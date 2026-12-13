"""PLC 侧：轮询寄存器 + 回写状态（Modbus TCP 客户端）。"""

from __future__ import annotations

import threading
import time

from . import registers as R
from .modbus import ModbusError, ModbusTcpClient


class PlcLink(threading.Thread):
    def __init__(self, cfg: dict, bus, store, logger) -> None:
        super().__init__(name="plc-link", daemon=True)
        self.cfg = cfg
        self.bus = bus
        self.store = store
        self.log = logger
        self._stop_event = threading.Event()

        self.client = ModbusTcpClient(
            cfg["host"],
            cfg.get("port", 502),
            cfg.get("unit_id", 1),
            float(cfg.get("timeout_ms", 1000)) / 1000.0,
        )
        self.poll_s = float(cfg.get("poll_ms", 150)) / 1000.0
        self.hb_timeout_s = float(cfg.get("heartbeat_timeout_s", 2.5))

        self._last_hb: int | None = None
        self._last_hb_change = 0.0
        self._last_written: list[int] | None = None
        self._last_write_ts = 0.0
        self._sw_heartbeat = 0
        self._online_reported = False
        # Modbus TCP 是单连接、按事务号匹配应答的，界面上要插入“写计数器”时
        # 必须和轮询串行化，否则两个事务的应答会互相错位。
        self._io_lock = threading.Lock()
        self._params_pending: tuple[int, int] | None = None
        # 信号变化时唤醒协调器，省掉固定轮询间隔带来的延迟
        self.wake_event: threading.Event | None = None

    # ------------------------------------------------------------ 生命周期
    def stop(self) -> None:
        self._stop_event.set()
        self.client.close()

    # ------------------------------------------------------------ 写计数器
    def write_counters(self, joint: int, print_seq: int) -> tuple[bool, str, tuple[int, int] | None]:
        """把接头/打印信号计数器写成指定值。

        两个 DINT 在 40004~40007 上正好连续（接头高/低字 + 打印高/低字），
        用一次 FC16 原子写完，避免 PLC 在中间读到一半新一半旧。

        注意：PLC 侧是 INCD 累加，这里写进去后 PLC 会从新值继续累加；
        写到一半刚好来一个脉冲时，回读值会比写入值大一点，属正常。
        返回值第三项是回读到的真实值，调用方应以它作为新的比较基线。
        """
        if not self.client.connected:
            return False, "PLC 未连接", None

        joint = max(0, int(joint))
        print_seq = max(0, int(print_seq))
        jh, jl = R.from_dint(joint)
        ph, pl = R.from_dint(print_seq)

        try:
            with self._io_lock:
                self.client.write_registers(
                    R.BASE_HOLDING + R.OFF_JOINT_SEQ, [jh, jl, ph, pl]
                )
                regs = self.client.read_holding(R.BASE_HOLDING, R.REG_COUNT)
        except ModbusError as exc:
            self.client.close()
            return False, f"写入失败：{exc}", None

        rj = R.to_dint(regs, R.OFF_JOINT_SEQ)
        rp = R.to_dint(regs, R.OFF_PRINT_SEQ)
        if rj < joint or rp < print_seq:
            return False, f"回读不一致（接头 {rj}/{joint}，打印 {rp}/{print_seq}）", None
        self.log.info("计数器已写入：接头 %s，打印 %s（回读 接头 %s 打印 %s）",
                      joint, print_seq, rj, rp)
        return True, f"已写入 接头={rj} 打印={rp}", (rj, rp)

    # ------------------------------------------------------------ 主循环
    def run(self) -> None:
        next_connect_try = 0.0
        while not self._stop_event.is_set():
            now = time.monotonic()

            if not self.client.connected:
                if now >= next_connect_try:
                    try:
                        self.client.connect()
                        self.log.info("PLC %s:%s 已连接", self.cfg["host"], self.cfg.get("port", 502))
                    except ModbusError as exc:
                        self.store.update(plc_online=False, plc_heartbeat_ok=False)
                        self._emit_offline(str(exc))
                        next_connect_try = now + 2.0
                self._stop_event.wait(0.2)
                continue

            try:
                with self._io_lock:
                    regs = self.client.read_holding(R.BASE_HOLDING, R.REG_COUNT)
            except ModbusError as exc:
                self.client.close()
                self.store.update(plc_online=False, plc_heartbeat_ok=False)
                self._emit_offline(f"读取失败：{exc}")
                next_connect_try = now + 1.0
                continue

            self._apply(regs, now)
            self._write_back_if_needed(now)
            self._flush_params()
            self._stop_event.wait(self.poll_s)

    # ------------------------------------------------------------ 复位请求
    def clear_reset(self) -> bool:
        """把复位请求地址 VD1014 清 0（电平式：PLC 置 1，软件处理完清 0）。"""
        if not self.client.connected:
            return False
        try:
            with self._io_lock:
                self.client.write_registers(R.BASE_HOLDING + R.OFF_RESET_REQ, [0, 0])
        except ModbusError as exc:
            self.client.close()
            self.log.warning("清复位请求失败：%s", exc)
            return False
        self.store.update(reset_req=0)
        return True

    # ------------------------------------------------------------ 参数区
    def set_params(self, interval_pulses: int, compensation_pulses: int) -> None:
        """登记要写入 PLC 的参数；连上 PLC 后自动补写一次。"""
        self._params_pending = (max(0, int(interval_pulses)), max(0, int(compensation_pulses)))

    def write_params(self, interval_pulses: int, compensation_pulses: int) -> tuple[bool, str]:
        """写产品间隔脉冲 / 补偿脉冲，写完回读校验。"""
        if not self.client.connected:
            return False, "PLC 未连接"
        ih, il = R.from_dint(max(0, int(interval_pulses)))
        ch, cl = R.from_dint(max(0, int(compensation_pulses)))
        try:
            with self._io_lock:
                self.client.write_registers(
                    R.BASE_HOLDING + R.OFF_PARAM_INTERVAL, [ih, il, ch, cl]
                )
                regs = self.client.read_holding(R.BASE_HOLDING, R.REG_COUNT)
        except ModbusError as exc:
            self.client.close()
            return False, f"写入失败：{exc}"

        ri = R.to_dint(regs, R.OFF_PARAM_INTERVAL)
        rc = R.to_dint(regs, R.OFF_PARAM_COMPENSATION)
        if ri != int(interval_pulses) or rc != int(compensation_pulses):
            return False, f"回读不一致（间隔 {ri}/{interval_pulses}，补偿 {rc}/{compensation_pulses}）"
        self.log.info("参数已写入 PLC：打码间隔=%s 棒号补偿=%s", ri, rc)
        return True, f"已写入 间隔={ri} 补偿={rc}"

    def _flush_params(self) -> None:
        if self._params_pending is None:
            return
        ok, msg = self.write_params(*self._params_pending)
        if ok:
            self._params_pending = None
        else:
            self.log.warning("产品参数写入失败，稍后重试：%s", msg)

    # ------------------------------------------------------------ 解析
    def _apply(self, regs: list[int], now: float) -> None:
        plc_hb = regs[R.OFF_PLC_HEARTBEAT]
        joint_seq = R.to_dint(regs, R.OFF_JOINT_SEQ)
        print_seq = R.to_dint(regs, R.OFF_PRINT_SEQ)
        reset_req = R.to_dint(regs, R.OFF_RESET_REQ)

        if self._last_hb is None or plc_hb != self._last_hb:
            self._last_hb = plc_hb
            self._last_hb_change = now

        hb_ok = (now - self._last_hb_change) <= self.hb_timeout_s

        if self.wake_event is not None:
            prev = self.store.snapshot()
            if (joint_seq != prev.joint_seq or print_seq != prev.print_seq
                    or reset_req != prev.reset_req):
                self.wake_event.set()

        snapshot = self.store.update(
            plc_online=True,
            plc_heartbeat=plc_hb,
            plc_heartbeat_ok=hb_ok,
            joint_seq=joint_seq,
            print_seq=print_seq,
            reset_req=reset_req,
        )
        # 心跳恢复时清掉自己写下的通讯错误，但不覆盖下发流程设置的其它错误码
        if hb_ok and snapshot.errcode == R.ERR_PLC_COMM:
            snapshot = self.store.update(errcode=R.ERR_NONE)
        elif not hb_ok:
            snapshot = self.store.update(errcode=R.ERR_PLC_COMM)

        if not self._online_reported:
            self._online_reported = True
            self.log.info("PLC 在线，接头=%s 打印=%s 复位=%s", joint_seq, print_seq, reset_req)
        self.bus.plc_state.emit(snapshot)

    def _emit_offline(self, detail: str) -> None:
        if self._online_reported:
            self._online_reported = False
            self.log.warning("PLC 通讯中断：%s", detail)
        try:
            self.bus.plc_state.emit(self.store.snapshot())
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------ 回写
    def _write_back_if_needed(self, now: float) -> None:
        # 软件心跳每 500ms 递增一次
        if now - self._last_write_ts >= 0.5:
            self._sw_heartbeat = (self._sw_heartbeat + 1) & 0xFFFF
            self._last_write_ts = now

        st = self.store.snapshot()
        status = 0
        if st.sending:
            status |= R.ST_SENDING
        if st.plc_heartbeat_ok:
            status |= R.ST_COMM_OK

        s1_hi, s1_lo = R.from_dint(st.s1)
        s2_hi, s2_lo = R.from_dint(st.s2)
        block = [
            self._sw_heartbeat,
            R.to_word(status),
            R.to_word(st.errcode),
            s1_hi,
            s1_lo,
            s2_hi,
            s2_lo,
            R.to_word(st.enable_mask),
        ]
        if block == self._last_written:
            return
        try:
            with self._io_lock:
                self.client.write_registers(R.BASE_HOLDING + R.OFF_SW_HEARTBEAT, block)
            self._last_written = block
        except ModbusError as exc:
            self._last_written = None
            self.client.close()
            self.log.warning("回写 PLC 失败：%s", exc)
