"""The bot's background tasks must outlive errors: a deleted live message, a database that cannot be written, a failed poll."""

from __future__ import annotations

import asyncio
import sqlite3
import time
import types
import unittest
from unittest import mock

from telegram.error import BadRequest, NetworkError

from evsarj import app as app_module
from evsarj.config import Settings
from evsarj.db import DB

SECRETS = types.SimpleNamespace(tg_chat_id=-1001234567890, tg_thread_id=None, tuya_ip="192.0.2.1")


class FakeBot:
    def __init__(self):
        self.sent: list[str] = []
        self.edits = 0

    async def send_message(self, **kw):
        self.sent.append(kw["text"])
        return types.SimpleNamespace(message_id=len(self.sent))

    async def edit_message_text(self, **kw):
        self.edits += 1
        raise BadRequest("Message to edit not found")


class FakeApplication:
    """Application and updater in one: only remembers how polling was started."""

    def __init__(self):
        self.bot = FakeBot()
        self.updater = self
        self.polling: dict = {}

    async def start_polling(self, **kw):
        self.polling = kw

    async def initialize(self):
        pass

    start = stop = shutdown = initialize


class BackgroundTaskTests(unittest.TestCase):
    def setUp(self):
        self.db = DB(":memory:")
        self.addCleanup(self.db.close)
        self.app = app_module.App(Settings(), SECRETS, self.db)
        self.app.bot = self.bot = FakeBot()
        self.clock = types.SimpleNamespace(t=time.time(), time=lambda: self.clock.t)

    def run_task(self, task, naps: int = 100) -> None:
        """Run an endless task with sleeps that only move the clock; stop the bot after `naps` of them."""
        left = iter(range(naps))

        async def nap(seconds):
            self.clock.t += seconds
            if next(left, None) is None:
                self.app.stop()

        with mock.patch.object(app_module.asyncio, "sleep", nap), mock.patch.object(app_module, "time", self.clock), mock.patch.object(app_module, "log"):
            asyncio.run(task())

    def failing_writes(self, count: int):
        """The next `count` writes fail as they do on a full disk."""
        real = self.db.x
        left = iter(range(count))

        def write(sql, params=()):
            if next(left, None) is not None:
                raise sqlite3.OperationalError("database or disk is full")
            return real(sql, params)

        return mock.patch.object(self.db, "x", write)

    def enqueue(self, *texts: str) -> None:
        for text in texts:
            self.db.enqueue("msg", text, self.clock.t)

    def test_deleted_live_message_does_not_block_the_queue(self):
        self.db.enqueue("edit", "live status", self.clock.t, message_id=77)
        self.enqueue("one", "two")
        self.run_task(self.app.sender)
        self.assertEqual((self.bot.edits, self.bot.sent), (1, ["one", "two"]))

    def test_sender_goes_on_after_the_queue_could_not_be_read(self):
        self.enqueue("one")
        row = self.db.next_outbox()
        with mock.patch.object(self.db, "next_outbox", side_effect=[sqlite3.OperationalError("disk I/O error"), row, *[None] * 200]):
            self.run_task(self.app.sender)
        self.assertEqual(self.bot.sent, ["one"])

    def test_message_is_sent_only_once_while_the_disk_is_full(self):
        self.enqueue("one", "two")
        with self.failing_writes(10):
            self.run_task(self.app.sender)
        self.assertEqual(self.bot.sent, ["one", "two"])
        self.assertEqual(self.db.outbox_pending_count(), 0)

    def test_live_message_is_linked_to_its_session_after_a_database_error(self):
        sid = self.db.create_session(self.clock.t)
        self.db.enqueue("live_create", "live status", self.clock.t, extra={"session_id": sid})
        fail_once = [sqlite3.OperationalError("disk I/O error"), mock.DEFAULT]
        with mock.patch.object(self.db, "update_session", wraps=self.db.update_session, side_effect=fail_once):
            self.run_task(self.app.sender)
        self.assertEqual(self.bot.sent, ["live status"])
        self.assertEqual(self.db.session(sid)["live_message_id"], 1)

    def test_reused_queue_id_is_a_new_message(self):
        self.enqueue("one")
        self.run_task(self.app.sender)
        self.db.x("DELETE FROM outbox")  # the 30-day clean-up can empty the table; SQLite then starts again from 1
        self.enqueue("two")
        self.app._stopping.clear()
        self.run_task(self.app.sender)
        self.assertEqual(self.bot.sent, ["one", "two"])

    def test_start_message_waits_until_it_can_be_queued(self):
        with self.failing_writes(5):  # the charger is unreachable, so the tick task announces the start
            self.run_task(self.app.tick)
        texts = [row["text"] for row in self.db.q("SELECT text FROM outbox")]
        self.assertEqual(len(texts), 1)
        self.assertIn("Bot restarted", texts[0])

    def test_polling_error_is_one_log_line(self):
        application = FakeApplication()
        self.app.tuya = mock.Mock()
        self.app.stop()
        with mock.patch("evsarj.telegram_bot.build_application", return_value=application), mock.patch.object(app_module, "log"):
            asyncio.run(self.app.run())
        with self.assertLogs("evsarj.app", "WARNING") as logs:
            try:
                raise NetworkError("Bad Gateway")
            except NetworkError as e:
                application.polling["error_callback"](e)
        self.assertEqual(len(logs.output), 1)
        self.assertIn("Bad Gateway", logs.output[0])
        self.assertNotIn("\n", logs.output[0])


if __name__ == "__main__":
    unittest.main()
