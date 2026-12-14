"""Per-platform commands and parsers.

A device's `platform` column picks its entry here. The poller itself does not
care: every platform produces the same parsed shapes for the same task names
(version, interfaces, lldp, bgp, ospf, routes, vpn, and vlans, trunks, stp, mac on IOS switches), so the apply steps, events and
topology work unchanged for all of them. Adding a vendor means adding an entry
here plus its parsers (Junos is planned, see docs/ROADMAP.md).

Status of each platform:
  cisco_ios / cisco_xe  verified against real IOS-XE 17.3 and 15.4 hardware
  paloalto_panos        XML API (transport "xml_api"); fixtures captured from a real PA-VM, PAN-OS 11.1
  snmp                  SNMP v1/v2c via net-snmp, version, interfaces and LLDP only

An unknown platform string falls back to the IOS entry (netmiko is still given
the platform string as its device_type).
"""

from .parsers import ios
from .parsers import panos

IOS = {
    "transport": "ssh",
    "commands": {
        "version": "show version",
        # Addresses only: the topology resolves a BGP/OSPF peer IP against them.
        "interfaces": "show interfaces",
        "lldp": "show lldp neighbors detail",
        "bgp": "show bgp summary",
        "ospf": "show ip ospf neighbor",
        # The global table, then each VRF's. IOS without VRF support answers "%": see routes_fallback_command.
        "routes": "show ip route vrf *",
        # Switches only (ssh.run_tasks leaves it out for a router, which answers "Invalid input").
        "vlans": "show vlan brief",
        "trunks": "show interfaces trunk",
        "stp": "show spanning-tree summary",
        "mac": "show mac address-table",
        # IPsec sessions. The algorithms are in vpn_transform_command. Neither prints a key.
        "vpn": "show crypto session detail",
        # Last, so a slow config read never delays the other tasks.
        "config": "show running-config",
    },
    "parsers": {
        "version": ios.parse_version,
        "interfaces": ios.parse_interfaces,
        "lldp": ios.parse_lldp_neighbors,
        "bgp": ios.parse_bgp_summary,
        "ospf": ios.parse_ospf_neighbors,
        "routes": ios.parse_routes,
        "vlans": ios.parse_vlans,
        "trunks": ios.parse_trunks,
        "stp": ios.parse_stp,
        "mac": ios.parse_mac,
        "vpn": ios.parse_vpn,
        "config": ios.parse_running_config,
    },
    # Older IOS leaves "Local Intf" out of the detail output; this table has it.
    "lldp_brief_command": "show lldp neighbors",
    "routes_fallback_command": "show ip route",
    "vpn_transform_command": "show crypto ipsec sa",
}

# Palo Alto PAN-OS over the XML API (collectors/panos.py): the commands are XML operations, read-only
# `<show>` ones only. BGP needs two: the peer list, and the summary that holds the router's own AS.
PANOS = {
    "transport": "xml_api",
    "commands": {
        "version": "<show><system><info/></system></show>",
        "interfaces": "<show><interface>all</interface></show>",
        "lldp": "<show><lldp><neighbors>all</neighbors></lldp></show>",
        "bgp": "<show><routing><protocol><bgp><peer/></bgp></protocol></routing></show>",
        "ospf": "<show><routing><protocol><ospf><neighbor/></ospf></protocol></routing></show>",
        "routes": "<show><routing><route/></routing></show>",   # the RIB; the FIB is fib_command
        # The configured IPsec tunnels and their state; vpn_commands and vpn_flow_command add the detail.
        "vpn": "<show><vpn><flow></flow></vpn></show>",
    },
    "parsers": {
        "version": panos.parse_version,
        "interfaces": panos.parse_interfaces,
        "lldp": panos.parse_lldp_neighbors,
        "bgp": panos.parse_bgp_peers,
        "ospf": panos.parse_ospf_neighbors,
        "routes": panos.parse_routes,
        "vpn": panos.parse_vpn_flow,
    },
    "bgp_summary_command": "<show><routing><protocol><bgp><summary/></bgp></protocol></routing></show>",
    "fib_command": "<show><routing><fib/></routing></show>",
    # Detail for the VPN tunnels, asked only when there is a tunnel. None of these returns a pre-shared key.
    "vpn_commands": {
        "ike_sa": "<show><vpn><ike-sa></ike-sa></vpn></show>",
        "gateway": "<show><vpn><gateway></gateway></vpn></show>",
        "ipsec_sa": "<show><vpn><ipsec-sa></ipsec-sa></vpn></show>",
        "tunnel": "<show><vpn><tunnel></tunnel></vpn></show>",
    },
    "vpn_flow_command": "<show><vpn><flow><tunnel-id>%d</tunnel-id></flow></vpn></show>",
}

# SNMP v1/v2c via net-snmp (collectors/snmp.py): version, interfaces and LLDP neighbors only.
SNMP = {"transport": "snmp", "tasks": ("version", "interfaces", "lldp")}

# A Confetti Traffic node, asked through its hub (collectors/hub.py): version, interfaces, lldp and routes, nothing sent to the node.
CONFETTI_NODE = {"transport": "hub_api", "tasks": ("version", "interfaces", "lldp", "routes")}

PLATFORMS = {
    "confetti_node": CONFETTI_NODE,
    "cisco_ios": IOS,
    "cisco_xe": IOS,
    "paloalto_panos": PANOS,
    "snmp": SNMP,
}


def get(platform):
    return PLATFORMS.get(platform or "cisco_ios", IOS)


# Tasks only a switch is asked for (ssh.run_tasks leaves them out for a router, which answers "Invalid input").
SWITCH_TASKS = ("vlans", "trunks", "stp", "mac")


def tasks(plat):
    return tuple(plat["commands"]) if plat["transport"] not in ("snmp", "hub_api") else plat["tasks"]
