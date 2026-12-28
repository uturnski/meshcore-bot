"""Name and DM-identity bans shared by message dispatch and response sending."""

from __future__ import annotations

import re
import unicodedata
from configparser import ConfigParser
from configparser import Error as ConfigError
from dataclasses import dataclass

_FULL_KEY = re.compile(r"[0-9a-f]{64}")
# The radio's contact-message event exposes a six-byte key prefix when the
# full contact key has not yet been resolved. Do not match shorter RF hop IDs.
_DM_KEY_PREFIX = re.compile(r"[0-9a-f]{12}")


@dataclass(frozen=True)
class BanPolicy:
    """Immutable settings snapshot, replaced on configuration reload.

    Display names are untrusted on shared channels. Only a DM's sender key
    (not a path/repeater ID or a contact inferred from a name) is used for
    the identity check.
    """

    names: tuple[str, ...] = ()
    public_keys: frozenset[str] = frozenset()
    case_insensitive: bool = True
    normalize_names: bool = True

    @classmethod
    def from_config(cls, config: ConfigParser, names: list[str] | None = None) -> BanPolicy:
        section = "Banned_Users"
        if names is None:
            names = [
                name.strip()
                for name in config.get(section, "banned_users", fallback="").split(",")
                if name.strip()
            ]
        keys = set()
        for index, entry in enumerate(config.get(section, "banned_public_keys", fallback="").split(","), 1):
            key = entry.strip().lower()
            if not key:
                continue
            if not _FULL_KEY.fullmatch(key):
                raise ValueError(f"[Banned_Users] banned_public_keys entry {index} must be a 64-digit hex public key")
            keys.add(key)
        return cls(
            names=tuple(names),
            public_keys=frozenset(keys),
            case_insensitive=config.getboolean(section, "case_insensitive", fallback=True),
            normalize_names=config.getboolean(section, "normalize_names", fallback=True),
        )

    def _normalize_name(self, name: str) -> str:
        if self.normalize_names:
            name = unicodedata.normalize("NFKC", name)
        if self.case_insensitive:
            name = name.casefold()
        if self.normalize_names:
            name = "".join(char for char in name if char.isalnum())
        return name

    def is_banned(self, sender_id: str | None, sender_pubkey: str | None = None, *, is_dm: bool = False) -> bool:
        """Return whether a name prefix or a DM sender identity is banned."""
        if is_dm and self.public_keys and isinstance(sender_pubkey, str) and sender_pubkey:
            key = sender_pubkey.strip().lower()
            if key in self.public_keys:
                return True
            if _DM_KEY_PREFIX.fullmatch(key) and any(full.startswith(key) for full in self.public_keys):
                return True
        if not self.names or not isinstance(sender_id, str) or not sender_id:
            return False
        name = self._normalize_name(sender_id)
        if not name:
            return False
        for entry in self.names:
            prefix = self._normalize_name(entry)
            # A punctuation-only entry must never become an all-wildcard ban.
            if prefix and name.startswith(prefix):
                return True
        return False


@dataclass(frozen=True)
class AllowPolicy:
    """Opt-in allowlist; DM identities and channel names are different trust levels."""

    enabled: bool = False
    public_keys: frozenset[str] = frozenset()
    channel_names: frozenset[str] = frozenset()
    case_insensitive: bool = False

    @classmethod
    def from_config(cls, config: ConfigParser) -> AllowPolicy:
        section = "Allowed_Users"
        keys = set()
        for index, entry in enumerate(config.get(section, "allowed_public_keys", fallback="").split(","), 1):
            key = entry.strip().lower()
            if not key:
                continue
            if not _FULL_KEY.fullmatch(key):
                raise ValueError(f"[{section}] allowed_public_keys entry {index} requires a full 64-digit hexadecimal key")
            keys.add(key)

        case_insensitive = config.getboolean(section, "case_insensitive", fallback=False)
        names = set()
        for entry in config.get(section, "allowed_users", fallback="").split(","):
            name = entry.strip()
            if not name:
                continue
            if name.casefold() == "channel user":
                raise ValueError(f"[{section}] the unattributed channel sender cannot be allowed")
            if any(unicodedata.category(c) in {"Cc", "Cs", "Zl", "Zp"} for c in name):
                raise ValueError(f"[{section}] allowed_users must not contain control characters")
            names.add(name.casefold() if case_insensitive else name)
        return cls(
            enabled=config.getboolean(section, "enabled", fallback=False),
            public_keys=frozenset(keys),
            channel_names=frozenset(names),
            case_insensitive=case_insensitive,
        )

    def is_allowed(self, sender_id: str | None, sender_pubkey: str | None = None, *, is_dm: bool = False) -> bool:
        """No prefix, wildcard or name fallback can grant access to a DM."""
        if not self.enabled:
            return True
        if is_dm:
            if not isinstance(sender_pubkey, str):
                return False
            key = sender_pubkey.strip().lower()
            return bool(_FULL_KEY.fullmatch(key) and key in self.public_keys)
        if not isinstance(sender_id, str) or not sender_id or sender_id.casefold() == "channel user":
            return False
        name = sender_id.casefold() if self.case_insensitive else sender_id
        # Group messages do not authenticate the sender's public key. Use only
        # explicitly opted-in display names, not keys inferred from the contact list.
        return name in self.channel_names


@dataclass(frozen=True)
class ResponseHopPolicy:
    """Inclusive receive-hop window for user-triggered responses."""

    minimum: int = 0
    maximum: int = 64

    @classmethod
    def from_config(cls, config: ConfigParser) -> ResponseHopPolicy:
        minimum = config.getint("Channels", "min_response_hops", fallback=0)
        maximum = config.getint("Channels", "max_response_hops", fallback=64)
        if not 0 <= minimum <= maximum <= 64:
            raise ValueError("[Channels] requires 0 <= min_response_hops <= max_response_hops <= 64")
        return cls(minimum, maximum)

    def allows(self, hops: int | str | None) -> bool:
        if hops is None:
            # Preserve the legacy default for unavailable hop counts only when
            # no minimum is requested; never treat an unknown count as a hop.
            return self.minimum == 0
        if isinstance(hops, bool):
            return False
        if isinstance(hops, str):
            if not hops.isascii() or not hops.isdecimal() or len(hops) > 2:
                return False
            hops = int(hops)
        if not isinstance(hops, int):
            return False
        return self.minimum <= hops <= self.maximum


def response_hops_allowed(config: ConfigParser, hops: int | str | None) -> bool:
    """Use the current settings, including for queued/delayed responses."""
    try:
        return ResponseHopPolicy.from_config(config).allows(hops)
    except (ValueError, ConfigError, TypeError):
        return False


def unambiguous_dm_key(prefix: str, resolved_key: str, contact_keys: list[str]) -> str:
    """Return the resolved full key only if the contact prefix is unambiguous.

    MeshCore exposes a six-byte DM sender prefix to the host; don't grant
    whitelist access based on an unresolved or ambiguous contact.
    """
    if not isinstance(prefix, str) or not isinstance(resolved_key, str):
        return ""
    prefix = prefix.lower()
    resolved_key = resolved_key.lower()
    if not (_DM_KEY_PREFIX.fullmatch(prefix) or _FULL_KEY.fullmatch(prefix)):
        return ""
    if not _FULL_KEY.fullmatch(resolved_key) or not resolved_key.startswith(prefix):
        return ""
    if any(
        isinstance(key, str)
        and key.lower() != resolved_key
        and _FULL_KEY.fullmatch(key.lower())
        and key.lower().startswith(prefix)
        for key in contact_keys
    ):
        return ""
    return resolved_key
