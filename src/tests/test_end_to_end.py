"""全链路测试：PLC 仿真器 -> 协调器 -> 两台激光机仿真器。

验证业务规则：
  · 接头信号（换料）→ S1+1，S2 重新为 1
  · 打印信号（打完一件）→ S2+1，S1 不变
  · 上位机只下发变量，从不发 Start/Stop

运行：python -m unittest tests.test_end_to_end -v
"""

from __future__ import annotations

import logging
import pathlib
import sys
import time
import types
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from laserbridge import registers as R  # noqa: E402
from laserbridge.coordinator import PrintCoordinator  # noqa: E402
from laserbridge.device import DeviceState, LaserDevice  # noqa: E402
from laserbridge.modbus import ModbusTcpClient  # noqa: E402
from laserbridge.plc_link import PlcLink  # noqa: E402
from laserbridge.state import MachineState, StateStore  # noqa: E402
from tools import laser_sim, plc_sim  # noqa: E402

PLC_PORT = 15031
LASER1_PORT = 17111
LASER2_PORT = 17112


def dummy_bus():
    return types.SimpleNamespace(
        device_state=types.SimpleNamespace(emit=lambda *a, **k: None),
        log=types.SimpleNamespace(emit=lambda *a, **k: None),
        machine_state=types.SimpleNamespace(emit=lambda *a, **k: None),
        plc_state=types.SimpleNamespace(emit=lambda *a, **k: None),
    )


def wait_for(cond, timeout=8.0, interval=0.05):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if cond():
            return True
        time.sleep(interval)
    return False


class TestEndToEnd(unittest.TestCase):
    def setUp(self):
        self.log = logging.getLogger("e2e")
        self.plc_server, self.plc_state = plc_sim.serve_in_thread(PLC_PORT)
        self.l1_server, self.l1 = laser_sim.serve_in_thread(LASER1_PORT)
        self.l2_server, self.l2 = laser_sim.serve_in_thread(LASER2_PORT)

        self.store = StateStore(MachineState(s1=1, s2=1, sending=True))

        def dev_cfg(name, port):
            return {
                "name": name,
                "enabled": True,
                "transport": "socket",
                "port": f"127.0.0.1:{port}",
                "baudrate": 19200,
                "protocol": "ultimate",   # 端到端测试用两台 Ultimate 仿真器
                "timeout_ms": 800,
                "retries": 2,
            }

        bus = dummy_bus()
        self.d1 = LaserDevice(0, "激光机1", dev_cfg("激光机1", LASER1_PORT), bus, self.log)
        self.d2 = LaserDevice(1, "激光机2", dev_cfg("激光机2", LASER2_PORT), bus, self.log)
        for dev in (self.d1, self.d2):
            dev.start()

        self.plc = PlcLink(
            {"host": "127.0.0.1", "port": PLC_PORT, "unit_id": 1, "poll_ms": 80,
             "timeout_ms": 800, "heartbeat_timeout_s": 2.5},
            bus, self.store, self.log,
        )
        self.plc.start()

        self.coord = PrintCoordinator(
            [self.d1, self.d2], self.store, bus, self.log,
            {"send_timeout_s": 3.0}, pad_width=4,
        )
        self.coord.reset_clear = self.plc.clear_reset
        self.coord.start()

        self.assertTrue(
            wait_for(lambda: self.d1.state == DeviceState.READY and self.d2.state == DeviceState.READY)
        )
        self.assertTrue(wait_for(lambda: self.store.snapshot().plc_online))

    def tearDown(self):
        self.coord.stop()
        self.plc.stop()
        for dev in (self.d1, self.d2):
            dev.shutdown()
        for srv in (self.plc_server, self.l1_server, self.l2_server):
            srv.shutdown()
            srv.server_close()

    # ------------------------------------------------------------ 规则
    def test_initial_values_pushed_on_connect(self):
        """设备连上后应自动补发当前变量（S1=1, S2=1 -> 0001/0001）。"""
        self.assertTrue(wait_for(lambda: self.l1.snapshot()["S1"] == "0001"))
        self.assertTrue(wait_for(lambda: self.l2.snapshot()["S1"] == "0001"))
        self.assertEqual(self.l1.snapshot()["S2"], "0001")

    def test_print_signal_sends_current_then_advances(self):
        """核心规则：打印信号是“这一件要打”，先发当前号，再把 S2+1 备下一件。"""
        self.assertTrue(wait_for(lambda: self.l1.snapshot()["S1"] == "0001"))

        self.plc_state.joint_pulse()                       # 换料
        self.assertTrue(wait_for(lambda: self.store.snapshot().s1 == 2))
        self.assertTrue(wait_for(lambda: self.l1.snapshot()["S1"] == "0002"))
        self.assertEqual(self.l1.snapshot()["S2"], "0001", "换料后第一件应是 0001")

        self.plc_state.print_pulse(1)                      # 第一件打印
        self.assertTrue(wait_for(lambda: self.store.snapshot().s2 == 2))
        time.sleep(0.3)
        self.assertEqual(self.l1.snapshot()["S2"], "0001", "打印信号那一刻下发的必须是 0001")
        self.assertEqual(self.l2.snapshot()["S2"], "0001")

        self.plc_state.print_pulse(1)                      # 第二件打印
        self.assertTrue(wait_for(lambda: self.store.snapshot().s2 == 3))
        self.assertTrue(wait_for(lambda: self.l1.snapshot()["S2"] == "0002"), "第二件应是 0002")
        st = self.store.snapshot()
        self.assertEqual(st.s1, 2, "打印信号不应改变 S1")

    def test_burst_print_signals(self):
        """一次轮询内跳多件：必须逐件补发，不能把中间号丢掉。"""
        self.assertTrue(wait_for(lambda: self.l1.snapshot()["S1"] == "0001"))
        self.plc_state.print_pulse(3)
        self.assertTrue(wait_for(lambda: self.store.snapshot().s2 == 4),
                        f"状态={self.store.snapshot()}")
        self.assertEqual(self.store.snapshot().s1, 1, "打印信号不应改变 S1")
        # 逐件补发后，激光机里应是最后一件的号 0003（而不是只发 0001）
        self.assertTrue(wait_for(lambda: self.l1.snapshot()["S2"] == "0003"),
                        f"激光机={self.l1.snapshot()}")

    def test_joint_signal_resets_s2(self):
        self.plc_state.print_pulse(5)
        self.assertTrue(wait_for(lambda: self.store.snapshot().s2 == 6))
        self.plc_state.joint_pulse()
        self.assertTrue(wait_for(lambda: self.store.snapshot().s1 == 2),
                        f"状态={self.store.snapshot()}")
        st = self.store.snapshot()
        self.assertEqual(st.s1, 2, "接头信号应让 S1+1")
        self.assertEqual(st.s2, 1, "接头信号应让 S2 归 1")
        self.assertTrue(wait_for(lambda: self.l1.snapshot()["S2"] == "0001"))
        self.assertEqual(self.l1.snapshot()["S1"], "0002")

    def test_full_sequence_two_batches(self):
        """换料 → 打 3 件 → 再换料 → 打 1 件。"""
        self.assertTrue(wait_for(lambda: self.l1.snapshot()["S1"] == "0001"))

        self.plc_state.print_pulse(3)
        self.assertTrue(wait_for(lambda: self.store.snapshot().s2 == 4))

        self.plc_state.joint_pulse()          # 第 2 根料
        self.assertTrue(wait_for(lambda: self.store.snapshot().s1 == 2))
        self.assertTrue(wait_for(lambda: self.store.snapshot().s2 == 1))

        self.plc_state.print_pulse(1)
        self.assertTrue(wait_for(lambda: self.store.snapshot().s2 == 2))
        st = self.store.snapshot()
        self.assertEqual((st.s1, st.s2), (2, 2))
        self.assertTrue(wait_for(lambda: self.l2.snapshot()["S1"] == "0002"))
        self.assertEqual(self.l2.snapshot()["S2"], "0001", "先发后加：激光机里是这一件的号")

    def test_only_one_device_enabled(self):
        self.d2.enabled = False
        self.assertTrue(wait_for(lambda: self.l1.snapshot()["S1"] == "0001"))
        before = self.l2.snapshot()["S2"]

        self.plc_state.print_pulse(1)                       # 第一件：发的还是 0001
        self.assertTrue(wait_for(lambda: self.store.snapshot().s2 == 2))
        self.assertEqual(self.l1.snapshot()["S2"], "0001")

        self.plc_state.print_pulse(1)                       # 第二件：这才发 0002
        self.assertTrue(wait_for(lambda: self.store.snapshot().s2 == 3))
        self.assertTrue(wait_for(lambda: self.l1.snapshot()["S2"] == "0002"))
        self.assertEqual(self.l2.snapshot()["S2"], before, "未启用的设备不应收到新值")

    def test_counter_correction(self):
        """人工校正 PLC 计数器：写入后不应被误判为回退，S1/S2 保持不变。"""
        self.plc_state.print_pulse(5)
        self.assertTrue(wait_for(lambda: self.store.snapshot().s2 == 6))

        ok, msg, actual = self.plc.write_counters(3, 0)
        self.assertTrue(ok, msg)
        self.assertEqual(actual, (3, 0))

        self.coord.resync_counters(*actual)
        time.sleep(0.6)
        st = self.store.snapshot()
        self.assertEqual(st.print_seq, 0)
        self.assertEqual(st.joint_seq, 3)
        self.assertEqual((st.s1, st.s2), (1, 6), "校正计数器不应改变 S1/S2")

        # 校正之后 PLC 继续累加：打一件 → 打印信号 0→1 → S2 6→7
        self.plc_state.print_pulse(1)
        self.assertTrue(wait_for(lambda: self.store.snapshot().s2 == 7),
                        f"状态={self.store.snapshot()}")

    def test_reset_request_level(self):
        """复位是电平式：PLC 置 1 → S1/S2 归 1 并下发 → 软件把该地址清回 0。"""
        self.plc_state.print_pulse(3)
        self.assertTrue(wait_for(lambda: self.store.snapshot().s2 == 4))
        self.plc_state.joint_pulse()
        self.assertTrue(wait_for(lambda: self.store.snapshot().s1 == 2))
        self.plc_state.print_pulse(2)
        self.assertTrue(wait_for(lambda: self.store.snapshot().s2 == 3))

        self.plc_state.request_reset()
        self.assertTrue(
            wait_for(lambda: (self.store.snapshot().s1, self.store.snapshot().s2) == (1, 1)),
            f"状态={self.store.snapshot()}",
        )
        # 软件必须把请求位清回 0，否则会无限重复复位
        self.assertTrue(wait_for(lambda: self.plc_state.snapshot()["reset"] == 0), "复位请求位未清除")
        self.assertEqual(self.store.snapshot().reset_req, 0)

        self.assertTrue(wait_for(lambda: self.l1.snapshot()["S2"] == "0001"))
        self.assertTrue(wait_for(lambda: self.l2.snapshot()["S2"] == "0001"))
        self.assertEqual(self.l1.snapshot()["S1"], "0001")

        # 清位后不应再触发：再打一件，S2 应为 2
        self.plc_state.print_pulse(1)
        self.assertTrue(wait_for(lambda: self.store.snapshot().s2 == 2))

    def test_enable_mask_written_to_plc(self):
        """启用状态回写到 VW1038：仅1号=1 仅2号=2 都启用=3 都不启用=0。"""
        client = ModbusTcpClient("127.0.0.1", PLC_PORT, 1, 1.0)
        client.connect()
        try:
            for mask in (1, 2, 3, 0):
                self.store.update(enable_mask=mask)
                self.assertTrue(
                    wait_for(lambda m=mask: client.read_holding(0, R.REG_COUNT)[R.OFF_DEV_ENABLE] == m),
                    f"启用状态 {mask} 未回写",
                )
        finally:
            client.close()

    def test_param_write(self):
        """产品间隔/补偿脉冲写入 PLC 并回读。"""
        ok, msg = self.plc.write_params(500, 20)
        self.assertTrue(ok, msg)
        snap = self.plc_state.snapshot()
        self.assertEqual(snap["interval"], 500)
        self.assertEqual(snap["compensation"], 20)

    def test_param_auto_push_on_connect(self):
        """set_params 登记后，轮询线程应自动写入 PLC。"""
        self.plc.set_params(123, 45)
        self.assertTrue(
            wait_for(lambda: self.plc_state.snapshot()["interval"] == 123),
            "参数未自动下发",
        )
        self.assertEqual(self.plc_state.snapshot()["compensation"], 45)

    def test_never_starts_marking(self):
        """全程不允许触发打标：两台仿真器的打标计数必须保持 0。"""
        self.plc_state.joint_pulse()
        self.assertFalse(self.d1.state == DeviceState.OFFLINE)
        self.plc_state.print_pulse(3)
        self.assertTrue(wait_for(lambda: self.store.snapshot().s2 == 4))
        time.sleep(0.3)
        self.assertEqual(self.l1.snapshot()["counter"], 0)
        self.assertEqual(self.l2.snapshot()["counter"], 0)


if __name__ == "__main__":
    unittest.main()
