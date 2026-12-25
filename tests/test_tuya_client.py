"""Reconnect back-off of the charger connection, with a scripted device and a clock that moves only when the client waits."""

from __future__ import annotations

import types
import unittest
from unittest import mock

from evsarj import tuya_client
from evsarj.config import Settings

UNREACHABLE = {"Error": "Network Error: Device Unreachable", "Err": "905"}


class FakeClock:
    def __init__(self):
        self.t = 1_800_000_000.0

    def time(self) -> float:
        return self.t


class FakeStop:
    """The client's stop event: records the waits and is set after `count` of them."""

    def __init__(self, clock: FakeClock, count: int):
        self.clock = clock
        self.count = count
        self.waits: list[int] = []

    def is_set(self) -> bool:
        return len(self.waits) >= self.count

    def wait(self, seconds: int) -> None:
        self.waits.append(seconds)
        self.clock.t += seconds


class FakeDevice:
    """Delivers data for `life` seconds, then goes silent; with None it cannot be reached at all."""

    def __init__(self, clock: FakeClock, life: int | None):
        self.clock = clock
        self.start = clock.t
        self.life = life

    def _reply(self, dps: dict) -> dict | None:
        return {"dps": dps} if self.clock.t - self.start <= self.life else None

    def status(self) -> dict | None:
        return UNREACHABLE if self.life is None else self._reply({"3": "charger_free"})

    def receive(self) -> dict | None:
        self.clock.t += 5
        return self._reply({"18": True})

    def updatedps(self, dps: list[int]) -> None:
        pass

    def heartbeat(self, nowait: bool) -> None:
        pass

    def close(self) -> None:
        pass


class BackoffTests(unittest.TestCase):
    def run_client(self, *lives: int | None) -> list[tuple[int, int]]:
        """One connection per entry (its seconds of data) → (attempt number, seconds waited) after each loss."""
        clock = FakeClock()
        devices = iter(lives)
        client = tuya_client.TuyaClient(types.SimpleNamespace(tuya_ip="192.0.2.1"), Settings(), post=lambda msg: None)
        client._connect = lambda: FakeDevice(clock, next(devices))
        client._scan_for_device = lambda: None
        client._stop = FakeStop(clock, len(lives))
        with mock.patch.object(tuya_client, "time", clock), self.assertLogs("evsarj.tuya", "WARNING") as logs:
            client.run()
        return [(record.args[1], waited) for record, waited in zip(logs.records, client._stop.waits, strict=True)]

    def test_starts_over_after_a_healthy_connection(self):
        self.assertEqual(self.run_client(300, 300, 300), [(1, 1), (1, 1), (1, 1)])

    def test_keeps_growing_while_connections_break_early(self):
        # 20 s of data; the loss is noticed 90 s later, and that silence does not count as healthy
        self.assertEqual(self.run_client(20, 20, 20, 20), [(1, 1), (2, 2), (3, 4), (4, 8)])

    def test_failed_reconnects_back_off_until_the_next_healthy_connection(self):
        self.assertEqual(self.run_client(300, None, None, 20, 300, None), [(1, 1), (2, 2), (3, 4), (4, 8), (1, 1), (2, 2)])


if __name__ == "__main__":
    unittest.main()
