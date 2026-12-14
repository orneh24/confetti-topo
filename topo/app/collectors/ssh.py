"""SSH collector — read-only 'show' commands via Netmiko.

Never writes configuration: SSH here is read-only `show` commands, nothing
else. Error handling follows the
netmiko-ssh-automation skill's safe_connect taxonomy: every failure mode
(auth, timeout, unreachable) is caught and reported per-task rather than
raised, so one dead device never blocks the poller from moving on to the
next one — see poller.py, which runs the device pool through a
ThreadPoolExecutor.
"""

import calendar
import hashlib
import json
import time

from netmiko import ConnectHandler

from .. import config
from .. import db
from .. import drift
from .. import events
from .. import flap
from .. import identity
from .. import lldp_crawl
from .. import pollerr
from .. import platforms
from .. import topology
from . import snmp
from ..parsers import ios

# The IOS entry, kept under these names: it is the default platform, and
# dev/regress.py reads them. Other platforms live in platforms.py.
COMMANDS = platforms.IOS["commands"]
PARSERS = platforms.IOS["parsers"]
TASKS = platforms.tasks(platforms.IOS)


def resolve_credentials(conn, device_id):
    """Per field: the device's own credentials row, then the Settings page
    (settings table), then the environment's lab default (config.py's
    DEFAULT_SSH_*). An empty value falls through to the next level."""
    row = conn.execute(
        "SELECT username, password, enable_secret, snmp_community, snmp_version "
        "FROM credentials WHERE device_id = ?", (device_id,)
    ).fetchone()
    saved = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM settings")}
    return {
        "username": (row and row["username"]) or saved.get("ssh_username") or config.DEFAULT_SSH_USERNAME,
        "password": (row and row["password"]) or saved.get("ssh_password") or config.DEFAULT_SSH_PASSWORD,
        "secret": (row and row["enable_secret"]) or saved.get("ssh_enable_secret") or config.DEFAULT_SSH_SECRET,
        "snmp_community": (row and row["snmp_community"]) or saved.get("snmp_community") or config.DEFAULT_SNMP_COMMUNITY,
        "snmp_version": (row and row["snmp_version"]) or saved.get("snmp_version") or config.DEFAULT_SNMP_VERSION,
    }


CONNECT_TIMEOUT_S = 15


class Unsupported(Exception):
    """The device does not know the command; the text is the finished task error (pollerr.unsupported)."""


def _error_text(exc, task=None):
    if isinstance(exc, Unsupported):
        return str(exc)
    return pollerr.explain(exc, "ssh", task, CONNECT_TIMEOUT_S)


def _run_command(conn, task, plat):
    # A large config is slow to read over SSH.
    read_timeout = 60 if task == "config" else 30 if task in ("routes", "vpn") else 20
    output = conn.send_command(plat["commands"][task], read_timeout=read_timeout)
    if task in platforms.SWITCH_TASKS and _is_cli_error(output):
        # "% Invalid input" is not an empty list: fail the task so nothing stored is deleted.
        raise RuntimeError("device answered: " + _cli_message(output))
    parsed = plat["parsers"][task](output)
    if task == "vpn":
        if parsed is None and "% Invalid input" in output[:300]:
            # IOS does not have the command at all. A login without privileged EXEC gets the same answer, so both are named.
            raise Unsupported(pollerr.unsupported(plat["commands"][task],
                                                  "no crypto feature or license, or the login is not in privileged EXEC"))
        if parsed is None:
            # Not "no tunnels" (that is an empty answer): fail the task so nothing stored is deleted.
            hint = " (no crypto feature or license, or the login is not in privileged EXEC)" if _is_cli_error(output) else ""
            raise RuntimeError("device answered: " + _cli_message(output) + hint)
        if parsed and plat.get("vpn_transform_command"):
            try:   # the algorithms are a bonus: the tunnels are worth having without them
                more = conn.send_command(plat["vpn_transform_command"], read_timeout=30)
            except Exception:
                more = ""
            output = output + "\n\n" + more
            parsed = ios.fill_vpn_encryption(parsed, ios.parse_vpn_transforms(more))
    if task == "config" and not parsed:
        # Unlike the other parsers, an empty result is not a normal device state: it is an error
        # message or a truncated read, and must never be stored as a backup (constraint 29).
        raise ValueError("output is not a complete running-config")
    if task == "lldp" and plat.get("lldp_brief_command") and any(not row["local_if"] for row in parsed):
        # Older IOS leaves Local Intf out of the detail output; the brief
        # table has it. Only fetched when needed.
        brief_out = conn.send_command(plat["lldp_brief_command"], read_timeout=20)
        output = output + "\n\n" + brief_out
        parsed = ios.fill_lldp_local_if(parsed, ios.parse_lldp_brief(brief_out))
    if task == "routes" and plat.get("routes_fallback_command") and _is_cli_error(output):
        # "vrf *" is not understood (an IOS without VRF support): the plain table is the whole answer.
        output = conn.send_command(plat["routes_fallback_command"], read_timeout=30)
        parsed = plat["parsers"][task](output)
    return output, parsed


def _is_switch(device):
    """Only a device the topology draws as a switch is asked for its VLANs. The model is known from the first poll on,
    so a new switch gets its VLANs from its second poll."""
    return topology.device_type(device.get("role"), device.get("model"), device.get("hostname"), device.get("platform")) == "switch"


def _cli_message(output):
    """The line of a CLI answer that says what is wrong: the "%" line (above it IOS only prints a "^" marker)."""
    rows = [x.strip() for x in output.splitlines() if x.strip()]
    return next((x for x in rows if x.startswith("%")), rows[0] if rows else "nothing")[:80]


def _is_cli_error(output):
    return output.lstrip().startswith("%") or "Invalid input" in output[:300]


def run_tasks(device, creds, tasks=None):
    """SSH to a device once and run each task's show command in turn.

    A generator: yields (task, ok, raw_output, error, parsed) per task, so
    the caller can commit each task's result before the next command runs
    — partial failure stays the normal case. One login per poll, not one per
    task: fewer auth lines in the device's log and a much shorter poll.

    ok is True whenever a response came back — even "not configured" or
    "feature disabled" is ok=True, since that's a normal device state
    (confirmed against a real CSR1000v with LLDP off and no BGP/OSPF
    configured), not a poll failure. A failed login fails every task with
    the same error; a failure on one command fails only that task.
    """
    plat = platforms.get(device.get("platform"))
    if plat["transport"] == "snmp":
        yield from snmp.run_tasks(device, creds)
        return
    tasks = tasks or platforms.tasks(plat)
    if not _is_switch(device):
        tasks = tuple(t for t in tasks if t not in platforms.SWITCH_TASKS)   # a router answers "Invalid input": do not ask

    host = device.get("mgmt_ip")
    if not host:
        for task in tasks:
            yield task, False, None, "device has no mgmt_ip", None
        return

    connect_kwargs = {
        "device_type": device.get("platform") or "cisco_ios",
        "host": host,
        "username": creds["username"],
        "password": creds["password"],
        "secret": creds["secret"] or "",
        "timeout": CONNECT_TIMEOUT_S,
    }

    try:
        conn = ConnectHandler(**connect_kwargs)
        if creds["secret"] and not conn.check_enable_mode():
            conn.enable()
    except Exception as exc:
        for task in tasks:
            yield task, False, None, _error_text(exc), None
        return

    try:
        for task in tasks:
            try:
                output, parsed = _run_command(conn, task, plat)
            except Exception as exc:
                yield task, False, None, _error_text(exc, task), None
            else:
                yield task, True, output, None, parsed
    finally:
        try:
            conn.disconnect()
        except Exception:
            pass


def apply_result(conn, device_id, task, parsed):
    """Write one task's parsed result into its table.

    Caller commits (or rolls back on identity.Conflict) — see poller.py.
    Each task writes independently: a failure applying one task's result
    must never roll back another task's already-committed data, which is
    why poller.py commits after each task rather than once per device.
    """
    now = db.sqlite_now()

    if task == "version":
        _apply_version(conn, device_id, parsed, now)
    elif task == "interfaces":
        _apply_interfaces(conn, device_id, parsed, now)
    elif task == "lldp":
        _apply_lldp(conn, device_id, parsed, now)
    elif task == "bgp":
        _apply_adjacencies(conn, device_id, "bgp", parsed, now)
    elif task == "ospf":
        _apply_adjacencies(conn, device_id, "ospf", parsed, now)
    elif task == "routes":
        _apply_routes(conn, device_id, parsed, now)
    elif task == "vlans":
        _apply_vlans(conn, device_id, parsed, now)
    elif task == "trunks":
        _apply_trunks(conn, device_id, parsed, now)
    elif task == "stp":
        _apply_stp(conn, device_id, parsed, now)
    elif task == "mac":
        _apply_mac(conn, device_id, parsed, now)
    elif task == "vpn":
        _apply_vpn(conn, device_id, parsed, now)
    elif task == "config":
        _apply_config(conn, device_id, parsed, now)


def _apply_version(conn, device_id, parsed, now):
    candidates = []
    if parsed.get("serial"):
        candidates.append(("serial", parsed["serial"]))
    if parsed.get("hostname_hint"):
        candidates.append(("hostname", parsed["hostname_hint"]))
    fields = {"model": parsed.get("model"), "os_version": parsed.get("os_version")}
    old = conn.execute("SELECT hostname, os_version FROM devices WHERE id = ?", (device_id,)).fetchone()
    if (old and old["os_version"] and fields["os_version"] and old["os_version"] != fields["os_version"]
            and not events.is_baseline(conn, device_id, "version")):
        events.emit(conn, device_id, "os_version_changed", "warning",
                    "{}: OS version changed".format(old["hostname"]),
                    "{} -> {}".format(old["os_version"], fields["os_version"]))

    if candidates:
        # May raise identity.Conflict — poller.py catches it and marks the
        # version task failed without touching interfaces/lldp/bgp/ospf.
        identity.observe(conn, device_id, candidates, fields, source="poll", ref="ssh")
    elif fields.get("model") or fields.get("os_version"):
        conn.execute(
            "UPDATE devices SET model = COALESCE(?, model), os_version = COALESCE(?, os_version) "
            "WHERE id = ?",
            (fields.get("model"), fields.get("os_version"), device_id),
        )
    if parsed.get("hub_info") is not None:   # a Confetti Traffic node (collectors/hub.py)
        conn.execute("UPDATE devices SET hub_info = ? WHERE id = ?", (parsed["hub_info"], device_id))
    # Not an identity alias (constraint 16): only used to match an LLDP chassis ID when that is switched on.
    if parsed.get("mgmt_mac"):
        conn.execute("UPDATE devices SET mgmt_mac = ? WHERE id = ?", (parsed["mgmt_mac"], device_id))


MIN_RATE_S = 30   # devices refresh their SNMP counters every few seconds: a shorter gap says nothing


def _src(row):
    return row["src"] if "src" in row.keys() else "cli"


def _base(text):
    try:
        return json.loads(text) if text else {"src": "cli"}
    except ValueError:
        return {"src": "cli"}


def _snmp_rates(conn, device_id, parsed):
    """SNMP has counters only: in_bps / out_bps from two readings (octets * 8 / seconds of the device's own clock,
    RFC 2863). No rate across a restart or counter discontinuity, a smaller counter, another collector's counters
    (a CLI "clear counters" leaves SNMP's alone), or one above the port's speed."""
    old = {r["name"]: r for r in conn.execute(
        "SELECT name, counter_base, in_bps, out_bps FROM interfaces WHERE device_id = ?", (device_id,))}
    for row in parsed:
        if row.get("src") != "snmp":
            continue
        new = {"src": "snmp", "ticks": row.get("ticks"), "disc": row.get("discontinuity"),
               "in": row.get("in_bytes"), "out": row.get("out_bytes")}
        row["counter_base"] = new
        before = old.get(row["name"])
        last = _base(before["counter_base"]) if before else {"src": None}
        if (last["src"] != "snmp" or last.get("disc") != new["disc"] or new["ticks"] is None
                or last.get("ticks") is None or new["ticks"] < last["ticks"]):
            continue
        seconds = (new["ticks"] - last["ticks"]) / 100.0
        if seconds < MIN_RATE_S:
            row.update(counter_base=last, in_bps=before["in_bps"], out_bps=before["out_bps"])
            continue
        top = topology.speed_bps(row.get("speed"))
        for way in ("in", "out"):
            a, b = last.get(way), new[way]
            if a is None or b is None or b < a:
                continue
            bps = int((b - a) * 8 / seconds)
            row[way + "_bps"] = None if top and bps > top * 1.05 else bps


def _apply_interfaces(conn, device_id, parsed, now):
    _snmp_rates(conn, device_id, parsed)
    if parsed and not events.is_baseline(conn, device_id, "interfaces"):
        old = {r["name"]: r for r in conn.execute(
            "SELECT name, oper_status, crc_errors, counter_base FROM interfaces WHERE device_id = ?", (device_id,))}
        host = _hostname(conn, device_id)
        for row in parsed:
            before = old.get(row["name"])
            if before is None:
                continue
            if before["oper_status"] != row["oper_status"]:
                events.emit(conn, device_id, "interface_" + ("up" if row["oper_status"] == "up" else "down"),
                            "info" if row["oper_status"] == "up" else "warning",
                            "{} {}: {}".format(host, row["name"], row["oper_status"]),
                            "{} -> {}".format(before["oper_status"], row["oper_status"]))
            crc = row.get("crc_errors")
            if (crc is not None and before["crc_errors"] is not None and crc > before["crc_errors"]
                    and _base(before["counter_base"])["src"] == row.get("src", "cli")):
                events.emit(conn, device_id, "interface_errors", "warning",
                            "{} {}: CRC errors rising".format(host, row["name"]),
                            "{} -> {}".format(before["crc_errors"], crc))
    for row in parsed:
        conn.execute(
            """INSERT INTO interfaces (device_id, name, description, ip, prefix_len, network,
                   admin_status, oper_status, speed, duplex, input_errors, crc_errors, mtu, mac,
                   in_bps, out_bps, last_seen, counter_base)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(device_id, name) DO UPDATE SET
                   description=excluded.description, ip=excluded.ip, prefix_len=excluded.prefix_len,
                   network=excluded.network, admin_status=excluded.admin_status,
                   oper_status=excluded.oper_status, speed=excluded.speed, duplex=excluded.duplex,
                   input_errors=excluded.input_errors, crc_errors=excluded.crc_errors,
                   mtu=excluded.mtu, mac=COALESCE(excluded.mac, interfaces.mac),   -- SNMP reports none
                    in_bps=excluded.in_bps, out_bps=excluded.out_bps,
                   last_seen=excluded.last_seen, counter_base=excluded.counter_base""",
            (device_id, row["name"], row["description"], row["ip"], row["prefix_len"], row["network"],
             row["admin_status"], row["oper_status"], row["speed"], row["duplex"],
             row.get("input_errors"), row.get("crc_errors"), row["mtu"], row.get("mac"),
             row.get("in_bps"), row.get("out_bps"), now,
             json.dumps(row.get("counter_base") or {"src": row.get("src", "cli")})),
        )
    _record_interface_stats(conn, device_id, parsed, now)
    # Drop interfaces this poll no longer reported (removed subinterface,
    # deleted loopback) — otherwise a dead address keeps resolving BGP/OSPF
    # peers to this device. Not on an empty result: every router has
    # interfaces, so empty means the output didn't parse, and wiping the
    # table then would be the bug.
    if parsed:
        conn.execute("DELETE FROM interfaces WHERE device_id = ? AND last_seen <> ?",
                     (device_id, now))


def _hostname(conn, device_id):
    row = conn.execute("SELECT hostname FROM devices WHERE id = ?", (device_id,)).fetchone()
    return row["hostname"] if row else str(device_id)


def _apply_lldp(conn, device_id, parsed, now):
    baseline = events.is_baseline(conn, device_id, "lldp")
    if not baseline:
        old = {(r["local_if"], r["remote_port"]): r["remote_sysname"] for r in conn.execute(
            "SELECT local_if, remote_port, remote_sysname FROM lldp_neighbors WHERE device_id = ?",
            (device_id,))}
        new = {(r["local_if"], r.get("remote_port")): r.get("remote_sysname") for r in parsed}
        host = _hostname(conn, device_id)
        for key in new.keys() - old.keys():
            events.emit(conn, device_id, "lldp_neighbor_added", "info",
                        "{} {}: neighbor {}".format(host, key[0], new[key] or key[1] or "?"),
                        "remote port {}".format(key[1] or "?"))
        for key in old.keys() - new.keys():
            events.emit(conn, device_id, "lldp_neighbor_removed", "warning",
                        "{} {}: lost neighbor {}".format(host, key[0], old[key] or key[1] or "?"),
                        "remote port {}".format(key[1] or "?"))
    for row in parsed:
        # Resolve by the management IP the neighbor advertises, matched
        # against mgmt_ip aliases. Not by chassis ID: IOS-XE has no command
        # that shows a device its own chassis ID ("show lldp entry local"
        # looks up a neighbor NAMED "local"), so a chassis alias can never be
        # self-registered. No match (or no advertised IP) stays NULL, and the
        # neighbor renders as a ghost node.
        remote_device_id = None
        if row.get("remote_mgmt_ip"):
            hit = conn.execute(
                "SELECT device_id FROM device_aliases WHERE kind = 'mgmt_ip' AND value = ?",
                (row["remote_mgmt_ip"],),
            ).fetchone()
            remote_device_id = hit["device_id"] if hit else None
            if remote_device_id is None and config.LLDP_AUTO_ADOPT:
                remote_device_id = lldp_crawl.adopt(
                    conn, row["remote_mgmt_ip"], row.get("remote_sysname"), _hostname(conn, device_id))
        conn.execute(
            """INSERT INTO lldp_neighbors (device_id, local_if, remote_chassis, remote_sysname,
                   remote_port, remote_mgmt_ip, remote_device_id, remote_descr, remote_port_descr, last_seen)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(device_id, local_if, remote_port) DO UPDATE SET
                   remote_chassis=excluded.remote_chassis, remote_sysname=excluded.remote_sysname,
                   remote_mgmt_ip=excluded.remote_mgmt_ip, remote_device_id=excluded.remote_device_id,
                   remote_descr=excluded.remote_descr, remote_port_descr=excluded.remote_port_descr,
                   last_seen=excluded.last_seen""",
            (device_id, row["local_if"], row.get("remote_chassis"), row.get("remote_sysname"),
             row.get("remote_port"), row.get("remote_mgmt_ip"), remote_device_id,
             row.get("remote_descr"), row.get("remote_port_descr"), now),
        )
    # A neighbor this poll didn't report is gone (cable moved, LLDP turned
    # off) — drop it so the topology doesn't keep a dead link. Empty is a
    # real answer here ("LLDP is not enabled"), so this runs regardless.
    conn.execute("DELETE FROM lldp_neighbors WHERE device_id = ? AND last_seen <> ?",
                 (device_id, now))


def _apply_adjacencies(conn, device_id, proto, parsed, now):
    flapping = {}   # BGP peer_ip -> 1 when it is flapping now (flap.py); stays empty on a baseline poll and for OSPF
    if not events.is_baseline(conn, device_id, proto):
        old_rows = {r["peer_ip"]: r for r in conn.execute(
            "SELECT peer_ip, state, uptime, flapping FROM adjacencies WHERE device_id = ? AND proto = ?",
            (device_id, proto))}
        old = {ip: r["state"] for ip, r in old_rows.items()}
        host = _hostname(conn, device_id)
        up = "Established" if proto == "bgp" else "FULL"
        seen = set()
        for row in parsed:
            seen.add(row["peer_ip"])
            before = old.get(row["peer_ip"])
            subject = "{} {} peer {}: ".format(host, proto.upper(), row["peer_ip"])
            # BGP's Up/Down timer says how long the peer has been in its state: that is when it changed.
            est = events.est_from_age(conn, device_id, proto, row.get("uptime")) if proto == "bgp" else None
            if before is None:
                events.emit(conn, device_id, proto + "_peer_added", "info", subject + row["state"],
                            est_at=est, est_source="BGP Up/Down timer")
            elif before != row["state"]:
                events.emit(conn, device_id, proto + "_state", "info" if row["state"] == up else "warning",
                            subject + row["state"], "{} -> {}".format(before, row["state"]),
                            est_at=est, est_source="BGP Up/Down timer")
            if proto == "bgp" and before is not None:
                prev = old_rows[row["peer_ip"]]
                kind = flap.changed(prev["state"], prev["uptime"], row["state"], row.get("uptime"))
                if kind:
                    flap.record(conn, device_id, row["peer_ip"], kind)
                if kind == "reset":
                    events.emit(conn, device_id, "bgp_reset", "warning", subject + "session reset",
                                "{} -> {}".format(prev["uptime"], row.get("uptime")),
                                est_at=est, est_source="BGP Up/Down timer")
                n = flap.count(conn, device_id, row["peer_ip"])
                now_flapping = n >= config.FLAP_COUNT
                flapping[row["peer_ip"]] = 1 if now_flapping else 0
                if now_flapping and not prev["flapping"]:
                    events.emit(conn, device_id, "bgp_flapping", "warning", subject + "flapping",
                                "{} changes in {} min".format(n, config.FLAP_WINDOW_S // 60))
                elif prev["flapping"] and not now_flapping:
                    events.emit(conn, device_id, "bgp_flap_stopped", "info", subject + "flap stopped")
        for peer in old.keys() - seen:
            events.emit(conn, device_id, proto + "_peer_removed", "warning",
                        "{} {} peer {} removed".format(host, proto.upper(), peer))
    for row in parsed:
        # A BGP/OSPF peer_ip is usually the neighbor's loopback or a
        # point-to-point interface address, not its management IP — so
        # this resolves far less often than LLDP's advertised-IP match, and NULL
        # is the expected common case, not a bug.
        peer = conn.execute(
            "SELECT device_id FROM device_aliases WHERE kind = 'mgmt_ip' AND value = ?",
            (row["peer_ip"],),
        ).fetchone()
        conn.execute(
            """INSERT INTO adjacencies (device_id, proto, peer_ip, peer_device_id, remote_as, local_as,
                   state, uptime, prefixes, local_if, last_seen, flapping)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(device_id, proto, peer_ip) DO UPDATE SET
                   peer_device_id=excluded.peer_device_id, remote_as=excluded.remote_as,
                   local_as=excluded.local_as,
                   state=excluded.state, uptime=excluded.uptime, prefixes=excluded.prefixes,
                   local_if=excluded.local_if, last_seen=excluded.last_seen, flapping=excluded.flapping""",
            (device_id, proto, row["peer_ip"], peer["device_id"] if peer else None,
             row.get("remote_as"), row.get("local_as"), row["state"], row.get("uptime"), row.get("prefixes"),
             row.get("local_if"), now, flapping.get(row["peer_ip"], 0)),
        )
    # Same as LLDP: a peer no longer listed was removed from the config.
    # A peer that is merely down is still listed (Active/Idle) and stays.
    conn.execute("DELETE FROM adjacencies WHERE device_id = ? AND proto = ? AND last_seen <> ?",
                 (device_id, proto, now))


def _apply_routes(conn, device_id, parsed, now):
    """Store the routing table. One event per poll ("+N -M"), not one per prefix: a link flap can move
    hundreds of routes. Compared on (vrf, prefix) of the RIB only; the FIB mirrors it."""
    rib = [r for r in parsed if r["kind"] == "rib"]
    if rib and not events.is_baseline(conn, device_id, "routes"):
        old = {(r["vrf"], r["prefix"]) for r in conn.execute(
            "SELECT vrf, prefix FROM routes WHERE device_id = ? AND kind = 'rib'", (device_id,))}
        new = {(r["vrf"], r["prefix"]) for r in rib}
        if old != new:
            lines = (["+ {} {}".format(v, p) for v, p in sorted(new - old)]
                     + ["- {} {}".format(v, p) for v, p in sorted(old - new)])
            # The youngest age among the added routes is when the table last gained one. A removal alone has no timer.
            ages = [(flap.uptime_seconds(r["age"]), r["age"]) for r in rib
                    if (r["vrf"], r["prefix"]) in new - old and flap.uptime_seconds(r["age"]) is not None]
            est = events.est_from_age(conn, device_id, "routes", min(ages)[1]) if ages else None
            events.emit(conn, device_id, "routes_changed", "info",
                        "{}: routes +{} -{}".format(_hostname(conn, device_id), len(new - old), len(old - new)),
                        "\n".join(lines[:20]) + ("\n..." if len(lines) > 20 else ""),
                        est_at=est, est_source="route age")
    for r in parsed:
        conn.execute(
            """INSERT INTO routes (device_id, vrf, kind, prefix, protocol, next_hop, interface,
                   distance, metric, age, flags, last_seen)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(device_id, vrf, kind, prefix, next_hop, interface) DO UPDATE SET
                   protocol=excluded.protocol, distance=excluded.distance, metric=excluded.metric,
                   age=excluded.age, flags=excluded.flags, last_seen=excluded.last_seen""",
            (device_id, r["vrf"], r["kind"], r["prefix"], r["protocol"], r["next_hop"], r["interface"],
             r["distance"], r["metric"], r["age"], r["flags"], now),
        )
    # Only a table that has rows may remove rows (a router always has connected routes, so an empty answer is a
    # parse failure), and only for the kind it holds: a FIB that failed to read must not wipe the stored FIB.
    for kind in {r["kind"] for r in parsed}:
        conn.execute("DELETE FROM routes WHERE device_id = ? AND kind = ? AND last_seen <> ?",
                     (device_id, kind, now))


_VPN_FIELDS = ("interface", "local_ip", "vrf", "ike_version", "ike_state", "ipsec_state", "status", "state", "encryption",
               "selectors", "packets_in", "packets_out", "bytes_in", "bytes_out", "uptime")


def _apply_vpn(conn, device_id, parsed, now):
    """Store the IPsec tunnels, one row per (name, peer). The list is only given for an answer that was understood
    (an unknown one fails the task), so an empty list is real and clears the table. A tunnel that appears, goes away
    or changes between up and down is an event, not on the first poll."""
    old = {(r["name"], r["peer_ip"]): r["status"] for r in conn.execute(
        "SELECT name, peer_ip, status FROM vpn_tunnels WHERE device_id = ?", (device_id,))}
    new = {(t["name"], t["peer_ip"]): t for t in parsed}
    if not events.is_baseline(conn, device_id, "vpn"):
        host = _hostname(conn, device_id)

        def subject(key, tail):
            return "{}: VPN tunnel {} to {}{}".format(host, key[0], key[1], tail)
        for key, t in new.items():
            # IOS reports how long an up tunnel has been up; a down tunnel has no timer, PAN-OS reports none.
            est = events.est_from_age(conn, device_id, "vpn", t.get("uptime")) if t["status"] == "up" else None
            if key not in old:
                events.emit(conn, device_id, "vpn_added", "info" if t["status"] == "up" else "warning",
                            subject(key, ": " + t["status"]), est_at=est, est_source="IPsec SA uptime")
            elif old[key] != t["status"]:
                events.emit(conn, device_id, "vpn_state", "info" if t["status"] == "up" else "warning",
                            subject(key, ": " + t["status"]), "{} -> {}".format(old[key], t["status"]),
                            est_at=est, est_source="IPsec SA uptime")
        for key in old:
            if key not in new:
                events.emit(conn, device_id, "vpn_removed", "warning", subject(key, " removed"))
    for key, t in new.items():
        conn.execute(
            """INSERT INTO vpn_tunnels (device_id, name, peer_ip, {cols}, last_seen) VALUES (?, ?, ?, {marks}, ?)
               ON CONFLICT(device_id, name, peer_ip) DO UPDATE SET {sets}, last_seen=excluded.last_seen""".format(
                cols=", ".join(_VPN_FIELDS), marks=", ".join("?" * len(_VPN_FIELDS)),
                sets=", ".join("{0}=excluded.{0}".format(c) for c in _VPN_FIELDS)),
            (device_id, key[0], key[1]) + tuple(t[c] for c in _VPN_FIELDS) + (now,),
        )
    for name, peer in old:
        if (name, peer) not in new:
            conn.execute("DELETE FROM vpn_tunnels WHERE device_id = ? AND name = ? AND peer_ip = ?", (device_id, name, peer))


def _apply_vlans(conn, device_id, parsed, now):
    """Store the VLAN list. A switch always has VLAN 1, so an answer with no rows is a parse failure (or a "%" error)
    and deletes nothing; a real list replaces the old one."""
    for v in parsed:
        conn.execute(
            """INSERT INTO vlans (device_id, vlan_id, name, status, ports, last_seen) VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(device_id, vlan_id) DO UPDATE SET
                   name=excluded.name, status=excluded.status, ports=excluded.ports, last_seen=excluded.last_seen""",
            (device_id, v["vlan_id"], v["name"], v["status"], v["ports"], now),
        )
    if parsed:
        conn.execute("DELETE FROM vlans WHERE device_id = ? AND last_seen <> ?", (device_id, now))


def _apply_trunks(conn, device_id, parsed, now):
    """Store the trunk ports. A switch can have none, so an empty answer is real and clears the table (a "%" error
    never gets here: _run_command fails the task for it, and a failed task deletes nothing)."""
    for t in parsed:
        conn.execute(
            """INSERT INTO trunks (device_id, port, mode, encapsulation, status, native_vlan, allowed, active, last_seen)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(device_id, port) DO UPDATE SET
                   mode=excluded.mode, encapsulation=excluded.encapsulation, status=excluded.status,
                   native_vlan=excluded.native_vlan, allowed=excluded.allowed, active=excluded.active,
                   last_seen=excluded.last_seen""",
            (device_id, t["port"], t["mode"], t["encapsulation"], t["status"], t["native_vlan"],
             t["allowed"], t["active"], now),
        )
    conn.execute("DELETE FROM trunks WHERE device_id = ? AND last_seen <> ?", (device_id, now))


def _apply_stp(conn, device_id, parsed, now):
    """Store the spanning-tree summary. An answer with no mode line parses to nothing and changes nothing. A change in the
    VLANs this switch is root for, or in the VLANs with blocking ports, is an event (not on the first poll)."""
    if not parsed:
        return
    new = parsed[0]
    old = conn.execute("SELECT root_for, blocking_vlans FROM stp WHERE device_id = ?", (device_id,)).fetchone()
    if old is not None and not events.is_baseline(conn, device_id, "stp"):
        host = _hostname(conn, device_id)
        for column, label in (("root_for", "root VLANs"), ("blocking_vlans", "blocking VLANs")):
            if old[column] != new[column]:
                events.emit(conn, device_id, "stp_changed", "warning",
                            "{}: spanning tree {}".format(host, label),
                            "{} -> {}".format(old[column] or "none", new[column] or "none"))
    conn.execute(
        """INSERT INTO stp (device_id, mode, root_for, blocking_vlans, instances, last_seen) VALUES (?, ?, ?, ?, ?, ?)
           ON CONFLICT(device_id) DO UPDATE SET mode=excluded.mode, root_for=excluded.root_for,
               blocking_vlans=excluded.blocking_vlans, instances=excluded.instances, last_seen=excluded.last_seen""",
        (device_id, new["mode"], new["root_for"], new["blocking_vlans"], new["instances"], now),
    )


MAC_ROW_LIMIT = 5000   # per switch; a bigger table keeps its first rows (the page says so)


def _apply_mac(conn, device_id, parsed, now):
    """Store the learned (dynamic) MAC addresses. A switch always lists its own static entries, so an answer with no
    rows at all is a parse failure and deletes nothing; otherwise the dynamic rows replace the old ones (a switch with
    nothing learned yet clears the table). No events: addresses come and go all day."""
    if not parsed:
        return
    dynamic = [r for r in parsed if r["type"] == "dynamic"][:MAC_ROW_LIMIT]
    for r in dynamic:
        conn.execute(
            """INSERT INTO mac_table (device_id, vlan, mac, port, last_seen) VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(device_id, vlan, mac) DO UPDATE SET port=excluded.port, last_seen=excluded.last_seen""",
            (device_id, r["vlan"], r["mac"], r["port"], now),
        )
    conn.execute("DELETE FROM mac_table WHERE device_id = ? AND last_seen <> ?", (device_id, now))


STATS_HEARTBEAT_S = 3600


def _record_interface_stats(conn, device_id, parsed, now):
    """Keep a sample of each interface's counters (errors, and bytes in and out) when they change, plus
    one an hour so a flat line still has points. A counter that went DOWN
    (device reload) is stored like any other change; growth() and rates() ignore resets.
    Bytes move on every busy interface, so a busy interface gets a sample on every poll: that is what
    the traffic graph is drawn from."""
    last = {r["name"]: r for r in conn.execute(
        """SELECT name, input_errors, crc_errors, in_bytes, out_bytes, at, src FROM interface_stats
           WHERE device_id = ? AND id IN
                 (SELECT MAX(id) FROM interface_stats WHERE device_id = ? GROUP BY name)""",
        (device_id, device_id))}
    for row in parsed:
        now_vals = (row.get("input_errors"), row.get("crc_errors"), row.get("in_bytes"), row.get("out_bytes"))
        if all(v is None for v in now_vals):
            continue
        prev = last.get(row["name"])
        if prev is not None and prev["src"] == row.get("src", "cli") and (
                prev["input_errors"], prev["crc_errors"], prev["in_bytes"], prev["out_bytes"]) == now_vals:
            age = conn.execute("SELECT strftime('%s', ?) - strftime('%s', ?)", (now, prev["at"])).fetchone()[0]
            if age is None or age < STATS_HEARTBEAT_S:
                continue
        conn.execute(
            "INSERT INTO interface_stats (device_id, name, at, input_errors, crc_errors, in_bytes, out_bytes, src) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (device_id, row["name"], now) + now_vals + (row.get("src", "cli"),))


def rates(samples, top=None):
    """Bits per second between consecutive samples (oldest first): [(at, in_bps, out_bps)], one per sample after the
    first. A byte counter that went down (reload, clear counters) gives no rate for that step (None), never a
    negative or a huge one. A rate above `top` (the port's speed) is a counter jump, not traffic."""
    out = []
    prev = None
    for s in samples:
        t = _epoch(s["at"])
        if prev is not None and prev[3] == _src(s) and t is not None and prev[0] is not None and t > prev[0]:
            dt = t - prev[0]
            vals = []
            for i, field in enumerate(("in_bytes", "out_bytes")):
                a, b = prev[1 + i], s[field]
                bps = None if a is None or b is None or b < a else int((b - a) * 8 / dt)
                vals.append(None if bps is not None and top and bps > top * 1.05 else bps)
            out.append((s["at"], vals[0], vals[1]))
        prev = (t, s["in_bytes"], s["out_bytes"], _src(s))
    return out


def _epoch(ts):
    """'YYYY-MM-DD HH:MM:SS' (db.sqlite_now, UTC) to seconds; None when it does not parse."""
    try:
        return calendar.timegm(time.strptime(ts, "%Y-%m-%d %H:%M:%S"))
    except (TypeError, ValueError):
        return None


def growth(samples, field):
    """Total increase of a counter across consecutive samples (oldest first).
    A decrease means the counters were reset by a reload; it adds nothing."""
    total = 0
    prev = None
    src = None
    for s in samples:
        if src != _src(s):          # another collector's counters: start again
            prev, src = None, _src(s)
        v = s[field]
        if v is None:
            continue
        if prev is not None and v > prev:
            total += v - prev
        prev = v
    return total


def _apply_config(conn, device_id, text, now):
    """Store the running-config only when it differs from the device's latest version (constraint 29)."""
    sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
    latest = conn.execute(
        "SELECT sha256 FROM config_versions WHERE device_id = ? ORDER BY id DESC LIMIT 1",
        (device_id,),
    ).fetchone()
    if latest and latest["sha256"] == sha:
        drift.refresh(conn, device_id)    # the template may have changed since the last poll
        return
    if latest:
        events.emit(conn, device_id, "config_changed", "info",
                    "{}: running-config changed".format(_hostname(conn, device_id)))
    conn.execute(
        "INSERT INTO config_versions (device_id, sha256, body, captured_at) VALUES (?, ?, ?, ?)",
        (device_id, sha, text, now),
    )
    if config.CONFIG_VERSIONS_KEEP > 0:
        conn.execute(
            """DELETE FROM config_versions WHERE device_id = ? AND id NOT IN
                   (SELECT id FROM config_versions WHERE device_id = ? ORDER BY id DESC LIMIT ?)""",
            (device_id, device_id, config.CONFIG_VERSIONS_KEEP),
        )
    drift.refresh(conn, device_id)
