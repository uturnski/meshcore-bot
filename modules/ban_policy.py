"""Name and DM-identity bans shared by message dispatch and response sending."""

from __future__ import annotations

import re
import unicodedata
from configparser import ConfigParser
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
