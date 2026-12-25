"""State machine rules that the recorded session does not cover: power from voltage × current, the charger counter (DP25)
when the car is unplugged unseen, and the "not drawing current" warning. All values are made up.
"""

from __future__ import annotations

import base64
import sqlite3
import unittest
from unittest import mock

from evsarj.config import Settings
from evsarj.db import DB
from evsarj.monitor import Monitor
from evsarj.reports import Reports
from tools.replay import Clock, PrintSink

VOLT = 230


def phase(amp: float) -> str:
    """Raw phase record as the charger sends it: its own power counts only the whole amps."""
    return base64.b64encode((VOLT * 10).to_bytes(2, "big") + round(amp * 1000).to_bytes(3, "big") + (VOLT * int(amp)).to_bytes(2, "big")).decode()


def dump(state: str, counter: int | None = None, power: int = 0) -> dict:
    """Status reply after (re)connecting. Like the real one it has no phase data, and no counter before the first record."""
    d = {"3": state, "4": 32, "9": power, "10": 0, "14": "charge_now", "18": True, "23": "V1"}
    if counter is not None:
        d["25"] = counter
    return d


class Bench:
    """A Monitor with an in-memory database and its own clock; the methods play the charger."""

    def __init__(self):
        self.db = DB(":memory:")
        self.clock = Clock()
        self.clock.t = 1_800_000_000.0
        self.start_bot()

    def start_bot(self) -> None:
        settings = Settings()
        self.sink = PrintSink(settings.tz, self.clock, verbose=False)
        self.mon = Monitor(settings, self.db, self.sink, Reports(settings), now_fn=self.clock.now)

    def stop_bot(self, seconds: int) -> None:
        self.mon._persist_session()  # what App.run does on shutdown
        self.clock.t += seconds

    def connect(self, status: dict, outage_s: float = 0) -> None:
        self.mon.on_conn(self.clock.t, "online", {"outage_s": outage_s})
        self.mon.on_dps(self.clock.t, status, snapshot=True)

    def disconnect(self) -> None:
        self.mon.on_conn(self.clock.t, "offline", {"since": self.clock.t})

    def push(self, **dps) -> None:
        self.mon.on_dps(self.clock.t, {k.removeprefix("dp"): v for k, v in dps.items()})

    def wait(self, seconds: int) -> None:
        step = 1 if seconds <= 30 else 5
        for _ in range(seconds // step):
            self.clock.t += step
            self.mon.on_tick(self.clock.t)

    def current(self, amp: float) -> None:
        """New current on all phases: the phase records arrive one by one, the total last."""
        for dp in ("6", "7", "8"):
            self.push(**{dp: phase(amp)})
        self.push(dp9=3 * VOLT * int(amp))

    def charge(self, amp: float, seconds: int) -> None:
        for _ in range(seconds // 10):
            self.current(amp)
            self.clock.t += 10
            self.mon.on_tick(self.clock.t)

    def plug_in(self, amp: float = 0.0) -> None:
        self.push(dp3="charger_wait")
        self.wait(10)
        self.push(dp3="charger_charging")
        if amp:
            self.current(amp)

    def events(self) -> list[str]:
        return [e[1] for e in self.sink.events]

    def last_session(self) -> dict:
        return dict(self.db.q1("SELECT * FROM sessions ORDER BY id DESC LIMIT 1"))


def idle_bench(counter: int | None = None) -> Bench:
    b = Bench()
    b.connect(dump("charger_free", counter))
    b.wait(10)
    return b


class PowerTests(unittest.TestCase):
    """The charger reports 230 V × 7.7 A as 230 × 7 W; 3 × 1.771 = 5.313 kW is what the car takes."""

    def test_power_and_energy_are_voltage_times_current(self):
        b = idle_bench()
        b.plug_in(7.7)
        b.charge(7.7, 600)
        self.assertAlmostEqual(b.mon.st.power_kw, 5.313)
        self.assertAlmostEqual(b.mon.sess.peak_kw, 5.313)
        self.assertAlmostEqual(b.mon.sess.energy_calc, 5.313 / 6, places=3)

    def test_live_message_and_samples_show_the_same_phase_power(self):
        b = idle_bench()
        b.plug_in(7.7)
        b.charge(7.7, 60)
        text = b.mon.R.live_status(b.mon.sess, b.mon.st, b.clock.t)
        self.assertIn("Power 5.3 kW", text)
        self.assertIn("A: 230 V · 7.7 A · 1.77 kW", text)
        row = b.db.q1("SELECT * FROM samples ORDER BY id DESC LIMIT 1")
        self.assertAlmostEqual(row["pa"], 1.771)
        self.assertAlmostEqual(row["power_kw"], row["pa"] + row["pb"] + row["pc"])

    def test_phase_data_before_the_total_do_not_start_a_charge(self):
        b = idle_bench()
        b.plug_in()
        b.push(dp6=phase(7.7))
        b.wait(30)
        self.assertEqual(b.mon.st.power_kw, 0.0)
        self.assertIsNone(b.mon.sess.seg)

    def test_stale_phase_data_after_the_total_do_not_delay_the_end(self):
        b = idle_bench()
        b.plug_in(7.7)
        b.charge(7.7, 300)
        ended = b.clock.t
        b.push(dp9=0)  # the phase records still say 7.7 A
        b.wait(65)
        self.assertEqual(b.events()[-1], "car_stopped")
        self.assertEqual(b.mon.sess.charge_end_ts, ended)

    def test_total_is_used_while_there_are_no_phase_data(self):
        b = idle_bench()
        b.plug_in()
        b.push(dp9=4830)
        b.wait(15)
        self.assertEqual(b.mon.st.power_kw, 4.83)
        self.assertEqual(b.events()[-1], "charging_started")

    def test_residual_current_before_the_total_does_not_backdate_the_end(self):
        b = idle_bench()
        b.plug_in(7.7)
        b.charge(7.7, 660)  # steady power: the last change of DP9 is 11 minutes ago
        for dp, amp in (("dp6", 0.1), ("dp7", 0.0), ("dp8", 0.0)):  # the phases drop first, a few W are left on one
            b.push(**{dp: phase(amp)})
        b.wait(5)
        self.assertIsNotNone(b.mon.sess.seg)
        ended = b.clock.t
        b.push(dp9=0)
        b.wait(65)
        self.assertEqual(b.events()[-1], "car_stopped")
        self.assertEqual(b.mon.sess.charge_end_ts, ended)


class CounterTests(unittest.TestCase):
    """DP25 of a car that was unplugged while the bot could not see it."""

    def charging_bench(self) -> Bench:
        b = idle_bench(counter=123)  # 1.23 kWh is the previous session
        b.plug_in(7.7)
        b.charge(7.7, 600)
        return b

    def test_unplugged_while_the_connection_was_lost(self):
        b = self.charging_bench()
        b.disconnect()
        b.wait(300)
        b.connect(dump("charger_free", counter=95), outage_s=300)
        b.wait(30)
        s = b.last_session()
        self.assertEqual((s["closed"], s["energy_device_kwh"], s["energy_kwh"]), (1, 0.95, 0.95))

    def test_unplugged_while_the_bot_was_down(self):
        b = self.charging_bench()
        b.stop_bot(600)
        b.start_bot()
        b.connect(dump("charger_free", counter=95))
        s = b.last_session()
        self.assertEqual((s["closed"], s["energy_device_kwh"], s["energy_kwh"]), (1, 0.95, 0.95))

    def test_replugged_while_the_bot_was_down(self):
        b = self.charging_bench()
        b.stop_bot(600)
        b.start_bot()
        b.connect(dump("charger_wait", counter=95))
        b.wait(30)
        self.assertEqual(b.events(), ["device_record"])
        b.push(dp18=False, dp25=40)
        b.push(dp3="charger_free")
        b.wait(30)
        s = b.last_session()
        self.assertEqual((s["energy_device_kwh"], s["energy_device2_kwh"], s["energy_kwh"]), (0.95, 0.4, 1.35))

    def test_known_value_in_a_dump_is_not_a_new_record(self):
        b = self.charging_bench()
        b.disconnect()
        b.wait(300)
        b.connect(dump("charger_free", counter=123), outage_s=300)
        b.wait(30)
        s = b.last_session()
        self.assertEqual((s["closed"], s["energy_device_kwh"]), (1, None))

    def test_first_value_ever_is_not_booked(self):
        b = Bench()
        b.connect(dump("charger_wait"))
        b.stop_bot(600)
        b.start_bot()
        b.connect(dump("charger_free", counter=1749))  # nothing to compare with: it may be an old session
        s = b.last_session()
        self.assertEqual((s["closed"], s["energy_device_kwh"]), (1, None))

    def test_first_value_ever_is_the_baseline_for_the_next(self):
        b = Bench()
        b.connect(dump("charger_wait", counter=1749))
        b.stop_bot(600)
        b.start_bot()
        b.connect(dump("charger_free", counter=95))
        self.assertEqual(b.last_session()["energy_device_kwh"], 0.95)

    def test_counter_is_booked_later_if_it_could_not_be_stored(self):
        b = self.charging_bench()
        with mock.patch.object(b.db, "set_meta", side_effect=sqlite3.OperationalError("database or disk is full")):
            with self.assertRaises(sqlite3.OperationalError):
                b.push(dp25=95)
        b.push(dp25=95)  # the charger repeats it in query replies
        b.push(dp3="charger_free")
        b.wait(30)
        self.assertEqual(b.last_session()["energy_device_kwh"], 0.95)

    def test_missed_charge_is_not_booked_to_the_next_session(self):
        b = idle_bench(counter=123)
        b.stop_bot(86400)
        b.start_bot()
        b.connect(dump("charger_wait", counter=1749))  # charged and unplugged unseen, then plugged in again
        b.wait(30)
        self.assertEqual(b.events(), [])
        self.assertIsNone(b.mon.sess.energy_device)

    def test_baseline_of_the_previous_version_may_be_outdated(self):
        """The previous version did not store a value first seen in a status reply:
        what it left behind can be older than the last session."""
        b = self.charging_bench()
        b.stop_bot(5)
        b.db.x("DELETE FROM meta WHERE key='dp25_seen'")
        b.db.set_meta("last_dp25", "42")
        b.start_bot()
        b.connect(dump("charger_charging", counter=123, power=4830))  # 1.23 kWh is still the previous session
        b.wait(30)
        self.assertEqual(b.events(), [])
        self.assertIsNone(b.mon.sess.energy_device)
        b.push(dp25=95)
        b.push(dp3="charger_free")
        b.wait(30)
        self.assertEqual(b.last_session()["energy_device_kwh"], 0.95)

    def test_zero_after_a_power_cut_is_not_a_record(self):
        b = self.charging_bench()
        b.disconnect()
        b.wait(60)
        b.connect(dump("charger_wait", counter=0), outage_s=60)
        b.push(dp25=0)
        b.wait(30)
        self.assertIsNone(b.mon.sess.energy_device)


class NoCurrentTests(unittest.TestCase):
    """"charging" with 0 A: expected after the car ended the charge, otherwise worth a warning."""

    def test_no_warning_after_the_car_stopped(self):
        b = idle_bench()
        b.plug_in(7.7)
        b.charge(7.7, 300)
        b.current(0)
        b.wait(300)
        self.assertEqual(b.events(), ["plugged", "charging_started", "car_stopped"])
        self.assertEqual(b.mon.sess.warnings, [])

    def test_no_warning_after_the_car_is_full(self):
        b = idle_bench()
        b.plug_in(7.7)
        b.charge(7.7, 600)
        b.charge(4.0, 400)
        b.current(0)
        b.wait(300)
        self.assertEqual(b.events()[-1], "complete")

    def test_warning_when_the_charge_never_started(self):
        b = idle_bench()
        b.plug_in()
        b.wait(100)
        self.assertEqual(b.events(), ["plugged", "no_current"])

    def test_warning_after_the_charger_cut_the_power(self):
        b = idle_bench()
        b.plug_in(7.7)
        b.charge(7.7, 300)
        b.push(dp10=64)
        b.current(0)
        b.wait(300)
        self.assertEqual(b.events(), ["plugged", "charging_started", "fault", "no_current"])


if __name__ == "__main__":
    unittest.main()
