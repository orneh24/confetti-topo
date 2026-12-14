"""Fill a NEW scratch database with a fake lab, for README screenshots and demos.

Three routers, a Palo Alto firewall, an IOS switch, an SNMP switch, a Confetti Traffic node and a plain
host (one of every device type; documentation-range IPs, fake serials 9SIMLAB000x), their
interfaces, IPsec tunnels, LLDP/OSPF/BGP neighbours (some resolve, some stay ghosts), one
unknown LLDP neighbour waiting to be added, one identity conflict, a few
change events, a config template with two running-config backups per router (one
drifted), interface error history, an overlapping prefix for IPAM
and some syslog. No real lab data.

    python scripts/seed_mock_lab.py mock-lab.db

Refuses to touch a file that already exists. Devices are marked "polled just
now" and next_poll_at is far in the future, so a server started on this file
never dials the fake addresses. Used by capture_readme.py.
"""

import os
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

if len(sys.argv) != 2:
    sys.exit("usage: seed_mock_lab.py <new-db-path>")
if os.path.exists(sys.argv[1]):
    sys.exit("{} already exists - pick a new path".format(sys.argv[1]))
os.environ["TOPO_DB_PATH"] = sys.argv[1]

from app import db, drift, history, identity, ipam, rendering  # noqa: E402  (env var must be set first)
from app.parsers import ios  # noqa: E402

ROUTERS = [
    # hostname, mgmt_ip, serial, os_version
    ("lab-rtr-a", "192.0.2.10", "9SIMLAB0001", "17.3.8a"),
    ("lab-rtr-b", "192.0.2.171", "9SIMLAB0002", "17.3.2"),
    ("lab-rtr-c", "192.0.2.167", "9SIMLAB0003", "3.11.4S"),
]

# device index -> (name, description, ip, prefix_len)
INTERFACES = {
    0: [("GigabitEthernet1", "mgmt", "192.0.2.10", 24),
        ("GigabitEthernet2", "to lab-rtr-b", "10.0.12.1", 24),
        ("GigabitEthernet3", "to lab-rtr-c", "10.0.13.1", 30),
        ("GigabitEthernet4", "shared LAN", "10.50.0.1", 24),
        ("GigabitEthernet5", "to lab-fw-1", "10.0.14.2", 24),
        ("GigabitEthernet6", "to lab-sw-1", "10.0.20.1", 24),
        ("Loopback0", "router id", "10.255.0.1", 32)],
    1: [("GigabitEthernet1", "mgmt", "192.0.2.171", 24),
        ("GigabitEthernet2", "to lab-rtr-a", "10.0.12.2", 24),
        ("GigabitEthernet3", "to lab-rtr-c", "10.0.23.1", 24),
        ("GigabitEthernet4", "shared LAN", "10.50.0.2", 24),
        ("GigabitEthernet5", "to lab-sw-1", "10.0.21.1", 24),
        ("Loopback0", "router id", "10.255.0.2", 32)],
    2: [("GigabitEthernet1", "mgmt", "192.0.2.167", 24),
        ("GigabitEthernet2", "to lab-rtr-b", "10.0.23.2", 24),
        ("GigabitEthernet3", "to lab-rtr-a", "10.0.13.2", 30),
        ("GigabitEthernet5", "shared LAN", "10.50.0.3", 24),
        ("Loopback0", "router id", "10.255.0.3", 32)],
}

# The firewall (index 3 in ids) has no config backup or template: those are IOS features.
FIREWALL = ("lab-fw-1", "192.0.2.20", "9SIMLAB0005", "11.1.4")
FIREWALL_INTERFACES = [("ethernet1/1", "to lab-rtr-a", "10.0.14.1", 24), ("loopback.1", "VPN address", "10.255.0.4", 32),
                       ("tunnel.100", "to lab-rtr-b", "10.99.0.1", 30)]

# The other device kinds (indexes 4..7 in `every`). hostname, mgmt_ip, serial, fields, interfaces
# (name, description, ip, prefix_len, oper_status). device_type() draws them as switch, switch, linux and host.
EXTRA_DEVICES = [
    ("lab-sw-1", "192.0.2.30", "9SIMLAB0006",
     {"os_version": "15.2(4)E10", "model": "WS-C3560CX", "role": "switch", "vendor": "cisco", "platform": "cisco_ios"},
     [("GigabitEthernet0/0", "mgmt", "192.0.2.30", 24, "up"), ("GigabitEthernet1/0/1", "to lab-rtr-a", None, 0, "up"),
      ("GigabitEthernet1/0/2", "to lab-rtr-b", None, 0, "up"), ("GigabitEthernet1/0/3", "to lab-snmp-sw-2", None, 0, "up"),
      ("GigabitEthernet1/0/4", "spare", None, 0, "down"), ("GigabitEthernet1/0/5", "lab-node-1", None, 0, "up")]),
    ("lab-snmp-sw-2", "192.0.2.31", "9SIMLAB0007",
     {"os_version": "15.2(7)E3", "model": "WS-C2960X", "role": "switch", "vendor": "cisco", "platform": "snmp"},
     [("Vlan1", "mgmt", "192.0.2.31", 24, "up"), ("GigabitEthernet0/1", "uplink", None, 0, "up")]),
    ("lab-node-1", "192.0.2.40", None,
     {"os_version": "alpine 3.19", "model": "VM", "role": "node", "vendor": "alpine", "platform": "confetti_node"},
     [("eth0", "", "192.0.2.40", 24, "up")]),
    ("lab-srv-1", "192.0.2.60", None,
     {"os_version": "", "model": "", "role": "server", "vendor": "linux", "platform": "snmp"},
     [("eth0", "shared LAN", "10.50.0.20", 24, "up"), ("eth1", "mgmt", "192.0.2.60", 24, "up")]),
]

# device index, tunnel, interface, local ip, peer ip, status, the device's word, IKE version, algorithms, packets in/out
VPN = [
    (3, "TO-RTR-B", "tunnel.100", "10.255.0.4", "10.255.0.2", "up", "active", "2", "A256GCM16", 482113, 479002),
    (1, "Tunnel100", "Tunnel100", "10.255.0.2", "10.255.0.4", "up", "UP-ACTIVE", "2", "esp-gcm 256", 479002, 482113),
    (0, "Tunnel13", "Tunnel13", "10.255.0.1", "10.255.0.3", "down", "DOWN-NEGOTIATING", "2", "", 0, 0),
    (2, "Tunnel13", "Tunnel13", "10.255.0.3", "10.255.0.1", "down", "DOWN-NEGOTIATING", "2", "", 0, 0),
    (3, "TO-BRANCH", "tunnel.200", "10.255.0.4", "203.0.113.44", "up", "active", "1", "A256 / SHA256", 91877, 88410),
    (3, "TO-PARTNER", "tunnel.300", "10.255.0.4", "203.0.113.80", "down", "init", "1", "", None, None),
]

# device index -> next hop of its default route: a goes out to an outside address (a ghost), b via a, c via b
DEFAULT_ROUTES = {0: "203.0.113.1", 1: "10.0.12.1", 2: "10.0.23.1"}

# device index, local_if, remote sysname, remote port, remote device index (None = unknown), remote mgmt ip
LLDP = [
    (0, "GigabitEthernet2", "lab-rtr-b", "GigabitEthernet2", 1, "192.0.2.171"),
    (1, "GigabitEthernet2", "lab-rtr-a", "GigabitEthernet2", 0, "192.0.2.10"),
    (1, "GigabitEthernet3", "lab-rtr-c", "GigabitEthernet2", 2, "192.0.2.167"),
    (2, "GigabitEthernet2", "lab-rtr-b", "GigabitEthernet3", 1, "192.0.2.171"),
    (2, "GigabitEthernet4", "sw-access-1", "Fa0/24", None, "192.0.2.50"),
    (0, "GigabitEthernet5", "lab-fw-1", "ethernet1/1", 3, "192.0.2.20"),
    (3, "ethernet1/1", "lab-rtr-a", "GigabitEthernet5", 0, "192.0.2.10"),
    # the switch (4) cables to both routers (only lab-rtr-a reports its end), the SNMP switch (5) and the node (6)
    (4, "GigabitEthernet1/0/1", "lab-rtr-a", "GigabitEthernet6", 0, "192.0.2.10"),
    (0, "GigabitEthernet6", "lab-sw-1", "GigabitEthernet1/0/1", 4, "192.0.2.30"),
    (4, "GigabitEthernet1/0/2", "lab-rtr-b", "GigabitEthernet5", 1, "192.0.2.171"),
    (4, "GigabitEthernet1/0/3", "lab-snmp-sw-2", "GigabitEthernet0/1", 5, "192.0.2.31"),
    (6, "eth0", "lab-sw-1", "GigabitEthernet1/0/5", 4, "192.0.2.30"),
]

LAB_AS = 65000   # all three routers: the 65000 peers are iBGP, the 64500 / 64501 ones eBGP

# device index, proto, peer_ip, remote_as, area, state, uptime, prefixes, local_if
# Peers on a loopback or a link address resolve through the interface table
# (the poller stored no peer_device_id); the 203.0.113.x / 198.51.100.x peers
# are outside the lab and stay ghosts.
ADJACENCIES = [
    (0, "ospf", "10.255.0.2", None, "0", "FULL", "2d03h", None, "GigabitEthernet2"),
    (1, "ospf", "10.255.0.1", None, "0", "FULL", "2d03h", None, "GigabitEthernet2"),
    (0, "bgp", "10.255.0.3", 65000, None, "Established", "1d02h", 14, None),
    (2, "bgp", "10.255.0.1", 65000, None, "Established", "1d02h", 9, None),
    (0, "bgp", "203.0.113.9", 64500, None, "Established", "1d02h", 14, None),
    (1, "bgp", "198.51.100.7", 64501, None, "Established", "05:12:44", 6, None),
    (2, "bgp", "198.51.100.8", 64501, None, "Idle (Admin)", "never", None, None),
]

# minutes ago, router index, kind, severity, subject, detail
EVENTS = [
    (3, 1, "bgp_state", "info", "lab-rtr-b BGP peer 198.51.100.7: Established", "Active -> Established"),
    (11, 2, "bgp_peer_added", "info", "lab-rtr-c BGP peer 198.51.100.8: Idle (Admin)", ""),
    (24, 0, "lldp_neighbor_added", "info", "lab-rtr-a GigabitEthernet3: neighbor lab-rtr-c", "remote port GigabitEthernet3"),
    (47, 2, "device_unreachable", "warning", "lab-rtr-c: polling failed: no answer on SSH (port 22) within 15 s", "no answer on SSH (port 22) within 15 s. The device may be down, the IP wrong, or a firewall drops the traffic"),
    (95, 1, "ospf_state", "warning", "lab-rtr-b OSPF peer 10.255.0.1: EXSTART", "FULL -> EXSTART"),
    (6, 1, "bgp_reset", "warning", "lab-rtr-b BGP peer 198.51.100.7: session reset", "07:10:02 -> 00:40:12"),
    (8, 0, "vpn_state", "warning", "lab-rtr-a: VPN tunnel Tunnel13 to 10.255.0.3: down", "up -> down"),
    (180, 3, "vpn_added", "info", "lab-fw-1: VPN tunnel TO-BRANCH to 203.0.113.44: up", ""),
    (4, 1, "bgp_flapping", "warning", "lab-rtr-b BGP peer 198.51.100.7: flapping", "3 changes in 60 min"),
    (15, 4, "interface_down", "warning", "lab-sw-1 GigabitEthernet1/0/4: down", "up -> down"),
]

# The BGP peer that flaps (device index, peer_ip) and when its changes were seen (minutes ago), see flap.py.
FLAPPING = (1, "198.51.100.7", [(40, "reset"), (22, "state"), (9, "state")])


# Where the nodes sit on the map, so the screenshots are readable. The page places the unknown nodes itself.
PLACES = {"lab-fw-1": (0, -300), "lab-rtr-a": (-340, -40), "lab-rtr-b": (340, -40), "lab-rtr-c": (0, 270),
          "subnet:10.50.0.0/24": (0, 70), "lab-sw-1": (-340, -330), "lab-snmp-sw-2": (-620, -330),
          "lab-node-1": (-340, -540), "lab-srv-1": (200, 170)}

# minutes ago, router index, severity, mnemonic, message
SYSLOG = [
    (1, 0, 5, "BGP-5-ADJCHANGE", "neighbor 203.0.113.9 Up"),
    (2, 1, 3, "CRYPTO-3-IKMP_NO_SA", "IKE message from 198.51.100.7 has no SA and is not an initialization offer"),
    (4, 0, 6, "SYS-6-LOGOUT", "User admin has exited tty session 2(192.0.2.5)"),
    (7, 2, 4, "BGP-4-NOTIFICATION", "received from neighbor 10.255.0.2 4/0 (hold time expired) 0 bytes"),
    (12, 2, 5, "LINEPROTO-5-UPDOWN", "Line protocol on Interface GigabitEthernet3, changed state to up"),
    (22, 0, 5, "OSPF-5-ADJCHG", "Process 1, Nbr 10.255.0.3 on GigabitEthernet3 from LOADING to FULL, Loading Done"),
    (41, 0, 5, "LINK-5-CHANGED", "Interface GigabitEthernet4, changed state to administratively down"),
]

# The config template every router uses, and what a router's own variables fill in.
TEMPLATE = """hostname {{ device.hostname }}
!
{% for i in interfaces if i.ip %}interface {{ i.name }}
 description {{ i.description }}
 ip address {{ i.ip }}/{{ i.prefix_len }}
 no shutdown
!
{% endfor %}enable secret {{ vars.enable_secret }}
"""


def ts(minutes_ago=0):
    t = datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)
    return t.strftime("%Y-%m-%d %H:%M:%S")


def older_snapshot(conn, ids, taken_at):
    """Store the map as it "was": one more router (since removed), lab-rtr-c still answering ping, one BGP
    session still up and sw-access-1 not plugged in yet. Then put today's rows back."""
    c = ids[2]
    vpn = "UPDATE vpn_tunnels SET status = ?, state = ? WHERE name = 'Tunnel13'"
    conn.execute(vpn, ("up", "UP-ACTIVE"))
    old = identity.ingest(conn, [("serial", "9SIMLAB0004"), ("hostname", "lab-rtr-old")],
                          {"serial": "9SIMLAB0004", "hostname": "lab-rtr-old", "site": "lab"}, "manual")
    conn.execute("INSERT INTO lldp_neighbors (device_id, local_if, remote_sysname, remote_port, remote_device_id, "
                 "last_seen) VALUES (?, 'GigabitEthernet7', 'lab-rtr-old', 'GigabitEthernet1', ?, ?)",
                 (ids[0], old, ts()))
    switch = conn.execute("SELECT * FROM lldp_neighbors WHERE device_id = ? AND remote_sysname = 'sw-access-1'",
                          (c,)).fetchone()
    conn.execute("DELETE FROM lldp_neighbors WHERE id = ?", (switch["id"],))
    peer = "UPDATE adjacencies SET state = ?, uptime = ? WHERE device_id = ? AND peer_ip = '198.51.100.8'"
    conn.execute(peer, ("Established", "3d04h", c))
    conn.execute("UPDATE devices SET reachable = 1 WHERE id = ?", (c,))

    history.maybe_snapshot(conn, force=True)
    conn.execute("UPDATE topology_snapshots SET taken_at = ?", (taken_at,))

    conn.execute("DELETE FROM lldp_neighbors WHERE remote_device_id = ?", (old,))
    for table in ("device_aliases", "device_sources"):
        conn.execute("DELETE FROM {} WHERE device_id = ?".format(table), (old,))
    conn.execute("DELETE FROM devices WHERE id = ?", (old,))
    keys = list(switch.keys())
    conn.execute("INSERT INTO lldp_neighbors ({}) VALUES ({})".format(",".join(keys), ",".join("?" * len(keys))),
                 tuple(switch))
    conn.execute(peer, ("Idle (Admin)", "never", c))
    conn.execute(vpn, ("down", "DOWN-NEGOTIATING"))
    conn.execute("UPDATE devices SET reachable = 0 WHERE id = ?", (c,))


def main():
    db.init_db()
    conn = db.connect()
    now = ts()
    ids = []
    for host, ip, serial, ver in ROUTERS:
        fields = {"hostname": host, "mgmt_ip": ip, "serial": serial, "os_version": ver,
                  "model": "CSR1000V", "site": "lab", "vendor": "cisco", "platform": "cisco_ios", "role": "router"}
        ids.append(identity.ingest(
            conn, [("serial", serial), ("mgmt_ip", ip), ("hostname", host)], fields, "manual"))

    host, ip, serial, ver = FIREWALL
    fw = identity.ingest(conn, [("serial", serial), ("mgmt_ip", ip), ("hostname", host)],
                         {"hostname": host, "mgmt_ip": ip, "serial": serial, "os_version": ver, "model": "PA-VM",
                          "site": "lab", "role": "firewall", "vendor": "paloalto", "platform": "paloalto_panos"}, "manual")
    conn.execute("UPDATE devices SET poll_state='idle', next_poll_at='2099-01-01 00:00:00', last_poll_ok=?, reachable=1 "
                 "WHERE id=?", (now, fw))
    for name, desc, ip, plen in FIREWALL_INTERFACES:
        conn.execute("INSERT INTO interfaces (device_id, name, description, ip, prefix_len, network, oper_status, last_seen) "
                     "VALUES (?,?,?,?,?,?, 'up', ?)", (fw, name, desc, ip, plen, ios._network(ip, plen), now))
    # One more device of every other kind: an IOS switch, an SNMP switch, a Confetti Traffic node and a plain host.
    extra = []
    for host, ip, serial, fields, ifaces in EXTRA_DEVICES:
        cands = [("mgmt_ip", ip), ("hostname", host)] + ([("serial", serial)] if serial else [])
        more = {"serial": serial} if serial else {}
        dev = identity.ingest(conn, cands, dict(fields, hostname=host, mgmt_ip=ip, site="lab", **more), "manual")
        conn.execute("UPDATE devices SET poll_state='idle', next_poll_at='2099-01-01 00:00:00', last_poll_ok=?, reachable=1 "
                     "WHERE id=?", (now, dev))
        for name, desc, ifip, plen, oper in ifaces:
            conn.execute("INSERT INTO interfaces (device_id, name, description, ip, prefix_len, network, admin_status, oper_status, "
                         "speed, duplex, mtu, last_seen) VALUES (?,?,?,?,?,?, 'up', ?, '1000', 'full', 1500, ?)",
                         (dev, name, desc, ifip, plen, ios._network(ifip, plen) if ifip else None, oper, now))
        extra.append(dev)
    sw1, node1 = extra[0], extra[2]
    conn.execute("INSERT INTO device_sources (device_id, source, ref, first_seen, last_seen) VALUES (?, 'confetti', "
                 "'http://traffic.example.test:8080', ?, ?)", (node1, now, now))
    for vid, name, ports in ((1, "default", "Gi1/0/6-24"), (10, "servers", "Gi1/0/5"), (20, "voice", "")):
        conn.execute("INSERT INTO vlans (device_id, vlan_id, name, status, ports, last_seen) VALUES (?,?,?,'active',?,?)",
                     (sw1, vid, name, ports, now))
    for port, mode in (("GigabitEthernet1/0/1", "on"), ("GigabitEthernet1/0/2", "on"), ("GigabitEthernet1/0/3", "on")):
        conn.execute("INSERT INTO trunks (device_id, port, mode, encapsulation, status, native_vlan, allowed, active, last_seen) "
                     "VALUES (?,?,?,'802.1q','trunking',1,'1-4094','1,10,20',?)", (sw1, port, mode, now))
    conn.execute("INSERT INTO stp (device_id, mode, root_for, blocking_vlans, instances, last_seen) VALUES (?,?,?,?,?,?)",
                 (sw1, "rapid-pvst", "1,10", "", 3, now))
    for vlan, mac, port in (("10", "0200.5e00.0140", "GigabitEthernet1/0/5"), ("10", "0200.5e00.0120", "GigabitEthernet1/0/3"),
                            ("1", "0200.5e00.0011", "GigabitEthernet1/0/1")):
        conn.execute("INSERT INTO mac_table (device_id, vlan, mac, port, last_seen) VALUES (?,?,?,?,?)", (sw1, vlan, mac, port, now))
    every = ids + [fw] + extra
    for idx, name, ifname, local, peer, status, state, ike, enc, pkts_in, pkts_out in VPN:
        conn.execute(
            "INSERT INTO vpn_tunnels (device_id, name, interface, local_ip, peer_ip, ike_version, ike_state, ipsec_state, "
            "status, state, encryption, selectors, packets_in, packets_out, uptime, last_seen) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (every[idx], name, ifname, local, peer, ike, status, status, status, state, enc, "0.0.0.0/0 0.0.0.0/0",
             pkts_in, pkts_out, "3d04h" if status == "up" and name.startswith("Tunnel") else "", now))

    for idx, dev_id in enumerate(ids):
        failing = idx == 2
        conn.execute(
            "UPDATE devices SET poll_state='idle', next_poll_at='2099-01-01 00:00:00', "
            "fail_count=?, last_poll_ok=?, reachable=?, last_poll_error=? WHERE id=?",
            (3 if failing else 0, ts(180) if failing else now, 0 if failing else 1,
             "no answer on SSH (port 22) within 15 s. The device may be down, the IP wrong, or a firewall drops the traffic" if failing else "", dev_id))
        for name, desc, ip, plen in INTERFACES[idx]:
            conn.execute(
                "INSERT INTO interfaces (device_id, name, description, ip, prefix_len, network, "
                "admin_status, oper_status, speed, duplex, input_errors, crc_errors, mtu, last_seen) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,1500,?)",
                (dev_id, name, desc, ip, plen, ios._network(ip, plen),
                 "up", "up", "1000", "full", 0, 0, now))
    # Error history on lab-rtr-b's link to lab-rtr-a: the counters grew over the last hours.
    for ago, in_err, crc in ((300, 10, 2), (120, 31, 7), (30, 42, 9)):
        conn.execute("INSERT INTO interface_stats (device_id, name, at, input_errors, crc_errors) VALUES (?,?,?,?,?)",
                     (ids[1], "GigabitEthernet2", ts(ago), in_err, crc))
    conn.execute("UPDATE interfaces SET input_errors = 42, crc_errors = 9 WHERE device_id = ? AND name = 'GigabitEthernet2'",
                 (ids[1],))

    for idx, next_hop in DEFAULT_ROUTES.items():
        conn.execute("INSERT INTO routes (device_id, vrf, kind, prefix, protocol, next_hop, interface, distance, metric, last_seen) "
                     "VALUES (?, 'default', 'rib', '0.0.0.0/0', 'static', ?, '', 1, 0, ?)", (ids[idx], next_hop, now))

    for idx, local_if, sysname, port, remote_idx, rip in LLDP:
        conn.execute(
            "INSERT INTO lldp_neighbors (device_id, local_if, remote_sysname, remote_port, "
            "remote_mgmt_ip, remote_device_id, last_seen) VALUES (?,?,?,?,?,?,?)",
            (every[idx], local_if, sysname, port, rip,
             every[remote_idx] if remote_idx is not None else None, now))
    for idx, proto, peer, asn, area, state, up, pfx, lif in ADJACENCIES:
        conn.execute(
            "INSERT INTO adjacencies (device_id, proto, peer_ip, remote_as, local_as, area, state, uptime, "
            "prefixes, local_if, last_seen) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (ids[idx], proto, peer, asn, LAB_AS if proto == "bgp" else None, area, state, up, pfx, lif, now))

    fidx, fpeer, fchanges = FLAPPING
    conn.execute("UPDATE adjacencies SET flapping = 1 WHERE device_id = ? AND peer_ip = ?", (ids[fidx], fpeer))
    for ago, kind in fchanges:
        conn.execute("INSERT INTO bgp_changes (device_id, peer_ip, at, kind) VALUES (?,?,?,?)",
                     (ids[fidx], fpeer, ts(ago), kind))

    for ago, idx, kind, sev, subject, detail in sorted(EVENTS, reverse=True):   # oldest first, as a server writes them
        conn.execute(
            "INSERT INTO events (at, device_id, kind, severity, subject, detail) VALUES (?,?,?,?,?,?)",
            (ts(ago), every[idx], kind, sev, subject, detail))

    for ago, idx, sev, mnem, msg in SYSLOG:
        host, ip = ROUTERS[idx][0], ROUTERS[idx][1]
        conn.execute(
            "INSERT INTO syslog (received_at, source_ip, host, facility, severity, mnemonic, "
            "device_time, message, raw) VALUES (?,?,?,23,?,?,?,?,?)",
            (ts(ago), ip, host, sev, mnem, ts(ago), msg, "%{}: {}".format(mnem, msg)))

    # A template for all three routers, each with the same variable.
    conn.execute("INSERT INTO templates (name, body, note, updated_at, version) VALUES (?,?,?,?,1)",
                 ("base-router", TEMPLATE, "Mock lab template", now))
    conn.execute("INSERT INTO template_versions (name, version, body, saved_at) VALUES (?,1,?,?)",
                 ("base-router", TEMPLATE, now))
    conn.execute("UPDATE devices SET template_name = 'base-router' WHERE id IN ({})".format(",".join("?" * len(ids))), ids)
    for dev_id in ids:
        conn.execute("INSERT INTO template_vars (device_id, key, value) VALUES (?,?,?)",
                     (dev_id, "enable_secret", "CHANGE-ME"))
    # Two running-config backups each. The newest one of lab-rtr-c lacks its last interface: that router is drifted.
    for idx, dev_id in enumerate(ids):
        rendered = rendering.render_for_device(conn, dev_id, TEMPLATE).rstrip(chr(10)) + chr(10)
        old = "version 17.3" + chr(10) + rendered.replace("no shutdown", "shutdown") + "end" + chr(10)
        new = "version 17.3" + chr(10) + rendered + "end" + chr(10)
        if idx == 2:
            blocks = new.split("interface ")
            new = "interface ".join(blocks[:-1]) + "!" + chr(10) + "end" + chr(10)
        for ago, body in ((240, old), (20, new)):
            conn.execute("INSERT INTO config_versions (device_id, sha256, body, captured_at) VALUES (?,?,?,?)",
                         (dev_id, "mock{}{}".format(idx, ago), body, ts(ago)))
        drift.refresh(conn, dev_id)
    # An overlapping prefix for IPAM.
    conn.execute(
        "INSERT INTO interfaces (device_id, name, description, ip, prefix_len, network, admin_status, oper_status, "
        "speed, duplex, input_errors, crc_errors, mtu, last_seen) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,1500,?)",
        (ids[2], "GigabitEthernet6", "lab segment", "10.0.13.254", 24, ios._network("10.0.13.254", 24),
         "up", "up", "1000", "full", 0, 0, now))
    ipam.analyze(conn)

    # An identity conflict: lab-rtr-b's IP now reports a different serial.
    try:
        identity.ingest(conn, [("serial", "9SIMLAB0099"), ("mgmt_ip", "192.0.2.171")],
                        {"serial": "9SIMLAB0099", "mgmt_ip": "192.0.2.171"}, "sweep", "192.0.2.0/24")
    except identity.Conflict:
        pass

    for name, (x, y) in PLACES.items():
        if not name.startswith("subnet:"):
            name = "dev:{}".format(conn.execute("SELECT id FROM devices WHERE hostname = ?", (name,)).fetchone()[0])
        conn.execute("INSERT INTO node_positions (node_id, x, y, updated_at) VALUES (?,?,?,?)", (name, x, y, now))

    # The latest result of each poll task (the device page's Poll results box). lab-rtr-c fails every task; one task
    # of lab-rtr-b fails while the rest are fine.
    for idx, dev_id in enumerate(every):
        tasks = ("version", "interfaces", "lldp", "bgp", "ospf", "routes", "vpn") + (() if dev_id == fw else ("config",))
        if idx >= 4:   # switch (IOS), SNMP switch, node (through its hub), SNMP host: each platform's own tasks
            tasks = {4: ("version", "interfaces", "lldp", "vpn", "vlans", "trunks", "stp", "mac"),
                     6: ("version", "interfaces", "lldp", "routes")}.get(idx, ("version", "interfaces"))
        for task in tasks:
            if idx == 4 and task == "vpn":
                state, error, good = "unsupported", "% Invalid input detected: no crypto feature, or not privileged EXEC", now
            elif idx == 2:
                state, error, good = "failed", "no answer on SSH (port 22) within 15 s", ts(180)
            elif idx == 1 and task == "config":
                state, error, good = "failed", "the command for config did not finish in time", ts(240)
            else:
                state, error, good = "ok", "", now
            conn.execute("INSERT INTO task_status (device_id, task, state, error, at, last_ok_at) VALUES (?,?,?,?,?,?)",
                         (dev_id, task, state, error, now, good))

    # Two topology snapshots, for the dashboard's Map changes widget and the topology page's Compare.
    older_snapshot(conn, ids, ts(180))
    history.maybe_snapshot(conn, force=True)

    conn.commit()
    conn.close()
    print("seeded {} with {} devices".format(sys.argv[1], len(every)))


main()
