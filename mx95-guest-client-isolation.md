# MX95 Guest Wi-Fi client isolation (Meraki Dashboard)

Use these steps to enter the same MX95 Layer 3 firewall policy as `meraki_mx95_guest_isolation.py`, directly in the Meraki Dashboard. This guide does not call the Meraki API and does not use an API key.

Guest Wi-Fi clients may use their own VLAN. They must not reach any other private VLAN. Public internet access stays open through the MX default allow rule.

## Before you start

You need a Dashboard administrator account for the network that contains the MX95, and the Guest VLAN subnet in CIDR form.

1. Sign in to the Meraki Dashboard and open the network that contains the MX95.
2. Go to **Security & SD-WAN > Addressing & VLANs**.
3. Find the VLAN used by the Guest SSID and copy its subnet. In this guide that value is `<guest-subnet-cidr>` (for example `192.168.50.0/24`). Use the subnet shown in your Dashboard. Do not commit it to this repository.
4. Confirm the Guest SSID is assigned to that VLAN under **Wireless > Access control**.

`<guest-subnet-cidr>` is inside one of the private ranges below. The allow rule has to be above the deny rules or the MX will block the Guest VLAN along with every other private VLAN.

## Rules to add

Add these outbound Layer 3 rules in this order, above the existing default rule. Leave every other custom rule in place.

| Order | Policy | Protocol | Source | Source port | Destination | Destination port | Comment |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | Allow | Any | `<guest-subnet-cidr>` | Any | `<guest-subnet-cidr>` | Any | Client isolation: allow Guest Wi-Fi traffic within its own VLAN subnet |
| 2 | Deny | Any | `<guest-subnet-cidr>` | Any | `10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16` | Any | Client isolation: deny Guest Wi-Fi access to other RFC1918 VLANs |

The default rule stays last and stays **Allow**, protocol **Any**, source **Any**, destination **Any**. That is what permits internet access. Do not delete it, do not move it above these rules, and do not change its logging unless you mean to.

If the Destination field accepts only one CIDR, replace row 2 with three Deny rules, still below the Allow rule and still above the default rule:

1. Deny `<guest-subnet-cidr>` to `10.0.0.0/8`
2. Deny `<guest-subnet-cidr>` to `172.16.0.0/12`
3. Deny `<guest-subnet-cidr>` to `192.168.0.0/16`

Use the same protocol, ports, and comment on each of those three rules.

## Add the rules on the MX

1. In the same network, go to **Security & SD-WAN > Firewall**.
2. Find **Layer 3** outbound rules.
3. Click **Add a rule**.
4. Enter rule 1 from the table. Policy **Allow**, protocol **Any**, source `<guest-subnet-cidr>`, source port **Any**, destination `<guest-subnet-cidr>`, destination port **Any**, and the allow comment from the table.
5. Click **Add a rule** again.
6. Enter rule 2 from the table. Policy **Deny**, protocol **Any**, source `<guest-subnet-cidr>`, source port **Any**, destination `10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16`, destination port **Any**, and the deny comment from the table. Use the three separate Deny rules above if the field rejects a comma-separated destination.
7. Drag the new rules so the Allow rule is first among them, the Deny rule (or the three Deny rules) is immediately after it, and **Default rule** remains last.
8. Leave **Logging** off on these rules unless you want syslog for them. Leave the default rule's logging as it already is.
9. Click **Save** at the bottom of the page.

Outbound rules are evaluated from top to bottom. First match wins. The Allow rule matches the Guest subnet before the Deny rule can match that same subnet inside `10.0.0.0/8`, `172.16.0.0/12`, or `192.168.0.0/16`. Traffic to public addresses matches neither rule and hits the default Allow.

These MX rules apply to traffic the MX routes. They stop Guest clients from reaching other VLANs. They do not replace wireless client isolation between two clients on the same SSID; that traffic stays on the access point and the switch.

## Same rules on the Guest SSID only

Use this when the policy should apply only to the Guest SSID, not to every client in the Guest subnet.

1. Go to **Wireless > Firewall & traffic shaping**.
2. Select the Guest SSID.
3. Under the Layer 3 firewall rules for that SSID, add the same Allow rule, then the same Deny rule (or the three Deny rules).
4. Keep that list's default rule as Allow so internet access still works.
5. Save the page.

Do not put a deny of the three private ranges above the allow of `<guest-subnet-cidr>` to itself.

## Check the result

From a client associated to the Guest SSID:

- Confirm it still receives an address on `<guest-subnet-cidr>` and can open a public website.
- Confirm it cannot reach an address on another VLAN (an address in `10.0.0.0/8`, `172.16.0.0/12`, or `192.168.0.0/16` that is not inside `<guest-subnet-cidr>`).

To remove the policy, delete only the rules whose comments match the table, then save. Leave the default rule in place.
