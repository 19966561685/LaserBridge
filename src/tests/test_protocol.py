"""协议层单元测试：python -m unittest src.tests.test_protocol -v"""

from __future__ import annotations

import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from laserbridge import protocol  # noqa: E402


class TestEncode(unittest.TestCase):
    def test_start(self):
        self.assertEqual(protocol.encode("Start"), b"Start;\r\n")

    def test_setvars(self):
        self.assertEqual(
            protocol.encode("SetVars", ["S1", "1001", "S2", "1"]),
            b"SetVars;S1;1001;S2;1;\r\n",
        )


class TestParse(unittest.TestCase):
    def test_ack_no_args(self):
        r = protocol.parse(b"\x06;0000;")
        self.assertTrue(r.ok)
        self.assertEqual(r.code, "0000")
        self.assertEqual(r.args, [])

    def test_ack_with_args(self):
        r = protocol.parse(b"\x06;0000;LaserStatusMarking;")
        self.assertTrue(r.ok)
        self.assertEqual(r.args, ["LaserStatusMarking"])

    def test_ack_counter(self):
        r = protocol.parse(b"\x06;0000;51;")
        self.assertEqual(r.args[0], "51")

    def test_nak(self):
        r = protocol.parse(b"\x15;41013;")
        self.assertFalse(r.ok)
        self.assertEqual(r.code, "41013")

    def test_text_ack_compat(self):
        r = protocol.parse(b"<ACK>;0000;LaserStatusReady;")
        self.assertTrue(r.ok)
        self.assertEqual(r.args, ["LaserStatusReady"])

    def test_event_is_ignored(self):
        with self.assertRaises(protocol.ProtocolError):
            protocol.parse(b"Event;StatusChanged;LaserStatusReady;0;")

    def test_negative_code(self):
        r = protocol.parse(b"\x06;0000;-1;")
        self.assertEqual(r.args[0], "-1")


if __name__ == "__main__":
    unittest.main()
