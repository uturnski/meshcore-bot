"""Admin-DM control for the Spam-to-Fleet queue."""
from __future__ import annotations

from ..models import MeshMessage
from .base_command import BaseCommand


class SpamCommand(BaseCommand):
    name = "spam"
    keywords = ["spam.pending", "spam.show", "spam.approve", "spam.reject",
                "spam.history", "spam.status", "spam.acks"]
    description = "Review and approve private spam filter reports (admin DM only)"
    short_description = "Spam-to-Fleet queue"
    usage = "spam.pending [after-id] | spam.show ID | spam.approve ID|all | spam.reject ID | spam.status | spam.history | spam.acks ID"
    examples = ["spam.pending", "spam.show 1", "spam.approve 1"]
    requires_dm = True
    admin_only = True
    render_safe = False
    category = "admin"

    async def execute(self, message: MeshMessage) -> bool:
        if not message.is_dm or not self.can_execute(message):
            return False
        # Do not permit synthetic/render-only invocations to change the queue.
        if message.capture_sink is not None:
            return False
        service = getattr(self.bot, "services", {}).get("spammonitor")
        if not service or not service.is_running() or not service.queue:
            return await self.send_response(message, "Spam monitor is not running.")
        queue = service.queue
        trigger, args = self.split_trigger_and_args(message.content)
        if trigger == "spam.pending" and (not args or args.isascii() and args.isdecimal() and len(args) <= 9):
            rows = queue.list("pending", limit=5, after=int(args or 0))
            chunks = (["Pending rule IDs: " + ", ".join(str(row["id"]) for row in rows)
                       + "\nspam.show ID for full rule"] if rows else ["No pending rules."])
        elif trigger == "spam.status" and not args:
            counts = ", ".join(f"{r['state']}:{r['n']}" for r in queue.counts()) or "empty"
            chunks = [f"Spam {service.mode}: {counts}"]
            if not service.expected:
                chunks.append("No repeater roster; send acceptance is not execution confirmation.")
        elif trigger == "spam.history" and not args:
            chunks = ["Recent: " + ", ".join(f"{r['id']}:{r['state']}" for r in queue.list())]
        elif trigger == "spam.approve" and args == "all":
            if service.mode != "manual":
                chunks = ["Approval requires manual mode in config."]
            else:
                chunks = [f"Approved {service.approve('all')} rule(s); queued, not yet applied."]
        elif args.isascii() and args.isdecimal() and 1 <= len(args) <= 9:
            number = int(args)
            row = queue.get(number)
            if not row:
                chunks = ["Rule not found."]
            elif trigger == "spam.show":
                chunks = [f"Rule {number}: {row['state']} ({row['job']})", service._script(row)]
            elif trigger == "spam.approve":
                chunks = [f"Rule {number} queued for fleet." if service.approve(args)
                          else "Not approved: manual mode and pending rule required."]
            elif trigger == "spam.reject":
                changed = (queue.transition(number, "pending", "rejected")
                           or queue.transition(number, "approved", "rejected"))
                chunks = [f"Rule {number} rejected." if changed else "Already sent or not pending."]
            elif trigger == "spam.acks":
                replies = queue.ack_rows(row["job"])
                chunks = [f"Rule {number}: {row['state']}. Fleet reports (sender names not signed)."]
                # Preserve UTF-8 boundaries and cap the output per invocation.
                for ack in replies[:5]:
                    value = f"{ack['sender']}: {ack['reply']}"
                    chunks.append(value.encode("utf-8")[:145].decode("utf-8", errors="ignore"))
                if not replies:
                    chunks.append("No acknowledgments recorded.")
            else:
                chunks = ["Use spam.pending, spam.show ID, spam.status"]
        else:
            chunks = ["Use spam.pending, spam.show ID, spam.approve ID|all, spam.reject ID, spam.history, spam.status, spam.acks ID"]
        # A fleet script is sent here only as a DM preview, never on a channel.
        return await self.send_response_chunked(message, chunks)
