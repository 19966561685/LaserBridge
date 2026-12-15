"""主流程：监听两个信号计数器的变化 -> 改 S1/S2 -> 下发 SetVars。

规则（与现场工艺一致）：
  · 接头信号变化（换料）：S1 + 1，S2 重新从 1 开始
  · 打印信号变化（打完一件）：S1 不变，S2 + 1

上位机**不控制激光机启停**，只负责把变量准备好；激光机由硬件触发自行打码。
"""

from __future__ import annotations

import threading
import time

from . import registers as R
from .device import DeviceState, JobResult, LaserDevice
from .jobs import make_setvars_job

MAX_DELTA_WARN = 50      # 一次轮询内信号跳变超过这个值就告警（多半是节拍异常）


class PrintCoordinator(threading.Thread):
    def __init__(self, devices: list[LaserDevice], store, bus, logger, cfg: dict | None = None,
                 pad_width: int = 4, wake_event: threading.Event | None = None) -> None:
        super().__init__(name="coordinator", daemon=True)
        self.devices = devices
        self.store = store
        self.bus = bus
        self.log = logger
        self.pad_width = int(pad_width)
        # 打印信号的语义决定号怎么发：
        #   send_first   —— 打印信号是"这一件要打"的触发（先按当前号发，再 +1 备下一件）
        #   advance_first—— 打印信号是"这一件已打完"的回执（先 +1，把下一件的号发进去）
        self.print_order = str((cfg or {}).get("order", "send_first"))
        # 一次轮询里 PLC 计数可能跳多件（产线快于轮询），逐件补发但要有上限，防止 8000 号那种情况
        self.max_catchup = int((cfg or {}).get("max_catchup", 10))
        self.send_timeout = float((cfg or {}).get("send_timeout_s", 4.0))
        self._stop_event = threading.Event()
        self._synced: dict[int, bool] = {}
        self._resync_request: tuple[int, int] | None = None
        # 由界面注入：清 PLC 复位请求位（回调，避免协调器直接依赖 PlcLink）
        self.reset_clear = None
        self.wake_event = wake_event

    def stop(self) -> None:
        self._stop_event.set()

    def resync_counters(self, joint: int, print_seq: int) -> None:
        """人工改过 PLC 计数器后，把比较基线跟过去，避免被误判成“计数器回退”。

        同时立刻刷新共享状态，防止主循环拿旧快照算出一次假增量。
        """
        joint, print_seq = int(joint), int(print_seq)
        self.store.update(joint_seq=joint, print_seq=print_seq)
        self._resync_request = (joint, print_seq)

    # ------------------------------------------------------------ 主循环
    def run(self) -> None:
        last_joint: int | None = None
        last_print: int | None = None

        while not self._stop_event.is_set():
            st = self.store.snapshot()

            req = self._resync_request
            if req is not None:
                self._resync_request = None
                last_joint, last_print = req
                self.log.info("计数器基线已重同步：接头=%s 打印=%s", req[0], req[1])
                self.bus.machine_state.emit(st)
                self._stop_event.wait(0.03)
                continue      # 本轮不做任何增减，避免用旧快照算出假增量

            if last_joint is None:
                last_joint, last_print = st.joint_seq, st.print_seq
                self._sync_ready_devices(st, initial=True)

            changed = False
            reason = ""

            # 接头信号（换料）：S1+1，S2 归 1
            if st.joint_seq != last_joint:
                delta = self._delta(last_joint, st.joint_seq, "接头信号")
                last_joint = st.joint_seq
                if delta:
                    st = self.store.update(s1=st.s1 + delta, s2=1)
                    reason = "接头信号"
                    changed = True
                    self.log.info(
                        "接头信号 ×%d（换料）→ S1=%s，S2 重置为 %s",
                        delta, self._fmt(st.s1), self._fmt(st.s2),
                    )

            # 打印信号：S1 不变，S2 处理（顺序由 print_order 决定）
            if st.print_seq != last_print:
                delta = self._delta(last_print, st.print_seq, "打印信号")
                last_print = st.print_seq
                if delta:
                    if self.print_order == "advance_first":
                        st = self.store.update(s2=st.s2 + delta)
                        reason = (reason + "+" if reason else "") + "打印信号"
                        changed = True
                        self.log.info(
                            "打印信号 ×%d → S1=%s（不变），S2=%s（已下发下一件）",
                            delta, self._fmt(st.s1), self._fmt(st.s2),
                        )
                    else:
                        # 先按“这一件”的号下发（此时 S2 还是 0001），再逐件推进
                        base = st.s2
                        burst = min(delta, self.max_catchup)
                        delivered = 0
                        for i in range(burst):
                            item = self.store.update(s2=base + i)
                            if not item.sending:
                                self.log.warning(
                                    "软件已停止运行，本件 %s/%s 未下发",
                                    self._fmt(item.s1), self._fmt(item.s2),
                                )
                                break
                            reason_i = "打印信号" if burst == 1 else f"打印信号 {i + 1}/{burst}"
                            if not self._send_values(item, reason_i):
                                self.log.error("第 %d/%d 件下发失败，后续不再补发", i + 1, burst)
                                break
                            delivered += 1

                        st = self.store.update(s2=base + delta)
                        if delta == 1:
                            self.log.info(
                                "打印信号 ×1 → 已下发 S1=%s S2=%s，下一件 S2=%s",
                                self._fmt(st.s1), self._fmt(base), self._fmt(st.s2),
                            )
                        else:
                            self.log.info(
                                "打印信号 ×%d → 逐件补发 %d 件（%s~%s），S2 现为 %s",
                                delta, delivered, self._fmt(base),
                                self._fmt(base + delivered - 1) if delivered else "-", self._fmt(st.s2),
                            )
                        if delta > burst:
                            self.log.warning(
                                "打印信号一次跳 %d 件，超过单次补发上限 %d（请检查 PLC 计数与节拍）",
                                delta, burst,
                            )
                        changed = False   # 本件已发；不要再把“下一件”的号刷给激光机

            # 复位请求（电平式）：PLC 置 1 → S1、S2 归 0001 → 软件把该地址清 0
            if st.reset_req:
                st = self.store.update(s1=1, s2=1, reset_req=0)
                reason = (reason + "+" if reason else "") + "复位"
                changed = True
                self.log.info("收到复位请求 → S1、S2 重置为 0001，并回清请求位")
                if self.reset_clear is not None and not self.reset_clear():
                    self.log.warning("复位请求位清除失败，下一轮轮询会再次触发复位")

            if changed:
                if st.sending:
                    self._send_values(st, reason)
                else:
                    self.log.warning("软件已停止运行，新值 %s/%s 未下发", self._fmt(st.s1), self._fmt(st.s2))

            self._sync_ready_devices(st)
            self.bus.machine_state.emit(st)
            if self.wake_event is not None:
                self.wake_event.wait(0.2)      # 有信号立刻醒，没事就 200ms 兜底
                self.wake_event.clear()
            else:
                self._stop_event.wait(0.03)

    # ------------------------------------------------------------ 基础动作
    def _fmt(self, value: int) -> str:
        return R.format_var(value, self.pad_width)

    def _delta(self, old: int, new: int, name: str) -> int:
        delta = new - old
        if delta < 0:
            self.log.warning("%s 计数回退（%s → %s），视为 PLC 复位，仅同步基线", name, old, new)
            return 0
        if delta > MAX_DELTA_WARN:
            self.log.warning("%s 一次变化 %d 次，请检查 PLC 节拍或轮询周期", name, delta)
        return delta

    def _send_values(self, st, reason: str, only: list[LaserDevice] | None = None) -> bool:
        """下发一组变量；返回是否至少有一台设备成功收到。"""
        active = [d for d in (only or self.devices) if d.enabled and d.state == DeviceState.READY]
        if not active:
            self.log.warning("没有就绪的设备，变量 %s/%s 未下发", self._fmt(st.s1), self._fmt(st.s2))
            return False

        futures = []
        for dev in active:
            fut = dev.submit(
                make_setvars_job(st.s1, st.s2, self.pad_width, reason), ttl=self.send_timeout
            )
            futures.append((dev, fut))

        errcode = R.ERR_NONE
        delivered = False
        # 两台设备各自在自己的线程里并行下发：这里共用一个总超时，
        # 一台慢/失败不能拖住另一台（原实现是“逐台各等 1.5s”，会叠加成 3s）。
        deadline = time.monotonic() + self.send_timeout
        for dev, fut in futures:
            remain = max(0.05, deadline - time.monotonic())
            try:
                res: JobResult = fut.result(timeout=remain)
            except Exception:  # noqa: BLE001
                res = JobResult(False, f"下发超时（{remain:.1f}s）",
                                R.ERR_DEV1_SEND if dev.index == 0 else R.ERR_DEV2_SEND)
            if not res.ok:
                errcode = res.errcode or (R.ERR_DEV1_SEND if dev.index == 0 else R.ERR_DEV2_SEND)
                self.log.error("[%s] 下发失败：%s", dev.name, res.message)
            else:
                delivered = True

        if errcode:
            self.store.update(errcode=errcode)
        elif self.store.snapshot().errcode in (
            R.ERR_DEV1_NAK, R.ERR_DEV2_NAK, R.ERR_DEV1_SEND, R.ERR_DEV2_SEND
        ):
            self.store.update(errcode=R.ERR_NONE)
        return delivered

    def _sync_ready_devices(self, st, initial: bool = False) -> None:
        """设备刚连上（或断线重连）时，补发一次当前值，避免激光机里还是旧码。"""
        for dev in self.devices:
            ready = dev.state == DeviceState.READY and dev.enabled
            if ready and not self._synced.get(dev.index):
                self._synced[dev.index] = True
                self.log.info("[%s] 已就绪，下发当前变量 S1=%s S2=%s",
                              dev.name, self._fmt(st.s1), self._fmt(st.s2))
                self._send_values(st, "连接初始化", only=[dev])
            elif not ready:
                self._synced[dev.index] = False
