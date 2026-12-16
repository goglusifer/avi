#!/usr/bin/env python3
"""Unit tests for meraki_mx95_guest_isolation.py."""

import contextlib
import io
import json
import unittest

import meraki_mx95_guest_isolation as mod


class TestMerakiMX95GuestIsolation(unittest.TestCase):
    def test_validate_guest_subnet_valid(self) -> None:
        self.assertEqual(
            mod.validate_guest_subnet("192.168.50.0/24"),
            "192.168.50.0/24",
        )

    def test_validate_guest_subnet_rejects_host_bits(self) -> None:
        with self.assertRaises(ValueError):
            mod.validate_guest_subnet("192.168.50.1/24")

    def test_validate_guest_subnet_rejects_ipv6(self) -> None:
        with self.assertRaises(ValueError):
            mod.validate_guest_subnet("fd00::/64")

    def test_build_guest_isolation_rules_order_and_fields(self) -> None:
        rules = mod.build_guest_isolation_rules(
            "10.50.0.0/24",
            syslog_enabled=True,
        )
        self.assertEqual(len(rules), 2)

        allow_rule, deny_rule = rules
        self.assertEqual(allow_rule["policy"], "allow")
        self.assertEqual(allow_rule["srcCidr"], "10.50.0.0/24")
        self.assertEqual(allow_rule["destCidr"], "10.50.0.0/24")
        self.assertTrue(allow_rule["syslogEnabled"])

        self.assertEqual(deny_rule["policy"], "deny")
        self.assertEqual(deny_rule["srcCidr"], "10.50.0.0/24")
        self.assertEqual(
            deny_rule["destCidr"],
            "10.0.0.0/8,172.16.0.0/12,192.168.0.0/16",
        )
        self.assertTrue(deny_rule["syslogEnabled"])

    def test_merge_rules_is_idempotent_and_strips_default_rule(self) -> None:
        guest_rules = mod.build_guest_isolation_rules("192.168.99.0/24")
        existing = [
            guest_rules[0],
            {"comment": "Custom corp rule", "policy": "allow", "srcCidr": "10.1.0.0/24"},
            guest_rules[1],
            {"comment": "Default rule", "policy": "allow", "srcCidr": "Any"},
        ]
        merged = mod.merge_rules(guest_rules, existing)
        self.assertEqual(len(merged), 3)
        self.assertEqual(merged[0]["comment"], mod.ALLOW_OWN_SUBNET_COMMENT)
        self.assertEqual(merged[1]["comment"], mod.DENY_RFC1918_COMMENT)
        self.assertEqual(merged[2]["comment"], "Custom corp rule")

    def test_get_default_rule_syslog_enabled(self) -> None:
        self.assertTrue(
            mod.get_default_rule_syslog_enabled(
                [{"comment": "Default rule", "syslogEnabled": True}]
            )
        )
        self.assertFalse(
            mod.get_default_rule_syslog_enabled(
                [{"comment": "Default rule", "syslogEnabled": False}]
            )
        )
        self.assertFalse(mod.get_default_rule_syslog_enabled([]))

    def test_dry_run_prints_payload_without_api_key(self) -> None:
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            exit_code = mod.main(
                [
                    "--network-id",
                    "L_1234567890",
                    "--guest-subnet",
                    "192.168.50.0/24",
                    "--dry-run",
                ]
            )
        self.assertEqual(exit_code, 0)
        data = json.loads(stdout.getvalue())
        self.assertTrue(data["dryRun"])
        self.assertEqual(
            data["url"],
            "https://api.meraki.com/api/v1/networks/L_1234567890/appliance/firewall/l3FirewallRules",
        )
        self.assertEqual(len(data["payload"]["rules"]), 2)
        self.assertFalse(data["payload"]["syslogDefaultRule"])


if __name__ == "__main__":
    unittest.main()
