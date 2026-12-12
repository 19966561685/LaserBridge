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

    # ------------------------------------------------------------ 生命周期
    def stop(self) -> None:
        self._stop_event.set()
        self.client.close()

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
                regs = self.client.read_holding(R.BASE_HOLDING, R.REG_COUNT)
            except ModbusError as exc:
                self.client.close()
                self.store.update(plc_online=False, plc_heartbeat_ok=False)
                self._emit_offline(f"读取失败：{exc}")
                next_connect_try = now + 1.0
                continue

            self._apply(regs, now)
            self._write_back_if_needed(now)
            self._stop_event.wait(self.poll_s)

    # ------------------------------------------------------------ 解析
    def _apply(self, regs: list[int], now: float) -> None:
        plc_hb = regs[R.OFF_PLC_HEARTBEAT]
        joint_seq = R.to_dint(regs, R.OFF_JOINT_SEQ)
        print_seq = R.to_dint(regs, R.OFF_PRINT_SEQ)

        if self._last_hb is None or plc_hb != self._last_hb:
            self._last_hb = plc_hb
            self._last_hb_change = now

        hb_ok = (now - self._last_hb_change) <= self.hb_timeout_s

        snapshot = self.store.update(
            plc_online=True,
            plc_heartbeat=plc_hb,
            plc_heartbeat_ok=hb_ok,
            joint_seq=joint_seq,
            print_seq=print_seq,
        )
        # 心跳恢复时清掉自己写下的通讯错误，但不覆盖下发流程设置的其它错误码
        if hb_ok and snapshot.errcode == R.ERR_PLC_COMM:
            snapshot = self.store.update(errcode=R.ERR_NONE)
        elif not hb_ok:
            snapshot = self.store.update(errcode=R.ERR_PLC_COMM)

        if not self._online_reported:
            self._online_reported = True
            self.log.info("PLC 在线，接头信号=%s 打印信号=%s", joint_seq, print_seq)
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
            0,
        ]
        if block == self._last_written:
            return
        try:
            self.client.write_registers(R.BASE_HOLDING + R.OFF_SW_HEARTBEAT, block)
            self._last_written = block
        except ModbusError as exc:
            self._last_written = None
            self.client.close()
            self.log.warning("回写 PLC 失败：%s", exc)
