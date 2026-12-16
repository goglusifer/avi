#!/usr/bin/env python3
"""Configure Cisco Meraki MX95 L3 firewall client isolation rules for Guest Wi-Fi.

Allows Guest Wi-Fi traffic within its own VLAN subnet, denies access to all
RFC1918 private ranges (10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16), and relies
on the MX95 implicit default allow rule for outbound internet access.
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

DEFAULT_BASE_URL = "https://api.meraki.com/api/v1"
RFC1918_CIDRS = "10.0.0.0/8,172.16.0.0/12,192.168.0.0/16"

ALLOW_OWN_SUBNET_COMMENT = (
    "Client isolation: allow Guest Wi-Fi traffic within its own VLAN subnet"
)
DENY_RFC1918_COMMENT = (
    "Client isolation: deny Guest Wi-Fi access to other RFC1918 VLANs"
)
MANAGED_COMMENTS = frozenset({ALLOW_OWN_SUBNET_COMMENT, DENY_RFC1918_COMMENT})


def validate_guest_subnet(cidr: str) -> str:
    """Validate and normalize an IPv4 CIDR block for the Guest VLAN."""
    try:
        network = ipaddress.ip_network(cidr.strip(), strict=True)
    except ValueError as exc:
        raise ValueError(
            f"Invalid Guest subnet CIDR {cidr!r}: {exc}. "
            "Provide a valid IPv4 network CIDR such as 192.168.50.0/24."
        ) from exc

    if not isinstance(network, ipaddress.IPv4Network):
        raise ValueError(
            f"Guest subnet CIDR {cidr!r} must be an IPv4 network (RFC1918 is IPv4)."
        )

    return str(network)


def build_guest_isolation_rules(
    guest_subnet: str,
    *,
    syslog_enabled: bool = False,
) -> list[dict[str, Any]]:
    """Build the ordered MX95 L3 firewall rules for Guest Wi-Fi client isolation."""
    normalized_subnet = validate_guest_subnet(guest_subnet)
    return [
        {
            "comment": ALLOW_OWN_SUBNET_COMMENT,
            "policy": "allow",
            "protocol": "any",
            "srcPort": "Any",
            "srcCidr": normalized_subnet,
            "destPort": "Any",
            "destCidr": normalized_subnet,
            "syslogEnabled": syslog_enabled,
        },
        {
            "comment": DENY_RFC1918_COMMENT,
            "policy": "deny",
            "protocol": "any",
            "srcPort": "Any",
            "srcCidr": normalized_subnet,
            "destPort": "Any",
            "destCidr": RFC1918_CIDRS,
            "syslogEnabled": syslog_enabled,
        },
    ]


def get_default_rule_syslog_enabled(existing_rules: list[dict[str, Any]]) -> bool:
    """Return the existing syslogEnabled setting of the MX95 implicit Default rule."""
    for rule in existing_rules:
        if rule.get("comment") == "Default rule":
            return bool(rule.get("syslogEnabled", False))
    return False


def merge_rules(
    guest_rules: list[dict[str, Any]],
    existing_rules: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Prepend managed Guest isolation rules ahead of existing non-default rules."""
    preserved = [
        rule
        for rule in existing_rules
        if rule.get("comment") != "Default rule"
        and rule.get("comment") not in MANAGED_COMMENTS
    ]
    return [*guest_rules, *preserved]


def build_l3_rules_url(base_url: str, network_id: str) -> str:
    encoded_network_id = urllib.parse.quote(network_id.strip(), safe="")
    return f"{base_url.rstrip('/')}/networks/{encoded_network_id}/appliance/firewall/l3FirewallRules"


def meraki_request(
    method: str,
    url: str,
    api_key: str,
    payload: dict[str, Any] | None = None,
    timeout: int = 30,
) -> dict[str, Any]:
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Accept": "application/json",
    }
    data: bytes | None = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload).encode("utf-8")

    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8")
            return json.loads(body) if body else {}
    except urllib.error.HTTPError as exc:
        error_body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(
            f"Meraki API {method} {url} failed with HTTP {exc.code}: {error_body}"
        ) from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(
            f"Meraki API {method} {url} request failed: {exc.reason}"
        ) from exc


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Configure Meraki MX95 L3 firewall client isolation rules so Guest Wi-Fi "
            "clients can only reach their own VLAN subnet and the internet, not other "
            "RFC1918 VLANs."
        )
    )
    parser.add_argument(
        "--network-id",
        default=os.environ.get("MERAKI_NETWORK_ID"),
        help="Meraki network ID containing the MX95 (env: MERAKI_NETWORK_ID).",
    )
    parser.add_argument(
        "--guest-subnet",
        default=os.environ.get("GUEST_SUBNET_CIDR"),
        help="Guest Wi-Fi VLAN IPv4 subnet CIDR, e.g. 192.168.50.0/24 (env: GUEST_SUBNET_CIDR).",
    )
    parser.add_argument(
        "--api-key",
        default=os.environ.get("MERAKI_API_KEY"),
        help="Meraki Dashboard API key (recommended via env: MERAKI_API_KEY). Not required for --dry-run.",
    )
    parser.add_argument(
        "--base-url",
        default=os.environ.get("MERAKI_BASE_URL", DEFAULT_BASE_URL),
        help=f"Meraki Dashboard API base URL (default: {DEFAULT_BASE_URL}).",
    )
    parser.add_argument(
        "--syslog",
        action="store_true",
        help="Enable syslog logging on the Guest client isolation rules.",
    )
    parser.add_argument(
        "--syslog-default-rule",
        action=argparse.BooleanOptionalAction,
        default=None,
        help=(
            "Explicitly enable or disable syslog logging on the MX95 implicit default "
            "allow rule. When omitted, preserves the existing setting (or false with --replace-all)."
        ),
    )
    parser.add_argument(
        "--replace-all",
        action="store_true",
        help=(
            "Replace all existing MX95 L3 firewall rules instead of fetching and "
            "preserving existing non-managed rules."
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the intended MX95 L3 firewall rules payload without calling the Meraki API.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)

    if not args.network_id:
        print(
            "Error: --network-id or MERAKI_NETWORK_ID is required.",
            file=sys.stderr,
        )
        return 2

    if not args.guest_subnet:
        print(
            "Error: --guest-subnet or GUEST_SUBNET_CIDR is required.",
            file=sys.stderr,
        )
        return 2

    try:
        guest_rules = build_guest_isolation_rules(
            args.guest_subnet,
            syslog_enabled=args.syslog,
        )
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    url = build_l3_rules_url(args.base_url, args.network_id)
    effective_syslog_default = (
        args.syslog_default_rule if args.syslog_default_rule is not None else False
    )
    payload: dict[str, Any] = {
        "rules": guest_rules,
        "syslogDefaultRule": effective_syslog_default,
    }

    if args.dry_run:
        output = {
            "dryRun": True,
            "method": "PUT",
            "url": url,
            "preserveExistingRules": not args.replace_all,
            "payload": payload,
            "implicitDefaultRule": {
                "comment": "Default rule (automatically appended by Meraki MX95)",
                "policy": "allow",
                "protocol": "Any",
                "srcPort": "Any",
                "srcCidr": "Any",
                "destPort": "Any",
                "destCidr": "Any",
                "syslogEnabled": effective_syslog_default,
            },
        }
        print(json.dumps(output, indent=2))
        return 0

    if not args.api_key:
        print(
            "Error: --api-key or MERAKI_API_KEY is required when not using --dry-run.",
            file=sys.stderr,
        )
        return 2

    try:
        if not args.replace_all:
            current = meraki_request("GET", url, args.api_key)
            existing_rules = current.get("rules", [])
            payload["rules"] = merge_rules(guest_rules, existing_rules)
            if args.syslog_default_rule is None:
                payload["syslogDefaultRule"] = get_default_rule_syslog_enabled(
                    existing_rules
                )

        result = meraki_request("PUT", url, args.api_key, payload=payload)
    except RuntimeError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
