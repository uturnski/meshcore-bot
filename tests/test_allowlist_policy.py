"""Standalone tests for whitelist identity and response hop rules."""
from __future__ import annotations

import configparser
import unittest

from modules.ban_policy import (
    AllowPolicy,
    ResponseHopPolicy,
    response_hops_allowed,
    unambiguous_dm_key,
)


class AllowPolicyTests(unittest.TestCase):
    def config(self, **settings):
        config = configparser.ConfigParser()
        config.read_dict({"Allowed_Users": settings})
        return config

    def test_disabled_is_compatible(self):
        self.assertTrue(AllowPolicy.from_config(configparser.ConfigParser()).is_allowed(None))

    def test_empty_allowlist_denies_everyone(self):
        policy = AllowPolicy.from_config(self.config(enabled="true"))
        self.assertFalse(policy.is_allowed("Alice"))
        self.assertFalse(policy.is_allowed("Alice", "ab" * 32, is_dm=True))

    def test_full_key_survives_name_change(self):
        key = "ab" * 32
        policy = AllowPolicy.from_config(self.config(enabled="true", allowed_public_keys=key.upper()))
        self.assertTrue(policy.is_allowed("Renamed", key, is_dm=True))
        self.assertFalse(policy.is_allowed("Renamed", key[:12], is_dm=True))
        self.assertFalse(policy.is_allowed("Renamed", "cd" * 32, is_dm=True))
        self.assertFalse(policy.is_allowed("Renamed", key, is_dm=False))

    def test_channel_name_exact_not_dm(self):
        policy = AllowPolicy.from_config(self.config(enabled="true", allowed_users="Alice, Tdot 🤖"))
        self.assertTrue(policy.is_allowed("Alice"))
        self.assertTrue(policy.is_allowed("Tdot 🤖"))
        for name in ("Alice2", "alice", "A.l.i.c.e", "Ali", "Channel User", None):
            self.assertFalse(policy.is_allowed(name))
        self.assertFalse(policy.is_allowed("Alice", "ab" * 32, is_dm=True))

    def test_casefold_without_punctuation_normalization(self):
        policy = AllowPolicy.from_config(self.config(enabled="true", allowed_users="A.Lice", case_insensitive="true"))
        self.assertTrue(policy.is_allowed("a.lice"))
        self.assertFalse(policy.is_allowed("alice"))

    def test_invalid_config(self):
        for settings in ({"allowed_public_keys": "abcd"}, {"allowed_users": "Channel User"}):
            with self.subTest(settings=settings), self.assertRaises(ValueError):
                AllowPolicy.from_config(self.config(enabled="true", **settings))

    def test_dm_prefix_resolution(self):
        key = "ab" * 32
        other = key[:12] + "cd" * 26
        self.assertEqual(unambiguous_dm_key(key[:12], key, [key]), key)
        self.assertEqual(unambiguous_dm_key(key[:12], key, [key, other]), "")
        self.assertEqual(unambiguous_dm_key(key[:12], key[:12], []), "")
        self.assertEqual(unambiguous_dm_key("ff" * 6, key, [key]), "")


class ResponseHopPolicyTests(unittest.TestCase):
    def config(self, **settings):
        config = configparser.ConfigParser()
        config.read_dict({"Channels": settings})
        return config

    def test_default_zero_and_unknown(self):
        policy = ResponseHopPolicy.from_config(configparser.ConfigParser())
        self.assertTrue(policy.allows(0))
        self.assertTrue(policy.allows(None))
        self.assertFalse(policy.allows(255))

    def test_inclusive_window(self):
        config = self.config(min_response_hops="2", max_response_hops="7")
        for hops in (2, 3, 7, "2"):
            self.assertTrue(response_hops_allowed(config, hops))
        for hops in (-1, 0, 1, 8, 255, None, True, "x", 2.5):
            self.assertFalse(response_hops_allowed(config, hops))

    def test_zero_only_and_hot_update(self):
        config = self.config(min_response_hops="0", max_response_hops="0")
        self.assertTrue(response_hops_allowed(config, 0))
        self.assertFalse(response_hops_allowed(config, 1))
        config.set("Channels", "max_response_hops", "7")
        config.set("Channels", "min_response_hops", "1")
        self.assertFalse(response_hops_allowed(config, 0))
        self.assertTrue(response_hops_allowed(config, 1))

    def test_invalid_settings_fail_closed(self):
        for minimum, maximum in (("8", "7"), ("-1", "64"), ("1", "65"), ("bad", "64")):
            config = self.config(min_response_hops=minimum, max_response_hops=maximum)
            with self.subTest(minimum=minimum, maximum=maximum):
                with self.assertRaises(ValueError):
                    ResponseHopPolicy.from_config(config)
                self.assertFalse(response_hops_allowed(config, 1))


if __name__ == "__main__":
    unittest.main()
