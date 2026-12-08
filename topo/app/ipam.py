"""IPAM analysis — discovery-first.

interfaces (populated by the poller) IS the source of truth; there is no
separate address-allocation table in v1. This is where the
network-config-validation skill's find_subnet_overlaps / find_duplicate_ips
logic lands, adapted to read already-parsed rows instead of raw config
text — the poller parsed 'show interfaces' once already, so this works
off structured data rather than re-parsing anything.
"""

import ipaddress
import re

from . import db

# The VRF an interface is in is not read from the device (interfaces.vrf is never filled); it is the VRF of the connected
# route the device lists for that interface (`show ip route vrf *`, the routes task). No such route (not polled yet,
# shut port): the global table.
VRF_SQL = ("COALESCE((SELECT r.vrf FROM routes r WHERE r.device_id = i.device_id AND r.kind = 'rib' "
           "AND r.protocol = 'connected' AND r.interface = i.name LIMIT 1), 'default')")


def analyze(conn):
    """Rebuild ipam_findings wholesale from the current interfaces table.

    Wholesale, not incremental — cheap at lab scale, and far simpler than
    tracking which findings a since-removed or since-fixed interface should
    retract. Caller commits.
    """
    now = db.sqlite_now()
    rows = conn.execute(
        """SELECT i.device_id, i.name, i.ip, i.prefix_len, i.network, d.hostname, {} AS vrf
           FROM interfaces i JOIN devices d ON d.id = i.device_id
           WHERE i.ip IS NOT NULL""".format(VRF_SQL)
    ).fetchall()

    findings = []
    findings.extend(_find_overlaps(rows, now))
    findings.extend(_find_duplicate_ips(rows, now))

    db.set_setting(conn, "ipam_analyzed_at", now)   # a run with no findings leaves no row to date it
    conn.execute("DELETE FROM ipam_findings")
    conn.executemany(
        "INSERT INTO ipam_findings (checked_at, kind, a, b, detail) VALUES (?, ?, ?, ?, ?)",
        findings,
    )
    return len(findings)


def usable_hosts(network):
    """Host addresses in a network: a /31 has 2 and a /32 1 (no network or broadcast address), else size - 2.
    None for a value that is not a network."""
    try:
        net = ipaddress.ip_network(network, strict=False)
    except ValueError:
        return None
    if net.num_addresses <= 2:
        return net.num_addresses
    return net.num_addresses - 2


def _label(row):
    return "{}:{}".format(row["hostname"], row["name"])


def _find_overlaps(rows, now):
    """Two different devices sharing the *identical* network (a point-to-
    point /30, a shared segment) is the normal, expected case — only a
    partial overlap (a /24 that swallows an already-configured /30, say)
    indicates a real misconfiguration, so identical networks are excluded.
    A device's own interfaces overlapping each other is excluded too
    (secondary addressing, HSRP-style configs are legitimately layered).
    """
    out = []
    networks = []
    for row in rows:
        if not row["network"]:
            continue
        try:
            net = ipaddress.ip_network(row["network"], strict=False)
        except ValueError:
            continue
        networks.append((net, row))

    for i, (net_a, row_a) in enumerate(networks):
        for net_b, row_b in networks[i + 1:]:
            if row_a["device_id"] == row_b["device_id"]:
                continue
            if row_a["vrf"] != row_b["vrf"]:   # the same addresses in two VRFs are not a clash
                continue
            if net_a == net_b:
                continue
            if net_a.overlaps(net_b):
                out.append((now, "overlap", _label(row_a), _label(row_b),
                            "{} and {} overlap".format(net_a, net_b)))
    return out


def _find_duplicate_ips(rows, now):
    """Any IP assigned more than once — same device or different — is worth
    a human's attention; a same-device duplicate is usually a copy-paste
    error, a cross-device one is a live address conflict.
    """
    by_ip = {}
    for row in rows:
        if row["ip"]:
            by_ip.setdefault((row["vrf"], row["ip"]), []).append(row)

    out = []
    for (vrf, ip), group in by_ip.items():
        if len(group) > 1:
            labels = ", ".join(_label(g) for g in group)
            out.append((now, "duplicate_ip", ip, None, "{} assigned to: {}{}".format(
                ip, labels, "" if vrf == "default" else " (vrf {})".format(vrf))))
    return out


_OVERLAP_RE = re.compile(r"^(\S+) and (\S+) overlap")


def overlapping_networks(conn):
    """The networks named by the last analysis' overlap findings, for the Prefixes table's warning mark."""
    out = set()
    for r in conn.execute("SELECT detail FROM ipam_findings WHERE kind = 'overlap'"):
        m = _OVERLAP_RE.match(r["detail"] or "")
        if m:
            out.update(m.groups())
    return out
