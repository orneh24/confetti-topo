"""SNMP collector for devices that cannot (or should not) be polled over SSH.

Shells out to net-snmp's snmpget / snmpwalk (apk: net-snmp-tools) rather than
a Python SNMP library — see CLAUDE.md Design Decisions. Select it by setting a
device's platform to "snmp". Read-only like every other collector.

Three tasks, the same names and row shapes the SSH collector uses so the rest of the app does
not care where the data came from: `version` (sysName / sysDescr, chassis serial and model),
`interfaces` (IF-MIB, the IPv4 address table and, where the device has them, MAC, byte counters,
speed, duplex and CRC errors) and `lldp` (LLDP-MIB). No routing, switch tables or config: those
need a CLI. SNMP v1 and v2c only; v3 needs per-user credentials this app does not store, so it
fails with a clear message.

The community string goes on the command line, so it is visible to other
users of the server VM (a single-purpose appliance) in the process list.
A community field may hold a comma separated list; the first that answers is used.
"""

import ipaddress
import re
import subprocess

from .. import config
from .. import pollerr
from ..parsers import ios

SYS_DESCR = ".1.3.6.1.2.1.1.1.0"
SYS_NAME = ".1.3.6.1.2.1.1.5.0"

IF_DESCR = ".1.3.6.1.2.1.2.2.1.2"
IF_MTU = ".1.3.6.1.2.1.2.2.1.4"
IF_SPEED = ".1.3.6.1.2.1.2.2.1.5"
IF_ADMIN = ".1.3.6.1.2.1.2.2.1.7"
IF_OPER = ".1.3.6.1.2.1.2.2.1.8"
IF_IN_ERRORS = ".1.3.6.1.2.1.2.2.1.14"
IF_ALIAS = ".1.3.6.1.2.1.31.1.1.1.18"
IP_ADDR = ".1.3.6.1.2.1.4.20.1.1"
IP_IFINDEX = ".1.3.6.1.2.1.4.20.1.2"
IP_MASK = ".1.3.6.1.2.1.4.20.1.3"

# Optional: a device without one of these leaves the field empty.
IF_MAC = ".1.3.6.1.2.1.2.2.1.6"
IF_HC_IN = ".1.3.6.1.2.1.31.1.1.1.6"
IF_HC_OUT = ".1.3.6.1.2.1.31.1.1.1.10"
IF_HIGH_SPEED = ".1.3.6.1.2.1.31.1.1.1.15"
IF_DUPLEX = ".1.3.6.1.2.1.10.7.2.1.19"        # EtherLike-MIB: 2 half, 3 full
IF_CRC = ".1.3.6.1.4.1.9.2.2.1.1.12"          # Cisco locIfInCRC
IF_IN_OCTETS = ".1.3.6.1.2.1.2.2.1.10"        # 32 bit: only for slow ports without the 64-bit counters
IF_OUT_OCTETS = ".1.3.6.1.2.1.2.2.1.16"
IF_DISCONTINUITY = ".1.3.6.1.2.1.31.1.1.1.19"
SYS_UPTIME = ".1.3.6.1.2.1.1.3.0"
SLOW_MBPS = 20   # up to this a 32-bit octet counter is enough (it wraps after about half an hour)
ENT_CLASS = ".1.3.6.1.2.1.47.1.1.1.1.5"       # 3 = chassis
ENT_SERIAL = ".1.3.6.1.2.1.47.1.1.1.1.11"
ENT_MODEL = ".1.3.6.1.2.1.47.1.1.1.1.13"
LLDP_REM = ".1.0.8802.1.1.2.1.4.1.1"          # .<column>.<timeMark>.<localPort>.<index>
LLDP_REM_ADDR = ".1.0.8802.1.1.2.1.4.2.1.3"   # the address itself is in the index
LLDP_LOC_PORT = ".1.0.8802.1.1.2.1.3.7.1.3"

TASKS = ("version", "interfaces", "lldp")
TIMEOUT_S = 20

# "<oid> <value>" as printed by snmpget/snmpwalk -Oqn; a quoted value may run over several lines.
_PAIR_RE = re.compile(r'^(\.[\d.]+)[ \t]+("(?:[^"\\]|\\.)*"|[^\n]*)', re.MULTILINE)


class SnmpError(Exception):
    pass


def _run(tool, community, version, host, *oids, flags="-Oqn"):
    cmd = [tool, "-v", version, "-c", community, flags, "-t", "3", "-r", "1", host] + list(oids)
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=TIMEOUT_S)
    except FileNotFoundError:
        raise SnmpError("{} not installed (apk add net-snmp-tools)".format(tool))
    except subprocess.TimeoutExpired:
        raise SnmpError("SNMP request timed out")
    if r.returncode != 0:
        msg = (r.stderr or r.stdout).strip().splitlines()
        raise SnmpError(msg[0] if msg else "{} failed".format(tool))
    return r.stdout


def parse_pairs(text):
    """{oid: value} from -Oqn output. Values lose surrounding quotes."""
    return {m.group(1): m.group(2).strip().strip('"') for m in _PAIR_RE.finditer(text)}


def table(pairs, base):
    """{index: value} for the rows of one column, keyed by the OID suffix."""
    prefix = base + "."
    return {oid[len(prefix):]: v for oid, v in pairs.items() if oid.startswith(prefix)}


def _status(value):
    # net-snmp prints "up", "up(1)" or "1" depending on options; accept all.
    v = value.lower()
    return "up" if v.startswith("up") or v == "1" else "down"


def _int(value):
    m = re.match(r"-?\d+", value or "")
    return int(m.group(0)) if m else None


def parse_entity(classes, serials, models):
    """(serial, model) of the chassis; the first one of a stack."""
    chassis = sorted((i for i, c in table(classes, ENT_CLASS).items() if c in ("3", "chassis(3)")), key=lambda i: _int(i) or 0)
    if not chassis:
        return None, None
    return (table(serials, ENT_SERIAL).get(chassis[0], "").strip() or None,
            table(models, ENT_MODEL).get(chassis[0], "").strip() or None)


def _mac(value):
    """"0:0:5e:0:53:1a" or "00 00 5E 00 53 1A" -> "0000.5e00.531a" as IOS writes it; None for no address."""
    parts = [p for p in re.split(r"[: ]+", (value or "").strip()) if p]
    if len(parts) != 6 or not all(re.match(r"[0-9a-fA-F]{1,2}$", p) for p in parts):
        return None
    h = "".join(p.zfill(2) for p in parts).lower()
    return None if h == "0" * 12 else ".".join((h[:4], h[4:8], h[8:]))


def _octets(value):
    """A value printed with -Ox: the bytes of "47 69 30", or None when it is not hex."""
    try:
        return bytes.fromhex(value)
    except ValueError:
        return None


def _text(value):
    raw = _octets(value)
    return value.strip() if raw is None else raw.decode("utf-8", "replace").strip("\x00 \r\n")


def _lldp_id(subtype, value, mac_subtype):
    raw = _octets(value)
    if raw is not None and subtype == mac_subtype and len(raw) == 6:
        return _mac(value)
    return _text(value) or None


def parse_lldp(rem, addr, loc):
    """rem, addr, loc: {oid: value} of the LLDP-MIB remote table, remote address table and local ports.
    Same row shape as parsers/ios.py parse_lldp_neighbors."""
    local = {i: _text(v) for i, v in table(loc, LLDP_LOC_PORT).items()}
    mgmt = {}                                   # "timeMark.port.index" -> IPv4
    for index in table(addr, LLDP_REM_ADDR):
        p = index.split(".")
        if len(p) == 9 and p[3:5] == ["1", "4"]:   # address subtype IPv4, 4 bytes
            mgmt.setdefault(".".join(p[:3]), ".".join(p[5:]))
    columns = {n: table(rem, "{}.{}".format(LLDP_REM, n)) for n in range(4, 11)}
    out = []
    for key, chassis in sorted(columns[5].items()):
        port = key.split(".")[1]
        if port not in local:
            continue
        descr = _text(columns[10].get(key, "")).splitlines()
        out.append({
            "local_if": local[port],
            "remote_chassis": _lldp_id(columns[4].get(key), chassis, "4"),
            "remote_port": _lldp_id(columns[6].get(key), columns[7].get(key, ""), "3"),
            "remote_sysname": _text(columns[9].get(key, "")) or None,
            "remote_mgmt_ip": mgmt.get(key),
            "remote_descr": descr[0].strip()[:200] if descr else None,
            "remote_port_descr": _text(columns[8].get(key, ""))[:100] or None,
        })
    return out


def parse_version(pairs):
    descr = pairs.get(SYS_DESCR, "")
    ver = re.search(r"Version\s+([\w.()-]+)", descr)
    return {
        "model": None, "serial": None,
        "os_version": ver.group(1).rstrip(",") if ver else None,
        "hostname_hint": pairs.get(SYS_NAME) or None,
    }


def parse_interfaces(walks):
    """walks: {column OID: {oid: value}} from the interface and address tables."""
    names = table(walks[IF_DESCR], IF_DESCR)
    admin = table(walks[IF_ADMIN], IF_ADMIN)
    oper = table(walks[IF_OPER], IF_OPER)
    mtu = table(walks[IF_MTU], IF_MTU)
    speed = table(walks[IF_SPEED], IF_SPEED)
    errors = table(walks[IF_IN_ERRORS], IF_IN_ERRORS)
    alias = table(walks[IF_ALIAS], IF_ALIAS)
    extra = {col: table(walks.get(col, {}), col)
             for col in (IF_MAC, IF_HC_IN, IF_HC_OUT, IF_HIGH_SPEED, IF_DUPLEX, IF_CRC, IF_IN_OCTETS, IF_OUT_OCTETS,
                         IF_DISCONTINUITY)}
    ticks = _int(walks.get(SYS_UPTIME, {}).get(SYS_UPTIME))

    addr_of = {}                       # ifIndex -> (ip, prefix)
    ifindex = table(walks[IP_IFINDEX], IP_IFINDEX)
    masks = table(walks[IP_MASK], IP_MASK)
    for ip, idx in ifindex.items():
        try:
            prefix = ipaddress.ip_network("0.0.0.0/" + masks.get(ip, "255.255.255.255")).prefixlen
        except ValueError:
            continue
        addr_of.setdefault(idx, (ip, prefix))

    out = []
    for idx, name in sorted(names.items(), key=lambda kv: _int(kv[0]) or 0):
        entry = {
            "name": name, "description": alias.get(idx, ""),
            "admin_status": _status(admin.get(idx, "2")), "oper_status": _status(oper.get(idx, "2")),
            "ip": None, "prefix_len": None, "network": None, "speed": None, "duplex": None,
            "mtu": _int(mtu.get(idx)), "input_errors": _int(errors.get(idx)),
            "crc_errors": _int(extra[IF_CRC].get(idx)), "mac": _mac(extra[IF_MAC].get(idx)),
            "in_bytes": _int(extra[IF_HC_IN].get(idx)), "out_bytes": _int(extra[IF_HC_OUT].get(idx)),
        }
        mbps = _int(extra[IF_HIGH_SPEED].get(idx)) or (_int(speed.get(idx)) or 0) // 1000000
        # Which counters restart, and when: the rate between two polls is only taken when these say nothing did.
        entry.update(src="snmp", ticks=ticks, discontinuity=extra[IF_DISCONTINUITY].get(idx))
        if mbps and mbps <= SLOW_MBPS and entry["in_bytes"] is None and entry["out_bytes"] is None:
            entry["in_bytes"] = _int(extra[IF_IN_OCTETS].get(idx))
            entry["out_bytes"] = _int(extra[IF_OUT_OCTETS].get(idx))
        bps = _int(speed.get(idx))
        if mbps:
            entry["speed"] = "{}Mb/s".format(mbps)
        elif bps:
            entry["speed"] = "{} bps".format(bps)
        entry["duplex"] = {"2": "Half", "3": "Full"}.get(str(_int(extra[IF_DUPLEX].get(idx))))
        if idx in addr_of:
            ip, prefix = addr_of[idx]
            entry["ip"], entry["prefix_len"] = ip, prefix
            entry["network"] = ios._network(ip, prefix)
        out.append(entry)
    return out


def run_tasks(device, creds):
    """Same contract as ssh.run_tasks: yields (task, ok, raw_output, error, parsed)."""
    host = device.get("mgmt_ip")
    if not host:
        for task in TASKS:
            yield task, False, None, "device has no mgmt_ip", None
        return
    try:
        ipaddress.ip_address(host)
    except ValueError:
        for task in TASKS:
            yield task, False, None, "mgmt_ip is not an IP address", None
        return
    version = (creds.get("snmp_version") or config.DEFAULT_SNMP_VERSION or "2c").lower()
    community = creds.get("snmp_community") or config.DEFAULT_SNMP_COMMUNITY
    if version not in ("1", "2c"):
        for task in TASKS:
            yield task, False, None, "SNMP v{} is not supported (v1 and v2c only)".format(version), None
        return

    # "a,b" is a list of communities: the first that answers is used.
    failed = None
    for community in [c.strip() for c in community.split(",") if c.strip()] or [community]:
        try:
            text = _run("snmpget", community, version, host, SYS_DESCR, SYS_NAME)
            break
        except SnmpError as exc:
            failed = exc
    else:
        for task in TASKS:
            yield task, False, None, pollerr.explain(failed, "snmp"), None
        return
    walker = "snmpwalk" if version == "1" else "snmpbulkwalk"

    def walk(col, flags="-Oqnt"):
        return parse_pairs(_run(walker, community, version, host, col, flags=flags))

    def optional(col):
        try:
            return walk(col)
        except SnmpError:
            return {}

    info = parse_version(parse_pairs(text))
    info["serial"], info["model"] = parse_entity(optional(ENT_CLASS), optional(ENT_SERIAL), optional(ENT_MODEL))
    yield "version", True, text, None, info

    try:
        walks = {col: walk(col) for col in (IF_DESCR, IF_MTU, IF_SPEED, IF_ADMIN, IF_OPER, IF_IN_ERRORS, IF_ALIAS,
                                             IP_IFINDEX, IP_MASK)}
        # The device's own clock, read right before the counters: a better time base than ours.
        try:
            walks[SYS_UPTIME] = parse_pairs(_run("snmpget", community, version, host, SYS_UPTIME, flags="-Oqnt"))
        except SnmpError:
            walks[SYS_UPTIME] = {}
        walks.update((col, optional(col)) for col in (IF_HC_IN, IF_HC_OUT, IF_IN_OCTETS, IF_OUT_OCTETS, IF_DISCONTINUITY,
                                                      IF_MAC, IF_HIGH_SPEED, IF_DUPLEX, IF_CRC))
        yield "interfaces", True, "", None, parse_interfaces(walks)
    except SnmpError as exc:
        yield "interfaces", False, None, pollerr.explain(exc, "snmp"), None

    try:
        loc = walk(LLDP_LOC_PORT, "-Oqnx")
        if not table(loc, LLDP_LOC_PORT):
            # A device without the LLDP MIB answers a walk with nothing: that is not "no neighbors" (constraint 14).
            yield "lldp", False, None, pollerr.UNSUPPORTED + "the device has no LLDP data over SNMP (LLDP off, or no LLDP-MIB)", None
            return
        yield "lldp", True, "", None, parse_lldp(walk(LLDP_REM, "-Oqnx"), walk(LLDP_REM_ADDR), loc)
    except SnmpError as exc:
        yield "lldp", False, None, pollerr.explain(exc, "snmp"), None
