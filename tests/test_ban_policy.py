"""Regression tests for sender bans (no radio or network needed)."""

import unittest
from configparser import ConfigParser

from modules.ban_policy import BanPolicy

KEY = "abcdef012345" + "1" * 52
OTHER_KEY = "abcdef012345" + "2" * 52


def policy(**options: str) -> BanPolicy:
    config = ConfigParser()
    config["Banned_Users"] = options
    return BanPolicy.from_config(config)


class TestBanPolicy(unittest.TestCase):
    def test_normalized_name_prefix_variants(self):
        ban = policy(banned_users="D.e.e")
        for name in ("Dee", "D.e.e", "D/e/e", "D E E", "dEe", "DEE", "Ｄｅｅ", "Dee's Nuts"):
            with self.subTest(name=name):
                self.assertTrue(ban.is_banned(name))
        self.assertFalse(ban.is_banned("OtherDee"))
        self.assertFalse(ban.is_banned("Good User"))
        self.assertFalse(ban.is_banned(None))

    def test_punctuation_only_entry_does_not_ban_everyone(self):
        ban = policy(banned_users="..., /, !")
        self.assertFalse(ban.is_banned("Good User"))

    def test_legacy_literal_prefix_matching(self):
        ban = policy(banned_users="Dee", case_insensitive="false", normalize_names="false")
        self.assertTrue(ban.is_banned("Dee 123"))
        self.assertFalse(ban.is_banned("dee"))
        self.assertFalse(ban.is_banned("D.e.e"))

    def test_case_insensitive_without_punctuation_normalization(self):
        ban = policy(banned_users="Dee", normalize_names="false")
        self.assertTrue(ban.is_banned("DEE"))
        self.assertFalse(ban.is_banned("D/e/e"))

    def test_dm_key_survives_renaming(self):
        ban = policy(banned_public_keys=KEY.upper())
        self.assertTrue(ban.is_banned("New Name", KEY, is_dm=True))
        self.assertTrue(ban.is_banned(None, KEY.upper(), is_dm=True))
        self.assertTrue(ban.is_banned("Unknown contact", KEY[:12], is_dm=True))
        self.assertFalse(ban.is_banned("New Name", OTHER_KEY, is_dm=True))
        self.assertFalse(ban.is_banned("New Name", KEY[:6], is_dm=True))

    def test_channel_key_is_not_treated_as_authenticated(self):
        ban = policy(banned_users="Dee", banned_public_keys=KEY)
        self.assertFalse(ban.is_banned("Renamed", KEY, is_dm=False))
        self.assertTrue(ban.is_banned("D/e/e", KEY, is_dm=False))

    def test_invalid_key_rejected(self):
        for key in ("abcdef", "x" * 64, "0x" + KEY):
            with self.subTest(key=key), self.assertRaises(ValueError):
                policy(banned_public_keys=key)

    def test_multiple_keys_and_whitespace(self):
        ban = policy(banned_public_keys=f" {KEY}, , {OTHER_KEY} ")
        self.assertTrue(ban.is_banned(None, KEY, is_dm=True))
        self.assertTrue(ban.is_banned(None, OTHER_KEY.upper(), is_dm=True))

    def test_missing_section_means_no_bans(self):
        ban = BanPolicy.from_config(ConfigParser())
        self.assertFalse(ban.is_banned("Dee", KEY, is_dm=True))
