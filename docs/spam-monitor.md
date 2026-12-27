# Spam-to-Fleet gateway (initial release)

This service runs in the existing bot. No second companion or daemon is needed.
It does not transmit when disabled (default) or in monitor mode.

## Setup

1. Add two **separate custom-PSK channels** on the bot's companion: incoming
   reports on `spam` and fleet administration on `Intercom`. A conventional
   hashtag channel has a publicly derivable key, including `#spam`; it is NOT
   private. Use a randomly generated custom key. The name `spam` matches either
   display name spelling, but the service verifies the cached channel keys,
   rejects the known Public key, zero keys, hashtag derivations for configured
   names, duplicate channels and reused keys. It cannot prove key secrecy.
2. The repeaters must already have the Intercom PSK configured with their
   J. Huebert fleet feature enabled. Never distribute this PSK to report
   providers; it gives full repeater admin access.
3. Copy [the example](examples/spam-monitor.ini) into your config.ini, set
   `enabled = true`, keep `mode = monitor`, and restart the bot. Ensure the bot
   account can create/write the configured SQLite database directory. For
   systemd, inspect the service user first and grant only that user access.
   Do NOT put either control channel in normal monitor/reply, scheduled message,
   Greeter, bridge, or webhook channel lists. Other raw-event plugins may still
   log or bridge those channels; exclude them explicitly.
4. Give your own full public key access through existing
   `[Admin_ACL] admin_pubkeys`, enable DMs, and use your normal command prefix.
5. Keep normal incoming flood-scope allowlists and outgoing fleet scope
   compatible with your repeaters. Set `flood_scope` in this section if needed.
   Set `expected_repeaters` to their distinct, exact advertised sender names
   (comma-separated) if you want ACK tracking.

## Start with monitor mode

Sample incoming report (one group message, or the command on its own from the configured sender):
```
Tdot 🤖: Spam Detected: New Guy
filter add sender="New Guy"
```

The sender prefix is supplied by the radio, not part of the command. Each
complete command line is parsed; headers and unrelated text are ignored.
The service stores new targeted drop rules, with quotes and pattern escapes
preserved. Duplicate rules, including reordered predicates and explicit
default action=drop, are ignored even after restarts. Rejected and sent rules
remain in the journal; it is not an inventory of existing repeater rules.

The initial parser supports only `sender`, `text`, `path`, `src`, `route`,
`hsize` (1–3), `type`, `chan` and `action=drop`; each rule needs a
sender/text/path/src target. This intentionally excludes broad channel-only,
rate-limit, index deletion and arbitrary CLI operations. Pattern semantics
are ultimately checked by the firmware; always review potentially broad
patterns, especially unanchored sender names and short path prefixes.

DM commands (admin ACL required):

| Command | Action |
| --- | --- |
| spam.pending [after-id] | Up to five pending IDs; pass last ID for next page |
| spam.show ID | Status and complete one-message fleet script |
| spam.approve ID | Queue one pending rule, manual mode only |
| spam.approve all | Queue at most max_rules_per_batch pending rules, manual only |
| spam.reject ID | Reject a pending or not-yet-sent approved rule |
| spam.history | Last five rule states |
| spam.status | Counts by state |
| spam.acks ID | Up to five matching repeater replies |

Example preview (job ID is generated and persisted):
```
!id sp-0123456789abcdef
!ack
filter add sender="New Guy"
```

This follows [Fleet v1.19.0-dev.6](https://github.com/jhuebert/MeshCore/blob/v1.19.0-dev.6/FLEET.md):
one script in one group text. The bot checks its actual UTF-8 body budget,
never deliberately splits fleet scripts, and rechecks before sending.

## Manual and automatic deployment

After validating previews, change to `mode = manual` and restart. Approve
rules by DM. The worker sends at most one job per deployment_interval seconds,
respects bot/channel pause and existing rate limits, and uses the existing
companion transport. No new broker or service is needed.

Only choose `mode = auto` with `trust_channel_members = true` if *every*
incoming channel key holder is trusted to submit drop rules. Group sender
names can be forged by key holders, so `trusted_sender` is merely a display-name
filter. Auto approves only newly received rules; it will not approve the
previous monitor backlog. Change mode via local config and restart, not via
channel chat. Existing explicitly approved jobs remain queued across restart;
use spam.reject before resuming if needed. In monitor mode the worker never
sends, even if approved jobs exist.

## Delivery states and limitations

- **pending / approved:** waiting for review / dispatch.
- **sending:** persisted before sending to avoid duplicate transmissions on a crash.
- **sent:** the radio accepted the group message; not proof of delivery.
- **acked:** every configured expected name reported an OK reply for that
  job ID. ACKs are channel-key authenticated but sender names are not signed;
  verify directly on repeaters when needed. Without a roster, status remains
  unverified (sent).
- **error / timeout / unknown:** reported failure, missing ACK, or uncertain
  transport outcome. Check fleet manually; no service-level automatic retries.
  The bot's existing radio transport may retry its own send using the same ID.
- **rejected:** not sent; remains in the duplicate journal.

Fleet job IDs are remembered by repeaters only until reboot; the bot persists
them and does not replay uncertain jobs. Check a particular repeater using
`fleet seen <job>` and `filter list` or `filter get <idx>`. The monitor does
not synchronize existing rules, remove rules, or turn filtering on/off.
