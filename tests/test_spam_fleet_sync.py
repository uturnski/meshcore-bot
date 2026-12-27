"""Offline tests for private spam ingestion and exactly-one-message fleet dispatch."""
from __future__ import annotations

import asyncio
import configparser
import hashlib
import logging
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from modules.models import MeshMessage
from modules.service_plugins.spam_filter_utils import Queue, candidate_lines, fleet_script, parse_rule
from modules.service_plugins.spam_monitor_service import SpamMonitorService


class RuleTests(unittest.TestCase):
    def test_sample_and_escaped_pattern(self):
        for rule in ('filter add sender="New Guy"', r'filter add sender="^x\.y$"', "filter add route=flood hsize=2,3 path=^5B3E9B"):
            self.assertEqual(parse_rule(rule)[0], rule)
        command = 'filter add sender="New Guy"'
        self.assertEqual(list(candidate_lines("Spam Detected: New Guy\r\n" + command)), [command])
        self.assertEqual(fleet_script("sp-test", command), "!id sp-test\n!ack\n" + command)

    def test_refuse_injection_and_broad_or_unsupported_rules(self):
        for command in [
            "reboot", "filter del 2", "filter add", "filter add route=flood",
            'filter add sender="x\nreboot"', 'filter add sender="x" reboot',
            "filter add sender=x action=forward", "filter add sender=x sender=y",
            'filter add sender="unterminated', "filter add path=zz",
            "filter add sender=.*", "filter add sender=x\x00", "filter add sender=x\u2028reboot",
            "filter add sender=x action=drop nonsense=y",
        ]:
            with self.subTest(command=command), self.assertRaises(ValueError):
                parse_rule(command)

    def test_dedup_default_and_order(self):
        a = 'filter add sender="New Guy" route=flood'
        b = 'filter add route=flood action=drop sender="New Guy"'
        self.assertEqual(parse_rule(a)[1], parse_rule(b)[1])


class QueueTests(unittest.TestCase):
    def test_persistence_and_uncertain_send(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "queue.db")
            queue = Queue(path)
            n = queue.add("filter add sender=Bob", "Tdot")
            self.assertTrue(queue.transition(n, "pending", "approved"))
            self.assertTrue(queue.claim(n))
            queue.close()
            queue = Queue(path)
            self.assertEqual(queue.get(n)["state"], "unknown")
            self.assertIsNone(queue.add("filter add sender=Bob action=drop", "Tdot"))
            self.assertEqual(queue.list("approved"), [])
            queue.close()

    def test_all_repeater_reports_required(self):
        q = Queue(":memory:")
        n = q.add("filter add sender=Bob", "Tdot", auto=True)
        q.claim(n)
        q.finish(n, "sent")
        job = q.get(n)["job"]
        q.record_ack(job, "R1", "OK - rule 3 added")
        q.reconcile({"R1", "R2"}, 120)
        self.assertEqual(q.get(n)["state"], "sent")
        q.record_ack(job, "R2", "OK - rule 4 added")
        q.reconcile({"R1", "R2"}, 120)
        self.assertEqual(q.get(n)["state"], "acked")
        q.close()

    def test_ack_error_and_late_ack(self):
        q = Queue(":memory:")
        n = q.add("filter add sender=Bob", "Tdot", auto=True)
        q.claim(n)
        q.finish(n, "sent")
        job = q.get(n)["job"]
        q.reconcile({"R1"}, 0)
        self.assertEqual(q.get(n)["state"], "timeout")
        q.record_ack(job, "R1", "Err - full")
        q.reconcile({"R1"}, 120, job)
        self.assertEqual(q.get(n)["state"], "error")
        q.close()


class ServiceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.config = configparser.ConfigParser()
        self.config.read_dict({
            "Bot": {"enabled": "true"},
            "Spam_Monitor": {
                "enabled": "true", "database": ":memory:", "mode": "monitor",
                "expected_repeaters": "R1,R2",
            },
        })
        self.channels = [
            {"channel_idx": 2, "channel_name": "spam", "channel_key_hex": "11" * 16},
            {"channel_idx": 3, "channel_name": "Intercom", "channel_key_hex": "22" * 16},
        ]
        self.bot = SimpleNamespace(
            config=self.config, logger=logging.getLogger("spam_test"), connected=True,
            channel_responses_enabled=True,
            channel_manager=SimpleNamespace(
                get_configured_channels=lambda: self.channels,
                generate_hashtag_key=lambda s: hashlib.sha256(("#" + s.removeprefix("#").lower()).encode()).digest()[:16],
            ),
            command_manager=SimpleNamespace(
                channel_body_budget=Mock(return_value=125), send_channel_message=AsyncMock(return_value=True),
            ),
        )
        self.svc = None

    async def asyncTearDown(self):
        if self.svc:
            await self.svc.stop()

    async def start(self, mode="monitor"):
        self.config.set("Spam_Monitor", "mode", mode)
        self.svc = SpamMonitorService(self.bot)
        await self.svc.start()
        # Test the worker deterministically via tick() rather than its timer.
        if self.svc._task:
            self.svc._task.cancel()
            await asyncio.gather(self.svc._task, return_exceptions=True)
            self.svc._task = None
        return self.svc

    def msg(self, body='Spam Detected: New Guy\nfilter add sender="New Guy"', sender="Tdot 🤖", channel="spam"):
        return MeshMessage(content=body, sender_id=sender, channel=channel)

    async def test_monitor_and_dedup(self):
        s = await self.start()
        s.receive(self.msg(), 2)
        s.receive(self.msg(), 2)
        self.assertEqual(len(s.queue.list("pending")), 1)
        self.assertEqual(s.approve("all"), 0)
        await s.tick()
        self.bot.command_manager.send_channel_message.assert_not_awaited()

    async def test_private_key_and_wrong_sender(self):
        s = await self.start()
        s.receive(self.msg(sender="imposter"), 2)
        s.receive(self.msg(), 3)
        self.channels[0]["channel_key_hex"] = self.bot.channel_manager.generate_hashtag_key("spam").hex()
        s.receive(self.msg(), 2)
        self.assertEqual(s.queue.list(), [])
        self.channels[0]["channel_key_hex"] = self.channels[1]["channel_key_hex"]
        s.receive(self.msg(), 2)
        self.assertEqual(s.queue.list(), [])

    async def test_manual_one_script_and_acks(self):
        s = await self.start("manual")
        s.receive(self.msg(), 2)
        self.assertEqual(s.approve("all"), 1)
        await s.tick()
        call = self.bot.command_manager.send_channel_message.await_args
        self.assertEqual(call.args[0], "Intercom")
        row = s.queue.get(1)
        self.assertEqual(call.args[1], fleet_script(row["job"], row["command"]))
        self.assertTrue(call.kwargs["_skip_length_guard"])
        self.assertEqual(row["state"], "sent")
        for sender in ("R1", "R2"):
            s.receive(self.msg(row["job"] + "\nOK - rule 0 added", sender, "Intercom"), 3)
        self.assertEqual(s.queue.get(1)["state"], "acked")
        s.receive(self.msg("filter add sender=Other"), 2)
        s.approve("all")
        await s.tick()  # interval is persisted, next job cannot immediately send
        self.assertEqual(self.bot.command_manager.send_channel_message.await_count, 1)

    async def test_oversize_and_paused(self):
        s = await self.start("manual")
        self.bot.command_manager.channel_body_budget.return_value = 30
        s.receive(self.msg(), 2)
        self.assertEqual(s.queue.list(), [])
        self.bot.command_manager.channel_body_budget.return_value = 125
        s.receive(self.msg(), 2)
        s.approve("all")
        self.bot.channel_responses_enabled = False
        await s.tick()
        self.bot.command_manager.send_channel_message.assert_not_awaited()

    async def test_auto_requires_explicit_trust(self):
        s = await self.start("auto")
        self.assertFalse(s.is_running())
        self.config.set("Spam_Monitor", "trust_channel_members", "true")
        s = await self.start("auto")
        s.receive(self.msg(), 2)
        self.assertEqual(s.queue.get(1)["state"], "approved")
        self.bot.command_manager.send_channel_message.return_value = False
        await s.tick()
        self.assertEqual(s.queue.get(1)["state"], "unknown")
        await s.tick()
        self.assertEqual(self.bot.command_manager.send_channel_message.await_count, 1)


if __name__ == "__main__":
    unittest.main()
