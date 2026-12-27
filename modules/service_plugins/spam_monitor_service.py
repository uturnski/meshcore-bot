"""Private-channel spam report collector and gated fleet dispatcher."""
from __future__ import annotations

import asyncio
import contextlib
import re
import time

from modules.config_validation import PUBLIC_CHANNEL_KEY_HEX
from .base_service import BaseServicePlugin
from .spam_filter_utils import Queue, candidate_lines, fleet_script, parse_rule


def channel_key(name: str) -> str:
    return (name or "").strip().removeprefix("#").casefold()


class SpamMonitorService(BaseServicePlugin):
    config_section = "Spam_Monitor"
    description = "Private spam reports, approval queue and Fleet dispatch"

    def __init__(self, bot):
        super().__init__(bot)
        cfg = bot.config
        section = self.config_section
        def get(k, default=""):
            return cfg.get(section, k, fallback=default).strip()
        def flag(k, default):
            return cfg.getboolean(section, k, fallback=default)
        self.source = get("source_channel", "spam")
        self.fleet = get("fleet_channel", "Intercom")
        self.mode = get("mode", "monitor").lower()
        self.sender = get("trusted_sender", "Tdot 🤖")
        self.trust_members = flag("trust_channel_members", False)
        self.ack = flag("track_acknowledgments", True)
        self.expected = {n.strip() for n in get("expected_repeaters").split(",") if n.strip()} if self.ack else set()
        self.interval = cfg.getint(section, "deployment_interval", fallback=15)
        self.batch = cfg.getint(section, "max_rules_per_batch", fallback=5)
        self.timeout = cfg.getint(section, "ack_timeout", fallback=120)
        self.database = get("database", "/var/lib/meshcore-bot/spam_filters.db")
        self.log_received = flag("log_received", True)
        self.log_rejected = flag("log_rejected", True)
        self.log_deployed = flag("log_deployed", True)
        self.allow_add = flag("allow_add", True)
        self.valid = (
            self.mode in ("monitor", "manual", "auto")
            and bool(channel_key(self.source)) and bool(channel_key(self.fleet))
            and channel_key(self.source) != channel_key(self.fleet)
            and "public" not in (channel_key(self.source), channel_key(self.fleet))
            and bool(self.sender) and 15 <= self.interval <= 3600
            and 1 <= self.batch <= 20 and 30 <= self.timeout <= 3600
            and (self.mode != "auto" or self.trust_members)
            and flag("require_private_channel", True) and flag("validate_rules", True)
            and flag("deduplicate", True) and not flag("allow_remove", False)
            and cfg.getint(section, "max_retries", fallback=0) == 0
        )
        self.queue = None
        self._task = None
        if not self.valid:
            self.logger.error("Spam_Monitor configuration invalid; no collection or transmission")

    def reserves(self, channel):
        return channel_key(channel) in (channel_key(self.source), channel_key(self.fleet))

    def _private_pair(self):
        """Fail closed on missing, ambiguous, public, hashtag-derived or shared keys."""
        cm = self.bot.channel_manager
        channels = cm.get_configured_channels()
        if not channels:
            return None
        matches = []
        for name in (self.source, self.fleet):
            found = [c for c in channels if channel_key(c.get("channel_name")) == channel_key(name)]
            if len(found) != 1:
                return None
            matches.append(found[0])
        keys = [str(c.get("channel_key_hex", "")).lower() for c in matches]
        if keys[0] == keys[1]:
            return None
        for match, key in zip(matches, keys, strict=True):
            if not re.fullmatch(r"[0-9a-f]{32}", key) or key in ("0" * 32, PUBLIC_CHANNEL_KEY_HEX):
                return None
            # Also reject keys reused under another configured channel or generated
            # from any of the known channel names.
            if any(key == cm.generate_hashtag_key(c["channel_name"]).hex()
                   for c in channels):
                return None
            if sum(str(c.get("channel_key_hex", "")).lower() == key for c in channels) != 1:
                return None
            if not isinstance(match.get("channel_idx"), int):
                return None
        return matches

    def _script(self, row):
        return fleet_script(row["job"], row["command"], self.ack)

    def _fits(self, script):
        budget = self.bot.command_manager.channel_body_budget(
            channel=self.fleet, scope=self.get_mesh_flood_scope()
        )
        return len(script.encode("utf-8")) <= budget

    async def start(self):
        if self._running or not self.valid:
            return
        self.queue = Queue(self.database)
        self._running = True
        self._task = asyncio.create_task(self._worker())
        self.logger.info("Spam monitor mode=%s; reserved channels %s and %s", self.mode, self.source, self.fleet)

    async def stop(self):
        self._running = False
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        if self.queue:
            self.queue.close()
            self.queue = None

    def _enabled(self):
        return self.bot.config.getboolean("Bot", "enabled", fallback=False)

    def receive(self, message, channel_idx):
        """Handle only actual radio channel events after the usual scope/cache gates."""
        if not self._running or not self._enabled() or not self.queue or message.is_dm:
            return
        pair = self._private_pair()
        if not pair:
            if self.log_rejected:
                self.logger.warning("Spam monitor: private channel pair not verified")
            return
        source, fleet = pair
        if channel_idx == fleet["channel_idx"] and channel_key(message.channel) == channel_key(self.fleet):
            if self.ack and message.sender_id and (not self.expected or message.sender_id in self.expected):
                job, sep, reply = message.original_content.partition("\n")
                if sep and re.fullmatch(r"sp-[0-9a-f]{16}", job) and reply.strip():
                    self.queue.record_ack(job, message.sender_id, reply.strip())
                    self.queue.reconcile(self.expected, self.timeout, job)
            return
        if channel_idx != source["channel_idx"] or channel_key(message.channel) != channel_key(self.source):
            return
        if message.sender_id != self.sender or not self.allow_add:
            return
        for line in candidate_lines(message.original_content):
            try:
                command, _ = parse_rule(line)
                if not self._fits(fleet_script("sp-" + "0" * 16, command, self.ack)):
                    raise ValueError("fleet job exceeds one radio frame")
                # Auto mode trusts all key holders; sender name is not authentication.
                number = self.queue.add(command, message.sender_id, auto=self.mode == "auto")
                if number is not None and self.log_received:
                    self.logger.info("Spam monitor queued rule %s: %s", number, command)
            except ValueError as exc:
                if self.log_rejected:
                    self.logger.warning("Spam monitor rejected rule: %s", exc)

    async def _worker(self):
        while self._running:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                self.logger.exception("Spam monitor dispatch failed")
            await asyncio.sleep(1)

    async def tick(self):
        queue = self.queue
        if not queue:
            return
        queue.reconcile(self.expected, self.timeout)
        if (self.mode not in ("manual", "auto") or not self.allow_add or not self._enabled()
                or not self.bot.connected or not getattr(self.bot, "channel_responses_enabled", True)
                or not self._private_pair() or time.time() - queue.last_send() < self.interval):
            return
        rows = queue.list("approved", limit=1)
        if not rows:
            return
        row = rows[0]
        job = self._script(row)
        if not self._fits(job):
            queue.transition(row["id"], "approved", "rejected")
            self.logger.warning("Spam rule %s no longer fits fleet packet", row["id"])
            return
        # Persist the claim first; on interruption, require manual fleet verification.
        if not queue.claim(row["id"]):
            return
        try:
            accepted = await self.bot.command_manager.send_channel_message(
                self.fleet, job, command_id=row["job"], scope=self.get_mesh_flood_scope(),
                skip_user_rate_limit=True, _skip_length_guard=True,
            )
        except asyncio.CancelledError:
            queue.finish(row["id"], "unknown", "Interrupted send; verify fleet")
            raise
        except Exception:
            queue.finish(row["id"], "unknown", "Send exception; verify fleet")
            raise
        queue.finish(row["id"], "sent" if accepted else "unknown",
                     "Radio accepted; await fleet reports" if accepted else "Not confirmed by radio; verify fleet")
        queue.reconcile(self.expected, self.timeout, row["job"])
        if self.log_deployed:
            self.logger.info("Spam fleet job %s radio accepted=%s", row["job"], accepted)

    def approve(self, number):
        if self.mode != "manual" or not self.allow_add:
            return 0
        rows = self.queue.list("pending", limit=self.batch) if number == "all" else [self.queue.get(int(number))]
        return sum(self.queue.transition(row["id"], "pending", "approved") for row in rows if row)
