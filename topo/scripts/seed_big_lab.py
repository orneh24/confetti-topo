"""Fill a NEW scratch database with a BIG fake lab, to look at the pages with many devices and many events.

    python scripts/seed_big_lab.py big-lab.db [devices=60] [sites=5]

It first runs seed_mock_lab.py (the small lab: routers, firewall, switches, a Confetti node and a host), then adds
`devices` routers and switches spread over `sites` sites (names big-<site>-<n>, addresses in 198.18.0.0/15 and 10.x,
serials 9SIMBIG...) plus a PAN-OS firewall and a Confetti node in every site:
a chain of cables per site, iBGP inside a site, eBGP between the site hubs, routes (connected, local, a default
route up the chain and a static route to every other site) for the Find page's route lookup, some failing, drifted
and unreachable devices, ~2000 events over 7 days (BGP and interface flaps that end where they began, route and
LLDP changes, polling failures, estimated times from device timers) and ~600 syslog lines.
No real lab data. Refuses to touch a file that already exists. Devices are marked "polled just now" and
next_poll_at is far in the future, so a server started on this file never dials the fake addresses
(also set TOPO_PING_ENABLED=false).
"""

import os
import random
import subprocess
import sys
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))

if len(sys.argv) < 2:
    sys.exit("usage: seed_big_lab.py <new-db-path> [devices=60] [sites=5]")
PATH = sys.argv[1]
N_DEVICES = int(sys.argv[2]) if len(sys.argv) > 2 else 60
N_SITES = int(sys.argv[3]) if len(sys.argv) > 3 else 5
if os.path.exists(PATH):
    sys.exit("{} already exists - pick a new path".format(PATH))

subprocess.check_call([sys.executable, os.path.join(HERE, "seed_mock_lab.py"), PATH])
os.environ["TOPO_DB_PATH"] = PATH

from app import db, identity  # noqa: E402  (env var must be set first)
from app.parsers import ios  # noqa: E402

rnd = random.Random(20261201)


def ts(minutes_ago=0):
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).strftime("%Y-%m-%d %H:%M:%S")


def main():
    db.init_db()
    conn = db.connect()
    now = ts()
    sites = ["site-{}".format(chr(ord("a") + k)) for k in range(N_SITES)]
    per_site = max(2, N_DEVICES // N_SITES)
    devs = []   # dicts: id, host, site_idx, pos, loop, ifaces
    for k, site in enumerate(sites):
        for n in range(per_site):
            switch = n % 6 == 5
            host = "big-{}-{}{:02d}".format(site[-1], "sw" if switch else "r", n)
            ip = "198.18.{}.{}".format(k, 10 + n)
            serial = "9SIMBIG{}{:03d}".format(k, n)
            fields = {"hostname": host, "mgmt_ip": ip, "serial": serial, "os_version": "17.3.8a", "site": site,
                      "model": "WS-C3560CX" if switch else "CSR1000V", "role": "switch" if switch else "router",
                      "vendor": "cisco", "platform": "cisco_ios"}
            did = identity.ingest(conn, [("serial", serial), ("mgmt_ip", ip), ("hostname", host)], fields, "manual")
            devs.append({"id": did, "host": host, "k": k, "n": n, "ip": ip, "loop": "10.{}.0.{}".format(100 + k, 10 + n),
                         "ifaces": [], "switch": switch})
    by_site = {k: [d for d in devs if d["k"] == k] for k in range(N_SITES)}

    def add_if(d, name, desc, ip, plen, oper="up"):
        conn.execute(
            "INSERT INTO interfaces (device_id, name, description, ip, prefix_len, network, admin_status, oper_status, "
            "speed, duplex, input_errors, crc_errors, mtu, last_seen) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,1500,?)",
            (d["id"], name, desc, ip, plen, ios._network(ip, plen) if ip else None, "up", oper, "1000", "full",
             rnd.choice([0, 0, 0, 5]), 0, now))
        d["ifaces"].append((name, ip, plen))

    def route(d, prefix, protocol, next_hop="", interface="", age=""):
        conn.execute(
            "INSERT OR IGNORE INTO routes (device_id, vrf, kind, prefix, protocol, next_hop, interface, distance, metric, age, last_seen) "
            "VALUES (?, 'default', 'rib', ?, ?, ?, ?, 1, 0, ?, ?)", (d["id"], prefix, protocol, next_hop, interface, age, now))

    def cable(a, a_if, b, b_if):
        for x, xi, y, yi in ((a, a_if, b, b_if), (b, b_if, a, a_if)):
            conn.execute(
                "INSERT INTO lldp_neighbors (device_id, local_if, remote_sysname, remote_port, remote_mgmt_ip, remote_device_id, last_seen) "
                "VALUES (?,?,?,?,?,?,?)", (x["id"], xi, y["host"], yi, y["ip"], y["id"], now))

    def bgp(a, b, asn_a, asn_b, state="Established"):
        for x, y, la, ra in ((a, b, asn_a, asn_b), (b, a, asn_b, asn_a)):
            conn.execute(
                "INSERT INTO adjacencies (device_id, proto, peer_ip, peer_device_id, remote_as, local_as, state, uptime, prefixes, last_seen) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)", (x["id"], "bgp", y["loop"], y["id"], ra, la, state, "1d02h", rnd.randint(3, 40), now))

    link = 0
    for k in range(N_SITES):
        site = by_site[k]
        for d in site:
            add_if(d, "Loopback0", "router id", d["loop"], 32)
            add_if(d, "GigabitEthernet1", "mgmt", d["ip"], 24)
        # A chain of cables: device n links to device n-1 over a /30.
        for i in range(1, len(site)):
            a, b = site[i - 1], site[i]
            link += 1
            net = "10.{}.{}".format(200 + k, i)
            add_if(a, "GigabitEthernet2", "to " + b["host"], net + ".1", 30)
            add_if(b, "GigabitEthernet3", "to " + a["host"], net + ".2", 30)
            cable(a, "GigabitEthernet2", b, "GigabitEthernet3")
            route(b, "0.0.0.0/0", "static", net + ".1")           # a default route up the chain
        # Down the chain: device j reaches the loopback of every device after it through its next device's address.
        for j in range(len(site) - 1):
            for i in range(j + 1, len(site)):
                route(site[j], site[i]["loop"] + "/32", "ospf", "10.{}.{}.2".format(200 + k, j + 1), "", "00:{:02d}:30".format(rnd.randint(1, 59)))
        if len(site) > 2:   # a second cable, so a pair has parallel links
            cable(site[0], "GigabitEthernet4", site[2], "GigabitEthernet4")
        for d in site:
            for name, ip, plen in d["ifaces"]:
                if ip:
                    route(d, ios._network(ip, plen), "connected", "", name)
                    route(d, ip + "/32", "local", "", name)
        for i in range(1, len(site)):                             # iBGP to the hub
            bgp(site[0], site[i], 65100 + k, 65100 + k)
        hub = site[0]
        if k > 0:   # eBGP between neighbouring hubs, over a link network the routes use
            prev = by_site[k - 1][0]
            net = "172.16.{}".format(k)
            add_if(prev, "GigabitEthernet6", "to " + hub["host"], net + ".1", 30)
            add_if(hub, "GigabitEthernet5", "to " + prev["host"], net + ".2", 30)
            cable(prev, "GigabitEthernet6", hub, "GigabitEthernet5")
            bgp(prev, hub, 65100 + k - 1, 65100 + k)
            route(prev, ios._network(net + ".1", 30), "connected", "", "GigabitEthernet6")
            route(hub, ios._network(net + ".2", 30), "connected", "", "GigabitEthernet5")
            # every site beyond is reached through the neighbouring hub
            for j in range(k):
                route(hub, "10.{}.0.0/16".format(100 + j), "bgp", net + ".1", "", "00:{:02d}:10".format(rnd.randint(1, 59)))
            for j in range(k, N_SITES):
                route(prev, "10.{}.0.0/16".format(100 + j), "bgp", net + ".2", "", "00:{:02d}:10".format(rnd.randint(1, 59)))
            route(hub, "0.0.0.0/0", "static", net + ".1")

    # One PAN-OS firewall and one Confetti Traffic node per site, so every device type is in every site. They are
    # not in `devs` (no events, routes or syslog of their own), only an interface, a cable and a polled-now state.
    for k in range(N_SITES):
        hub = by_site[k][0]
        sw = next((d for d in by_site[k] if d["switch"]), hub)
        for host, ip_end, fields, local, remote_if, peer, peer_if in (
                ("big-{}-fw".format(chr(ord("a") + k)), 200, {"model": "PA-VM", "role": "firewall", "vendor": "paloalto",
                                                              "platform": "paloalto_panos"}, "ethernet1/1", "GigabitEthernet7", hub, "GigabitEthernet7"),
                ("big-{}-node".format(chr(ord("a") + k)), 201, {"model": "VM", "role": "node", "vendor": "alpine",
                                                                "platform": "confetti_node"}, "eth0", "eth0", sw, "GigabitEthernet1/0/9")):
            ip = "198.18.{}.{}".format(k, ip_end)
            did = identity.ingest(conn, [("mgmt_ip", ip), ("hostname", host)],
                                  dict(fields, hostname=host, mgmt_ip=ip, site=sites[k], os_version="11.1.4"), "manual")
            conn.execute("UPDATE devices SET poll_state='idle', next_poll_at='2099-01-01 00:00:00', last_poll_ok=?, reachable=1 "
                         "WHERE id=?", (now, did))
            other = {"id": did, "host": host, "ip": ip, "ifaces": []}
            add_if(other, local, "to " + peer["host"], "10.{}.{}.1".format(210 + k, ip_end), 30)
            cable(other, local, peer, peer_if)
    # A few VPN tunnels between hubs of far sites (the IPsec layer).
    for k in range(N_SITES - 2):
        a, b = by_site[k][0], by_site[k + 2][0]
        for x, y in ((a, b), (b, a)):
            conn.execute(
                "INSERT INTO vpn_tunnels (device_id, name, interface, local_ip, peer_ip, ike_version, ike_state, ipsec_state, "
                "status, state, encryption, selectors, packets_in, packets_out, uptime, last_seen) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (x["id"], "Tunnel{}".format(k), "Tunnel{}".format(k), x["loop"], y["loop"], "2", "up", "up", "up", "UP-ACTIVE",
                 "esp-gcm 256", "0.0.0.0/0 0.0.0.0/0", rnd.randint(1000, 90000), rnd.randint(1000, 90000), "02:11:30", now))

    # Poll state: most fine, some failing or unreachable, a few drifted.
    for i, d in enumerate(devs):
        failing = i % 11 == 7
        conn.execute(
            "UPDATE devices SET poll_state='idle', next_poll_at='2099-01-01 00:00:00', fail_count=?, last_poll_ok=?, reachable=?, "
            "last_poll_error=?, drift_status=? WHERE id=?",
            (3 if failing else 0, ts(200) if failing else now, 0 if i % 13 == 5 else 1,
             "no answer on SSH (port 22) within 15 s. The device may be down, the IP wrong, or a firewall drops the traffic" if failing else "",
             "drifted" if i % 9 == 4 else None, d["id"]))
        for task in ("version", "interfaces", "lldp", "bgp", "ospf", "routes", "vpn"):
            bad = failing or (i % 17 == 3 and task == "ospf")
            conn.execute("INSERT INTO task_status (device_id, task, state, error, at, last_ok_at) VALUES (?,?,?,?,?,?)",
                         (d["id"], task, "failed" if bad else "ok", "no answer on SSH (port 22) within 15 s" if bad else "", now,
                          ts(200) if bad else now))

    # ---- Events: ~2000 over 7 days. A flap (Established -> Idle -> Established) ends where it began.
    def ev(minutes_ago, dev, kind, sev, subject, detail="", est_ago=None, src=""):
        est = ts(est_ago) if est_ago is not None else None
        conn.execute("INSERT INTO events (at, device_id, kind, severity, subject, detail, est_at, est_source) VALUES (?,?,?,?,?,?,?,?)",
                     (ts(minutes_ago), dev["id"] if dev else None, kind, sev, subject, detail, est, src if est else ""))

    rows = []
    for _ in range(330):   # BGP flaps: 2 to 6 changes of one peer within an hour
        d = rnd.choice(devs)
        peers = [r for r in conn.execute("SELECT peer_ip FROM adjacencies WHERE device_id = ? AND proto = 'bgp'", (d["id"],))]
        if not peers:
            continue
        peer = rnd.choice(peers)["peer_ip"]
        t0 = rnd.randint(10, 7 * 24 * 60)
        up = True
        for c in range(rnd.choice([2, 2, 4, 6])):
            t = t0 - c * rnd.randint(2, 9)
            if t < 1:
                break
            up = not up
            state, before = ("Idle", "Established") if not up else ("Established", "Idle")
            rows.append((t, d, "bgp_state", "info" if up else "warning", "{} BGP peer {}: {}".format(d["host"], peer, state),
                         "{} -> {}".format(before, state), t + 1 if c % 2 == 0 else None, "BGP Up/Down timer"))
    for _ in range(260):   # interface flaps
        d = rnd.choice(devs)
        ifn = rnd.choice(d["ifaces"])[0]
        t0 = rnd.randint(10, 7 * 24 * 60)
        up = True
        for c in range(rnd.choice([1, 2, 2, 3])):
            up = not up
            word = "up" if up else "down"
            rows.append((t0 - c * rnd.randint(1, 5), d, "interface_" + word, "info" if up else "warning",
                         "{} {}: {}".format(d["host"], ifn, word), "{} -> {}".format("down" if up else "up", word), None, ""))
    for _ in range(420):   # route changes, with a route age timer for some
        d = rnd.choice(devs)
        t = rnd.randint(5, 7 * 24 * 60)
        a, r = rnd.randint(0, 6), rnd.randint(0, 6)
        if a == r == 0:
            continue
        rows.append((t, d, "routes_changed", "info", "{}: routes +{} -{}".format(d["host"], a, r),
                     "+ default 10.1.1.0/24", t + 2 if a and rnd.random() < 0.6 else None, "route age"))
    for _ in range(300):   # LLDP
        d = rnd.choice(devs)
        n = rnd.choice(devs)
        added = rnd.random() < 0.5
        rows.append((rnd.randint(5, 7 * 24 * 60), d, "lldp_neighbor_" + ("added" if added else "removed"), "info" if added else "warning",
                     "{} GigabitEthernet{}: {}neighbor {}".format(d["host"], rnd.randint(2, 5), "" if added else "lost ", n["host"]), "", None, ""))
    for _ in range(200):   # polling failures and recoveries, ping
        d = rnd.choice(devs)
        t = rnd.randint(5, 7 * 24 * 60)
        rows.append((t, d, "device_unreachable", "warning", "{}: polling failed: no answer on SSH (port 22) within 15 s".format(d["host"]), "no answer", None, ""))
        rows.append((t - rnd.randint(3, 30), d, "device_recovered", "info", "{}: polling recovered".format(d["host"]), "", None, ""))
        rows.append((t - 1, d, "ping_down", "warning", "{} ({}) stopped answering ping".format(d["host"], d["ip"]), "", None, ""))
    for _ in range(120):   # IPsec
        d = rnd.choice(by_site[0] + by_site[N_SITES - 1])
        t = rnd.randint(5, 7 * 24 * 60)
        up = rnd.random() < 0.5
        rows.append((t, d, "vpn_state", "info" if up else "warning", "{}: VPN tunnel Tunnel0 to 10.102.0.10: {}".format(d["host"], "up" if up else "down"),
                     "{} -> {}".format("down" if up else "up", "up" if up else "down"), t + 1 if up else None, "IPsec SA uptime"))
    for minutes_ago, dev, kind, sev, subject, detail, est_ago, src in sorted(rows, key=lambda r: -r[0]):   # oldest first
        ev(minutes_ago, dev, kind, sev, subject, detail, est_ago, src)
    # Polling mode changes belong to no device.
    for minutes_ago, mode, before in ((300, "paused", "continuous"), (240, "continuous", "paused"), (30, "manual", "continuous")):
        ev(minutes_ago, None, "poll_mode_changed", "info" if mode == "continuous" else "warning",
           "Polling mode: {} (by hand)".format(mode), "{} -> {}".format(before, mode))

    # ---- Syslog: ~600 lines over 3 days.
    mnems = [(5, "BGP-5-ADJCHANGE", "neighbor {} Up"), (3, "BGP-3-NOTIFICATION", "sent to neighbor {} 4/0 (hold time expired)"),
             (6, "SYS-6-LOGOUT", "User admin has exited tty session 2"), (5, "LINK-5-CHANGED", "Interface GigabitEthernet2, changed state to down"),
             (4, "OSPF-4-ERRRCV", "Received invalid packet: mismatch area ID"), (2, "SYS-2-MALLOCFAIL", "Memory allocation of 65536 bytes failed")]
    for _ in range(600):
        d = rnd.choice(devs)
        sev, mn, msg = rnd.choice(mnems)
        msg = msg.format(rnd.choice(devs)["loop"]) if "{}" in msg else msg
        t = rnd.randint(1, 3 * 24 * 60)
        conn.execute("INSERT INTO syslog (received_at, source_ip, host, facility, severity, mnemonic, device_time, message, raw) "
                     "VALUES (?,?,?,23,?,?,?,?,?)", (ts(t), d["ip"], d["host"], sev, mn, ts(t), msg, "%{}: {}".format(mn, msg)))

    conn.commit()
    conn.close()
    print("added {} devices in {} sites to {}".format(len(devs), N_SITES, PATH))


main()
