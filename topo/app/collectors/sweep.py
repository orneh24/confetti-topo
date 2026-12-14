"""Subnet sweep discovery — the fallback when nothing else has found a
device yet. Fingerprinting is deliberately coarse: a TCP connect to port 22,
80 or 443 is the "worth investigating" signal. A new device has platform
"unknown" (only pinged); webident.py guesses what it is from its web page.
This keeps the sweep itself fast and dependency-free.

A live network scan only ever runs when explicitly invoked via
POST /api/discover/sweep — nothing here runs on a schedule.
"""

import ipaddress
import socket
from concurrent.futures import ThreadPoolExecutor

from .. import identity, topology, webident

SWEEP_PORTS = (22, 80, 443)
SWEEP_TIMEOUT_S = 1.0
SWEEP_WORKERS = 32
SWEEP_MAX_ADDRESSES = 4096   # /20; every address is probed, so a mistyped prefix must not run for days


def _probe(ip):
    for port in SWEEP_PORTS:
        try:
            with socket.create_connection((str(ip), port), timeout=SWEEP_TIMEOUT_S):
                return str(ip)
        except OSError:
            pass
    return None


def sweep(conn, cidr, add_unknown=False):
    """Scan a CIDR for hosts with SSH or a web page, ingesting each by mgmt_ip alone.

    No hostname field is set — a brand-new device falls back to its key
    ("mgmt:<ip>") as a display name via identity._create_device, and an
    already-known device's real hostname is never overwritten with a raw
    IP on re-sweep, since fields stays empty here.

    A host no device has as its mgmt_ip is added only when its web page says what it is (webident), unless add_unknown.

    An address configured on exactly one device's interface, or linked to a device on the map, is that device: not added.

    Returns (found_ips, device_ids, conflicts, skipped_unknown_ips, on_known_device_ips). Caller commits (webident.identify also commits).
    """
    network = ipaddress.ip_network(cidr, strict=False)
    if network.version != 4 or network.num_addresses > SWEEP_MAX_ADDRESSES:
        raise ValueError("{} cannot be swept: IPv4 only, /20 or smaller".format(network))
    hosts = list(network.hosts()) if network.num_addresses > 2 else [network.network_address]

    found = []
    with ThreadPoolExecutor(max_workers=SWEEP_WORKERS) as executor:
        for result in executor.map(_probe, hosts):
            if result:
                found.append(result)

    known = {r[0] for r in conn.execute("SELECT value FROM device_aliases WHERE kind = 'mgmt_ip'")}
    owners = topology.interface_owners(conn)
    linked = {r[0] for r in conn.execute("SELECT node_id FROM node_links")}
    elsewhere = [ip for ip in found if ip not in known and (ip in owners or "ghost:peer:" + ip in linked)]
    new = [ip for ip in found if ip not in known and ip not in elsewhere]
    with ThreadPoolExecutor(max_workers=SWEEP_WORKERS) as executor:
        pages = dict(zip(new, executor.map(webident.fetch, new)))

    device_ids = []
    conflicts = []
    skipped = []
    for ip in found:
        if ip in elsewhere:
            continue
        if ip in pages and not add_unknown and not webident.match(pages[ip])[0]:
            skipped.append(ip)
            continue
        try:
            device_id = identity.ingest(conn, [("mgmt_ip", ip)], {}, source="sweep", ref=cidr)
        except identity.Conflict as exc:
            conflicts.append({"ip": ip, "device_ids": exc.device_ids})
            continue
        device_ids.append(device_id)
        if pages.get(ip):
            webident.identify(conn, device_id, fetcher=lambda _ip, p=pages[ip]: p)

    return found, device_ids, conflicts, skipped, elsewhere
