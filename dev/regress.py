#!/usr/bin/env python3
"""dev/regress.py - the regression suite, as one script.

One check per numbered constraint in CLAUDE.md (R1..R14 are constraints 1..14),
plus checks for what was added later and cross-file consistency (R15 and up).
Prints one line per check; details only on failure.

    python dev/regress.py            # everything
    python dev/regress.py --static   # skip the live tier (no server started)
    python dev/regress.py -v         # details for passes too

Exit 0 when nothing failed (some checks may be NOT RUN), 1 on any failure.
The reasoning behind each check is the matching constraint in CLAUDE.md.

The script itself is stdlib only. The unit tier imports the app, so it needs
the app's own packages (flask, jinja2, netmiko ...); without them those checks
are NOT RUN, never PASS. R39 also needs ruff (pip install -r
dev/requirements-dev.txt), else it is NOT RUN.
"""
import glob
import importlib.util
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time

sys.dont_write_bytecode = True
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
for _name in [k for k in os.environ if k.startswith("TOPO_")]:
    del os.environ[_name]      # the app reads these at import; a developer's shell must not change a result

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(ROOT)

VERBOSE = "-v" in sys.argv
STATIC_ONLY = "--static" in sys.argv

results = []   # (status, id, desc, [detail lines])
LIVE = [("R20", "live: the real server starts, its threads run, every page answers, a JSON write and read work, UDP syslog round trip, /metrics")]
TMP = tempfile.mkdtemp(prefix="topo-regress-")


class Skip(Exception):
    pass


def _config_state():
    """Every setting in app.config except the database path (fresh_db sets that); None when the app is not importable."""
    try:
        cfg = app_modules()["config"]
    except Skip:
        return None
    return {k: getattr(cfg, k) for k in dir(cfg) if k.isupper() and k != "DB_PATH"}


def check(cid, desc):
    """Register and run a check. It returns a list of problems (empty =
    pass) or raises Skip(reason). A crash is a FAIL, never a pass."""
    def wrap(fn):
        saved = _config_state()
        try:
            problems = fn() or []
            results.append(("FAIL" if problems else "PASS", cid, desc, problems))
        except Skip as e:
            results.append(("NOT RUN", cid, desc, [str(e)]))
        except Exception as e:
            results.append(("FAIL", cid, desc, ["check crashed: %r" % e]))
        finally:
            if saved is not None:      # whatever a check set in app.config is put back for the next one
                for name, value in saved.items():
                    setattr(_mods["config"], name, value)
        return fn
    return wrap


# ---------------------------------------------------------------- helpers

_cache = {}


def read(path):
    """The file as LF text: a CRLF checkout must read the same as an LF one."""
    if path not in _cache:
        with open(path, encoding="utf-8", errors="replace") as f:
            _cache[path] = f.read()
    return _cache[path]


def read_raw(path):
    """The file with its line ends as they are on disk."""
    with open(path, encoding="utf-8", errors="replace", newline="") as f:
        return f.read()


def lines(path):
    return read(path).splitlines()


def is_comment(line):
    s = line.strip()
    return s.startswith(("#", "//", "/*", "*", "<!--"))


def grep(pattern, path, flags=0, comments=False):
    """[(lineno, line)] matching pattern, skipping comment lines by default."""
    rx = re.compile(pattern, flags)
    return [(n, l) for n, l in enumerate(lines(path), 1)
            if rx.search(l) and (comments or not is_comment(l))]


def at(path, hits):
    return ["%s:%d %s" % (path, n, l.strip()) for n, l in hits]


def need(cond, msg, problems):
    if not cond:
        problems.append(msg)


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def py_files(sub="topo/app"):
    return sorted(glob.glob(sub + "/**/*.py", recursive=True))


# The unit tier imports the real app against scratch databases. The env var
# must be set before app.config is first imported.
_mods = {}


def app_modules():
    if _mods:
        return _mods
    os.environ["TOPO_DB_PATH"] = os.path.join(TMP, "import.db")
    sys.path.insert(0, os.path.join(ROOT, "topo"))
    try:
        from app import config, db, identity, poller, events
        from app import app as app_pkg_app            # the Flask module
        from app.collectors import ssh, sweep, confetti, panos
        from app.parsers import ios
        from app.parsers import panos as panos_parser
    except ImportError as e:
        raise Skip("app not importable here (%s)" % e)
    _mods.update(config=config, db=db, identity=identity,
                 poller=poller, events=events,
                 appmod=app_pkg_app, ssh=ssh, sweep=sweep, confetti=confetti, ios=ios,
                 panos=panos, panos_parser=panos_parser)
    return _mods


_n = [0]


def fresh_db():
    """A new empty scratch database; returns (modules, open connection)."""
    m = app_modules()
    _n[0] += 1
    m["config"].DB_PATH = os.path.join(TMP, "t%d.db" % _n[0])
    m["db"].init_db()
    return m, m["db"].connect()


def add_device(conn, ip, hostname="rtr", role="router"):
    m = app_modules()
    did = m["identity"].ingest(conn, [("mgmt_ip", ip)], {"hostname": hostname, "role": role, "platform": "cisco_ios"},
                               source="manual")
    conn.commit()
    return did


def _put_lldp(conn, dev, local_if, sysname, port, remote_id=None, chassis=None, mgmt_ip=None):
    conn.execute("INSERT INTO lldp_neighbors (device_id, local_if, remote_chassis, remote_sysname, remote_port, "
                 "remote_mgmt_ip, remote_device_id, last_seen) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                 (dev, local_if, chassis, sysname, port, mgmt_ip, remote_id, "2026-01-01 00:00:00"))

def _put_adj(conn, dev, proto, peer_ip, state="Established", peer_device_id=None):
    conn.execute("INSERT INTO adjacencies (device_id, proto, peer_ip, peer_device_id, state, last_seen) "
                 "VALUES (?, ?, ?, ?, ?, ?)", (dev, proto, peer_ip, peer_device_id, state, "2026-01-01 00:00:00"))

def _put_iface(conn, dev, name, ip):
    conn.execute("INSERT INTO interfaces (device_id, name, ip, last_seen) VALUES (?, ?, ?, ?)",
                 (dev, name, ip, "2026-01-01 00:00:00"))


# ============================================================ checks (source text and the app in-process)

@check("R1", "aliases are never deleted (static + a re-IP keeps the old IP)")
def _():
    p = []
    for path in py_files():
        p += at(path, grep(r"DELETE\s+FROM\s+device_aliases", path, re.I))
    m, conn = fresh_db()
    ident = m["identity"]
    did = ident.ingest(conn, [("serial", "S1"), ("mgmt_ip", "192.0.2.1")], {}, source="manual")
    ident.ingest(conn, [("serial", "S1"), ("mgmt_ip", "192.0.2.2")], {}, source="manual")
    conn.commit()
    row = conn.execute("SELECT device_id FROM device_aliases WHERE kind='mgmt_ip' AND value='192.0.2.1'").fetchone()
    need(row and row["device_id"] == did, "old mgmt_ip alias 192.0.2.1 is gone after a re-IP", p)

    # Merge: the loser's aliases, events and the rows that point at it move to the survivor; nothing is left behind.
    loser = add_device(conn, "192.0.2.50", "twin")
    third = add_device(conn, "192.0.2.60", "third")
    _put_lldp(conn, third, "Gi1", "twin", "Gi1", remote_id=loser)
    _put_adj(conn, third, "bgp", "192.0.2.50")
    conn.execute("UPDATE adjacencies SET peer_device_id = ?", (loser,))
    m["events"].emit(conn, loser, "device_discovered", "info", "twin", "")
    ident.merge(conn, did, loser)
    conn.commit()

    def one(sql, *args):
        return conn.execute(sql, args).fetchone()[0]
    need(one("SELECT device_id FROM device_aliases WHERE kind='mgmt_ip' AND value='192.0.2.50'") == did,
         "merge: the loser's alias did not move to the survivor", p)
    need(one("SELECT COUNT(*) FROM devices WHERE id = ?", loser) == 0, "merge: the loser is still there", p)
    need(one("SELECT remote_device_id FROM lldp_neighbors") == did and one("SELECT peer_device_id FROM adjacencies") == did,
         "merge: a neighbor or peer still points at the loser", p)
    need(one("SELECT COUNT(*) FROM events WHERE device_id = ?", did) >= 1, "merge: the loser's events were lost", p)
    for a, b in ((did, did), (did, 999999), (999999, did)):
        try:
            ident.merge(conn, a, b)
            p.append("merge(%s, %s) was accepted" % (a, b))
        except ValueError:
            pass

    # Delete: nothing keeps pointing at a deleted device.
    conn.execute("INSERT INTO node_positions (node_id, x, y, updated_at) VALUES (?, 1, 1, '')", ("dev:%d" % did,))
    conn.commit()
    client = m["appmod"].app.test_client()
    need(client.delete("/api/devices/%d" % did).status_code == 200, "DELETE /api/devices failed", p)
    need(one("SELECT COUNT(*) FROM device_aliases WHERE device_id = ?", did) == 0
         and one("SELECT COUNT(*) FROM lldp_neighbors WHERE remote_device_id IS NOT NULL") == 0
         and one("SELECT COUNT(*) FROM adjacencies WHERE peer_device_id IS NOT NULL") == 0
         and one("SELECT COUNT(*) FROM node_positions WHERE node_id = ?", "dev:%d" % did) == 0,
         "delete left an alias, a neighbor/peer reference or a saved map place behind", p)
    need(client.delete("/api/devices/%d" % did).status_code == 404, "deleting a missing device must be 404", p)
    conn.close()
    return p


@check("R2", "stronger identifier disagreeing = conflict; weaker drifting = update")
def _():
    p = []
    m, conn = fresh_db()
    ident = m["identity"]
    ident.ingest(conn, [("serial", "S1"), ("mgmt_ip", "192.0.2.1")], {}, source="manual")
    conn.commit()
    try:   # match via the weak IP while a DIFFERENT serial arrives
        ident.ingest(conn, [("mgmt_ip", "192.0.2.1"), ("serial", "S2")], {}, source="manual")
        p.append("different serial behind a known IP was merged silently (no Conflict)")
    except ident.Conflict:
        conn.rollback()
    serial = conn.execute("SELECT serial FROM devices").fetchone()["serial"]
    need(serial in (None, "S1"), "stored serial was overwritten: %r" % serial, p)
    try:   # match via the strong serial while the IP drifted
        ident.ingest(conn, [("serial", "S1"), ("mgmt_ip", "192.0.2.9")], {}, source="manual")
    except ident.Conflict:
        p.append("a legitimate re-IP (same serial) was flagged as a conflict")
        conn.rollback()
    conn.close()
    return p


@check("R3", "IOS-XE commands: no invalid LLDP self-query, no textfsm, brief-table fallback present")
def _():
    p = []
    cmds = " | ".join(app_modules()["ssh"].COMMANDS.values())
    for bad in ("lldp local-info", "lldp entry local"):
        need(bad not in cmds, "COMMANDS uses '%s' (invalid / always empty on IOS-XE 17.3)" % bad, p)
    import ast
    for path in py_files():
        for node in ast.walk(ast.parse(read(path))):
            if isinstance(node, ast.Call):
                for kw in node.keywords:
                    if kw.arg == "use_textfsm" and getattr(kw.value, "value", None) is True:
                        p.append("%s:%d use_textfsm=True (needs ntc-templates on Alpine)" % (path, node.lineno))
    # An older IOS prints no "Local Intf:" in the detail output: the collector must take it from the brief table.
    from app import platforms
    ssh = app_modules()["ssh"]
    detail = "------------------------------------------------\nChassis id: 0200.0000.0001\nPort id: Gi0/1\nSystem Name: sw1\n"
    brief = ("Device ID           Local Intf     Hold-time  Capability      Port ID\n"
             "sw1                 Gi3            120        B               Gi0/1\n")

    class _Conn:
        def send_command(self, cmd, **kw):
            return brief if cmd == platforms.IOS.get("lldp_brief_command") else detail

        def disconnect(self):
            pass
    real = ssh.ConnectHandler
    ssh.ConnectHandler = lambda **kw: _Conn()
    try:
        got = list(ssh.run_tasks({"mgmt_ip": "192.0.2.9", "platform": "cisco_ios", "role": "router"},
                                 {"username": "u", "password": "p", "secret": ""}, ["lldp"]))
    finally:
        ssh.ConnectHandler = real
    rows = got[0][4] or []
    need(got[0][1] and [r["local_if"] for r in rows] == ["Gi3"], "Local Intf was not filled from the brief table: %r" % (got,), p)
    return p


@check("R4", "timestamps: sqlite_now format, iso() conversion, no isoformat() stored")
def _():
    p = []
    m = app_modules()
    db = m["db"]
    now = db.sqlite_now()
    need(re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d", now) is not None, "sqlite_now() = %r" % now, p)
    need(db.iso(now) == now.replace(" ", "T") + "Z", "iso() does not produce ...T...Z", p)
    need(db.sqlite_ts_arg(db.iso(now)) == now, "sqlite_ts_arg(iso(x)) != x", p)
    for path in py_files():
        if not path.endswith("db.py"):
            p += at(path, grep(r"\.isoformat\(", path))
    return p


@check("R5", "busy_timeout on every connection, set before journal_mode")
def _():
    p = []
    m = app_modules()
    import inspect
    src = inspect.getsource(m["db"].connect)
    # The PRAGMA statements, not the docstring that also mentions both words.
    need("PRAGMA busy_timeout" in src and "PRAGMA journal_mode" in src
         and src.index("PRAGMA busy_timeout") < src.index("PRAGMA journal_mode"),
         "db.connect(): busy_timeout must be set before journal_mode", p)
    for path in py_files():
        text = read(path)
        if "sqlite3.connect(" in text and "busy_timeout" not in text:
            p.append("%s opens a raw sqlite3 connection without busy_timeout" % path)
    m["config"].DB_PATH = os.path.join(TMP, "r5.db")
    conn = m["db"].connect()
    got = conn.execute("PRAGMA busy_timeout").fetchone()[0]
    need(got == m["config"].BUSY_TIMEOUT_MS, "busy_timeout is %r, expected %r" % (got, m["config"].BUSY_TIMEOUT_MS), p)
    conn.close()
    return p


# Every page in the menu (and none of the open ones): R6 renders them in-process, R20 asks the real server.
PAGES = ("/overview/vpn", "/overview/bgp", "/overview/ospf", "/", "/devices", "/conflicts", "/topology", "/settings", "/ipam", "/templates", "/find", "/backups", "/changes",
         "/syslog")


@check("R6", "every page renders (a stray Jinja2 {{ in inline JS makes Flask 500)")
def _():
    p = []
    m, conn = fresh_db()
    did = add_device(conn, "192.0.2.1")
    conn.close()
    client = m["appmod"].app.test_client()
    for url in PAGES + ("/devices/%d" % did,):
        code = client.get(url).status_code
        need(code == 200, "GET %s -> %s" % (url, code), p)
    # The menu: no open conflict = "Conflicts" after Settings; an open one = "Conflicts (1)", highlighted, before Settings.
    html = client.get("/devices").get_data(as_text=True)
    need(html.find('href="/settings" class="btn-nav"') < html.find('href="/conflicts" class="btn-nav"') and "nav-attn" not in html,
         "with no open conflict, Conflicts is not last in the menu (or is highlighted)", p)
    c2 = m["db"].connect()
    c2.execute("INSERT INTO merge_conflicts (seen_at, source, candidate, device_ids, detail, resolved) "
               "VALUES ('2026-01-01 00:00:00', 'manual', '{}', '1,2', 'test', 0)")
    c2.commit()
    c2.close()
    html = client.get("/devices").get_data(as_text=True)
    need('class="btn-nav nav-attn">Conflicts (1)</a>' in html
         and html.find("Conflicts (1)") < html.find('href="/settings" class="btn-nav"'),
         "an open conflict is not shown as a highlighted \"Conflicts (1)\" before Settings", p)
    return p


@check("R7", "poller path uses identity.observe, never identity.ingest")
def _():
    p = []
    for path in ("topo/app/collectors/ssh.py", "topo/app/poller.py"):
        p += at(path, grep(r"identity\.ingest\(", path))
    need(grep(r"identity\.observe\(", "topo/app/collectors/ssh.py"), "ssh.py no longer calls identity.observe", p)
    return p


@check("R8", "role='node' devices are never claimed by the poller, unless they are managed (platform confetti_node)")
def _():
    p = []
    m, conn = fresh_db()
    router = add_device(conn, "192.0.2.1", "r1", "router")
    add_device(conn, "192.0.2.2", "n1", "node")
    managed = add_device(conn, "192.0.2.3", "n2", "node")
    conn.execute("UPDATE devices SET platform = 'confetti_node' WHERE id = ?", (managed,))
    conn.commit()
    conn.close()

    class Rec:
        def __init__(self):
            self.ids = []

        def submit(self, fn, device_id):
            self.ids.append(device_id)
    rec = Rec()
    m["poller"]._tick(rec)
    need(sorted(rec.ids) == sorted([router, managed]), "poller claimed %r, expected the router and the managed node [%d, %d]" % (rec.ids, router, managed), p)
    return p


@check("R9", "a sweep never overwrites a known hostname with an IP")
def _():
    p = []
    m, conn = fresh_db()
    did = add_device(conn, "192.0.2.5", hostname="real-rtr")
    sweep = m["sweep"]
    real_probe = sweep._probe
    sweep._probe = lambda ip: str(ip)
    real_fetch, sweep.webident.fetch = sweep.webident.fetch, lambda ip: []
    try:
        sweep.sweep(conn, "192.0.2.5/32")
        sweep.sweep(conn, "192.0.2.6/32", add_unknown=True)
        probed = []
        sweep._probe = probed.append
        for big in ("10.0.0.0/19", "10.0.0.0/8", "2001:db8::/120"):
            try:
                sweep.sweep(conn, big)
                p.append("a sweep of %s was not refused" % big)
            except ValueError:
                pass
        need(not probed, "a refused sweep still probed %d address(es)" % len(probed), p)
    finally:
        sweep._probe = real_probe
        sweep.webident.fetch = real_fetch
    conn.commit()
    hn = conn.execute("SELECT hostname FROM devices WHERE id = ?", (did,)).fetchone()["hostname"]
    need(hn == "real-rtr", "re-sweep changed the hostname to %r" % hn, p)
    new = conn.execute("SELECT key, hostname FROM devices WHERE mgmt_ip = '192.0.2.6'").fetchone()
    need(new is not None and new["hostname"] == new["key"], "new swept device should fall back to its key as name", p)
    conn.close()
    return p


@check("R10", "confetti-traffic imports are vendor=alpine, platform=confetti_node, role=node")
def _():
    p = []
    m, conn = fresh_db()
    conf = m["confetti"]

    class Resp:
        def raise_for_status(self):
            pass

        def json(self):
            return [{"hostname": "alp1", "ip": "192.0.2.50", "group_name": "labgroup"}]
    real_get = conf.requests.get
    conf.requests.get = lambda *a, **k: Resp()
    try:
        conf.discover(conn, "http://hub.invalid")
    finally:
        conf.requests.get = real_get
    conn.commit()
    row = conn.execute("SELECT vendor, platform, role, site FROM devices").fetchone()
    need(row is not None and (row["vendor"], row["platform"], row["role"], row["site"])
         == ("alpine", "confetti_node", "node", "labgroup"), "imported node row is %r" % (dict(row) if row else None), p)
    conn.close()
    return p


@check("R11", "events: no events on a task's first poll, none on repeat, emit() never commits")
def _():
    p = []
    m, conn = fresh_db()
    ssh, poller = m["ssh"], m["poller"]
    did = add_device(conn, "192.0.2.1")

    def intf(oper):
        return [dict(name="Gi1", description="", ip=None, prefix_len=None, network=None,
                     admin_status="up", oper_status=oper, speed=None, duplex=None, mtu=1500)]

    def count():
        return conn.execute("SELECT count(*) FROM events").fetchone()[0]
    ssh.apply_result(conn, did, "interfaces", intf("up"))
    ssh.apply_result(conn, did, "interfaces", intf("down"))
    need(count() == 0, "events were emitted during the baseline poll (%d)" % count(), p)
    conn.execute("INSERT INTO poll_history (device_id, transport, task, ok, started_at, received_at) "
                 "VALUES (?, 'ssh', 'interfaces', 1, ?, ?)", (did, m["db"].sqlite_now(), m["db"].sqlite_now()))
    ssh.apply_result(conn, did, "interfaces", intf("down"))
    need(count() == 0, "an unchanged interface emitted an event", p)
    ssh.apply_result(conn, did, "interfaces", intf("up"))
    need(count() == 1, "an interface coming up emitted %d events, expected 1" % count(), p)
    conn.commit()
    poller._finish(conn, did, False)
    poller._finish(conn, did, False)
    kinds = [r["kind"] for r in conn.execute("SELECT kind FROM events ORDER BY id")]
    need(kinds.count("device_unreachable") == 1, "unreachable fired %d times, expected once: %r"
         % (kinds.count("device_unreachable"), kinds), p)
    conn.close()
    p += at("topo/app/events.py", grep(r"\.commit\(", "topo/app/events.py"))
    return p


@check("R12", "peers resolve by a unique interface IP: not an ambiguous one, not to themselves, never stored as an alias")
def _():
    p = []
    m, conn = fresh_db()
    from app import topology
    a = add_device(conn, "192.0.2.1", "a")
    b = add_device(conn, "192.0.2.2", "b")
    c = add_device(conn, "192.0.2.3", "c")
    _put_iface(conn, a, "Lo0", "10.255.0.1")
    _put_iface(conn, b, "Lo0", "10.255.0.2")
    _put_iface(conn, b, "Gi2", "10.9.9.9")      # the same address on two devices (HSRP, a reused lab IP)
    _put_iface(conn, c, "Gi2", "10.9.9.9")
    _put_adj(conn, a, "bgp", "10.255.0.2")                           # unique -> b
    _put_adj(conn, a, "bgp", "10.9.9.9")                             # ambiguous -> ghost
    _put_adj(conn, a, "ospf", "10.255.0.1")                          # its own address -> ghost, not a self-loop
    _put_adj(conn, a, "bgp", "10.77.0.1")                            # nobody's -> ghost
    _put_adj(conn, a, "ospf", "10.255.0.2", "FULL", peer_device_id=c)   # the poller's match wins
    _put_lldp(conn, a, "Gi1", "r-b", "Gi1", mgmt_ip="10.255.0.2")    # LLDP falls back to the same lookup
    conn.commit()
    g = topology.build(conn)
    need(any(e["layer"] == "bgp" and e["to"] == "dev:%d" % b for e in g["edges"]), "bgp peer on b's loopback did not resolve to b", p)
    need(any(e["layer"] == "bgp" and e["to"] == "ghost:peer:10.9.9.9" for e in g["edges"]), "an address held by two devices was resolved instead of staying a ghost", p)
    need(any(e["layer"] == "ospf" and e["to"] == "ghost:peer:10.255.0.1" for e in g["edges"]), "a device's own address became a self-loop or vanished", p)
    need(any(e["layer"] == "bgp" and e["to"] == "ghost:peer:10.77.0.1" for e in g["edges"]), "an unknown peer is not a ghost", p)
    need(any(e["layer"] == "ospf" and e["to"] == "dev:%d" % c for e in g["edges"]), "the poller's peer_device_id was overridden", p)
    need(any(e["layer"] == "lldp" and e["to"] == "dev:%d" % b for e in g["edges"]), "an LLDP neighbor's advertised IP did not fall back to the interface lookup", p)
    need(all(e["from"] != e["to"] for e in g["edges"]), "an edge loops back to its own device", p)
    adj = {r["peer_ip"]: r["peer_device_id"] for r in topology.adjacencies(conn, a) if r["proto"] == "bgp"}
    need(adj.get("10.255.0.2") == b and adj.get("10.9.9.9") is None, "/api/adjacencies peer_device_id disagrees with the graph: %r" % adj, p)
    stored = conn.execute("SELECT COUNT(*) FROM device_aliases WHERE value LIKE '10.%'").fetchone()[0]
    need(stored == 0, "interface addresses were stored as identity aliases (%d)" % stored, p)
    p += at("topo/app/topology.py", grep(r"device_aliases|INSERT|UPDATE|DELETE", "topo/app/topology.py"))
    conn.close()
    return p


@check("R13", "topology: an unresolved neighbor is a ghost node; a cable or session both ends report is drawn once")
def _():
    p = []
    m, conn = fresh_db()
    from app import topology
    a = add_device(conn, "192.0.2.1", "a")
    b = add_device(conn, "192.0.2.2", "b")
    _put_lldp(conn, a, "Gi1", "b", "Gi2", remote_id=b)
    _put_lldp(conn, b, "Gi2", "a", "Gi1", remote_id=a)                     # the same cable from the other end
    _put_lldp(conn, a, "Gi4", "b", "GigabitEthernet4", remote_id=b)
    _put_lldp(conn, b, "Gi4", "a", "GigabitEthernet4", remote_id=a)        # spelled differently: both stay
    # One cable to a Linux host: the router gets its port id as a MAC (described eth0), Linux itself calls it eth0.
    _put_lldp(conn, a, "Gi9", "b", "0200.0000.0009", remote_id=b)
    conn.execute("UPDATE lldp_neighbors SET remote_port_descr = 'eth0' WHERE remote_port = '0200.0000.0009'")
    _put_lldp(conn, b, "eth0", "a", "Gi9", remote_id=a)
    _put_lldp(conn, a, "Gi5", "sw9", "Gi0/1")                              # unknown, has a name
    _put_lldp(conn, a, "Gi6", None, "Gi0/2", chassis="aabb.ccdd.eeff")     # unknown, only a chassis id
    _put_lldp(conn, a, "Gi7", "sw9", "Gi0/3")                              # a second cable to the same ghost
    conn.commit()
    g = topology.build(conn)
    lldp = [e for e in g["edges"] if e["layer"] == "lldp"]
    need(len([e for e in lldp if e["label"] == "Gi1 - Gi2" or e["label"] == "Gi2 - Gi1"]) == 1, "the Gi1/Gi2 cable is not drawn exactly once", p)
    need(len([e for e in lldp if "Gi9" in e["label"]]) == 1, "a MAC port id and the port name it describes are one cable", p)
    need(len([e for e in lldp if "4" in e["label"] and "Gi5" not in e["label"]]) == 2, "differently spelled ports must keep both edges (a duplicate line beats a hidden link)", p)
    g = topology.build(conn)
    ghosts = {n["id"]: n for n in g["nodes"] if n["ghost"]}
    need("ghost:lldp:sw9" in ghosts and "ghost:lldp:aabb.ccdd.eeff" in ghosts, "unresolved neighbors are not ghost nodes: %r" % sorted(ghosts), p)
    need(len([e for e in lldp if e["to"] == "ghost:lldp:sw9"]) == 2, "links to a ghost must not be de-duplicated", p)
    need(not [e for e in topology.build(conn, "bgp")["edges"] if e["layer"] == "lldp"], "?layer=bgp returned LLDP edges", p)
    # BGP/OSPF: a session both routers report is one edge, down if either end says so.
    _put_iface(conn, a, "Lo0", "10.255.0.1")
    _put_iface(conn, b, "Lo0", "10.255.0.2")
    _put_adj(conn, a, "bgp", "10.255.0.2")
    _put_adj(conn, b, "bgp", "10.255.0.1")
    _put_adj(conn, a, "ospf", "10.255.0.2", "FULL")
    _put_adj(conn, b, "ospf", "10.255.0.1", "EXSTART")
    conn.commit()
    sess = [e for e in topology.build(conn)["edges"] if e["layer"] in ("bgp", "ospf")]
    bgp = [e for e in sess if e["layer"] == "bgp"]
    ospf = [e for e in sess if e["layer"] == "ospf"]
    need(len(bgp) == 1 and bgp[0]["up"] is True, "a BGP session both ends report must be one up edge: %r" % bgp, p)
    need(len(ospf) == 1 and ospf[0]["up"] is False and "EXSTART" in ospf[0]["label"],
         "an OSPF session with one end not FULL must be one down edge showing that state: %r" % ospf, p)
    need(all(e["from"] == "dev:%d" % a and e["to"] == "dev:%d" % b for e in sess), "session edges between a pair must all point the same way", p)
    need(len(bgp[0]["details"]) == 2 and {d["reported_by"] for d in bgp[0]["details"]} == {"a", "b"},
         "a session both ends report must carry both reports in details: %r" % bgp[0].get("details"), p)
    need(all(len(e["details"]) == 1 for e in topology.build(conn, "lldp")["edges"] if e["to"].startswith("ghost:")),
         "a ghost link carries exactly the one report that saw it", p)
    mixed = {e["layer"] for e in topology.build(conn, "lldp,bgp")["edges"]}
    need("lldp" in mixed and "bgp" in mixed and "ospf" not in mixed, "?layer=lldp,bgp must show exactly those two layers: %r" % sorted(mixed), p)
    need(not topology.build(conn, "none")["edges"], "an unknown layer name must draw no edges", p)
    conn.close()
    return p


@check("R13-labels", "topology labels and node looks: MAC port ids, BGP AS and iBGP/eBGP, Linux ghosts, device type and vendor")
def _():
    p = []
    m, conn = fresh_db()
    from app import topology
    a = add_device(conn, "192.0.2.1", "a")
    b = add_device(conn, "192.0.2.2", "b")
    # A port id that is only a MAC (Linux lldpd) is labelled with the port description; the cable key keeps the id.
    _put_lldp(conn, a, "Gi8", "host9", "0200.0000.0008")
    conn.execute("UPDATE lldp_neighbors SET remote_port_descr = 'eth0' WHERE remote_port = '0200.0000.0008'")
    conn.commit()
    need("Gi8 - eth0" in [e["label"] for e in topology.build(conn)["edges"]], "a MAC port id must be shown as the port description", p)
    need(topology.port_text("Gi1", "Management") == "Gi1" and topology.port_text("0200.0000.0008", None) == "0200.0000.0008",
         "a real port name stays, and a MAC with no description stays", p)
    conn.execute("DELETE FROM lldp_neighbors WHERE local_if = 'Gi8'")
    conn.commit()
    _put_iface(conn, a, "Lo0", "10.255.0.1")
    _put_iface(conn, b, "Lo0", "10.255.0.2")
    _put_adj(conn, a, "bgp", "10.255.0.2")
    _put_adj(conn, b, "bgp", "10.255.0.1")
    _put_adj(conn, a, "ospf", "10.255.0.2", "FULL")
    _put_adj(conn, b, "ospf", "10.255.0.1", "EXSTART")
    conn.commit()
    # The BGP label carries the AS numbers: a row stores its peer's AS, so a's own AS is b's row.
    conn.execute("UPDATE adjacencies SET remote_as = 65002 WHERE device_id = ? AND proto = 'bgp'", (a,))
    conn.execute("UPDATE adjacencies SET remote_as = 65001 WHERE device_id = ? AND proto = 'bgp'", (b,))
    conn.commit()
    built = topology.build(conn, "bgp")
    labels = [e["label"] for e in built["edges"]]
    need(labels == ["eBGP AS65001 - AS65002 Established"], "BGP label must name both AS numbers: %r" % labels, p)
    need([e["bgp_type"] for e in built["edges"]] == ["ebgp"], "two different ASes must be an eBGP edge: %r" % built["edges"], p)
    need({n["device_id"]: n["asn"] for n in built["nodes"]} == {a: 65001, b: 65002}, "nodes must carry their AS: %r" % built["nodes"], p)
    # Different AS are different sites by default; a site set on the device wins, and nothing is written to devices.site
    sites = lambda: {n["device_id"]: n["site"] for n in topology.build(conn, "bgp")["nodes"]}
    need(sites() == {a: "AS 65001", b: "AS 65002"}, "with no site of its own a device's AS must be its site: %r" % sites(), p)
    need({r[0] or "" for r in conn.execute("SELECT site FROM devices")} == {""}, "the AS must not be stored as a device's site", p)
    conn.execute("UPDATE devices SET site = 'hq' WHERE id = ?", (a,))
    need(sites() == {a: "hq", b: "AS 65002"}, "a site set on the device must win over its AS: %r" % sites(), p)
    conn.execute("UPDATE devices SET site = '' WHERE id = ?", (a,))
    lone = add_device(conn, "192.0.2.77", "no-bgp")
    need(sites()[lone] == "", "no site and no AS must stay without a site: %r" % sites(), p)
    conn.execute("DELETE FROM devices WHERE id = ?", (lone,))
    # Same AS at both ends is iBGP, and a router's own `local AS` wins over what the other row says about it.
    conn.execute("UPDATE adjacencies SET remote_as = 65001, local_as = 65001 WHERE proto = 'bgp'")
    conn.commit()
    same = topology.build(conn, "bgp")["edges"]
    need([(e["bgp_type"], e["label"]) for e in same] == [("ibgp", "iBGP AS65001 Established")], "same AS at both ends must be iBGP: %r" % same, p)
    conn.execute("UPDATE adjacencies SET remote_as = 65002, local_as = NULL WHERE device_id = ? AND proto = 'bgp'", (a,))
    conn.execute("UPDATE adjacencies SET remote_as = 65001, local_as = NULL WHERE device_id = ? AND proto = 'bgp'", (b,))
    conn.commit()
    need([e["label"] for e in topology.build(conn, "ospf")["edges"]] == ["ospf EXSTART"], "an OSPF label must not get an AS", p)
    # LLDP says "Linux" and names no network vendor: a Linux server (ghost or known device); a Cisco description is not
    did = conn.execute("SELECT id FROM devices ORDER BY id LIMIT 1").fetchone()[0]
    conn.execute("INSERT INTO lldp_neighbors (device_id, local_if, remote_chassis, remote_sysname, remote_port, remote_descr, last_seen)"
                 " VALUES (?, 'Gi9', 'c1', 'web1', 'eth0', 'Ubuntu 22.04 Linux 5.15', '2000-01-01 00:00:00')", (did,))
    conn.execute("INSERT INTO lldp_neighbors (device_id, local_if, remote_chassis, remote_sysname, remote_port, remote_descr, last_seen)"
                 " VALUES (?, 'Gi8', 'c2', 'rtr9', 'Gi1', 'Cisco IOS Software, Linux-based', '2000-01-01 00:00:00')", (did,))
    conn.commit()
    ghosts = {n["label"]: n for n in topology.build(conn, "lldp")["nodes"] if n["ghost"]}
    need(ghosts.get("web1", {}).get("device_type") == "linux", "an LLDP neighbor described as Linux must be a linux ghost", p)
    need(ghosts.get("rtr9", {}).get("device_type") == "unknown", "a Cisco description that mentions Linux must not become a Linux server", p)
    # node icons: the type and vendor the page draws come from here
    dt = topology.device_type
    need(dt("router", "", "core-sw-01") == "switch" and dt("router", "ASA5506", "e1") == "firewall"
         and dt("router", "CSR1000V", "r1") == "router" and dt("node", "", "a", "linux") == "linux" and dt("node", "", "a", "confetti_node") == "linux"
         and dt("router", "", "answer") == "router", "device_type words/platform rules are off", p)
    conn.execute("UPDATE devices SET vendor = 'Juniper'")
    conn.commit()
    nodes = [n for n in topology.build(conn)["nodes"] if not n["ghost"]]
    need(nodes and all(n["vendor"] == "juniper" and n["device_type"] for n in nodes), "topology nodes must carry vendor (lower case) and device_type", p)
    conn.close()
    return p


@check("R13-positions", "saved map places: stored for every viewer, returned with the map, a bad value refused, DELETE clears")
def _():
    p = []
    m, conn = fresh_db()
    nid = "dev:%d" % add_device(conn, "192.0.2.1", "a")
    conn.close()
    client = m["appmod"].app.test_client()
    url = "/api/topology/positions"

    def node():
        return next(n for n in client.get("/api/topology").get_json()["nodes"] if n["id"] == nid)
    need(client.put(url, json={"positions": {nid: {"x": 12.5, "y": -3}}}).status_code == 200, "saving a node position failed", p)
    need((node().get("x"), node().get("y")) == (12.5, -3), "saved position not returned by /api/topology: %r" % node(), p)
    need(client.get("/api/topology").get_json().get("positions", {}).get(nid) == {"x": 12.5, "y": -3},
         "/api/topology 'positions' lacks the saved place", p)
    need(client.put(url, json={"positions": {nid: {"x": "a", "y": 1}}}).status_code == 400, "a non-numeric position was accepted", p)
    need(client.delete(url).status_code == 200, "clearing positions failed", p)
    need("x" not in node(), "position still returned after DELETE", p)
    return p


@check("R14", "a failed poll deletes nothing; a successful empty answer does")
def _():
    p = []
    m, conn = fresh_db()
    ssh, poller = m["ssh"], m["poller"]
    did = add_device(conn, "192.0.2.1", "a")
    _put_lldp(conn, did, "Gi1", "sw1", "Gi0/1")
    _put_adj(conn, did, "bgp", "192.0.2.9")
    _put_iface(conn, did, "Lo0", "10.0.0.1")
    conn.commit()
    conn.close()
    real = ssh.run_tasks

    def counts():
        c = m["db"].connect()
        try:
            return tuple(c.execute("SELECT COUNT(*) FROM %s" % t).fetchone()[0]
                         for t in ("lldp_neighbors", "adjacencies", "interfaces"))
        finally:
            c.close()
    try:
        ssh.run_tasks = lambda device, creds, tasks=None: iter(
            [(t, False, None, "connection timed out", None) for t in ("version", "interfaces", "lldp", "bgp", "ospf")])
        poller._poll_device(did)
        need(counts() == (1, 1, 1), "a timed-out poll deleted rows: %r" % (counts(),), p)
        ssh.run_tasks = lambda device, creds, tasks=None: iter([("lldp", True, "", None, [])])
        poller._poll_device(did)
        need(counts() == (0, 1, 1), "LLDP answering 'not enabled' should clear only the LLDP rows: %r" % (counts(),), p)
    finally:
        ssh.run_tasks = real
    c = m["db"].connect()
    row = c.execute("SELECT poll_state, fail_count FROM devices WHERE id = ?", (did,)).fetchone()
    need(row["poll_state"] == "idle", "the per-device lock was not released: %r" % row["poll_state"], p)
    c.close()
    return p


@check("R15", "CLAUDE.md names the right number of poll tasks and lists them all")
def _():
    p = []
    tasks = app_modules()["ssh"].TASKS
    words = {w: n for n, w in enumerate(("one two three four five six seven eight nine ten eleven twelve thirteen "
                                         "fourteen fifteen sixteen seventeen eighteen nineteen twenty").split(), 1)}
    doc = read("CLAUDE.md")
    for pat in (r"Per device, (\w+) tasks", r"All (\w+) tasks share"):
        m = re.search(pat, doc)
        need(m is not None, "CLAUDE.md lost the sentence matching %r" % pat, p)
        if m:
            need(words.get(m.group(1)) == len(tasks), "CLAUDE.md says %r tasks, code has %d" % (m.group(1), len(tasks)), p)
    m = re.search(r"Per device, \w+ tasks run independently.*?(?=\n\n)", doc, re.S)
    for t in tasks:
        need(m is not None and "`%s`" % t in m.group(0), "task %r is not listed in CLAUDE.md's per-device sentence" % t, p)
    return p


@check("R16", "shell/Alpine hygiene: LF, shebang, no bashisms, sh -n, exact pins")
def _():
    p = []
    sh = shutil.which("sh")
    files = sorted(glob.glob("topo/**/*.sh", recursive=True) + glob.glob("topo/services/*.initd"))
    need(len(files) >= 5, "expected the shell scripts under topo/, found %d" % len(files), p)
    for f in files:
        text = read_raw(f)
        need("\r" not in text, "%s has CR characters (CRLF breaks the shebang on Alpine)" % f, p)
        # login-setup.sh is sourced from /etc/profile.d, not executed.
        need(text.startswith("#!") or f.endswith("login-setup.sh"), "%s has no shebang" % f, p)
        for n, l in grep(r"\[\[|<\(|\$RANDOM|\$\{[A-Za-z_]+,,|function\s+\w+\s*\{", f):
            p.append("%s:%d bashism: %s" % (f, n, l.strip()))
        if sh:
            r = subprocess.run([sh, "-n", f], capture_output=True, text=True)
            need(r.returncode == 0, "%s fails sh -n: %s" % (f, r.stderr.strip()[:120]), p)
    for n, l in enumerate(lines("topo/requirements.txt"), 1):
        if l.strip() and not l.startswith("#"):
            need(re.fullmatch(r"[A-Za-z0-9_.-]+==\d[\w.]*", l.strip()) is not None,
                 "topo/requirements.txt:%d is not an exact pin: %r" % (n, l), p)
    ga = read(".gitattributes")
    need("*.sh" in ga and "eol=lf" in ga, ".gitattributes no longer pins *.sh to LF", p)
    if not sh and not p:
        raise Skip("no sh for the syntax check (the other parts passed)")
    return p


@check("R17", "poller always releases its per-device lock and resets stuck rows at start")
def _():
    p = []
    m, conn = fresh_db()
    ssh, poller = m["ssh"], m["poller"]
    did = add_device(conn, "192.0.2.1", "a")
    conn.execute("UPDATE devices SET poll_state = 'running' WHERE id = ?", (did,))
    conn.commit()

    def state():
        return tuple(conn.execute("SELECT poll_state, fail_count FROM devices WHERE id = ?", (did,)).fetchone())

    def broken(*a, **k):
        raise RuntimeError("collector blew up")

    class Stop(BaseException):      # not an Exception, so the loop's own "keep going" does not swallow it
        pass

    def stop(*a, **k):
        raise Stop()
    real_run, real_tick = ssh.run_tasks, poller._tick
    ssh.run_tasks, poller._tick = broken, stop
    try:
        try:
            poller._loop()          # start-up: a row left 'running' by a stopped server is reset
        except Stop:
            pass
        need(state()[0] == "idle", "the poller loop no longer resets stuck 'running' rows: %r" % (state(),), p)
        conn.execute("UPDATE devices SET poll_state = 'running' WHERE id = ?", (did,))
        conn.commit()
        try:
            poller._poll_device(did)
        except RuntimeError:
            pass
        need(state() == ("idle", 1), "a crash inside a poll did not release the lock and count a failure: %r" % (state(),), p)

        c = m["appmod"].app.test_client()
        ssh.run_tasks = lambda *a, **k: iter([("version", True, "RAW-OUTPUT", None, {})])
        conn.execute("UPDATE devices SET poll_state = 'running' WHERE id = ?", (did,))
        conn.commit()
        r = c.post("/api/devices/%d/poll" % did)
        need(r.status_code == 409 and state()[0] == "running",
             "Poll now polled a device that is already being polled: %r %r" % (r.status_code, state()), p)
        conn.execute("UPDATE devices SET poll_state = 'idle' WHERE id = ?", (did,))
        conn.commit()
        r = c.post("/api/devices/%d/poll" % did)
        need(r.status_code == 200 and state() == ("idle", 0), "Poll now on an idle device: %r %r" % (r.status_code, state()), p)
        out = [x[0] for x in conn.execute("SELECT output FROM poll_history WHERE device_id = ?", (did,))]
        need(out and not any(out), "raw device output is stored in poll_history again: %r" % out, p)
        for bad in ("300s", None, 5, True, 10 ** 12):
            r = c.put("/api/devices/%d" % did, json={"poll_interval_s": bad})
            need(r.status_code == 400, "PUT poll_interval_s=%r answered %d" % (bad, r.status_code), p)
        r = c.post("/api/devices", json={"mgmt_ip": "192.0.2.77", "poll_interval_s": "x"})
        need(r.status_code == 400, "POST poll_interval_s='x' answered %d" % r.status_code, p)
        need(c.put("/api/devices/%d" % did, json={"poll_interval_s": 60}).status_code == 200, "a valid interval was refused", p)
        got = conn.execute("SELECT poll_interval_s FROM devices WHERE id = ?", (did,)).fetchone()[0]
        need(got == 60, "stored poll_interval_s is %r" % got, p)
    finally:
        ssh.run_tasks, poller._tick = real_run, real_tick
    conn.close()
    return p


@check("R18", "every repo file the build/update/migrate scripts copy exists")
def _():
    p = []
    for script in ("topo/build-topo.sh", "topo/scripts/topo-update.sh"):
        for ref in sorted(set(re.findall(r'\$\{(?:SCRIPT_DIR|SRC_DIR|SRC)\}/([\w./-]+?)["\s]', read(script)))):
            if ref.endswith("/") or "*" in ref:
                continue
            need(os.path.exists(os.path.join("topo", ref)) or os.path.exists(ref),
                 "%s copies '%s' which does not exist" % (script, ref), p)
    bt = read("topo/build-topo.sh")
    need("/etc/periodic/daily/topo-backup" in bt, "nightly backup must be installed without a dot in its name", p)
    return p


# ---- features added after R14 -----------------------------------------

SAMPLES = "dev/samples/"


def sample(name):
    return read(SAMPLES + name)


@check("R19", "platform registry: same core tasks everywhere (vlans, trunks, stp and mac are IOS-only), unknown platform = IOS, every command read-only")
def _():
    p = []
    m = app_modules()
    from app import platforms
    ios_tasks = tuple(platforms.IOS["commands"])
    ios_only = set(platforms.SWITCH_TASKS) | {"config"}
    core = tuple(t for t in ios_tasks if t not in ios_only)
    need(set(core) >= {"version", "interfaces", "lldp", "bgp", "ospf", "routes"}, "IOS lost a core task: %r" % (ios_tasks,), p)
    for name, plat in platforms.PLATFORMS.items():
        if plat["transport"] == "snmp":
            # SNMP asks version, interfaces and LLDP only, through net-snmp's get and walk: no CLI.
            need(tuple(plat["tasks"]) == ("version", "interfaces", "lldp"), "%s tasks are %r" % (name, plat.get("tasks")), p)
            need("commands" not in plat, "%s: an SNMP platform has no CLI commands" % name, p)
            continue
        if plat["transport"] == "hub_api":
            # A Confetti Traffic node, asked through its hub: four tasks, no device command at all.
            need(tuple(plat["tasks"]) == ("version", "interfaces", "lldp", "routes") and "commands" not in plat, "%s: hub platform is %r" % (name, plat), p)
            continue
        # "vlans" is a switch task of the IOS entry only, and "config" (the running-config backup) too;
        # every platform has the six core tasks.
        have = tuple(t for t in plat["commands"] if t not in platforms.SWITCH_TASKS and t != "config")
        need(have == core, "%s tasks are %r, expected the core %r" % (name, tuple(plat["commands"]), core), p)
        need(not (set(plat["commands"]) & (set(platforms.SWITCH_TASKS) | {"config"})) or plat is platforms.IOS, "%s: vlans, trunks, stp, mac and config are only for the IOS entry" % name, p)
        need(set(plat["parsers"]) == set(plat["commands"]), "%s: commands and parsers differ" % name, p)
        # SSH platforms run `show ...`; the XML API platform sends `<show>...</show>` operations. Nothing else.
        prefix = "<show>" if plat.get("transport") == "xml_api" else "show "
        # Every helper command the platform sends: any key ending in _command (one) or _commands (a dict of several).
        extra = [(k, v) for k, v in plat.items() if k.endswith("_command")]
        for k, v in plat.items():
            if k.endswith("_commands"):
                extra += [("%s.%s" % (k, name2), cmd2) for name2, cmd2 in v.items()]
        for task, cmd in list(plat["commands"].items()) + extra:
            need(cmd.startswith(prefix), "%s %s runs %r: only read-only 'show' commands are allowed" % (name, task, cmd), p)
    need(platforms.get(None) is platforms.IOS and platforms.get("no-such-os") is platforms.IOS, "unknown platform must fall back to IOS", p)
    need(m["ssh"].TASKS == ios_tasks, "ssh.TASKS drifted from platforms.IOS", p)
    for path in py_files():
        p += at(path, grep(r"send_config_set|send_config_from_file|\.config_mode\(", path))
    return p


@check("R21", "ICMP checker: baseline silent, down after N fails, up on recovery, never shells out a non-IP")
def _():
    p = []
    m, conn = fresh_db()
    from app import reach
    a = add_device(conn, "192.0.2.1", "a")
    b = add_device(conn, "192.0.2.2", "b", "node")      # nodes are pinged too
    conn.close()
    answers = {"192.0.2.1": [True, False, False, True], "192.0.2.2": [False, False, False, False]}
    step = [0]

    def fake_ping(host):
        return answers[host][step[0]]

    def kinds():
        c = m["db"].connect()
        try:
            return [(r["device_id"], r["kind"]) for r in c.execute("SELECT device_id, kind FROM events ORDER BY id")]
        finally:
            c.close()
    for i in range(4):
        step[0] = i
        reach.run_cycle(ping=fake_ping)
        if i == 0:
            need(kinds() == [], "first result emitted an event: %r" % kinds(), p)
        if i == 1:
            need(kinds() == [], "one lost ping already raised an event", p)
        if i == 2:
            need(kinds() == [(a, "ping_down")], "after 2 failures expected ping_down, got %r" % kinds(), p)
    need(kinds() == [(a, "ping_down"), (a, "ping_up")], "recovery expected ping_up, got %r" % kinds(), p)
    c = m["db"].connect()
    need(c.execute("SELECT reachable FROM devices WHERE id = ?", (b,)).fetchone()[0] == 0, "node device not marked down", p)
    c.close()
    need(reach._ping("-h") is None and reach._ping("192.0.2.1; id") is None and reach._ping("") is None,
         "_ping must refuse anything that is not an IP", p)
    return p


@check("R22", "/metrics is valid Prometheus text with escaped labels")
def _():
    p = []
    m, conn = fresh_db()
    did = add_device(conn, "192.0.2.1", 'a"b\\c')
    conn.execute("INSERT INTO adjacencies (device_id, proto, peer_ip, state, last_seen) VALUES (?, 'bgp', '192.0.2.9', 'Active', ?)",
                 (did, m["db"].sqlite_now()))
    conn.execute("UPDATE devices SET reachable = 0 WHERE id = ?", (did,))
    conn.commit()
    conn.close()
    resp = m["appmod"].app.test_client().get("/metrics")
    need(resp.status_code == 200 and resp.content_type.startswith("text/plain"), "status/content-type: %s %s" % (resp.status_code, resp.content_type), p)
    text = resp.get_data(as_text=True)
    sample_rx = re.compile(r'^[a-zA-Z_:][a-zA-Z0-9_:]*(\{([a-zA-Z_][a-zA-Z0-9_]*="([^"\\\n]|\\.)*",?)*\})? -?\d+(\.\d+)?$')
    declared = []
    for ln in text.splitlines():
        if ln.startswith("# HELP "):
            declared.append(ln.split()[2])
        elif ln.startswith("# TYPE "):
            continue
        elif not sample_rx.match(ln):
            p.append("not valid exposition format: %r" % ln)
    need(len(declared) == len(set(declared)), "a metric is declared (# HELP) more than once", p)
    for want in ('topo_up 1', 'topo_adjacency_up{device="a\\"b\\\\c",peer="192.0.2.9",proto="bgp"} 0',
                 'topo_device_reachable{device="a\\"b\\\\c",role="router"} 0'):
        need(want in text, "missing line: %s" % want, p)
    return p


@check("R23", "LLDP crawl: adopted devices are inventory-only; off by default; bad IPs refused")
def _():
    p = []
    m, conn = fresh_db()
    need(m["config"].LLDP_AUTO_ADOPT is False, "TOPO_LLDP_AUTO_ADOPT must default to false", p)
    need(m["config"].DISCOVERY_INTERVAL_S == 0, "TOPO_DISCOVERY_INTERVAL_S must default to 0 (off)", p)
    from app import lldp_crawl as crawl
    ssh, config = m["ssh"], m["config"]
    did = add_device(conn, "192.0.2.1", "r1")

    def nb(ip, name, port):
        return [dict(local_if="Gi1", remote_chassis="aa", remote_sysname=name, remote_port=port, remote_mgmt_ip=ip)]
    ssh.apply_result(conn, did, "lldp", nb("192.0.2.50", "sw9", "Gi0/1"))
    need([u["ip"] for u in crawl.unknown_neighbors(conn)] == ["192.0.2.50"], "unknown neighbor not listed", p)
    need(conn.execute("SELECT COUNT(*) FROM devices").fetchone()[0] == 1, "a neighbor became a device with auto-adopt off", p)
    new = crawl.adopt(conn, "192.0.2.50", "sw9", "r1")
    conn.commit()
    row = conn.execute("SELECT enabled, hostname FROM devices WHERE id = ?", (new,)).fetchone()
    need(row and row["enabled"] == 0 and row["hostname"] == "sw9", "adopted device must start disabled: %r" % (dict(row) if row else None), p)
    need(conn.execute("SELECT COUNT(*) FROM events WHERE kind = 'device_discovered'").fetchone()[0] == 1, "no device_discovered event", p)
    need(conn.execute("SELECT remote_device_id FROM lldp_neighbors").fetchone()[0] == new, "lldp row not linked to the adopted device", p)
    need(crawl.unknown_neighbors(conn) == [], "adopted neighbor still listed as unknown", p)
    for bad in ("127.0.0.1", "0.0.0.0", "224.0.0.1", "999.1.1.1", "not-an-ip", ""):
        need(crawl.adopt(conn, bad, "x", "r1") is None, "adopt accepted %r" % bad, p)
    config.LLDP_AUTO_ADOPT = True
    try:
        ssh.apply_result(conn, did, "lldp", nb("192.0.2.51", "sw10", "Gi0/2"))
    finally:
        config.LLDP_AUTO_ADOPT = False
    auto = conn.execute("SELECT enabled FROM devices WHERE mgmt_ip = '192.0.2.51'").fetchone()
    need(auto is not None and auto["enabled"] == 0, "auto-adopt did not create a disabled device", p)
    conn.close()
    return p


@check("R24", "scheduled discovery: one source failing keeps the others; new devices announced once")
def _():
    p = []
    m, conn = fresh_db()
    conn.close()
    from app import discovery as disc
    config, conf = m["config"], m["confetti"]
    need(disc._thread is None and config.DISCOVERY_INTERVAL_S == 0, "discovery thread should not run by default", p)
    disc.start()
    need(disc._thread is None, "discovery.start() started a thread with the interval at 0", p)

    def fake(c, url):
        return [m["identity"].ingest(c, [("mgmt_ip", "192.0.2.77")], {"hostname": "found1"}, source="confetti")], []
    real, old = conf.discover, (config.DISCOVERY_CONFETTI_URL, config.DISCOVERY_SEEDFILE)
    conf.discover = fake
    config.DISCOVERY_CONFETTI_URL, config.DISCOVERY_SEEDFILE = "http://hub.invalid", os.path.join(TMP, "missing.yaml")
    try:
        s1 = disc.run_once()
        s2 = disc.run_once()
    finally:
        conf.discover = real
        config.DISCOVERY_CONFETTI_URL, config.DISCOVERY_SEEDFILE = old
    need(s1.get("confetti", {}).get("new") == 1 and "error" in s1.get("seedfile", {}), "first run summary: %r" % s1, p)
    need(s2.get("confetti", {}).get("new") == 0, "second run reported the device as new again: %r" % s2, p)
    c = m["db"].connect()
    n = c.execute("SELECT COUNT(*) FROM events WHERE kind = 'device_discovered'").fetchone()[0]
    need(n == 1, "device_discovered events: %d, expected exactly 1" % n, p)
    need(c.execute("SELECT COUNT(*) FROM devices WHERE hostname = 'found1'").fetchone()[0] == 1,
         "the confetti device was lost when the seedfile source failed", p)
    c.close()

    return p


@check("R25", "container files agree with the repo (COPY sources, contexts, ignored secrets)")
def _():
    p = []
    df = read("container/Dockerfile")
    for src in re.findall(r"^COPY\s+(\S+)\s+\S+", df, re.M):
        need(os.path.exists(os.path.join("topo", src)), "Dockerfile copies '%s', not in topo/" % src, p)
    need(re.search(r"^FROM alpine:\d", df, re.M) is not None, "Dockerfile base image is not a pinned alpine:<version>", p)
    need("TOPO_HEALTH_SERVICES=" in df, "Dockerfile must empty TOPO_HEALTH_SERVICES (no OpenRC in a container)", p)
    for pin in ("netmiko", "waitress"):
        need("'^%s=='" % pin in df, "Dockerfile does not install %s from the requirements.txt pin" % pin, p)
    dc = read("container/docker-compose.yml")
    need("context: ../topo" in dc and "dockerfile: ../container/Dockerfile" in dc, "docker-compose.yml build paths are off", p)
    dev = read("container/docker-compose.dev.yml")
    need(dev.count("context: ../topo") == 2 and dev.count("dockerfile: ../container/Dockerfile") == 2,
         "docker-compose.dev.yml build paths are off", p)
    need(re.search(r'TOPO_PING_ENABLED: "false"', dev) is not None, "dev mock service must switch ping off (fake IPs)", p)
    need(not re.search(r"^\s*TOPO_SSH_(PASSWORD|SECRET):[ \t]*[^$\s]", dev, re.M), "docker-compose.dev.yml hardcodes an SSH secret", p)
    need("scripts/seed_mock_lab.py" in dev and os.path.exists("topo/scripts/seed_mock_lab.py"),
         "dev mock service seeds from scripts/seed_mock_lab.py, which is missing", p)
    di = read("topo/.dockerignore")
    need("topo.env" in di and "topo.db" in di, "topo/.dockerignore must keep topo.env and topo.db* out of the image", p)
    return p


@check("R27", "SSH server is OpenSSH: sshd installed, root password login on, switched from Dropbear last, health list says sshd")
def _():
    # Dropbear has no SFTP server and drops large packets (found 2026-10-14). The build
    # installs sshd, and on a VM that still has Dropbear it switches only after sshd is
    # confirmed running. The switch must sit above the --update exit, or a deployed VM
    # would never get it.
    p = []
    bt = read("topo/build-topo.sh")
    need(re.search(r"^switch_ssh_server\(\) \{", bt, re.M), "build-topo.sh lost switch_ssh_server()", p)
    need("openssh-server openssh-sftp-server" in bt, "build must install openssh-server and openssh-sftp-server", p)
    need("PermitRootLogin yes" in bt, "sshd drop-in must keep root password login on (the lab logins depend on it)", p)
    need(not re.search(r"^[^#\n]*apk add[^\n]*\bdropbear\b(?!-convert)", bt, re.M), "build installs dropbear again", p)
    call = [m.start() for m in re.finditer(r"^switch_ssh_server$", bt, re.M)]
    exit_at = bt.find('log "=== Update install complete ==="')
    need(call and 0 <= exit_at and call[0] < exit_at,
         "switch_ssh_server must be called before the --update exit", p)
    need("rc-update del dropbear" in bt and bt.find("rc-update del dropbear") > bt.find("rc-service sshd start"),
         "Dropbear must only be removed after sshd was started", p)
    need("dropbear" not in read("topo/app/config.py").split("HEALTH_SERVICES")[1].split(")")[0],
         "config.py health default still lists dropbear", p)
    need(re.search(r"HEALTH_SERVICES=[^\n]*\bsshd\b", bt), "topo.env health list must name sshd", p)
    return p


@check("R28", "credentials: device row > Settings page > TOPO_SSH_* env, empty falls through, no secret in any GET, bulk is all-or-nothing")
def _():
    p = []
    m, conn = fresh_db()
    config, ssh = m["config"], m["ssh"]
    a = add_device(conn, "192.0.2.1", "a")
    b = add_device(conn, "192.0.2.2", "b")
    conn.close()
    config.DEFAULT_SSH_USERNAME, config.DEFAULT_SSH_PASSWORD, config.DEFAULT_SSH_SECRET = "envuser", "envpw", "envsecret"
    client = m["appmod"].app.test_client()

    def creds(did, fields=("username", "password", "secret")):
        c = m["db"].connect()
        try:
            got = ssh.resolve_credentials(c, did)
            return {k: got[k] for k in fields}
        finally:
            c.close()
    need(creds(a) == {"username": "envuser", "password": "envpw", "secret": "envsecret"}, "env defaults not used: %r" % creds(a), p)
    client.put("/api/settings/credentials", json={"username": "setuser", "password": "setpw", "enable_secret": "SETSECRET"})
    need(creds(a) == {"username": "setuser", "password": "setpw", "secret": "SETSECRET"}, "Settings page does not beat env: %r" % creds(a), p)
    client.put("/api/settings/credentials", json={"enable_secret": ""})
    need(creds(a)["secret"] == "envsecret", "an emptied Settings value must fall back to env: %r" % creds(a), p)
    client.put("/api/devices/%d/credentials" % a, json={"username": "devuser", "password": "DEVPW"})
    need(creds(a) == {"username": "devuser", "password": "DEVPW", "secret": "envsecret"}, "device row does not beat Settings: %r" % creds(a), p)
    need(creds(b)["username"] == "setuser", "another device must keep using the Settings default: %r" % creds(b), p)
    for url in ("/api/settings/credentials", "/api/credentials", "/api/devices/%d/credentials" % a):
        body = client.get(url).get_data(as_text=True)
        for secret in ("DEVPW", "setpw", "SETSECRET"):
            need(secret not in body, "GET %s returns a secret" % url, p)
    r = client.post("/api/credentials/bulk", json={"device_ids": [a, 9999], "username": "bulk"})
    need(r.status_code == 404, "bulk with an unknown id should be 404, got %s" % r.status_code, p)
    need(creds(a)["username"] == "devuser", "a failed bulk apply changed a device", p)
    r = client.post("/api/credentials/bulk", json={"device_ids": [a, b], "username": "bulk"})
    need(r.status_code == 200 and creds(a)["username"] == creds(b)["username"] == "bulk", "bulk apply did not reach both devices", p)
    client.post("/api/credentials/clear", json={"device_ids": [a, b]})
    need(creds(a)["username"] == "setuser" and creds(a)["password"] == "setpw", "clearing own credentials should fall back to Settings: %r" % creds(a), p)
    # SNMP community and version follow the same order; only the Settings page GET returns its saved community.
    snmp = ("snmp_community", "snmp_version")
    config.DEFAULT_SNMP_COMMUNITY, config.DEFAULT_SNMP_VERSION = "envcomm", "1"
    need(creds(a, snmp) == {"snmp_community": "envcomm", "snmp_version": "1"}, "env SNMP defaults not used: %r" % creds(a, snmp), p)
    client.put("/api/settings/credentials", json={"snmp_community": "SETCOMM", "snmp_version": "2c"})
    need(creds(a, snmp) == {"snmp_community": "SETCOMM", "snmp_version": "2c"}, "Settings SNMP does not beat env: %r" % creds(a, snmp), p)
    client.put("/api/devices/%d/credentials" % a, json={"snmp_community": "DEVCOMM"})
    need(creds(a, snmp)["snmp_community"] == "DEVCOMM", "device SNMP community does not beat Settings: %r" % creds(a, snmp), p)
    need(creds(b, snmp)["snmp_community"] == "SETCOMM", "another device must keep the Settings SNMP community: %r" % creds(b, snmp), p)
    # The Settings page shows its own saved community as text (asked for by the operator); nothing else returns one.
    need(client.get("/api/settings/credentials").get_json().get("snmp_community") == "SETCOMM", "Settings does not return its saved SNMP community", p)
    need("envcomm" not in client.get("/api/settings/credentials").get_data(as_text=True), "an environment SNMP community was returned", p)
    for url in ("/api/credentials", "/api/devices/%d/credentials" % a):
        body = client.get(url).get_data(as_text=True)
        for secret in ("DEVCOMM", "SETCOMM"):
            need(secret not in body, "GET %s returns an SNMP community" % url, p)
    return p


@check("R29", "right-click menus: base.html loads ctxmenu.js, rows and handlers pair up, data-* values are quote-safe, inline scripts parse")
def _():
    # static/ctxmenu.js is the same file in confetti-traffic and here. A log line
    # or hostname can hold a double quote and esc() does not escape it, so attributes on data-ctx
    # rows are filled with ctxMenu.attr(). The changes page once had its own inline menu; it and the
    # topology map now use the shared one.
    p = []
    need(os.path.exists("topo/static/ctxmenu.js"), "topo/static/ctxmenu.js is missing", p)
    base = read("topo/templates/base.html")
    need('src="/static/ctxmenu.js"' in base, "base.html does not load /static/ctxmenu.js", p)
    need(base.find("/static/ctxmenu.js") < base.find("{% block scripts %}"),
         "ctxmenu.js must load before the page scripts (they call ctxMenu.register)", p)
    need(".ctx-menu" in read("topo/static/layout.css"), "layout.css lost the .ctx-menu rules", p)
    node = shutil.which("node")
    for f in sorted(glob.glob("topo/templates/*.html")):
        src = read(f)
        for m in re.finditer(r"data-[\w-]+=\"' \+ esc\(", src):
            p.append("%s: data-* attribute filled with esc(), use ctxMenu.attr(): %s" % (f, src[m.start():m.start() + 40]))
        used = set(re.findall(r'data-ctx="(\w+)', src)) | set(re.findall(r"setAttribute\('data-ctx', '(\w+)'", src))
        reg = set(re.findall(r"ctxMenu\.register\('(\w+)'", src))
        if not f.endswith("base.html"):
            for kind in sorted(used - reg):
                p.append("%s: data-ctx '%s' has no ctxMenu.register" % (f, kind))
            for kind in sorted(reg - used):
                p.append("%s: ctxMenu.register('%s') has no data-ctx row" % (f, kind))
        if "danger: true" in src and "confirm(" not in src and "confirm:" not in src:
            p.append("%s has a danger menu item but never asks confirm()" % f)
        if 'id="ctx-menu"' in src or "closeContextMenu" in src:
            p.append("%s still carries its own menu code; use ctxMenu" % f)
        if node:
            for i, m in enumerate(re.finditer(r"<script>\r?\n(.*?)</script>", src, re.S)):
                js = re.sub(r"\{\{.*?\}\}", "0", re.sub(r"\{%.*?%\}", "", m.group(1)))
                tmp = os.path.join(TMP, "r29_%d.js" % i)
                with open(tmp, "w", encoding="utf-8") as fh:
                    fh.write(js)
                r = subprocess.run([node, "--check", tmp], capture_output=True, text=True)
                need(r.returncode == 0, "%s script %d does not parse: %s" % (f, i, r.stderr.strip()[:150]), p)
    if not node and not p:
        raise Skip("no node: the inline scripts were not parsed (the other parts passed)")
    return p


@check("R26", "IOS BGP summary: an administratively shut peer keeps '(Admin)' (found on a real 15.4 router)")
def _():
    p = []
    ios = app_modules()["ios"]
    rows = {r["peer_ip"]: r for r in ios.parse_bgp_summary(sample("ios_bgp_summary_15_4.txt"))}
    need(rows.get("192.0.2.250", {}).get("state") == "Idle (Admin)", "admin-down peer parsed as %r" % rows.get("192.0.2.250"), p)
    need(rows.get("198.51.100.81", {}).get("state") == "Established" and rows["198.51.100.81"]["prefixes"] == 4, "established peer: %r" % rows.get("198.51.100.81"), p)
    need(rows.get("198.51.100.164", {}).get("state") == "Idle", "idle peer: %r" % rows.get("198.51.100.164"), p)
    need(all(r.get("local_as") == 65030 for r in rows.values()) and rows, "local AS from the header line: %r" % [r.get("local_as") for r in rows.values()], p)
    return p


@check("R30", "PAN-OS XML API: parses real output, read-only <show> ops only, password in the body and key in a header, never a URL")
def _():
    p = []
    m = app_modules()
    pp, panos, poller = m["panos_parser"], m["panos"], m["poller"]
    from app import platforms
    plat = platforms.PLATFORMS["paloalto_panos"]

    # Parsers, on fixtures captured from a real PA-VM (PAN-OS 11.1).
    v = pp.parse_version(sample("panos_version.xml"))
    need(v["model"] == "PA-VM" and v["serial"] and v["os_version"] == "11.1.10-h1" and v["hostname_hint"], "version: %r" % v, p)
    ifs = {r["name"]: r for r in pp.parse_interfaces(sample("panos_interfaces.xml"))}
    e1 = ifs.get("ethernet1/1", {})
    need(e1.get("ip") == "198.51.100.81" and e1.get("prefix_len") == 24 and e1.get("oper_status") == "up"
         and e1.get("network") == "198.51.100.0/24", "interface with an address: %r" % e1, p)
    need(ifs.get("ethernet1/1.3101", {}).get("oper_status") is None, "a sub-interface has no link state of its own, none must be invented", p)
    need(ifs.get("ethernet1/2", {}).get("ip") is None, "an interface with ip N/A must have no address", p)
    need(e1.get("mac") == "0200.0000.000a" and ifs.get("ethernet1/1.3101", {}).get("mac") is None, "interface hardware MAC (dotted, none for a sub-interface): %r" % (e1.get("mac"),), p)
    ll = pp.parse_lldp_neighbors(sample("panos_lldp.xml"))
    sw = [r for r in ll if r["remote_port"] == "Gi0/7"]
    need(len(ll) == 9 and len(sw) == 1 and sw[0]["local_if"] == "ethernet1/1" and sw[0]["remote_mgmt_ip"] == "198.51.100.2",
         "lldp: the remote port is the neighbor's port id, not its port description (%d rows): %r" % (len(ll), sw), p)
    need(any(r["remote_sysname"] is None and r["remote_mgmt_ip"] is None for r in ll), "a neighbor with no name or address must still parse", p)
    need(any(r["remote_port"] == "02:00:00:00:00:08" and r["remote_port_descr"] == "eth0" for r in ll) and sw[0]["remote_port_descr"] is not None,
         "lldp: the port description must be kept as remote_port_descr, beside the port id", p)
    peers = pp.fill_bgp_local_as(pp.parse_bgp_peers(sample("panos_bgp.xml")), pp.parse_bgp_local_as(sample("panos_bgp_summary.xml")))
    by_ip = {r["peer_ip"]: r for r in peers}
    est = by_ip.get("198.51.100.167", {})
    need(est.get("state") == "Established" and est.get("remote_as") == 65030 and est.get("local_as") == 65000 and est.get("prefixes") == 3,
         "established peer (the :179 port must be dropped from its address): %r" % est, p)
    need(by_ip.get("198.51.100.164", {}).get("state") == "Connect", "a peer that is not up keeps the state it reports: %r" % by_ip.get("198.51.100.164"), p)
    need([r["state"] for r in pp.parse_ospf_neighbors(sample("panos_ospf_neighbor.xml"))] == ["FULL"], "ospf 'full' must read FULL like IOS", p)
    for fn in (pp.parse_version, pp.parse_interfaces, pp.parse_lldp_neighbors, pp.parse_bgp_peers, pp.parse_ospf_neighbors):
        for junk in ("", "<x", None, '<response status="error"><msg>no</msg></response>', '<response status="success"><result></result></response>'):
            try:
                fn(junk)
            except Exception as exc:
                p.append("%s raised %r on %r: parsers must fail soft" % (fn.__name__, exc, junk))

    # Static: the collector sends only keygen and op requests.
    path = "topo/app/collectors/panos.py"
    p += at(path, grep(r'"type":\s*"(?!keygen"|op")', path))
    p += at(path, grep(r"requests\.(get|put|delete)|\.get\(\s*[\"']https", path))

    # The collector against a fake HTTP session.
    class Resp:
        status_code = 200

        def __init__(self, text):
            self.text = text

    class FakeSession:
        calls = []
        answers = {}
        reject_login = False

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def post(self, url, data=None, headers=None, verify=None, timeout=None):
            FakeSession.calls.append({"url": url, "data": dict(data), "headers": dict(headers or {})})
            if data["type"] == "keygen":
                if FakeSession.reject_login:
                    return Resp('<response status="error"><result><msg>Invalid credentials.</msg></result></response>')
                return Resp('<response status="success"><result><key>FAKEKEY123</key></result></response>')
            return Resp(FakeSession.answers.get(data["cmd"], '<response status="error"><msg>no such</msg></response>'))

    cmds = plat["commands"]
    FakeSession.answers = {cmds["version"]: sample("panos_version.xml"), cmds["interfaces"]: sample("panos_interfaces.xml"),
                           cmds["lldp"]: sample("panos_lldp.xml"), cmds["bgp"]: sample("panos_bgp.xml"),
                           cmds["ospf"]: sample("panos_ospf_neighbor.xml"),
                           plat["bgp_summary_command"]: sample("panos_bgp_summary.xml"),
                           cmds["routes"]: sample("panos_route.xml"), plat["fib_command"]: sample("panos_fib.xml"),
                           cmds["vpn"]: sample("panos_vpn_flow.xml")}
    real = panos.requests.Session
    panos.requests.Session = FakeSession
    try:
        creds = {"username": "reader", "password": "s3cret!#pw", "secret": ""}
        dev = {"mgmt_ip": "192.0.2.9", "platform": "paloalto_panos"}
        got = list(panos.run_tasks(dev, creds))
        need([t for t, ok, *_ in got] == list(cmds) and all(ok for _, ok, *_ in got), "every task must succeed on a good answer: %r" % [(t, ok, e) for t, ok, _, e, _ in got], p)
        types = [c["data"]["type"] for c in FakeSession.calls]
        need(types[0] == "keygen" and set(types) == {"keygen", "op"}, "only keygen and op requests may be sent: %r" % types, p)
        need(all(c["data"]["cmd"].startswith("<show>") for c in FakeSession.calls if c["data"]["type"] == "op"), "an op request is not a <show> command", p)
        need(all("?" not in c["url"] and "s3cret" not in c["url"] and "FAKEKEY" not in c["url"] for c in FakeSession.calls), "a secret or a query string is in a URL", p)
        need(FakeSession.calls[0]["data"].get("password") == "s3cret!#pw" and not FakeSession.calls[0]["headers"], "keygen: the password goes in the POST body, with no key header", p)
        need(all(c["headers"] == {"X-PAN-KEY": "FAKEKEY123"} and "password" not in c["data"] for c in FakeSession.calls[1:]), "an op call must carry the key in the header and no password", p)
        need(all("s3cret" not in (out or "") and "FAKEKEY" not in (out or "") for _, _, out, _, _ in got), "a secret ended up in the stored raw output", p)
        bgp = [parsed for t, _, _, _, parsed in got if t == "bgp"][0]
        need({r["local_as"] for r in bgp} == {65000}, "bgp rows must carry the router's own AS from the summary: %r" % bgp, p)

        # The summary is a bonus: without it the peers are still reported.
        del FakeSession.answers[plat["bgp_summary_command"]]
        got = list(panos.run_tasks(dev, creds, ["bgp"]))
        need(got[0][1] and {r["local_as"] for r in got[0][4]} == {None}, "a failed bgp summary must not lose the peers: %r" % (got,), p)

        # A wrong password fails every task, and nothing else is sent.
        FakeSession.calls.clear()
        FakeSession.reject_login = True
        got = list(panos.run_tasks(dev, creds))
        need(len(got) == len(cmds) and not any(ok for _, ok, *_ in got) and len(FakeSession.calls) == 1, "a failed login must fail every task after one request", p)
        need(all("s3cret" not in (e or "") for _, _, _, e, _ in got), "the password is in an error text", p)
        FakeSession.reject_login = False

        # A management address that could change the URL is refused before any request.
        FakeSession.calls.clear()
        got = list(panos.run_tasks({"mgmt_ip": "192.0.2.9/evil", "platform": "paloalto_panos"}, creds))
        need(not any(ok for _, ok, *_ in got) and not FakeSession.calls, "a mgmt_ip with a slash must be refused without a request", p)
        try:
            panos._op(FakeSession(), "192.0.2.9", "k", "<request><restart><system/></restart></request>")
            p.append("_op sent a command that is not <show>")
        except ValueError:
            pass

        # Through the poller: a PAN-OS device is polled by the XML collector, recorded as that transport,
        # and a failed poll deletes nothing (R14 covers the shared apply steps).
        mm, conn = fresh_db()
        did = add_device(conn, "192.0.2.9", "fw1")
        conn.execute("UPDATE devices SET platform = 'paloalto_panos' WHERE id = ?", (did,))
        conn.commit()
        conn.close()
        FakeSession.answers[plat["bgp_summary_command"]] = sample("panos_bgp_summary.xml")
        real_ssh = poller.ssh_collector.run_tasks
        poller.ssh_collector.run_tasks = lambda *a, **k: (_ for _ in ()).throw(AssertionError("a PAN-OS device was polled over SSH"))
        try:
            res = poller._poll_device(did)
        finally:
            poller.ssh_collector.run_tasks = real_ssh
        need(res and all(r["ok"] for r in res.values()), "polling a PAN-OS device through the poller: %r" % (res,), p)
        c = mm["db"].connect()
        try:
            need({r["transport"] for r in c.execute("SELECT transport FROM poll_history")} == {"xml_api"}, "poll_history must record the xml_api transport", p)
            need(c.execute("SELECT count(*) FROM adjacencies WHERE device_id = ? AND proto = 'bgp' AND local_as = 65000", (did,)).fetchone()[0] == 2, "bgp peers with local_as must be stored", p)
            before = c.execute("SELECT count(*) FROM lldp_neighbors").fetchone()[0]
            need(c.execute("SELECT mgmt_mac FROM devices WHERE id = ?", (did,)).fetchone()[0] == "02:00:00:00:00:09", "the version task must store the management MAC", p)
        finally:
            c.close()
        FakeSession.reject_login = True
        poller._poll_device(did)
        c = mm["db"].connect()
        try:
            need(c.execute("SELECT count(*) FROM lldp_neighbors").fetchone()[0] == before > 0, "a failed login deleted LLDP neighbors", p)
        finally:
            c.close()
    finally:
        panos.requests.Session = real
    return p


@check("R31", "LLDP chassis/name matching: off by default, unique owner only, never itself, never an alias, one cable once")
def _():
    p = []
    m, conn = fresh_db()
    from app import topology
    cfg = m["config"]
    client = m["appmod"].app.test_client()
    fw = add_device(conn, "192.0.2.10", "lab-fw-1", "firewall")
    sw = add_device(conn, "192.0.2.2", "sw1")
    csr = add_device(conn, "192.0.2.3", "csr-1.lab.local")
    conn.execute("UPDATE devices SET mgmt_mac = '02:00:00:00:00:09' WHERE id = ?", (fw,))
    _put_lldp(conn, sw, "Gi0/7", "lab-fw-1", "ethernet1/1", chassis="0200.0000.0009")   # the switch's view of the firewall
    _put_lldp(conn, fw, "ethernet1/1", "sw1", "Gi0/7", remote_id=sw)                         # the firewall's view of the switch
    conn.commit()

    def edges():
        return [e for e in topology.build(conn, "lldp")["edges"]]

    def ghosts():
        return sorted(n["id"] for n in topology.build(conn)["nodes"] if n["ghost"])

    def set_on(chassis, name):
        conn.commit()   # the API writes through its own connection; an open write here would lock it
        r = client.put("/api/settings/lldp-matching", json={"chassis": chassis, "name": name})
        need(r.status_code == 200, "PUT lldp-matching -> %s" % r.status_code, p)

    # Default: off, nothing changes (constraints 3 and 13).
    cfg.LLDP_MATCH_CHASSIS = cfg.LLDP_MATCH_NAME = False
    need(topology.lldp_matching(conn)["chassis"] is False and topology.lldp_matching(conn)["name"] is False, "matching must be off by default", p)
    need(ghosts() == ["ghost:lldp:lab-fw-1"] and len(edges()) == 2, "off: the unknown neighbor must stay a ghost: %r %d" % (ghosts(), len(edges())), p)

    # Chassis on: one cable, two reports, no ghost.
    set_on(True, False)
    e = edges()
    need(not ghosts() and len(e) == 1 and len(e[0]["details"]) == 2, "chassis on: one edge with two reports and no ghost: %r %r" % (ghosts(), e), p)
    need({d["matched_by"] for d in e[0]["details"]} == {"chassis", None}, "the report must say it was matched by chassis: %r" % e[0]["details"], p)
    need(topology.lldp_neighbors(conn, sw)[0]["remote_device_id"] == fw, "/api/lldp-neighbors disagrees with the graph", p)

    # Name only (chassis off): same result, other label. Name on its own must not need a MAC.
    conn.execute("UPDATE devices SET mgmt_mac = NULL")
    set_on(False, True)
    e = edges()
    need(not ghosts() and len(e) == 1 and {d["matched_by"] for d in e[0]["details"]} == {"name", None}, "name on: matched by name: %r %r" % (ghosts(), e), p)
    set_on(True, False)
    need(ghosts() == ["ghost:lldp:lab-fw-1"], "chassis on with no MAC on file must not match by name: %r" % ghosts(), p)
    set_on(False, False)
    need(ghosts() == ["ghost:lldp:lab-fw-1"], "both switched off again: the ghost must return", p)

    # The domain suffix and the case of a name do not matter, in both directions.
    _put_lldp(conn, sw, "Gi0/9", "CSR-1", "Gi1")
    _put_lldp(conn, sw, "Gi0/10", "csr-1.LAB.local", "Gi2")
    conn.commit()
    set_on(False, True)
    need(len([x for x in edges() if x["to"] == "dev:%d" % csr]) == 2, "CSR-1 and csr-1.LAB.local must both find csr-1.lab.local", p)

    # Ambiguous: two devices with one name or one MAC stay ghosts.
    dup = add_device(conn, "192.0.2.4", "csr-1")
    need("ghost:lldp:CSR-1" in ghosts(), "a name two devices answer to must stay a ghost: %r" % ghosts(), p)
    conn.execute("DELETE FROM devices WHERE id = ?", (dup,))
    conn.execute("UPDATE devices SET mgmt_mac = '02-00-00-00-00-09' WHERE id IN (?, ?)", (fw, sw))
    conn.commit()
    set_on(True, False)
    need("ghost:lldp:lab-fw-1" in ghosts(), "a MAC two devices hold must stay a ghost: %r" % ghosts(), p)
    conn.execute("UPDATE devices SET mgmt_mac = NULL WHERE id = ?", (sw,))

    # Never to itself; the stored match and the IP match win.
    _put_lldp(conn, fw, "ethernet1/5", "lab-fw-1", "x", chassis="0200.0000.0009")
    conn.commit()
    set_on(True, True)
    need(all(x["from"] != x["to"] for x in edges()), "a neighbor that is the device itself became a self-loop", p)
    need(topology.resolve_lldp({"owners": {}, "macs": {"020000000009": fw}, "names": None}, sw, csr, None, "0200.0000.0009", None) == (csr, None),
         "the poller's stored match must win over a chassis match", p)
    need(topology.resolve_lldp({"owners": {"10.0.0.9": csr}, "macs": None, "names": {"lab-fw-1": fw}}, sw, None, "10.0.0.9", None, "lab-fw-1") == (csr, None),
         "an interface IP match must win over a name match", p)

    # Formats, and nothing written as an identity.
    for t in ("02:00:00:00:00:09", "0200.0000.0009", "02-00-00-00-00-09", "020000000009"):
        need(topology.norm_mac(t) == "020000000009", "norm_mac(%r) = %r" % (t, topology.norm_mac(t)), p)
    need(topology.norm_mac("sw1") is None and topology.norm_mac("0200.0000") is None and topology.norm_mac(None) is None, "norm_mac must refuse what is not a MAC", p)
    n = conn.execute("SELECT COUNT(*) FROM device_aliases WHERE lower(value) LIKE '%0009%' OR lower(value) LIKE '%lab-fw-1%'").fetchone()[0]
    need(n == 0, "a matched MAC or name was stored as an identity alias (%d)" % n, p)

    # Settings API: partial update, bad body, env fallback.
    set_on(True, True)
    client.put("/api/settings/lldp-matching", json={"name": False})
    got = client.get("/api/settings/lldp-matching").get_json()
    need(got["chassis"] is True and got["name"] is False and got["source"] == {"chassis": "settings", "name": "settings"}, "partial PUT: %r" % got, p)
    need(client.put("/api/settings/lldp-matching", json={"chassis": "yes"}).status_code == 400, "a non-boolean value must be refused", p)
    need(client.put("/api/settings/lldp-matching", json={}).status_code == 400, "an empty body must be refused", p)
    conn.execute("DELETE FROM settings WHERE key LIKE 'lldp_match_%'")
    conn.commit()
    cfg.LLDP_MATCH_NAME = True
    got = topology.lldp_matching(conn)
    need(got["name"] is True and got["chassis"] is False and got["source"]["name"] == "env", "env default not used when no Settings row: %r" % got, p)
    cfg.LLDP_MATCH_NAME = False
    conn.close()
    return p



# ---- templates, config backups, drift, SNMP, error history ----


@check("R43", "template rendering: StrictUndefined and sandboxed")
def _():
    p = []
    import jinja2
    import jinja2.sandbox
    app_modules()
    from app import rendering as r
    need(isinstance(r._ENV, jinja2.sandbox.SandboxedEnvironment), "environment is not a SandboxedEnvironment", p)
    need(r._ENV.undefined is jinja2.StrictUndefined, "undefined is not StrictUndefined", p)
    for src, what in (("{{ vars.nope }}", "unset variable"),
                      ("{{ cycler.__init__.__globals__ }}", "sandbox escape")):
        try:
            out = r.render(src, {"vars": {}})
            p.append("%s rendered instead of raising: %r" % (what, out[:60]))
        except r.RenderError:
            pass
    return p


@check("R44", "GET /configs/<key>.cfg stays unauthenticated, also with TOPO_AUTH_TOKEN set (a device cannot send a token); the API still needs it")
def _():
    p = []
    m, conn = fresh_db()
    did = add_device(conn, "192.0.2.1")
    key = conn.execute("SELECT key FROM devices WHERE id = ?", (did,)).fetchone()["key"]
    conn.execute("INSERT INTO templates (name, body, updated_at) VALUES ('t', 'hostname {{ device.hostname }}', ?)",
                 (m["db"].sqlite_now(),))
    conn.execute("UPDATE devices SET template_name = 't' WHERE id = ?", (did,))
    conn.commit()
    conn.close()
    client = m["appmod"].app.test_client()
    resp = client.get("/configs/%s.cfg" % key)
    need(resp.status_code == 200 and b"hostname rtr" in resp.data,
         "pull returned %s %r" % (resp.status_code, resp.data[:60]), p)
    need(client.get("/configs/nope.cfg").status_code == 404, "unknown key should be 404, not an auth error", p)
    need(client.get("/configs/").status_code == 200, "/configs/ index should be open", p)
    config = m["config"]
    old, config.AUTH_TOKEN = config.AUTH_TOKEN, "s3cret-token"
    try:
        resp = client.get("/configs/%s.cfg" % key)
        need(resp.status_code == 200 and b"hostname rtr" in resp.data,
             "with an access token set, the pull returned %s" % resp.status_code, p)
        need(client.get("/api/templates").status_code == 401, "with an access token set, /api/templates must need it", p)
        need(client.get("/api/devices/%d/configs" % did).status_code == 401, "with an access token set, the config backups must need it", p)
        need(client.get("/templates").status_code == 302, "with an access token set, the templates page must redirect to /login", p)
    finally:
        config.AUTH_TOKEN = old
    return p


RUNNING = """Building configuration...

Current configuration : 1234 bytes
!
! Last configuration change at 10:00:00 UTC Mon Oct 5 2026
version 17.3
hostname r1
enable secret 9 $9$abc$def
username bob password 0 hunter2
snmp-server community lab123 RO
ntp clock-period 123456
end
"""


@check("R45", "running-config backup: only complete configs, stored on change only, secrets masked")
def _():
    p = []
    m, conn = fresh_db()
    ios, ssh = m["ios"], m["ssh"]
    from app import rendering
    need(ios.parse_running_config("% Invalid input detected at '^' marker.") == "", "error text accepted as a config", p)
    need(ios.parse_running_config(RUNNING.replace("end\n", "")) == "", "truncated config (no 'end') accepted", p)
    a = ios.parse_running_config(RUNNING)
    b = ios.parse_running_config(RUNNING.replace("10:00:00", "11:11:11").replace("123456", "999"))
    need(a and a == b, "volatile lines (last change / clock-period) make identical configs differ", p)
    did = add_device(conn, "192.0.2.1")
    ssh.apply_result(conn, did, "config", a)
    ssh.apply_result(conn, did, "config", b)
    conn.commit()
    n = conn.execute("SELECT count(*) FROM config_versions").fetchone()[0]
    need(n == 1, "same config stored %d times" % n, p)
    masked = rendering.redact_secrets(a)
    for leak in ("$9$abc", "hunter2", "lab123"):
        need(leak not in masked, "secret %r survives redact_secrets" % leak, p)
    # Found leaking on a real router's config (the isakmp pre-shared key came back unmasked).
    more = rendering.redact_secrets(
        "crypto isakmp key s3cretpsk address 198.51.100.7\n"
        "ntp authentication-key 1 md5 ntpk3y\n"
        "standby 1 authentication md5 key-string hsrpk3y\n"
        " description crypto isakmp key is a topic\n")
    for leak in ("s3cretpsk", "ntpk3y", "hsrpk3y"):
        need(leak not in more, "secret %r survives redact_secrets" % leak, p)
    need(" description crypto isakmp key is a topic" in more, "redact_secrets masked a description line", p)
    conn.close()
    resp = m["appmod"].app.test_client().get("/api/devices/%d/configs/1" % did)
    need(resp.status_code == 200 and b"hunter2" not in resp.data, "API returns an unmasked secret by default", p)
    # The Backups page: the list, and a search that can neither find nor show a secret.
    client = m["appmod"].app.test_client()
    listed = client.get("/api/backups").get_json()
    need([(x["device_id"], x["versions"]) for x in listed] == [(did, 1)] and "body" not in listed[0], "GET /api/backups: %r" % listed, p)
    word = a.split()[0]

    def found(**q):
        return client.get("/api/backups/search", query_string=q).get_json()["devices"]
    hit = found(q=word)
    need(len(hit) == 1 and hit[0]["count"] >= 1, "search for %r found %r" % (word, hit), p)
    need(found(q=word, invert="1") == [], "invert must drop a device that has the line", p)
    for leak in ("$9$abc", "hunter2", "lab123"):
        need(found(q=leak) == [], "a secret can be searched for: %r" % leak, p)
    everything = client.get("/api/backups/search", query_string={"q": ".", "regex": "1"}).get_data(as_text=True)
    need(not [x for x in ("$9$abc", "hunter2", "lab123") if x in everything], "the search returns an unmasked secret", p)
    need(client.get("/api/backups/search").status_code == 400
         and client.get("/api/backups/search", query_string={"q": "(", "regex": "1"}).status_code == 400, "a bad search must be a 400", p)
    return p


@check("R48", "SNMP collector: parses real snmpd output, refuses v3, bad hosts, missing tools")
def _():
    p = []
    app_modules()
    from app.collectors import snmp
    walks = {c: {} for c in (snmp.IF_DESCR, snmp.IF_MTU, snmp.IF_SPEED, snmp.IF_ADMIN, snmp.IF_OPER,
                             snmp.IF_IN_ERRORS, snmp.IF_ALIAS, snmp.IP_IFINDEX, snmp.IP_MASK)}
    for col, f in ((snmp.IF_DESCR, "snmp_ifDescr.txt"), (snmp.IF_ADMIN, "snmp_ifAdminStatus.txt"),
                   (snmp.IF_OPER, "snmp_ifOperStatus.txt"), (snmp.IP_IFINDEX, "snmp_ipAdEntIfIndex.txt"),
                   (snmp.IP_MASK, "snmp_ipAdEntNetMask.txt")):
        walks[col] = snmp.parse_pairs(sample(f))
    rows = {r["name"]: r for r in snmp.parse_interfaces(walks)}
    need(set(rows) == {"lo", "eth0"}, "interfaces parsed: %r" % sorted(rows), p)
    if "lo" in rows:
        need((rows["lo"]["ip"], rows["lo"]["prefix_len"], rows["lo"]["oper_status"]) == ("127.0.0.1", 8, "up"), "lo row: %r" % rows["lo"], p)
    v = snmp.parse_version(snmp.parse_pairs(sample("snmp_sys.txt")))
    need((v["hostname_hint"], v["os_version"]) == ("lab-snmp-1", "15.4(1)S2"), "version: %r" % v, p)

    def errors(device, creds):
        return [e for (_t, ok, _o, e, _p) in snmp.run_tasks(device, creds) if not ok]
    need(all("not supported" in e for e in errors({"mgmt_ip": "192.0.2.1"}, {"snmp_version": "3"})), "v3 must fail with a clear message", p)
    need(all("not an IP" in e for e in errors({"mgmt_ip": "192.0.2.1; id"}, {"snmp_version": "2c"})), "a non-IP host reached the subprocess", p)
    real = snmp.subprocess.run

    def missing(*a, **k):
        raise FileNotFoundError()
    snmp.subprocess.run = missing
    try:
        errs = errors({"mgmt_ip": "192.0.2.1"}, {"snmp_version": "2c", "snmp_community": "x"})
    finally:
        snmp.subprocess.run = real
    need(errs and all("net-snmp-tools" in e for e in errs), "missing snmpwalk should name the apk package: %r" % errs, p)
    return p


@check("R49", "drift check: containment by parent chain, secrets skipped, statuses, events only on a change")
def _():
    p = []
    m, conn = fresh_db()
    from app import drift
    ssh = m["ssh"]
    run = ("version 17.3\nhostname r1\nenable secret 9 $9$abc\n!\ninterface GigabitEthernet1\n"
           " ip address 10.0.0.1 255.255.255.0\n no shutdown\n!\nrouter bgp 65000\n"
           " neighbor 10.0.0.2 remote-as 65001\n address-family ipv4\n  neighbor 10.0.0.2 activate\n"
           " exit-address-family\nend\n")
    tpl = ("hostname r1\nenable secret {{ vars.x }}\n\ninterface GigabitEthernet1\n    ip address 10.0.0.1 255.255.255.0\n"
           "exit\nrouter bgp 65000\n  neighbor 10.0.0.2 remote-as 65001\n  address-family ipv4\n"
           "      neighbor 10.0.0.2 activate\n")
    miss, skipped = drift.compare(tpl, run)
    need(miss == [] and skipped == 1, "matching config reported %r (skipped %r)" % (miss, skipped), p)
    miss, _ = drift.compare(tpl.replace("65001", "65002").replace("10.0.0.1 255", "10.0.0.9 255"), run)
    need({x["line"] for x in miss} == {"ip address 10.0.0.9 255.255.255.0", "neighbor 10.0.0.2 remote-as 65002"},
         "changed values: %r" % miss, p)
    # the same line under a different parent is NOT a match
    miss, _ = drift.compare("interface GigabitEthernet2\n ip address 10.0.0.1 255.255.255.0\n", run)
    need(len(miss) == 2, "a line under the wrong interface counted as present: %r" % miss, p)
    need(drift.compare(tpl, run + "interface Loopback9\n description extra\n")[0] == [], "extra running lines must not be drift", p)
    # `no X` in a template: met when X is absent (a default is never printed); drift when X is present
    nos = "interface GigabitEthernet1\n no shutdown\nno ip http server\n"
    bare = run.replace(" no shutdown\n", "")                    # IOS prints nothing for an enabled interface
    need(drift.compare(nos, bare)[0] == [], "`no shutdown` must be met by the line being absent: %r" % drift.compare(nos, bare)[0], p)
    shut = run.replace(" no shutdown\n", " shutdown\n") + "ip http server\n"
    need({x["line"] for x in drift.compare(nos, shut)[0]} == {"no shutdown", "no ip http server"},
         "`no X` with X present must be drift: %r" % drift.compare(nos, shut)[0], p)

    did = add_device(conn, "192.0.2.1", "r1")
    need(drift.evaluate(conn, did)["status"] == "no_template", "no template -> %r" % drift.evaluate(conn, did)["status"], p)
    conn.execute("INSERT INTO templates (name, body, updated_at) VALUES ('t', ?, ?)", (tpl, m["db"].sqlite_now()))
    conn.execute("UPDATE devices SET template_name = 't' WHERE id = ?", (did,))
    need(drift.evaluate(conn, did)["status"] == "no_backup", "no backup -> %r" % drift.evaluate(conn, did)["status"], p)
    conn.execute("INSERT INTO config_versions (device_id, sha256, body, captured_at) VALUES (?, 'x', ?, ?)",
                 (did, run, m["db"].sqlite_now()))
    need(drift.evaluate(conn, did)["status"] == "render_error", "an unset template variable must be a render_error", p)
    conn.execute("INSERT INTO template_vars (device_id, key, value) VALUES (?, 'x', 'whatever')", (did,))
    need(drift.evaluate(conn, did)["status"] == "compliant", "compliant expected: %r" % drift.evaluate(conn, did), p)

    def kinds():
        return [r["kind"] for r in conn.execute("SELECT kind FROM events WHERE kind LIKE 'config_%' AND kind != 'config_changed' ORDER BY id")]
    drift.refresh(conn, did)                                    # baseline
    need(kinds() == [], "baseline evaluation emitted %r" % kinds(), p)
    drifted = run.replace("10.0.0.1 255", "10.0.0.7 255")
    ssh.apply_result(conn, did, "config", drifted)              # a poll sees a changed config
    need(kinds() == ["config_drift"], "compliant -> drifted emitted %r" % kinds(), p)
    ssh.apply_result(conn, did, "config", drifted)
    need(kinds() == ["config_drift"], "an unchanged drifted config emitted again: %r" % kinds(), p)
    ssh.apply_result(conn, did, "config", run)
    need(kinds() == ["config_drift", "config_compliant"], "drifted -> compliant emitted %r" % kinds(), p)
    conn.commit()
    conn.close()
    # saving the template re-evaluates the devices that use it
    client = m["appmod"].app.test_client()
    client.put("/api/templates/t", json={"body": tpl + "banner motd ^hello^\n"})
    status = client.get("/api/devices").get_json()[0]["drift_status"]
    need(status == "drifted", "template save did not refresh drift_status (%r)" % status, p)
    need(client.get("/api/devices/%d/drift" % did).get_json()["status"] == "drifted", "drift API", p)
    return p


@check("R50", "interface error history: sampled on change, resets ignored, 24h growth in the API")
def _():
    p = []
    m, conn = fresh_db()
    ssh = m["ssh"]
    need(ssh.growth([{"x": v} for v in (10, 15, 3, 8)], "x") == 10, "growth() should ignore a counter reset", p)
    did = add_device(conn, "192.0.2.1")

    def intf(crc):
        return [dict(name="Gi1", description="", ip=None, prefix_len=None, network=None, admin_status="up",
                     oper_status="up", speed=None, duplex=None, input_errors=crc, crc_errors=crc, mtu=1500)]

    def samples():
        return conn.execute("SELECT COUNT(*) FROM interface_stats").fetchone()[0]
    ssh.apply_result(conn, did, "interfaces", intf(5))
    ssh.apply_result(conn, did, "interfaces", intf(5))
    need(samples() == 1, "unchanged counters stored %d samples, expected 1" % samples(), p)
    ssh.apply_result(conn, did, "interfaces", intf(9))
    need(samples() == 2, "changed counters not sampled (%d)" % samples(), p)
    conn.commit()
    conn.close()
    c = m["appmod"].app.test_client()
    row = c.get("/api/devices/%d/interfaces" % did).get_json()[0]
    need(row["crc_errors_24h"] == 4, "crc_errors_24h = %r, expected 4" % row["crc_errors_24h"], p)
    hist = c.get("/api/devices/%d/interface-stats?name=Gi1" % did).get_json()
    need([h["crc_errors"] for h in hist] == [5, 9], "history: %r" % hist, p)
    return p


@check("R51", "an existing database upgrades in place: the oldest schema in git gets every table and column, keeps its rows, and init_db twice is harmless")
def _():
    p = []
    if not shutil.which("git"):
        raise Skip("git not found")
    first = subprocess.run(["git", "log", "--diff-filter=A", "--format=%H", "--", "topo/app/db.py"],
                           capture_output=True, text=True).stdout.split()
    if not first:
        raise Skip("no git history for topo/app/db.py")
    old = subprocess.run(["git", "show", first[-1] + ":topo/app/db.py"], capture_output=True, text=True).stdout
    m = re.search(r'executescript\("""(.*?)"""\)', old, re.S)
    need(m is not None, "cannot find the CREATE script in the oldest db.py (%s)" % first[-1][:7], p)
    if not m:
        return p
    mods, fresh = fresh_db()                       # the schema the current code makes
    def schema(c):
        out = {}
        for (t,) in c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"):
            out[t] = {r[1] for r in c.execute("PRAGMA table_info(%s)" % t)}
        return out
    want = schema(fresh)
    fresh.close()
    path = os.path.join(TMP, "upgrade.db")
    old_db = sqlite3.connect(path)
    old_db.executescript(m.group(1))
    old_db.execute("INSERT INTO devices (key, hostname, mgmt_ip, first_seen, last_seen) VALUES ('mgmt:192.0.2.1', 'old-rtr', '192.0.2.1', '2000-01-01 00:00:00', '2000-01-01 00:00:00')")
    old_db.commit()
    old_db.close()
    mods["config"].DB_PATH = path
    mods["db"].init_db()
    mods["db"].init_db()                           # twice: must be harmless
    c = mods["db"].connect()
    have = schema(c)
    for t, cols in sorted(want.items()):
        need(t in have, "table %s missing after the upgrade" % t, p)
        if t in have:
            need(cols <= have[t], "%s: columns missing after the upgrade: %s" % (t, sorted(cols - have[t])), p)
    row = c.execute("SELECT hostname FROM devices WHERE key='mgmt:192.0.2.1'").fetchone()
    need(row is not None and row[0] == "old-rtr", "the device row did not survive the upgrade", p)
    c.close()
    return p


@check("R52", "interface traffic: real-format byte counters and rates parse, a counter reset gives no rate, rates reach the API")
def _():
    p = []
    m, conn = fresh_db()
    ios, ssh = m["ios"], m["ssh"]
    rows = {r["name"]: r for r in ios.parse_interfaces(read(SAMPLES + "ios_interfaces_counters.txt"))}
    g1, g2 = rows.get("GigabitEthernet1"), rows.get("GigabitEthernet2")
    need(g1 is not None and (g1["in_bps"], g1["out_bps"], g1["in_bytes"], g1["out_bytes"]) == (2000, 0, 309403139, 228680377),
         "GigabitEthernet1 counters: %r" % (((g1 or {}).get("in_bps"), (g1 or {}).get("in_bytes")),), p)
    need(g2 is not None and (g2["in_bps"], g2["out_bps"]) == (58000, 10000), "the '30 second ... rate' lines did not parse", p)
    # rates(): bits per second between samples; a counter that went down (reload, clear counters) gives None, never a negative.
    smp = [{"at": "2026-01-01 00:00:00", "in_bytes": 1000, "out_bytes": 500},
           {"at": "2026-01-01 00:00:10", "in_bytes": 2250, "out_bytes": 500},
           {"at": "2026-01-01 00:00:20", "in_bytes": 100, "out_bytes": 1750}]
    r = ssh.rates(smp)
    need([(x[1], x[2]) for x in r] == [(1000, 0), (None, 1000)], "rates(): %r" % r, p)
    # The apply step stores the device's own rate and a byte sample; an unchanged sample within the hour adds nothing.
    did = add_device(conn, "192.0.2.1")
    one = [dict(g1, name="Gi1")]
    ssh.apply_result(conn, did, "interfaces", one)
    ssh.apply_result(conn, did, "interfaces", one)
    n = conn.execute("SELECT COUNT(*) FROM interface_stats WHERE in_bytes IS NOT NULL").fetchone()[0]
    need(n == 1, "byte samples after two identical polls: %d, expected 1" % n, p)
    conn.execute("DELETE FROM interface_stats")
    for ago, b in (("-10 minutes", 1000000), ("-5 minutes", 1300000)):
        conn.execute("INSERT INTO interface_stats (device_id, name, at, in_bytes, out_bytes) "
                     "VALUES (?, 'Gi1', datetime('now', ?), ?, 0)", (did, ago, b))
    conn.commit()
    conn.close()
    c = m["appmod"].app.test_client()
    hist = c.get("/api/devices/%d/interface-stats?name=Gi1" % did).get_json()
    need(len(hist) == 2 and hist[0]["in_bps"] is None and hist[1]["in_bps"] == 8000,
         "interface-stats rates: %r" % [(h.get("in_bps"), h.get("out_bps")) for h in hist], p)
    row = c.get("/api/devices/%d/interfaces" % did).get_json()[0]
    need(row.get("in_bps") == 2000, "/interfaces in_bps = %r, expected 2000" % row.get("in_bps"), p)
    return p


@check("R53", "database backup and restore: POST only, stored names only, a bad file changes nothing, the current database is saved first, topo.env export has no secrets")
def _():
    p = []
    m, conn = fresh_db()
    from app import backup
    add_device(conn, "192.0.2.1", hostname="before")
    conn.close()
    c = m["appmod"].app.test_client()
    need(c.get("/api/backup/download").status_code == 405, "GET /api/backup/download must not serve the database", p)
    r = c.post("/api/backup/download", json={})
    need(r.status_code == 200 and r.data[:15] == b"SQLite format 3", "POST /api/backup/download did not return a database", p)
    good = os.path.join(TMP, "r53-good.db")
    with open(good, "wb") as f:
        f.write(r.data)
    r.close()
    for bad_name in ("../t1.db", "/etc/passwd", "topo.db", "x"):
        need(backup.path_of(bad_name) is None, "path_of accepted %r" % bad_name, p)
        need(c.post("/api/backup/download", json={"name": bad_name}).status_code == 404, "download of %r was not refused" % bad_name, p)
    files = c.get("/api/backup").get_json()["files"]
    need(files and all(set(f) == {"name", "size", "modified"} and "/" not in f["name"] and "\\" not in f["name"] for f in files),
         "/api/backup lists more than bare names: %r" % files[:1], p)
    conn = m["db"].connect()
    conn.execute("UPDATE devices SET hostname = 'after'")
    conn.commit()
    conn.close()
    import io
    notdb = c.post("/api/backup/restore", data={"file": (io.BytesIO(b"not a database at all" * 10), "x.db")},
                   content_type="multipart/form-data")
    need(notdb.status_code == 400, "a file that is not a database was not refused (%d)" % notdb.status_code, p)
    other = os.path.join(TMP, "r53-other.db")
    o = __import__("sqlite3").connect(other)
    o.execute("CREATE TABLE something (x)")
    o.commit()
    o.close()
    with open(other, "rb") as f:
        wrong = c.post("/api/backup/restore", data={"file": (io.BytesIO(f.read()), "o.db")}, content_type="multipart/form-data")
    need(wrong.status_code == 400, "a database without a devices table was not refused", p)
    conn = m["db"].connect()
    need(conn.execute("SELECT hostname FROM devices").fetchone()[0] == "after", "a refused restore changed the live data", p)
    conn.execute("UPDATE devices SET poll_state = 'running'")
    conn.commit()
    conn.close()
    with open(good, "rb") as f:
        busy = c.post("/api/backup/restore", data={"file": (io.BytesIO(f.read()), "g.db")}, content_type="multipart/form-data")
    need(busy.status_code == 400, "a restore while a poll runs was not refused (%d)" % busy.status_code, p)
    conn = m["db"].connect()
    need(conn.execute("SELECT hostname FROM devices").fetchone()[0] == "after", "a restore during a poll changed the live data", p)
    conn.execute("UPDATE devices SET poll_state = 'idle'")
    conn.commit()
    conn.close()
    with open(good, "rb") as f:
        ok = c.post("/api/backup/restore", data={"file": (io.BytesIO(f.read()), "g.db")}, content_type="multipart/form-data")
    res = ok.get_json() or {}
    need(ok.status_code == 200 and res.get("devices") == 1, "restore of a good backup failed: %r" % res, p)
    conn = m["db"].connect()
    need(conn.execute("SELECT hostname FROM devices").fetchone()[0] == "before", "the restore did not bring the backup's data back", p)
    conn.close()
    need(str(res.get("saved_as", "")).startswith("topo-pre-restore-") and backup.path_of(res.get("saved_as", "")),
         "the database before the restore was not saved", p)
    saved = backup.path_of(res.get("saved_as", "")) or good
    jm = __import__("sqlite3").connect(saved)
    mode = jm.execute("PRAGMA journal_mode").fetchone()[0]
    jm.close()
    need(mode == "delete", "a backup file is in %s mode: opening it later leaves -wal/-shm files beside it" % mode, p)
    left = [f for f in os.listdir(backup.backup_dir()) if not backup.NAME_RE.match(f)]
    need(not left, "the backups folder holds leftovers after a restore: %r" % left, p)
    keep = {k: os.environ.get(k) for k in ("TOPO_AUTH_TOKEN", "TOPO_SNMP_COMMUNITY", "TOPO_SSH_PASSWORD", "TOPO_PORT")}
    os.environ.update(TOPO_AUTH_TOKEN="r53-token-value", TOPO_SNMP_COMMUNITY="r53-snmp-value",
                      TOPO_SSH_PASSWORD="r53-ssh-value", TOPO_PORT="8099")
    try:
        text = c.get("/api/backup/env").get_data(as_text=True)
    finally:
        for k, v in keep.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    need("r53-" not in text, "the topo.env export holds a secret value", p)
    need("TOPO_PORT=8099" in text, "the topo.env export lost a plain setting", p)
    sh = read("topo/scripts/topo-db.sh")
    need("pre-restore" in sh and "quick_check" in sh and ".backup" in sh, "topo-db.sh must check the file and save the current database before a restore", p)
    need("topo-db.sh" in read("topo/build-topo.sh"), "build-topo.sh does not install topo-db.sh", p)
    need("backups/" in read(".gitignore"), ".gitignore must keep backups (they hold credentials) out of git", p)
    return p


@check("R54", "Find and Test login only read: no row, alias, event or poll state changes; Find never stores an alias")
def _():
    p = []
    m, conn = fresh_db()
    a = add_device(conn, "192.0.2.1", hostname="rtr-a")
    b = add_device(conn, "192.0.2.2", hostname="rtr-b")
    _put_iface(conn, a, "Gi2", "198.51.100.1")
    _put_iface(conn, b, "Gi2", "198.51.100.2")
    conn.execute("INSERT INTO routes (device_id, vrf, kind, prefix, protocol, next_hop, interface, last_seen) VALUES "
                 "(?, 'default', 'rib', '203.0.113.0/24', 'static', '198.51.100.2', '', '2026-01-01 00:00:00')", (a,))
    conn.execute("UPDATE interfaces SET prefix_len = 24, network = '198.51.100.0/24', mac = '0011.2233.4455' WHERE device_id = ?", (a,))
    conn.execute("INSERT INTO mac_table (device_id, vlan, mac, port, last_seen) VALUES (?, '10', '0011.2233.4455', 'Gi0/7', ?)",
                 (b, m["db"].sqlite_now()))
    conn.commit()

    def snapshot():
        tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'")]
        rows = {t: conn.execute("SELECT COUNT(*) FROM " + t).fetchone()[0] for t in tables}
        rows["devices"] = [tuple(r) for r in conn.execute("SELECT id, poll_state, next_poll_at, fail_count, last_poll_ok FROM devices")]
        return rows
    before = snapshot()
    c = m["appmod"].app.test_client()
    from app import find
    need(find.classify("00:11:22:33:44:55") == ("mac", "001122334455") and find.classify("0011.2233.4455")[0] == "mac",
         "MAC formats are not read as a MAC", p)
    need(find.classify("123456789012")[0] == "text", "12 digits must not be read as a MAC", p)
    ip = c.get("/api/find?q=198.51.100.1").get_json()
    keys = {s["key"]: s for s in ip.get("sections", [])}
    need(ip.get("kind") == "ip" and "owner" in keys and keys["owner"]["rows"][0]["device_id"] == a,
         "Find did not name the interface that holds the address: %r" % list(keys), p)
    mac = c.get("/api/find?q=00-11-22-33-44-55").get_json()
    mkeys = {s["key"]: s for s in mac.get("sections", [])}
    need("learned" in mkeys and mkeys["learned"]["rows"][0]["port"] == "Gi0/7", "Find did not show the switch port that learned the MAC", p)
    need(c.get("/api/find?q=").status_code == 400, "an empty query must be a 400", p)
    c.get("/api/find?q=rtr")
    c.get("/api/find?q=198.51.100.0/24")
    # Route lookup follows stored routes to the device that holds the next hop, and only reads.
    rl = c.get("/api/route-lookup?device_id=%d&ip=203.0.113.9" % a).get_json() or {}
    paths = rl.get("paths") or [{}]
    hops = paths[0].get("hops", [])
    need([h.get("device") for h in hops] == ["rtr-a", "rtr-b"] and paths[0].get("result") == "no route",
         "route lookup must go from the static route to the next hop's device and stop where it has no route: %r" % rl, p)
    need(c.get("/api/route-lookup?device_id=%d&ip=nope" % a).status_code == 400, "a bad address must be a 400", p)
    # Test login: the collector is replaced by a fake that answers the version task; nothing may be stored.
    ssh = m["ssh"]
    real = ssh.run_tasks
    asked = []

    def fake(device, creds, tasks=None):
        asked.append(tasks)
        yield "version", True, "Cisco IOS XE Software", None, {"model": "CSR1000V", "os_version": "17.3", "serial": "X1"}
        yield "interfaces", True, "", None, []
    ssh.run_tasks = fake
    try:
        t = c.post("/api/devices/%d/credentials/test" % a).get_json()
    finally:
        ssh.run_tasks = real
    need(t.get("ok") is True and t.get("found", {}).get("model") == "CSR1000V", "Test login answer: %r" % t, p)
    need(asked == [("version",)], "Test login must ask only the version task, asked %r" % asked, p)
    need(snapshot() == before, "Find or Test login changed the database", p)
    conn.execute("UPDATE devices SET role = 'node' WHERE id = ?", (b,))
    conn.commit()
    need(c.post("/api/devices/%d/credentials/test" % b).status_code == 400, "a role=node device must not be logged in to", p)
    need(c.get("/api/devices/%d/credentials/test" % a).status_code == 405, "Test login must be a POST", p)
    conn.close()
    return p


# ---- failed-poll reasons, managed nodes, IPAM ------------------------

@check("R55", "a failed poll says why: plain one-line reasons per cause, no secret in any of them, the event and devices.last_poll_error carry the reason, one event per failure, success clears it")
def _():
    p = []
    m, conn = fresh_db()
    app_modules()
    from app import pollerr
    from app.collectors import snmp
    import socket
    import requests
    from netmiko.exceptions import NetmikoAuthenticationException, NetmikoTimeoutException, ReadTimeout
    secret = "Sup3rS3cret!"

    def chained(outer, inner):
        try:
            try:
                raise inner
            except Exception:
                raise outer
        except Exception as e:
            return e
    cases = {
        "login": NetmikoAuthenticationException("Authentication failed for user admin password " + secret),
        "refused": chained(NetmikoTimeoutException("TCP connection to device failed.\n\nCommon causes ..."), ConnectionRefusedError(111, "refused")),
        "timeout": chained(NetmikoTimeoutException("TCP connection to device failed."), socket.timeout("timed out")),
        "dns": chained(NetmikoTimeoutException("DNS failure"), socket.gaierror(-2, "Name or service not known")),
        "command": ReadTimeout("Pattern not detected: '#' in output"),
        "negotiate": NetmikoTimeoutException("A paramiko SSHException occurred during connection creation:\n\nIncompatible ssh peer (no acceptable kex algorithm)"),
        "enable": ValueError("Failed to enter enable mode. Please ensure you pass the 'secret' argument"),
        "https": requests.exceptions.ConnectionError("x"),
        "snmp": snmp.SnmpError("Timeout: No Response from 192.0.2.1"),
    }
    texts = {}
    for name, exc in cases.items():
        via = "https" if name == "https" else "snmp" if name == "snmp" else "ssh"
        t = pollerr.explain(exc, via, "lldp", 15)
        texts[name] = t
        need(len(t.splitlines()) == 1 and 0 < len(t) < 300, "%s: not one short line: %r" % (name, t), p)
        need(secret not in t, "%s: the message carries a secret" % name, p)
    need(len(set(texts.values())) == len(texts), "two different causes gave the same text: %r" % texts, p)
    need("rejected" in texts["login"] and "refused" in texts["refused"] and "no answer" in texts["timeout"]
         and "resolve" in texts["dns"] and "lldp" in texts["command"] and "connection" not in texts["command"].lower()
         and "negotiation" in texts["negotiate"] and "enable" in texts["enable"], "reasons do not name their cause: %r" % texts, p)

    did = add_device(conn, "192.0.2.1", "rtr-x")
    poller = m["poller"]
    conn.execute("INSERT INTO poll_history (device_id, transport, task, ok, started_at, received_at) VALUES (?, 'ssh', 'version', 1, '', '')", (did,))
    conn.commit()
    poller._finish(conn, did, False, {"version": texts["timeout"], "lldp": texts["timeout"]})
    ev = conn.execute("SELECT subject, detail FROM events WHERE kind = 'device_unreachable'").fetchall()
    need(len(ev) == 1 and "no answer" in ev[0]["subject"] and "no answer" in ev[0]["detail"], "unreachable event lacks the reason: %r" % [tuple(r) for r in ev], p)
    poller._finish(conn, did, False, {"version": texts["login"]})
    need(conn.execute("SELECT COUNT(*) FROM events WHERE kind = 'device_unreachable'").fetchone()[0] == 1, "a second failure wrote a second event", p)
    last = conn.execute("SELECT last_poll_error FROM devices WHERE id = ?", (did,)).fetchone()[0]
    need("rejected" in last, "last_poll_error was not updated by the second failure: %r" % last, p)
    poller._finish(conn, did, True, {})
    need(conn.execute("SELECT last_poll_error FROM devices WHERE id = ?", (did,)).fetchone()[0] == "", "a good poll did not clear last_poll_error", p)
    conn.close()
    return p


@check("R56", "a Confetti Traffic node is managed from its hub, read-only: four tasks parsed from the hub's answers, a silent node or an unreachable hub fails and deletes nothing, GET only, one fetch per round")
def _():
    p = []
    m, conn = fresh_db()
    app_modules()
    from app.collectors import hub
    poller = m["poller"]
    eps = json.loads(read(SAMPLES + "hub_endpoints.json"))
    lldp = json.loads(read(SAMPLES + "hub_lldp.json"))
    calls = []

    class Resp:
        status_code = 200

        def __init__(self, data):
            self.content = json.dumps(data).encode()
            self.data = data

        def raise_for_status(self):
            pass

        def json(self):
            return self.data
    answer = {"/endpoints": eps, "/api/lldp": lldp}

    def fake_get(url, **kw):
        calls.append((url, kw))
        key = "/" + url.split("//", 1)[1].split("/", 1)[1]
        if key not in answer:
            raise AssertionError("unexpected hub path " + key)
        return Resp(answer[key])
    real_get = hub.requests.get
    hub.requests.get = fake_get
    try:
        ids, _ = m["confetti"].discover(conn, "http://hub.invalid")
        conn.commit()
        need(len(ids) == 2, "import gave %r" % ids, p)
        a, b = ids
        calls.clear()
        # node-a reports now, node-b went silent long ago.
        from datetime import datetime, timezone
        eps[0]["last_seen"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        eps[1]["last_seen"] = "2000-01-01T00:00:00Z"
        hub._cache.clear()
        res = poller.poll_now(a)
        need(all(r["ok"] for r in res.values()) and set(res) == {"version", "interfaces", "lldp", "routes"}, "node-a poll: %r" % res, p)
        need(len(calls) == 2 and all(k.get("allow_redirects") is False and "auth" not in k and "headers" not in k for _, k in calls),
             "expected two plain GETs without redirects or credentials: %r" % calls, p)
        row = conn.execute("SELECT os_version, model, hub_info FROM devices WHERE id = ?", (a,)).fetchone()
        need(row["os_version"] == "build 2026-11-20.1" and "clock synced" in row["hub_info"], "version not applied: %r" % dict(row), p)
        ifc = conn.execute("SELECT ip, prefix_len, network FROM interfaces WHERE device_id = ?", (a,)).fetchall()
        need(len(ifc) == 1 and ifc[0]["network"] == "192.0.2.0/24" and ifc[0]["prefix_len"] == 24, "interface row: %r" % [dict(r) for r in ifc], p)
        nb = conn.execute("SELECT local_if, remote_sysname, remote_port, remote_mgmt_ip FROM lldp_neighbors WHERE device_id = ?", (a,)).fetchall()
        need(len(nb) == 1 and nb[0]["remote_sysname"] == "lab-sw-a" and nb[0]["remote_port"] == "Gi1/0/7", "lldp row: %r" % [dict(r) for r in nb], p)
        def routes_of(dev):
            return [(r["prefix"], r["next_hop"]) for r in conn.execute(
                "SELECT prefix, next_hop FROM routes WHERE device_id = ? ORDER BY prefix", (dev,))]
        need(routes_of(a) == [("0.0.0.0/0", "192.0.2.1"), ("192.0.2.0/24", "")], "node-a routes: %r" % routes_of(a), p)
        # a gateway that goes away (null) removes the default and keeps the connected row; a hub that does not
        # report one at all (old hub) fails the task and keeps the rows (constraint 14)
        eps[0]["gateway"] = None
        hub._cache.clear()
        conn.execute("UPDATE routes SET last_seen = '2000-01-01 00:00:00'")   # polls in one second share a stamp
        conn.commit()
        poller.poll_now(a)
        need(routes_of(a) == [("192.0.2.0/24", "")], "a null gateway did not remove the default: %r" % routes_of(a), p)
        eps[0]["gateway"] = "192.0.2.1"
        hub._cache.clear()
        conn.execute("UPDATE routes SET last_seen = '2000-01-01 00:00:00'")
        conn.commit()
        poller.poll_now(a)
        del eps[0]["gateway"]
        hub._cache.clear()
        conn.execute("UPDATE routes SET last_seen = '2000-01-01 00:00:00'")
        conn.commit()
        res_old = poller.poll_now(a)
        need(not res_old["routes"]["ok"] and "gateway" in res_old["routes"]["error"] and len(routes_of(a)) == 2,
             "an old hub must fail the routes task and keep the rows: %r %r" % (res_old.get("routes"), routes_of(a)), p)
        eps[0]["gateway"] = "192.0.2.1"
        hub._cache.clear()
        poller.poll_now(a)   # fills the cache again for the silent-node check below
        before = len(calls)
        res_b = poller.poll_now(b)
        need(len(calls) == before and not any(r["ok"] for r in res_b.values()) and "stopped reporting" in res_b["version"]["error"],
             "a silent node must fail with a reason and reuse the cached hub answer: %r" % res_b, p)
        # an empty LLDP answer is real and clears; a hub that fails changes nothing
        answer["/api/lldp"] = []
        hub._cache.clear()
        conn.execute("UPDATE lldp_neighbors SET last_seen = '2000-01-01 00:00:00'")   # polls in one second share a stamp
        conn.commit()
        poller.poll_now(a)
        need(conn.execute("SELECT COUNT(*) FROM lldp_neighbors WHERE device_id = ?", (a,)).fetchone()[0] == 0, "an empty LLDP answer did not clear the neighbours", p)
        answer["/api/lldp"] = lldp
        hub._cache.clear()
        poller.poll_now(a)
        need(conn.execute("SELECT COUNT(*) FROM lldp_neighbors WHERE device_id = ?", (a,)).fetchone()[0] == 1, "the neighbour did not come back", p)

        def boom(url, **kw):
            raise hub.requests.exceptions.ConnectionError("x")
        hub.requests.get = boom
        hub._cache.clear()
        res = poller.poll_now(a)
        need(not any(r["ok"] for r in res.values()) and "hub" in res["lldp"]["error"], "an unreachable hub must fail every task naming the hub: %r" % res, p)
        need(conn.execute("SELECT COUNT(*) FROM lldp_neighbors WHERE device_id = ?", (a,)).fetchone()[0] == 1, "a failed hub read deleted the neighbours", p)
    finally:
        hub.requests.get = real_get
    # a plain role='node' device is not polled (and the API says so)
    plain = add_device(conn, "192.0.2.9", "plain", "node")
    c = m["appmod"].app.test_client()
    need(c.post("/api/devices/%d/poll" % plain).status_code == 400, "poll now on a plain node must be refused", p)
    conn.close()
    p += at("topo/app/collectors/hub.py", grep(r"requests\.(post|put|delete|patch)|send_config|\.config_mode\(", "topo/app/collectors/hub.py"))
    return p


@check("R57", "IPAM prefixes: the VRF comes from the interface's connected route, the same address in two VRFs is no duplicate, rows carry use %, status, sites and the duplicate / overlap marks")
def _():
    p = []
    m, conn = fresh_db()
    a = add_device(conn, "192.0.2.1", "rt-a")
    b = add_device(conn, "192.0.2.2", "rt-b")
    conn.execute("UPDATE devices SET site = 'north' WHERE id = ?", (a,))
    now = m["db"].sqlite_now()
    for dev in (a, b):
        conn.execute("INSERT INTO interfaces (device_id, name, ip, prefix_len, network, oper_status, last_seen) "
                     "VALUES (?, 'Gi1', '10.9.0.1', 24, '10.9.0.0/24', 'up', ?)", (dev, now))
    conn.execute("INSERT INTO interfaces (device_id, name, ip, prefix_len, network, oper_status, last_seen) "
                 "VALUES (?, 'Gi2', '10.9.0.129', 25, '10.9.0.128/25', 'down', ?)", (b, now))

    def route(dev, vrf):
        conn.execute("INSERT INTO routes (device_id, vrf, kind, prefix, protocol, interface, last_seen) "
                     "VALUES (?, ?, 'rib', '10.9.0.0/24', 'connected', 'Gi1', ?)", (dev, vrf, now))
    route(a, "blue")
    route(b, "red")
    conn.commit()
    client = m["appmod"].app.test_client()

    def findings():
        client.post("/api/ipam/analyze")
        return client.get("/api/ipam/findings").get_json()
    kinds = [f["kind"] for f in findings()]
    need("duplicate_ip" not in kinds, "the same address in two VRFs was reported as a duplicate: %r" % kinds, p)
    rows = client.get("/api/ipam/prefixes").get_json()
    byk = {(r["vrf"], r["network"]): r for r in rows}
    need(("blue", "10.9.0.0/24") in byk and ("red", "10.9.0.0/24") in byk, "one row per VRF expected: %r" % list(byk), p)
    r = byk.get(("blue", "10.9.0.0/24"), {})
    need(r.get("sites") == ["north"] and r.get("util") == 0 and r.get("size") == 254 and r.get("up") == 1 and not r.get("dup"),
         "blue row fields: %r" % r, p)
    low = byk.get(("default", "10.9.0.128/25"), {})
    need(low.get("up") == 0 and low.get("interfaces") == 1 and low.get("util") == 1, "a shut interface with no connected route is in the global table: %r" % low, p)
    # both interfaces in the same VRF: now it is a duplicate, and the row says so
    conn.execute("UPDATE routes SET vrf = 'blue' WHERE device_id = ?", (b,))
    conn.commit()
    kinds = [f["kind"] for f in findings()]
    need("duplicate_ip" in kinds, "the same address twice in one VRF was not reported: %r" % kinds, p)
    rows = client.get("/api/ipam/prefixes").get_json()
    need([x for x in rows if x["vrf"] == "blue" and x["network"] == "10.9.0.0/24"][0]["dup"] is True, "the duplicate mark is missing", p)
    need(client.get("/api/ipam/addresses").get_json()[0].get("vrf") in ("blue", "default"), "addresses carry no vrf", p)
    conn.close()
    return p


@check("R32", "routes: real-output fixtures parse, an empty table deletes nothing, one summary event per changed poll, none on baseline")
def _():
    p = []
    m, conn = fresh_db()
    from app.parsers import ios, panos
    ssh = m["ssh"]
    a = ios.parse_routes(read(SAMPLES + "ios_route_17_3.txt"))
    need(len(a) == 12 and {r["vrf"] for r in a} == {"default", "MGMT"}, "ios_route_17_3: %d rows, vrfs %r" % (len(a), sorted({r["vrf"] for r in a})), p)
    need(any(r["prefix"] == "203.0.113.0/25" and r["protocol"] == "ospf" and r["age"] == "2w5d" for r in a),
         "a route under 'is subnetted' lost its mask or fields", p)
    need(any(r["protocol"] == "bgp" and r["interface"] == "" and r["next_hop"] == "192.0.2.81" for r in a), "a BGP route without an interface did not parse", p)
    b = ios.parse_routes(read(SAMPLES + "ios_route_not_captured.txt"))
    need(len(b) == 4 and sorted(r["next_hop"] for r in b)[:2] == ["", "192.0.2.1"], "ECMP / long-prefix / summary lines: %d rows" % len(b), p)
    rib, fib = panos.parse_routes(read(SAMPLES + "panos_route.xml")), panos.parse_fib(read(SAMPLES + "panos_fib.xml"))
    need(len(rib) == 6 and {r["vrf"] for r in rib} == {"default", "vr-b"}, "panos_route: %d rows (multicast and IPv6 must be skipped)" % len(rib), p)
    need(len(fib) == 4 and all(r["kind"] == "fib" for r in fib), "panos_fib: %d rows" % len(fib), p)
    need(panos.parse_routes("") == [] and panos.parse_fib("<x/>") == [] and ios.parse_routes("") == [], "an empty answer must parse to []", p)

    did = add_device(conn, "192.0.2.1", "rt")
    count = lambda kind=None: conn.execute("SELECT COUNT(*) FROM routes WHERE device_id=?" + (" AND kind='%s'" % kind if kind else ""), (did,)).fetchone()[0]
    events = lambda: conn.execute("SELECT subject FROM events WHERE kind='routes_changed'").fetchall()
    def stale():
        # Every apply here lands in the same second, which is the stamp a stored row carries; backdate them so
        # "not seen in this poll" is true, as it is between two real polls.
        conn.execute("UPDATE routes SET last_seen = '2000-01-01 00:00:00'")
    def poll(rows):
        stale()
        ssh.apply_result(conn, did, "routes", rows)
        conn.execute("INSERT INTO poll_history (device_id, transport, task, ok, started_at, received_at) VALUES (?, 'ssh', 'routes', 1, '', '')", (did,))
        conn.commit()
    ssh.apply_result(conn, did, "routes", a + fib)    # first poll: no poll_history row yet = baseline
    conn.commit()
    need(count() == 16 and not events(), "first poll: %d rows, %d events (baseline must be silent)" % (count(), len(events())), p)
    poll(a + fib)
    need(not events(), "an unchanged table emitted an event", p)
    poll(a[:-1] + fib)
    ev = events()
    need(len(ev) == 1 and "+0 -1" in ev[0][0], "one removed prefix must give exactly one 'routes +0 -1' event, got %r" % ev, p)
    stale()
    ssh.apply_result(conn, did, "routes", []); conn.commit()
    need(count("rib") == 11, "an empty routes answer deleted rows: %d left" % count("rib"), p)
    stale()
    ssh.apply_result(conn, did, "routes", a); conn.commit()   # RIB only, as when the FIB could not be read
    need(count("fib") == 4, "a poll without FIB rows wiped the stored FIB", p)
    return p


@check("R33", "optional access token: off by default; when set, pages redirect to /login, API and /metrics give 401, health and static stay open, bearer / header / cookie work, no open redirect")
def _():
    p = []
    m, conn = fresh_db()
    conn.close()
    config = m["config"]
    client = m["appmod"].app.test_client()
    need(config.AUTH_TOKEN == "", "TOPO_AUTH_TOKEN must default to empty (no login)", p)
    need(client.get("/api/devices").status_code == 200, "with no token set the API must stay open", p)
    config.AUTH_TOKEN = "regress-token"
    try:
        r = client.get("/devices")
        need(r.status_code == 302 and "/login" in r.headers.get("Location", ""), "a page must redirect to /login: %s" % r.status_code, p)
        for url in ("/api/devices", "/metrics", "/api/topology"):
            need(client.get(url).status_code == 401, "%s must be 401 without the token" % url, p)
        need(client.get("/api/health").status_code == 200, "/api/health must stay open", p)
        need(client.get("/static/theme.css").status_code == 200, "/static must stay open", p)
        need(client.get("/login").status_code == 200, "/login page must render", p)
        need(client.get("/api/devices", headers={"Authorization": "Bearer regress-token"}).status_code == 200, "bearer token rejected", p)
        need(client.get("/api/devices", headers={"X-Topo-Token": "regress-token"}).status_code == 200, "X-Topo-Token rejected", p)
        need(client.get("/api/devices", headers={"Authorization": "Bearer wrong"}).status_code == 401, "a wrong bearer token was accepted", p)
        need(client.get("/api/devices", headers={"Authorization": "Bearer "}).status_code == 401, "an empty bearer token was accepted", p)
        r = client.post("/login", data={"token": "wrong"})
        need(r.status_code == 401 and "Set-Cookie" not in r.headers, "a wrong login must be 401 with no cookie", p)
        r = client.post("/login", data={"token": "regress-token", "next": "//evil.example"})
        cookie = r.headers.get("Set-Cookie", "")
        need(r.status_code == 302 and r.headers.get("Location") == "/", "login must not redirect off-site: %s" % r.headers.get("Location"), p)
        need("HttpOnly" in cookie and "SameSite=Strict" in cookie, "the cookie must be HttpOnly and SameSite=Strict: %s" % cookie, p)
        need("regress-token" not in cookie, "the cookie must not hold the token itself", p)
        need(client.get("/api/devices").status_code == 200, "the cookie from /login did not open the API", p)
        client.get("/logout")
        need(client.get("/api/devices").status_code == 401, "/logout did not close access", p)
    finally:
        config.AUTH_TOKEN = ""
    return p


@check("R34", "vlans, trunks, stp and mac (switches only): parse the real output, a router is never asked, an empty VLAN list deletes nothing, a \"%\" answer fails the task, a real list replaces the old one")
def _():
    p = []
    m, conn = fresh_db()
    from app.parsers import ios
    ssh = m["ssh"]
    text = read(SAMPLES + "ios_vlan_brief.txt")
    v = ios.parse_vlans(text)
    need(len(v) == 11 and v[0]["vlan_id"] == 1 and v[0]["ports"].startswith("Gi0/1, Gi0/2"), "ios_vlan_brief: %d rows, first %r" % (len(v), v[:1]), p)
    need([x["status"] for x in v if x["vlan_id"] == 1002] == ["act/unsup"], "act/unsup status lost", p)
    cont = ios.parse_vlans(text + "                                                Gi0/11, Gi0/12\n")   # written from IOS's documented format
    need(cont[-1]["ports"] == "Gi0/11, Gi0/12", "a continuation line must add to the row above: %r" % cont[-1], p)
    need({"vlans", "trunks", "stp", "mac"} <= set(ssh.TASKS), "vlans / trunks / stp / mac missing from the IOS tasks", p)
    mac = ios.parse_mac(read(SAMPLES + "ios_mac_table.txt"))
    need(len(mac) == 17 and mac[0] == {"vlan": "All", "mac": "0100.0ccc.cccc", "type": "static", "port": "CPU"}
         and mac[3] == {"vlan": "1", "mac": "0200.f9ba.effa", "type": "dynamic", "port": "Gi0/1"}, "ios_mac_table: %d rows, %r" % (len(mac), mac[:1]), p)
    need(ios.parse_mac("% Invalid input") == [], "an error answer must parse to nothing", p)
    stp = ios.parse_stp(read(SAMPLES + "ios_stp_summary.txt"))
    need(stp == [{"mode": "pvst", "root_for": "1,10-12,15,100,156,170,200", "blocking_vlans": "11", "instances": 6}],
         "ios_stp_summary: %r" % (stp,), p)
    need(ios.parse_stp("% Invalid input") == [], "an answer with no mode line must parse to nothing", p)
    tr = ios.parse_trunks(read(SAMPLES + "ios_trunk.txt"))
    need([(t["port"], t["native_vlan"], t["status"]) for t in tr] == [("Gi0/3", 253, "trunking"), ("Gi0/7", 1, "trunking"), ("Gi0/8", 253, "trunking")],
         "ios_trunk: %r" % [(t["port"], t["native_vlan"]) for t in tr], p)
    need(tr[0]["allowed"] == "1-4094" and tr[0]["active"] == "1,10-12,15,100,3961-3963", "trunk VLAN lists: %r %r" % (tr[0]["allowed"], tr[0]["active"]), p)
    wrapped = ios.parse_trunks(read(SAMPLES + "ios_trunk.txt").replace("1,10-12,15,100,3961-3963", "1,10-12,15,\n            100,3961-3963", 1))
    need(wrapped[0]["active"] == "1,10-12,15,100,3961-3963", "a wrapped VLAN list must be joined: %r" % wrapped[0]["active"], p)
    sw = {"role": "router", "model": "WS-C3560CG-8TC-S", "hostname": "sw1", "platform": "cisco_ios"}
    rt = {"role": "router", "model": "CSR1000V", "hostname": "csr1", "platform": "cisco_ios"}
    need(ssh._is_switch(sw) and not ssh._is_switch(rt), "only a switch may be asked for VLANs", p)
    asked = []
    class _Conn:
        def send_command(self, cmd, **kw):
            asked.append(cmd)
            return ""   # an empty answer
        def disconnect(self):
            pass
        def check_enable_mode(self):
            return True
    real = ssh.ConnectHandler
    ssh.ConnectHandler = lambda **kw: _Conn()
    try:
        for dev in (sw, rt):
            asked.clear()
            list(ssh.run_tasks(dict(dev, mgmt_ip="192.0.2.9"), {"username": "u", "password": "p", "secret": ""}))
            need(all((c in asked) == (dev is sw) for c in ("show vlan brief", "show interfaces trunk", "show spanning-tree summary", "show mac address-table")),
                 "switch-only commands asked=%r for %s" % (asked, dev["model"]), p)
    finally:
        ssh.ConnectHandler = real
    did = add_device(conn, "192.0.2.9", "sw1")
    ssh.apply_result(conn, did, "vlans", v)
    conn.commit()
    n = lambda: conn.execute("SELECT COUNT(*) FROM vlans WHERE device_id = ?", (did,)).fetchone()[0]
    need(n() == 11, "stored %d vlans" % n(), p)
    ssh.apply_result(conn, did, "vlans", [])
    conn.commit()
    need(n() == 11, "an empty answer must delete nothing", p)
    def stale(table):      # as between two real polls: the stored rows are older than this one
        conn.execute("UPDATE %s SET last_seen = '2000-01-01 00:00:00'" % table)
    stale("vlans")
    ssh.apply_result(conn, did, "vlans", [x for x in v if x["vlan_id"] != 12])
    conn.commit()
    need(n() == 10, "a real list must replace the old one (VLAN 12 should be gone): %d" % n(), p)
    r = m["appmod"].app.test_client().get("/api/vlans?device_id=%d" % did)
    need(r.status_code == 200 and len(r.get_json()) == 10, "GET /api/vlans: %s" % r.status_code, p)
    need(m["appmod"].app.test_client().get("/api/vlans").status_code == 400, "/api/vlans needs device_id", p)
    # trunks: stored, replaced, and an empty list (a switch with no trunks) is a real answer that clears them
    ssh.apply_result(conn, did, "trunks", tr)
    conn.commit()
    nt = lambda: conn.execute("SELECT COUNT(*) FROM trunks WHERE device_id = ?", (did,)).fetchone()[0]
    need(nt() == 3, "stored %d trunks" % nt(), p)
    stale("trunks")
    ssh.apply_result(conn, did, "trunks", tr[:2])
    conn.commit()
    need(nt() == 2, "a real trunk list must replace the old one: %d" % nt(), p)
    r = m["appmod"].app.test_client().get("/api/trunks?device_id=%d" % did)
    need(r.status_code == 200 and len(r.get_json()) == 2, "GET /api/trunks: %s" % r.status_code, p)
    # a "%" answer must fail the task (so nothing is deleted), not come back as an empty list
    class _Err(_Conn):
        def send_command(self, cmd, **kw):
            return "% Invalid input detected at the '^' marker."
    ssh.ConnectHandler = lambda **kw: _Err()
    try:
        res = {t: ok for t, ok, *_ in ssh.run_tasks(dict(sw, mgmt_ip="192.0.2.9"), {"username": "u", "password": "p", "secret": ""})}
    finally:
        ssh.ConnectHandler = real
    need(res.get("vlans") is False and res.get("trunks") is False and res.get("stp") is False and res.get("mac") is False, "an error answer must fail vlans, trunks, stp and mac: %r" % res, p)
    # stp: stored; a change of root VLANs or blocking VLANs is one event each, none on the first poll or when nothing changed
    ev = lambda: conn.execute("SELECT subject, detail FROM events WHERE device_id = ? AND kind = 'stp_changed' ORDER BY id", (did,)).fetchall()
    ssh.apply_result(conn, did, "stp", stp)
    conn.commit()
    need(conn.execute("SELECT blocking_vlans FROM stp WHERE device_id = ?", (did,)).fetchone()[0] == "11", "stp row not stored", p)
    need(ev() == [], "the first stp poll must emit nothing: %r" % [tuple(e) for e in ev()], p)
    ssh.apply_result(conn, did, "stp", [])
    need(conn.execute("SELECT COUNT(*) FROM stp WHERE device_id = ?", (did,)).fetchone()[0] == 1, "an empty stp parse must change nothing", p)
    conn.execute("INSERT INTO poll_history (device_id, transport, task, ok, started_at, received_at) VALUES (?, 'ssh', 'stp', 1, datetime('now'), datetime('now'))", (did,))
    ssh.apply_result(conn, did, "stp", stp)
    need(ev() == [], "an unchanged stp answer must emit nothing", p)
    ssh.apply_result(conn, did, "stp", [dict(stp[0], blocking_vlans="", root_for="1,10")])
    conn.commit()
    got = [tuple(e) for e in ev()]
    need(len(got) == 2 and got[0][1] == "1,10-12,15,100,156,170,200 -> 1,10" and got[1][1] == "11 -> none", "stp change events: %r" % (got,), p)
    r = m["appmod"].app.test_client().get("/api/stp?device_id=%d" % did)
    need(r.status_code == 200 and r.get_json().get("root_for") == "1,10", "GET /api/stp: %s %r" % (r.status_code, r.get_json()), p)
    # mac: only the dynamic rows are stored; an empty parse deletes nothing; a real answer replaces the old rows
    nm = lambda: conn.execute("SELECT COUNT(*) FROM mac_table WHERE device_id = ?", (did,)).fetchone()[0]
    ssh.apply_result(conn, did, "mac", mac)
    conn.commit()
    need(nm() == 14, "mac: only the 14 dynamic rows must be stored: %d" % nm(), p)
    stale("mac_table")
    ssh.apply_result(conn, did, "mac", [])
    need(nm() == 14, "an empty mac parse must delete nothing: %d" % nm(), p)
    stale("mac_table")
    ssh.apply_result(conn, did, "mac", mac[:5])
    conn.commit()
    need(nm() == 2, "a real mac answer must replace the old rows: %d" % nm(), p)
    c = m["appmod"].app.test_client()
    need(len(c.get("/api/mac?device_id=%d" % did).get_json()) == 2 and len(c.get("/api/mac?device_id=%d&q=gi0/5" % did).get_json()) == 1
         and c.get("/api/mac").status_code == 400, "GET /api/mac and its filter", p)
    # a learned MAC that is an interface address on exactly one other device names that device; two owners name none
    hw = ios.parse_interfaces("GigabitEthernet1 is up, line protocol is up" + chr(10) + "  Hardware is CSR vNIC, address is 0200.F9BA.EFFA (bia 0200.f9ba.effa)" + chr(10) + "  MTU 1500 bytes" + chr(10))
    need(hw and hw[0]["mac"] == "0200.f9ba.effa", "parse_interfaces must read the hardware address: %r" % (hw,), p)
    other = add_device(conn, "192.0.2.77", "mac-owner")
    ssh.apply_result(conn, other, "interfaces", hw)
    conn.commit()
    row = [r for r in c.get("/api/mac?device_id=%d" % did).get_json() if r["mac"] == "0200.f9ba.effa"]
    need(row and row[0]["device_id"] == other and row[0]["interface"] == "GigabitEthernet1", "a MAC owned by one device must name it: %r" % (row,), p)
    twin = add_device(conn, "192.0.2.78", "mac-twin")
    ssh.apply_result(conn, twin, "interfaces", hw)
    conn.commit()
    row = [r for r in c.get("/api/mac?device_id=%d" % did).get_json() if r["mac"] == "0200.f9ba.effa"]
    need(row and row[0]["device_id"] is None, "a MAC on two devices must name none: %r" % (row,), p)
    return p


@check("R35", "topology history: a snapshot only when the map's shape changed, none with the interval at 0, old ones pruned, read-only API, no secrets in it")
def _():
    p = []
    m, conn = fresh_db()
    from app import history
    config = m["config"]
    need(config.SNAPSHOT_INTERVAL_S > 0 and config.SNAPSHOT_RETENTION_DAYS > 0, "history must be on by default", p)
    need(history.maybe_snapshot(conn, force=True) is None, "an empty map must not be stored", p)
    did = add_device(conn, "192.0.2.10", "h1")
    conn.execute("INSERT INTO credentials (device_id, username, password, updated_at) VALUES (?, 'u', 'SECRET-PW-123', datetime('now'))", (did,))
    conn.commit()
    first = history.maybe_snapshot(conn, force=True)
    conn.commit()
    need(first is not None, "the first map must be stored", p)
    need(history.maybe_snapshot(conn, force=True) is None, "an unchanged map must not add a snapshot", p)
    add_device(conn, "192.0.2.11", "h2")
    second = history.maybe_snapshot(conn, force=True)
    conn.commit()
    need(second is not None and second != first, "a new device must add a snapshot", p)
    link = {"from": "dev:1", "to": "dev:2", "layer": "bgp", "label": "eBGP AS1 - AS2 Idle", "as_ends": [1, 2], "up": False}
    shape = lambda **kw: history._shape({"nodes": [], "edges": [dict(link, **kw)]})
    need(shape() == shape(label="eBGP AS1 - AS2 Active"), "a down session moving between Idle and Active must not count as a map change", p)
    need(shape() != shape(up=True), "a session coming up must count as a map change", p)
    need(shape() != shape(as_ends=[1, 3]), "another AS at a session's end must count as a map change", p)
    need(shape(layer="lldp") != shape(layer="lldp", label="Gi9 - Gi9"), "another cable port must count as a map change", p)
    old = config.SNAPSHOT_INTERVAL_S
    config.SNAPSHOT_INTERVAL_S = 0
    try:
        add_device(conn, "192.0.2.12", "h3")
        need(history.maybe_snapshot(conn) is None, "with the interval at 0 nothing may be stored", p)
    finally:
        config.SNAPSHOT_INTERVAL_S = old
    need("SECRET-PW-123" not in " ".join(r[0] for r in conn.execute("SELECT data FROM topology_snapshots")), "a snapshot must not hold a credential", p)
    client = m["appmod"].app.test_client()
    lst = client.get("/api/topology/snapshots").get_json()
    need([x["id"] for x in lst] == [second, first], "snapshot list (newest first): %r" % (lst,), p)
    one = client.get("/api/topology/snapshots/%d" % first).get_json()
    need(len(one["nodes"]) == 1 and one.get("taken_at"), "GET snapshot: %r" % (one,), p)
    need(client.get("/api/topology/snapshots/99999").status_code == 404, "a missing snapshot must be 404", p)
    need(client.post("/api/topology/snapshots").status_code == 405 and client.delete("/api/topology/snapshots/%d" % first).status_code == 405,
         "snapshots must be read-only over the API", p)
    conn.execute("UPDATE topology_snapshots SET taken_at = datetime('now', '-400 days') WHERE id = ?", (first,))
    history.prune(conn)
    conn.commit()
    need([r[0] for r in conn.execute("SELECT id FROM topology_snapshots")] == [second], "an old snapshot must be pruned, a new one kept", p)
    return p


@check("R36", "other Confetti project's URL: http(s) only, refused values change nothing, empty clears, no secret, header shortcut file safe")
def _():
    p = []
    m, conn = fresh_db()
    client = m["appmod"].app.test_client()
    url = "/api/settings/links"
    need(client.get(url).get_json() == {"traffic": ""}, "nothing set yet: %r" % client.get(url).get_json(), p)
    r = client.put(url, json={"traffic": " https://hub.example:8080/ "})
    need(r.status_code == 200 and r.get_json() == {"traffic": "https://hub.example:8080"},
         "a good URL is trimmed and has no trailing slash: %s %r" % (r.status_code, r.get_json()), p)
    before = client.get(url).get_json()
    bad = ["javascript:alert(1)", "ftp://x.example", "http://", "x.example", "http://u:p@h.example", "http://a b.example",
           "http://h.example/\"x", "http://h.example:99999", "http://" + "a" * 300, 123, None, ["http://h.example"]]
    for v in bad:
        r = client.put(url, json={"traffic": v})
        need(r.status_code == 400 and client.get(url).get_json() == before,
             "%r must be refused (400) and change nothing: %s" % (v, r.status_code), p)
    for body in ({}, {"unknown": "http://h.example"}, {"butler": "http://h.example"}, [], "text"):
        r = client.put(url, json=body)
        need(r.status_code == 400 and client.get(url).get_json() == before, "body %r must be refused and change nothing" % (body,), p)
    r = client.put(url, json={"traffic": ""})
    need(r.get_json() == {"traffic": ""}, "an empty value must clear the field: %r" % r.get_json(), p)
    need(conn.execute("SELECT COUNT(*) FROM settings WHERE key = 'url_traffic'").fetchone()[0] == 0, "an empty value must delete the row", p)
    need(conn.execute("SELECT COUNT(*) FROM settings WHERE key != 'url_traffic'").fetchone()[0] == 0, "only url_* rows may be written", p)
    need(client.delete(url).status_code == 405 and client.post(url, json={}).status_code == 405, "only GET and PUT", p)
    page = client.get("/settings").get_data(as_text=True)
    need("Confetti Traffic</span>" in page and 'id="links-form"' in page and 'id="sp-form"' in page, "/settings has no Confetti Traffic section holding the URL and the syslog pull", p)
    # The header shortcut: a placeholder in base.html, the shared script, never HTML built from the URL, opens safely.
    base = read("topo/templates/base.html")
    need('id="confetti-links"' in base and 'src="/static/confetti-links.js"' in base, "base.html must hold the shortcut span and load confetti-links.js", p)
    js = read("topo/static/confetti-links.js")
    need("innerHTML" not in js and "document.write" not in js, "confetti-links.js must not build HTML from the URL", p)
    need("noopener" in js and "_blank" in js and "https?" in js, "confetti-links.js must open in a new tab with noopener and re-check http(s)", p)
    # Node import from the saved URL: only on a click or an opt-in interval, only from that URL, a bad value changes nothing.
    ti = "/api/settings/traffic-import"
    from app import discovery as disc
    calls = []
    real, real_start = disc.confetti.discover, disc.start
    disc.confetti.discover = lambda c, u: (calls.append(u) or ([], []))
    disc.start = lambda: None   # saving an interval would start the real timer thread
    try:
        r = client.post("/api/discover/traffic")
        need(r.status_code == 400 and not calls, "an import with no saved URL must be refused (400) and not connect: %s %r" % (r.status_code, calls), p)
        need(client.get(ti).get_json()["interval_min"] == 0, "the automatic import must be off by default", p)
        for v in (-1, 3, 2000, "x", None, True, 5.5):
            r = client.put(ti, json={"interval_min": v})
            need(r.status_code == 400 and client.get(ti).get_json()["interval_min"] == 0, "interval %r must be refused and change nothing" % (v,), p)
        need(client.put(ti, json={"interval_min": 10}).get_json()["interval_min"] == 10, "interval 10 must be saved", p)
        client.put(ti, json={"interval_min": 0})
        client.put(url, json={"traffic": "http://hub.example:8080"})
        r = client.post("/api/discover/traffic")
        need(r.status_code == 200 and calls == ["http://hub.example:8080"], "the import must use exactly the saved URL: %s %r" % (r.status_code, calls), p)
        calls.clear()
        disc._traffic_tick()   # what the timer runs; the loop itself skips it while the interval is 0
        need(calls == ["http://hub.example:8080"], "the timer's import did not ask the saved URL: %r" % calls, p)
        src = read("topo/app/discovery.py")
        need("minutes > 0 and has_url" in src, "the timer must import only when the interval is above 0 and a URL is saved", p)
    finally:
        disc.confetti.discover, disc.start = real, real_start
    return p


@check("R37", "BGP flap detection: timer formats, silent baseline, a timer reset or a state change counts, 3 in the window = one flapping event, quiet = one stop event, BGP only")
def _():
    p = []
    m, conn = fresh_db()
    from app import flap
    ssh, config = m["ssh"], m["config"]
    for text, want in (("never", 0), ("00:05:12", 312), ("1d02h", 93600), ("3w2d", 1987200), ("1y12w", 38793600), ("junk", None), (None, None)):
        need(flap.uptime_seconds(text) == want, "uptime_seconds(%r) must be %r, got %r" % (text, want, flap.uptime_seconds(text)), p)
    need(config.FLAP_COUNT == 3 and config.FLAP_WINDOW_S == 3600, "the defaults must be 3 changes in 3600 s", p)
    did = add_device(conn, "192.0.2.10", "h1")
    peer = "198.51.100.1"

    def poll(state, up, proto="bgp"):
        row = {"peer_ip": peer, "state": state, "uptime": up, "remote_as": 65001, "local_as": 65000, "prefixes": 1}
        if proto == "ospf":
            row = {"peer_ip": peer, "state": state, "local_if": "Gi1"}
        ssh.apply_result(conn, did, proto, [row])
        conn.execute("INSERT INTO poll_history (device_id, transport, task, ok, started_at, received_at) VALUES (?, 'ssh', ?, 1, '', '')", (did, proto))
        conn.commit()
    kinds = lambda: [r[0] for r in conn.execute("SELECT kind FROM events ORDER BY id")]
    flapping = lambda: conn.execute("SELECT flapping FROM adjacencies WHERE proto = 'bgp'").fetchone()[0]

    poll("Established", "01:00:00")                      # first poll: baseline, silent
    need(not kinds() and not conn.execute("SELECT COUNT(*) FROM bgp_changes").fetchone()[0], "the first poll must record nothing: %r" % kinds(), p)
    poll("Established", "01:05:00")                      # the timer grows: no change
    need(not conn.execute("SELECT COUNT(*) FROM bgp_changes").fetchone()[0], "a growing timer is not a change", p)
    poll("Established", "00:01:00")                      # the timer went back: it dropped and came back between two polls
    need(kinds() == ["bgp_reset"] and not flapping(), "a timer reset must give one bgp_reset and not flapping yet: %r" % kinds(), p)
    poll("Idle", "00:00:10")                             # change 2
    need(not flapping(), "two changes must not be flapping", p)
    poll("Active", "00:00:20")                           # Idle -> Active is a peer that is down, not a flap
    need(conn.execute("SELECT COUNT(*) FROM bgp_changes").fetchone()[0] == 2, "a change between two states that are not Established must not count", p)
    poll("Established", "00:00:30")                      # change 3
    need(flapping() == 1 and kinds().count("bgp_flapping") == 1, "three changes must give flapping=1 and exactly one bgp_flapping: %r" % kinds(), p)
    poll("Established", "00:05:30")
    need(kinds().count("bgp_flapping") == 1, "a flapping peer must not emit bgp_flapping again", p)
    conn.execute("UPDATE bgp_changes SET at = datetime('now', '-2 hours')")
    conn.commit()
    poll("Established", "00:10:30")
    need(flapping() == 0 and kinds().count("bgp_flap_stopped") == 1, "a quiet window must clear flapping with one bgp_flap_stopped: %r" % kinds(), p)
    # OSPF never records, and a flap check never talks to a device.
    poll("FULL", None, "ospf")
    poll("EXSTART", None, "ospf")
    poll("FULL", None, "ospf")
    need(conn.execute("SELECT COUNT(*) FROM adjacencies WHERE proto = 'ospf' AND flapping = 1").fetchone()[0] == 0, "OSPF must never be flapping", p)
    need(conn.execute("SELECT COUNT(*) FROM bgp_changes WHERE peer_ip = ? AND at > datetime('now', '-1 hour')", (peer,)).fetchone()[0] == 0, "OSPF changes must not be recorded", p)
    # the Devices page's Flapping sessions chip: /api/devices counts the device's flapping sessions
    for _ in range(3):
        poll("Idle", "00:00:10")
        poll("Established", "00:00:20")
    need(flapping() == 1, "the setup must leave the peer flapping", p)
    listed = {d["id"]: d for d in m["appmod"].app.test_client().get("/api/devices").get_json()}
    need(listed[did].get("flapping") == 1, "/api/devices must count a flapping session on its device: %r" % listed[did].get("flapping"), p)
    src = read("topo/app/flap.py")
    need("send_command" not in src and "ConnectHandler" not in src, "flap.py must not talk to a device", p)
    need(len(grep(r"flap\.prune", "topo/app/poller.py")) == 1, "the poller tick must prune bgp_changes", p)
    return p


@check("R38", "Default and Connected layers: a default route points at the unique owner of its next hop (else a ghost, never itself), a shared subnet is one line or a subnet node, the management subnet and /32 are skipped, nothing stored")
def _():
    p = []
    m, conn = fresh_db()
    from app import topology
    a = add_device(conn, "192.0.2.1", "a")
    b = add_device(conn, "192.0.2.2", "b")
    c = add_device(conn, "192.0.2.3", "c")
    now = "2026-01-01 00:00:00"

    def iface(dev, name, ip, net, plen, oper="up"):
        conn.execute("INSERT INTO interfaces (device_id, name, ip, prefix_len, network, oper_status, last_seen) "
                     "VALUES (?, ?, ?, ?, ?, ?, ?)", (dev, name, ip, plen, net, oper, now))

    def route(dev, nh, vrf="default", kind="rib", prefix="0.0.0.0/0"):
        conn.execute("INSERT INTO routes (device_id, vrf, kind, prefix, protocol, next_hop, interface, last_seen) "
                     "VALUES (?, ?, ?, ?, 'static', ?, '', ?)", (dev, vrf, kind, prefix, nh, now))

    iface(b, "Gi1", "10.1.1.2", "10.1.1.0/30", 30)        # a's next hop: only b owns it
    iface(b, "Gi9", "10.9.9.9", "10.9.9.0/24", 24)        # an address on two devices stays a ghost
    iface(c, "Gi9", "10.9.9.9", "10.9.9.0/24", 24)
    iface(a, "Gi0", "10.0.0.1", "10.0.0.0/24", 24)        # a's own address
    route(a, "10.1.1.2")                                  # -> b
    route(a, "10.77.0.1")                                 # -> ghost
    route(a, "10.0.0.1")                                  # its own address -> ghost, not a self-loop
    route(a, "10.9.9.9")                                  # two owners -> ghost
    route(c, "10.1.1.2", kind="fib")                      # RIB only
    route(c, "10.1.1.2", prefix="10.5.0.0/16")            # not a default route
    # Connected: a /30 shared by a and b, a /24 shared by all three, a /32 pair, the management subnet.
    iface(a, "Gi1", "10.1.1.1", "10.1.1.0/30", 30)
    for dev, n in ((a, 1), (b, 2), (c, 3)):
        iface(dev, "Gi5", "10.5.5.%d" % n, "10.5.5.0/24", 24)
        iface(dev, "Lo9", "10.255.9.%d" % n, "10.255.9.%d/32" % n, 32)
        iface(dev, "Mgmt", "192.0.2.%d" % n, "192.0.2.0/24", 24)
    iface(c, "Gi7", "10.7.7.1", "10.7.7.0/24", 24)        # a subnet with one device
    conn.commit()
    before = {t: conn.execute("SELECT COUNT(*) FROM %s" % t).fetchone()[0] for t in ("device_aliases", "routes", "interfaces")}
    g = topology.build(conn)
    dflt = [e for e in g["edges"] if e["layer"] == "default"]
    to = sorted(e["to"] for e in dflt)
    need(to == sorted(["dev:%d" % b, "ghost:peer:10.77.0.1", "ghost:peer:10.0.0.1", "ghost:peer:10.9.9.9"]),
         "default edges must go to b and three ghosts (unknown, own address, two owners): %r" % to, p)
    need(all(e["from"] == "dev:%d" % a for e in dflt), "only a has a RIB default route: %r" % [e["from"] for e in dflt], p)
    conn_edges = [e for e in g["edges"] if e["layer"] == "connected"]
    pair = [e for e in conn_edges if e["label"] == "10.1.1.0/30"]
    need(len(pair) == 1 and {pair[0]["from"], pair[0]["to"]} == {"dev:%d" % a, "dev:%d" % b},
         "a /30 shared by two devices must be one direct line: %r" % pair, p)
    hub = [n for n in g["nodes"] if n["id"] == "subnet:10.5.5.0/24"]
    need(len(hub) == 1 and not hub[0]["ghost"], "a /24 shared by three devices must make one subnet node", p)
    need(len([e for e in conn_edges if e["to"] == "subnet:10.5.5.0/24"]) == 3, "the subnet node needs one line from each of the three devices", p)
    need(not [e for e in conn_edges if "192.0.2" in e["label"] or "192.0.2" in e["to"]], "the management subnet must draw nothing", p)
    need(not [n for n in g["nodes"] if "/32" in n["label"]] and not [e for e in conn_edges if "/32" in e["label"]], "a /32 must draw nothing", p)
    need(not [e for e in conn_edges if "10.7.7.0" in e["label"] or "10.7.7.0" in e["to"]], "a subnet with one device must draw nothing", p)
    need(all(e["from"] != e["to"] for e in g["edges"]), "an edge loops back to its own device", p)
    conn.execute("UPDATE interfaces SET oper_status = 'down' WHERE device_id = ? AND name = 'Gi1'", (b,))
    conn.commit()
    pair = [e for e in topology.build(conn)["edges"] if e["layer"] == "connected" and e["label"] == "10.1.1.0/30"]
    need(len(pair) == 1 and pair[0]["up"] is False, "a down port must draw the connected line down", p)
    layers = lambda s: {e["layer"] for e in topology.build(conn, s)["edges"]}
    need(layers("default") == {"default"} and layers("connected") == {"connected"}, "?layer= must limit to the one new layer", p)
    need(not layers("lldp,bgp,ospf"), "?layer=lldp,bgp,ospf must not draw the new layers", p)
    after = {t: conn.execute("SELECT COUNT(*) FROM %s" % t).fetchone()[0] for t in ("device_aliases", "routes", "interfaces")}
    need(before == after, "building the map must not store anything (an alias, a route or an interface): %r -> %r" % (before, after), p)
    return p


@check("R37-display", "the flapping rule for Recent changes: default 3 within 60, whole numbers in range only, all or nothing")
def _():
    p = []
    m, conn = fresh_db()
    conn.close()
    client = m["appmod"].app.test_client()
    url = "/api/settings/flap-display"
    need(client.get(url).get_json() == {"count": 3, "window_min": 60}, "defaults: %r" % client.get(url).get_json(), p)
    need(client.put(url, json={"count": 5}).get_json() == {"count": 5, "window_min": 60}, "a partial PUT must keep the other value", p)
    for bad in ({"count": 1}, {"count": 101}, {"window_min": 0}, {"window_min": 1441}, {"count": "4"}, {"count": True},
                {"count": 4.5}, {"count": 10, "window_min": 0}, {}, [1]):
        r = client.put(url, json=bad)
        need(r.status_code == 400 and client.get(url).get_json() == {"count": 5, "window_min": 60},
             "%r must be refused (400) and change nothing: %s" % (bad, r.status_code), p)
    return p


@check("R39", "ruff F rules: no undefined names, unused imports or variables, redefinitions (topo/, dev/)")
def _():
    # Not a constraint check. ruff is a dev tool
    # (dev/requirements-dev.txt), so a machine without it is NOT RUN, never a pass.
    ruff = [shutil.which("ruff")] if shutil.which("ruff") else [sys.executable, "-m", "ruff"]
    if subprocess.run(ruff + ["--version"], capture_output=True).returncode != 0:
        raise Skip("ruff is not installed (pip install -r dev/requirements-dev.txt)")
    r = subprocess.run(ruff + ["check", "--config", "ruff.toml", "--output-format", "concise", "topo", "dev"],
                       capture_output=True, text=True)
    if r.returncode == 0:
        return []
    return [l for l in r.stdout.splitlines() if l.strip() and not l.startswith(("Found", "[*]"))] or [r.stderr.strip()[:200]]


SYSLOG_CORE = "topo/app/syslog_core.py"
SYSLOG_CASES = "dev/samples/syslog_cases.json"
SYSLOG_PULL = "topo/app/syslog_pull.py"
# The other repo: (repo directory, the directory in it that holds syslog_core.py)
SYSLOG_SIBLINGS = (("../confetti-traffic", "hub/app"),)


def _syslog_core():
    spec = importlib.util.spec_from_file_location("syslog_core", SYSLOG_CORE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@check("R40", "syslog_core: every fixture line parses as expected, a copy pulled from another server is stored once, two local repeats are both kept")
def _():
    # syslog_core.py is the SAME file in confetti-traffic and here. It imports no
    # app code, so this check needs no app packages.
    p = []
    sc = _syslog_core()
    cases = json.loads(read(SYSLOG_CASES))["cases"]
    need(len(cases) >= 9, "dev/samples/syslog_cases.json lost cases", p)
    for c in cases:
        got = sc.parse(c["raw"], c["source_ip"])
        need(got["raw"] == c["raw"] and got["source_ip"] == c["source_ip"], "%s: raw or source_ip changed" % c["name"], p)
        for k, v in c["expect"].items():
            need(got[k] == v, "%s: %s expected %r, got %r" % (c["name"], k, v, got[k]), p)
    for raw in ("", " ", "<>", "<999>x", "<1>1 2026-01-01T00:00:00Z"):
        try:
            sc.parse(raw, "192.0.2.1")
        except Exception as e:
            p.append("parse(%r) raised %r; it must never raise" % (raw, e))

    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE syslog (id INTEGER PRIMARY KEY AUTOINCREMENT, received_at TEXT NOT NULL, "
               "source_ip TEXT NOT NULL, host TEXT, facility INTEGER, severity INTEGER, mnemonic TEXT, "
               "device_time TEXT, message TEXT, raw TEXT)")
    sc.migrate(db)
    sc.migrate(db)          # twice: must be harmless
    cols = [r[1] for r in db.execute("PRAGMA table_info(syslog)")]
    need({"origin", "origin_id", "msg_hash"} <= set(cols), "migrate() did not add the extra columns: %r" % cols, p)
    rec = sc.parse("<189>Nov 18 10:15:02 R1 %LINK-3-UPDOWN: Interface Gi1, changed state to down", "192.0.2.1")
    t0 = "2026-11-18 10:00:00"
    a = sc.insert(db, rec, t0)
    b = sc.insert(db, rec, "2026-11-18 10:00:02")
    need(a and b, "two identical messages this server received itself must both be kept (a real repeat)", p)
    pulled = dict(rec, received_at="2026-11-18T10:00:01Z")
    need(sc.insert(db, pulled, t0, origin="traffic", origin_id=7) is None,
         "a copy pulled from another server within the window must not be stored again", p)
    later = dict(rec, received_at="2026-11-18T10:05:00Z")
    need(sc.insert(db, later, t0, origin="traffic", origin_id=8) is not None,
         "the same text five minutes later is a new message and must be stored", p)
    need(sc.insert(db, later, t0, origin="traffic", origin_id=8) is None,
         "the same (origin, origin_id) twice must store once", p)
    other = sc.parse(rec["raw"], "192.0.2.2")
    need(sc.insert(db, dict(other, received_at="2026-11-18T10:05:01Z"), t0, origin="traffic", origin_id=1) is not None,
         "the same line from a different source IP is a different message", p)
    first_pull = sc.insert(db, dict(rec, received_at="2026-11-18T11:00:00Z"), t0, origin="traffic", origin_id=9)
    need(first_pull is not None and sc.insert(db, rec, "2026-11-18 11:00:03") is None,
         "a local copy arriving just after a pulled copy must not be stored again", p)
    need(sc.insert(db, dict(rec, received_at="2026-11-18T11:00:02Z"), t0, origin="traffic", origin_id=3) is None,
         "a copy pulled from a second server must not duplicate one pulled from the first", p)
    n = db.execute("SELECT COUNT(*) FROM syslog").fetchone()[0]
    db.rollback()
    need(db.execute("SELECT COUNT(*) FROM syslog").fetchone()[0] == 0 and n > 0,
         "insert() must not commit (the caller does)", p)
    return p


def _lf_bytes(path):
    with open(path, "rb") as f:
        return f.read().replace(b"\r\n", b"\n")


@check("R40-sync", "syslog_core.py, syslog_pull.py and syslog_cases.json are byte-identical in confetti-traffic and confetti-topo")
def _():
    p = []
    for repo, appdir in SYSLOG_SIBLINGS:
        if not os.path.isdir(repo):
            raise Skip("%s is not next to this repo, cannot compare" % repo)
        for mine, theirs in ((SYSLOG_CORE, os.path.join(repo, appdir, "syslog_core.py")),
                             (SYSLOG_PULL, os.path.join(repo, appdir, "syslog_pull.py")),
                             (SYSLOG_CASES, os.path.join(repo, "dev/samples/syslog_cases.json"))):
            if not os.path.exists(theirs):
                p.append("%s does not exist" % theirs)
                continue
            need(_lf_bytes(mine) == _lf_bytes(theirs), "%s differs from %s" % (mine, theirs), p)
    return p


@check("R41", "syslog poll trigger: only a topology message from a known, enabled, healthy device asks for an early poll, never touches poll_state, never stored as an alias")
def _():
    # Constraint 25. A spoofed UDP packet must cost at most one extra poll: the trigger only sets
    # devices.poll_requested_at; poller._tick claims it through the normal 'idle' check.
    p = []
    m, conn = fresh_db()
    trig = importlib.import_module("app.syslog_trigger")
    sc = _syslog_core()
    poller = m["poller"]

    def rec(line, ip):
        return sc.parse(line, ip)
    down = "<189>Nov 18 10:15:02 R1 %LINK-3-UPDOWN: Interface GigabitEthernet1, changed state to down"
    a = add_device(conn, "192.0.2.1", "a")
    conn.execute("UPDATE devices SET enabled = 1 WHERE id = ?", (a,))
    conn.commit()

    def requested(did):
        return conn.execute("SELECT poll_requested_at, poll_state, next_poll_at FROM devices WHERE id = ?", (did,)).fetchone()
    before = requested(a)
    trig._last_request.clear()
    need(trig.maybe_request(conn, rec(down, "192.0.2.1"), min_s=30) == a, "a link-down message from the device's management IP did not ask for a poll", p)
    after = requested(a)
    need(after["poll_requested_at"] != "", "poll_requested_at was not set", p)
    need((after["poll_state"], after["next_poll_at"]) == (before["poll_state"], before["next_poll_at"]),
         "the trigger must not touch poll_state or next_poll_at: %r -> %r" % (tuple(before), tuple(after)), p)
    need(trig.maybe_request(conn, rec(down, "192.0.2.1"), min_s=30) is None, "a second message inside the window asked again", p)

    def asks(line, ip, **setup):
        trig._last_request.clear()
        conn.execute("UPDATE devices SET poll_requested_at = '', enabled = ?, role = ?, fail_count = ? WHERE id = ?",
                     (setup.get("enabled", 1), setup.get("role", "router"), setup.get("fail", 0), a))
        conn.commit()
        return trig.maybe_request(conn, rec(line, ip), min_s=30)
    need(asks("<189>Nov 18 10:15:02 R1 %SYS-5-CONFIG_I: Configured from console", "192.0.2.1") is None, "a message that is not a topology change asked for a poll", p)
    need(asks(down, "192.0.2.99") is None, "a message from an unknown address asked for a poll", p)
    need(asks(down, "192.0.2.1", fail=1) is None, "a failing device (backoff) was asked for a poll", p)
    need(asks(down, "192.0.2.1", role="node") is None, "a role='node' device was asked for a poll", p)
    need(asks(down, "192.0.2.1", enabled=0) is None, "a disabled device was asked for a poll", p)
    need(asks("<189>Nov 18 10:15:02 R1 %BGP-5-ADJCHANGE: neighbor 192.0.2.9 Down", "192.0.2.1") == a, "a BGP adjacency message did not ask for a poll", p)
    need(asks("<189>Nov 18 10:15:02 R1 %OSPF-5-ADJCHG: Process 1, Nbr 192.0.2.9 on Gi1 from FULL to DOWN", "192.0.2.1") == a, "an OSPF adjacency message did not ask for a poll", p)

    # source address = an interface address held by exactly one device; never stored as an alias
    b = add_device(conn, "192.0.2.2", "b")
    c2 = add_device(conn, "192.0.2.3", "c")
    conn.execute("UPDATE devices SET enabled = 1 WHERE id IN (?, ?)", (b, c2))
    _put_iface(conn, b, "Lo0", "10.9.9.1")
    _put_iface(conn, b, "Lo1", "10.9.9.2")
    _put_iface(conn, c2, "Lo0", "10.9.9.2")      # held by two devices: ambiguous
    conn.commit()
    aliases = conn.execute("SELECT COUNT(*) FROM device_aliases").fetchone()[0]
    trig._last_request.clear()
    need(trig.maybe_request(conn, rec(down, "10.9.9.1"), min_s=30) == b, "an address held by exactly one device did not resolve", p)
    need(trig.maybe_request(conn, rec(down, "10.9.9.2"), min_s=30) is None, "an address held by two devices was resolved to a guess", p)
    need(conn.execute("SELECT COUNT(*) FROM device_aliases").fetchone()[0] == aliases, "the trigger stored an alias (constraint 12)", p)

    # the poller claims a requested device, clears the request, and skips a failing one
    class FakePool:
        def __init__(self):
            self.ids = []

        def submit(self, fn, did):
            self.ids.append(did)
    conn.execute("UPDATE devices SET poll_requested_at = '', poll_state = 'idle', fail_count = 0, next_poll_at = '2999-01-01 00:00:00'")
    conn.execute("UPDATE devices SET poll_requested_at = '2026-01-01 00:00:00' WHERE id = ?", (a,))
    conn.execute("UPDATE devices SET poll_requested_at = '2026-01-01 00:00:00', fail_count = 2 WHERE id = ?", (b,))
    conn.commit()
    pool = FakePool()
    poller._tick(pool)
    need(pool.ids == [a], "_tick claimed %r, expected only the requested healthy device %r" % (pool.ids, a), p)
    row = requested(a)
    need(row["poll_state"] == "running" and row["poll_requested_at"] == "", "a claimed request must set 'running' and clear the request: %r" % (tuple(row),), p)
    need(requested(b)["poll_state"] == "idle", "a failing device with a request was claimed (backoff bypassed)", p)

    listener = importlib.import_module("app.syslog_server")
    need(not listener._Server.allow_reuse_address, "the syslog listener must not set allow_reuse_address", p)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(syslog)")}
    need({"origin", "origin_id", "msg_hash"} <= cols, "db.init_db must add syslog_core's columns: %r" % sorted(cols), p)
    return p


def _syslog_pull_engine(sc, sp, conn, get, put, peer, p, token=None):
    """The pull rules (the syslog pull constraint), against a fake peer server on 127.0.0.1. The same helper is in
    all three regress.py files; the caller passes its own settings get/put and the peer's name."""
    import http.server
    import threading

    state = {"rows": [], "max": 0, "mode": "ok", "seen": []}

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            state["seen"].append((self.path, self.headers.get("Authorization")))
            if state["mode"] == "500":
                self.send_response(500)
                self.end_headers()
                return
            if state["mode"] == "redirect":
                self.send_response(302)
                self.send_header("Location", "http://127.0.0.1:%d/followed" % self.server.server_address[1])
                self.end_headers()
                return
            after = int(re.search(r"after_id=(\d+)", self.path).group(1))
            def newer(r):
                return not (isinstance(r, dict) and isinstance(r.get("id"), int)) or r["id"] > after
            body = json.dumps([r for r in state["rows"] if newer(r)]).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            if state["mode"] != "nomax":
                self.send_header("X-Syslog-Max-Id", str(state["max"]))
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = "http://127.0.0.1:%d" % server.server_address[1]
    sp.status.clear()

    def row(i, text, ip="192.0.2.1", at="2026-11-18T10:00:00Z"):
        r = sc.parse("<189>Nov 18 10:00:00 R1 %LINK-3-UPDOWN: " + text, ip)
        r.update(id=i, received_at=at, origin="local")
        return r

    def stored():
        return conn.execute("SELECT COUNT(*) FROM syslog WHERE origin = ?", (peer,)).fetchone()[0]

    def pull():
        return sp.pull_server(conn, peer, get, put, dedup_s=10)
    try:
        put(conn, "url_" + peer, url)
        if token:
            put(conn, "syslog_token_" + peer, token)
        conn.commit()
        need(pull() is None and state["seen"] == [], "a server that is not switched on was contacted", p)

        put(conn, "syslog_pull_" + peer, "1")
        conn.commit()
        state["rows"] = [row(i, "old %d" % i) for i in range(1, 6)]
        state["max"] = 5
        need(pull() == 0 and stored() == 0 and get(conn, "syslog_cursor_" + peer) == "5",
             "switching on must start from the newest message and copy no history (cursor %r)" % get(conn, "syslog_cursor_" + peer), p)

        state["rows"] += [row(i, "new %d" % i) for i in (6, 7, 8)]
        state["max"] = 8
        need(pull() == 3 and stored() == 3 and get(conn, "syslog_cursor_" + peer) == "8",
             "the next pull must store the 3 new rows and move the cursor to 8 (stored %d)" % stored(), p)
        path, auth = state["seen"][-1]
        need(path.startswith("/api/syslog?after_id=5&origin=local"), "the pull must ask for after_id=N&origin=local only: %s" % path, p)
        if token:
            need(auth == "Bearer " + token and token not in path, "the token must travel in the Authorization header, never in the URL", p)
        else:
            need(auth is None, "no token is set, but an Authorization header was sent", p)
        got = conn.execute("SELECT origin_id, origin, host, mnemonic FROM syslog WHERE origin = ? ORDER BY origin_id", (peer,)).fetchall()
        need([tuple(g)[:2] for g in got] == [(6, peer), (7, peer), (8, peer)] and got[0][2] == "R1" and got[0][3] == "%LINK-3-UPDOWN",
             "pulled rows must keep origin, origin_id and the parsed fields: %r" % ([tuple(g) for g in got],), p)

        # the same device line, received here and also pulled: stored once
        sc.insert(conn, sc.parse("<189>Nov 18 10:00:00 R1 %LINK-3-UPDOWN: dup", "192.0.2.5"), "2026-11-18 10:00:00")
        conn.commit()
        state["rows"].append(row(9, "dup", ip="192.0.2.5", at="2026-11-18T10:00:03Z"))
        state["max"] = 9
        need(pull() == 0 and stored() == 3 and get(conn, "syslog_cursor_" + peer) == "9",
             "a message this server already has must not be stored again, but the cursor moves on", p)

        # the other server was reset: its newest id is below our cursor
        state["rows"] = [row(1, "after the reset")]
        state["max"] = 1
        need(pull() == 1 and get(conn, "syslog_cursor_" + peer) == "1", "a reset peer must restart the cursor at 0 and pull again", p)

        # a failing peer: nothing stored, cursor kept, the error is shown, other servers are not affected.
        # It has a new row, so a client that did not refuse the answer would store it.
        state["rows"] = [row(1, "after the reset"), row(2, "while failing", at="2026-11-18T10:03:00Z")]
        state["max"] = 2
        for mode in ("500", "nomax", "redirect"):
            state["mode"] = mode
            before = (stored(), get(conn, "syslog_cursor_" + peer))
            sp.status.clear()
            pull()
            need((stored(), get(conn, "syslog_cursor_" + peer)) == before, "mode %s changed the stored rows or the cursor" % mode, p)
            need(sp.status.get(peer, {}).get("last_error"), "mode %s: the error was not recorded" % mode, p)
        state["mode"] = "ok"
        seen_before = len(state["seen"])
        for q in state["seen"]:
            need("/followed" not in q[0], "a redirect was followed", p)

        # junk rows are skipped, a good row after them is stored
        state["rows"] = ["junk", {"id": "7"}, {"id": 10, "source_ip": "192.0.2.1"}, row(11, "good", at="2026-11-18T10:05:00Z")]
        state["max"] = 11
        need(pull() == 1 and get(conn, "syslog_cursor_" + peer) == "11", "rows that are not usable must be skipped, not stop the pull", p)
        need(len(state["seen"]) > seen_before, "the fake peer was not asked", p)

        for bad in ("file:///etc/passwd", "ftp://127.0.0.1/", "http://user:pw@127.0.0.1/", "127.0.0.1"):
            try:
                sc.fetch(bad, 0)
                p.append("fetch() accepted %r; only http(s) addresses without a user name may be fetched" % bad)
            except ValueError:
                pass
    finally:
        server.shutdown()
        server.server_close()


@check("R42", "syslog pull: off until switched on, starts from now, one request shape, skips duplicates, survives a bad or reset peer, never follows redirects or non-http URLs, serves only its own rows")
def _():
    # Constraint 26. Everything another server sends is untrusted text; nothing is stored from a failed request.
    p = []
    m, conn = fresh_db()
    sc = _syslog_core()
    sp = importlib.import_module("app.syslog_pull")
    db = m["db"]
    _syslog_pull_engine(sc, sp, conn, db.get_setting, db.set_setting, "traffic", p)
    conn.close()

    m, conn = fresh_db()
    client = m["appmod"].app.test_client()
    url = "/api/settings/syslog-pull"
    state = client.get(url).get_json()
    need(set(state["servers"]) == {"traffic"} and not any(v["pull"] for v in state["servers"].values()),
         "pulling must be off for every server by default: %r" % state, p)
    r = client.put(url, json={"traffic": {"pull": True}})
    need(r.status_code == 400 and conn.execute("SELECT COUNT(*) FROM settings").fetchone()[0] == 0,
         "switching a server on without its URL must be a 400 that changes nothing: %s" % r.status_code, p)
    client.put("/api/settings/links", json={"traffic": "http://hub.example:8080"})
    r = client.put(url, json={"traffic": {"pull": True}})
    need(r.status_code == 200 and r.get_json()["servers"]["traffic"]["pull"] is True, "switching on with a URL set failed: %s" % r.status_code, p)
    for bad in ({"traffic": True}, {"traffic": {"pull": "yes"}}, {"nope": {"pull": True}}, {"butler": {"pull": True}}, {}, {"traffic": {"pull": True, "x": 1}},
                {"traffic": {"pull": False}, "nope": {"pull": True}}, [1], "x"):
        r = client.put(url, json=bad)
        need(r.status_code == 400, "%r was accepted (%s)" % (bad, r.status_code), p)
    need(client.get(url).get_json()["servers"]["traffic"]["pull"] is True, "a rejected PUT changed something (all or nothing)", p)
    db.set_setting(conn, "syslog_cursor_traffic", "42")
    conn.commit()
    client.put("/api/settings/links", json={"traffic": "http://other.example:8080"})
    need(db.get_setting(conn, "syslog_cursor_traffic") is None, "a different URL is a different server: its cursor must be forgotten", p)
    db.set_setting(conn, "syslog_cursor_traffic", "42")
    conn.commit()
    client.put(url, json={"traffic": {"pull": False}})
    need(db.get_setting(conn, "syslog_pull_traffic") is None and db.get_setting(conn, "syslog_cursor_traffic") is None,
         "switching off must delete the switch and the cursor", p)

    # only this server's own messages are served to a puller: a pulled row is never passed on
    sc.insert(conn, sc.parse("<189>Nov 18 10:00:00 R1 %LINK-3-UPDOWN: mine", "192.0.2.1"), db.sqlite_now())
    sc.insert(conn, dict(sc.parse("<189>Nov 18 10:00:00 R2 %LINK-3-UPDOWN: theirs", "192.0.2.2"), received_at=db.sqlite_now()),
              db.sqlite_now(), origin="traffic", origin_id=5)
    conn.commit()
    r = client.get("/api/syslog?after_id=0&origin=local")
    rows = r.get_json()
    need([x["host"] for x in rows] == ["R1"], "origin=local must return only rows this server received: %r" % ([x.get("host") for x in rows],), p)
    need(r.headers.get("X-Syslog-Max-Id", "").isdigit(), "X-Syslog-Max-Id header is missing", p)
    need(client.get("/api/syslog?after_id=x").status_code == 400, "a bad after_id must be a 400", p)
    did = add_device(conn, "192.0.2.1", "r1", "router")
    r = client.get("/api/syslog?minutes=5&device_id=%d" % did)
    need(r.status_code == 200 and [x["host"] for x in r.get_json()] == ["R1"], "the device_id filter must find the device's rows: %s %r" % (r.status_code, r.get_json()), p)
    need(client.get("/api/syslog?device_id=x").status_code == 400, "a bad device_id must be a 400", p)
    r = client.get("/api/syslog?minutes=5&q=mine")
    need(r.status_code == 200 and [x["host"] for x in r.get_json()] == ["R1"], "the q filter must work: %s" % r.status_code, p)
    page = client.get("/api/syslog?minutes=5").get_json()
    need(len(page) == 2 and all("raw" not in x and "msg_hash" not in x for x in page) and {x["origin"] for x in page} == {"local", "traffic"},
         "the page API must show both rows with their origin and without raw or msg_hash", p)

    src = read("topo/app/syslog_core.py")
    need("urlopen(" not in src.replace("opener.open(", "") and "Authorization" in src, "the pull must use the no-redirect opener, with the token in a header", p)
    need(re.search(r"token[^\n]*\{", src.split("def fetch")[1].split("def pull_once")[0].split("req = ")[0]) is None, "the token must not be built into the URL", p)
    return p


@check("R58", "IPsec VPN: real answers parse, only read-only commands that cannot print a key, an answer that is not understood deletes nothing, quiet first poll, one map line per tunnel, peers never stored")
def _():
    p = []
    m, conn = fresh_db()
    ssh, panos, pp, ios = m["ssh"], m["panos"], m["panos_parser"], m["ios"]
    from app import events, platforms, topology

    # ---- parsers, on sanitised real answers (and one written from Cisco's documented layout)
    real = ios.parse_vpn(sample("ios_crypto_session_detail.txt"))
    need(len(real) == 1 and (real[0]["name"], real[0]["peer_ip"], real[0]["local_ip"], real[0]["ike_version"], real[0]["status"],
                             real[0]["state"], real[0]["packets_in"], real[0]["packets_out"], real[0]["uptime"]) ==
         ("Tunnel100", "192.0.2.87", "198.51.100.171", "1", "up", "UP-ACTIVE", 330552, 330553, "2w1d"), "ios session: %r" % real, p)
    enc = ios.fill_vpn_encryption(real, ios.parse_vpn_transforms(sample("ios_crypto_ipsec_sa.txt")))
    need(enc[0]["encryption"] == "esp-256-aes esp-sha-hmac", "ios transform: %r" % enc[0]["encryption"], p)
    odd = {r["name"]: r for r in ios.parse_vpn(sample("ios_crypto_session_not_captured.txt"))}
    need(len(odd) == 2 and (odd["Tunnel200"]["status"], odd["Tunnel200"]["ike_state"], odd["Tunnel200"]["ike_version"]) == ("down", "down", "2"),
         "a negotiating tunnel must be down: %r" % odd.get("Tunnel200"), p)
    idle = odd.get("GigabitEthernet2", {})
    need((idle.get("status"), idle.get("ike_state"), idle.get("ipsec_state"), idle.get("ike_version"), idle.get("vrf"),
          idle.get("packets_in"), idle.get("packets_out")) == ("down", "up", "down", "", "BLUE", 7, 9),
         "UP-IDLE (IKE only) must be down, counters summed over the flows: %r" % idle, p)
    need(ios.parse_vpn("") == [] and ios.parse_vpn("\n  \n") == [], "an empty answer is 'no tunnels'", p)
    for junk in ("% Invalid input detected at '^' marker.", "        ^\n% Incomplete command.", "something else"):
        need(ios.parse_vpn(junk) is None, "%r must not read as a tunnel list" % junk[:30], p)
    flow = pp.parse_vpn_flow(sample("panos_vpn_flow.xml"))
    need(len(flow or []) == 1 and (flow[0]["name"], flow[0]["interface"], flow[0]["local_ip"], flow[0]["peer_ip"], flow[0]["status"]) ==
         ("TO-RTR-A", "tunnel.100", "192.0.2.87", "198.51.100.171", "up"), "panos flow: %r" % flow, p)
    down = pp.parse_vpn_flow(sample("panos_vpn_flow.xml").replace("<mon>up</mon>", "<mon>down</mon>"))
    need(down and down[0]["status"] == "down", "a tunnel monitor that says down must make the tunnel down", p)
    need(pp.parse_vpn_flow('<response status="success"><result><num_ipsec>0</num_ipsec></result></response>') == [], "no tunnels must be []", p)
    for junk in ("", "<x", '<response status="error"><msg>no</msg></response>', '<response status="success"><result></result></response>'):
        need(pp.parse_vpn_flow(junk) is None, "panos: %r must not read as a tunnel list" % junk[:40], p)

    # ---- every command is a read-only show that cannot print a configuration or a key; the capture tool holds the same line
    spec = importlib.util.spec_from_file_location("capture_output", "dev/capture_output.py")
    cap = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cap)
    pan, ios_plat = platforms.PANOS, platforms.IOS
    for cmd in [ios_plat["commands"]["vpn"], ios_plat["vpn_transform_command"]]:
        need(cap.allowed(cmd, False), "IOS VPN command refused as unsafe: %r" % cmd, p)
    for cmd in [pan["commands"]["vpn"], pan["vpn_flow_command"] % 1] + list(pan["vpn_commands"].values()):
        need(cap.allowed(cmd, True), "PAN-OS VPN command refused as unsafe: %r" % cmd, p)
    for cmd, xml in (("show running-config", False), ("show crypto key mypubkey rsa", False), ("clear crypto session", False),
                     ("configure terminal", False), ("show crypto isakmp key", False), ("<show><config><running/></config></show>", True),
                     ("<request><vpn/></request>", True), ("<test><vpn><ike-sa/></vpn></test>", True)):
        need(not cap.allowed(cmd, xml), "the capture tool would send %r" % cmd, p)

    # ---- the SSH collector: algorithms from the second command, which may fail; anything not understood fails the task
    asked = []
    answers = {}

    class _Conn:
        def send_command(self, cmd, **kw):
            asked.append(cmd)
            got = answers.get(cmd, "")
            if isinstance(got, Exception):
                raise got
            return got

        def disconnect(self):
            pass
    dev = {"mgmt_ip": "192.0.2.9", "platform": "cisco_ios", "role": "router"}

    def over_ssh():
        asked.clear()
        real_connect = ssh.ConnectHandler
        ssh.ConnectHandler = lambda **kw: _Conn()
        try:
            return list(ssh.run_tasks(dev, {"username": "u", "password": "p", "secret": ""}, ["vpn"]))[0]
        finally:
            ssh.ConnectHandler = real_connect
    show, more = ios_plat["commands"]["vpn"], ios_plat["vpn_transform_command"]
    answers.update({show: sample("ios_crypto_session_detail.txt"), more: sample("ios_crypto_ipsec_sa.txt")})
    got = over_ssh()
    need(got[1] and got[4][0]["encryption"] == "esp-256-aes esp-sha-hmac", "ssh vpn task: %r" % (got,), p)
    answers[more] = RuntimeError("timeout")
    got = over_ssh()
    need(got[1] and len(got[4]) == 1 and got[4][0]["encryption"] == "", "a failed algorithm command must keep the tunnels: %r" % (got,), p)
    answers[show] = ""
    got = over_ssh()
    need(got[1] and got[4] == [] and asked == [show], "no tunnels: ok, empty, and nothing else asked: %r %r" % (got, asked), p)
    answers[show] = "% Authorization failed."
    got = over_ssh()
    need(not got[1] and "% Authorization failed" in (got[3] or ""), "a '%%' answer must fail the task and say what the device said: %r" % (got,), p)
    for plat_name in ("snmp", "confetti_node"):
        need("vpn" not in platforms.tasks(platforms.get(plat_name)), "%s must not run the vpn task" % plat_name, p)

    # ---- the XML API collector
    replies = {pan["commands"]["vpn"]: sample("panos_vpn_flow.xml"), pan["vpn_commands"]["ike_sa"]: sample("panos_vpn_ike_sa.xml"),
               pan["vpn_commands"]["gateway"]: sample("panos_vpn_gateway.xml"),
               pan["vpn_commands"]["ipsec_sa"]: sample("panos_vpn_ipsec_sa.xml"),
               pan["vpn_commands"]["tunnel"]: sample("panos_vpn_tunnel.xml"), pan["vpn_flow_command"] % 2: sample("panos_vpn_flow_tunnel.xml")}
    sent = []

    class _Resp:
        status_code = 200

        def __init__(self, text):
            self.text = text

    class _Session:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def post(self, url, data=None, **kw):
            if data["type"] == "keygen":
                return _Resp('<response status="success"><result><key>K</key></result></response>')
            sent.append(data["cmd"])
            return _Resp(replies.get(data["cmd"], '<response status="error"><msg>denied</msg></response>'))

    def over_api():
        sent.clear()
        real_session = panos.requests.Session
        panos.requests.Session = _Session
        try:
            return list(panos.run_tasks({"mgmt_ip": "192.0.2.9"}, {"username": "u", "password": "p"}, ["vpn"]))[0]
        finally:
            panos.requests.Session = real_session
    got = over_api()
    t = (got[4] or [{}])[0]
    need(got[1] and (t.get("ike_state"), t.get("ike_version"), t.get("encryption"), t.get("selectors"), t.get("bytes_in"),
                     t.get("packets_out")) == ("up", "1", "A256 / SHA1", "0.0.0.0/0 0.0.0.0/0", 129049920, 1075440),
         "panos vpn task: %r" % (got[4],), p)
    need(all(c.startswith("<show>") for c in sent), "a command that is not <show>: %r" % sent, p)
    for key in list(replies):
        if key != pan["commands"]["vpn"]:
            del replies[key]
    got = over_api()
    need(got[1] and got[4][0]["ike_state"] == "" and got[4][0]["status"] == "up",
         "refused helper commands must keep the tunnel, IKE state unknown (not 'down'): %r" % (got,), p)
    replies[pan["commands"]["vpn"]] = '<response status="success"><result><num_ipsec>0</num_ipsec></result></response>'
    got = over_api()
    need(got[1] and got[4] == [] and len(sent) == 1, "no tunnels: one request only: %r" % sent, p)
    replies[pan["commands"]["vpn"]] = '<response status="success"><result></result></response>'
    need(not over_api()[1], "an answer that is not a tunnel list must fail the task", p)

    # ---- store, events, and "a failed task deletes nothing"
    a = add_device(conn, "192.0.2.1", "a")
    b = add_device(conn, "192.0.2.2", "b")

    def tunnel(name, peer, local, status="up", iface=None):
        return {"name": name, "peer_ip": peer, "interface": iface or name, "local_ip": local, "vrf": "", "ike_version": "2",
                "ike_state": status, "ipsec_state": status, "status": status, "state": status, "encryption": "x",
                "selectors": "", "packets_in": 1, "packets_out": 2, "bytes_in": None, "bytes_out": None, "uptime": ""}

    def poll(dev_id, rows):
        ssh.apply_result(conn, dev_id, "vpn", rows)
        conn.execute("INSERT INTO poll_history (device_id, transport, task, ok, started_at, received_at) VALUES (?, 'ssh', 'vpn', 1, '', '')", (dev_id,))
        conn.commit()
    kinds = lambda: [(r[0], r[1]) for r in conn.execute("SELECT kind, severity FROM events ORDER BY id")]
    count = lambda: conn.execute("SELECT COUNT(*) FROM vpn_tunnels WHERE device_id = ?", (a,)).fetchone()[0]
    one = tunnel("Tunnel1", "198.51.100.2", "198.51.100.1")
    poll(a, [one])
    poll(a, [one])
    need(kinds() == [] and count() == 1, "the first poll and an unchanged one must be silent: %r" % kinds(), p)
    poll(a, [dict(one, status="down", state="DOWN"), tunnel("Tunnel2", "198.51.100.9", "198.51.100.1")])
    need(sorted(kinds()) == [("vpn_added", "info"), ("vpn_state", "warning")], "one down and one new tunnel: %r" % kinds(), p)
    poll(a, [one])
    need(kinds()[2:] == [("vpn_state", "info"), ("vpn_removed", "warning")] and count() == 1, "back up and one gone: %r" % kinds(), p)
    for kind, change, item in (("vpn_state", "changed", "Tunnel1 to 198.51.100.2"), ("vpn_removed", "removed", "Tunnel2 to 198.51.100.9"),
                               ("vpn_added", "added", "Tunnel2 to 198.51.100.9")):
        row = conn.execute("SELECT subject, detail FROM events WHERE kind = ? ORDER BY id LIMIT 1", (kind,)).fetchone()
        d = events.describe(kind, row[0], row[1], "a")
        need((d["type"], d["change"], d["item"]) == ("VPN tunnel", change, item), "describe(%s): %r" % (kind, d), p)

    real_run = ssh.run_tasks
    ssh.run_tasks = lambda *x, **k: iter([("version", True, "", None, {}), ("vpn", False, None, "no answer", None)])
    try:
        m["poller"]._poll_device(a)
    finally:
        ssh.run_tasks = real_run
    need(count() == 1, "a failed vpn task deleted tunnels", p)

    # ---- the map: mirrored reports are one line, up only if both are up; unknown and two-owner peers are unknown nodes
    _put_iface(conn, a, "Lo0", "198.51.100.1")
    _put_iface(conn, b, "Lo0", "198.51.100.2")
    conn.commit()
    poll(b, [tunnel("Tunnel1", "198.51.100.1", "198.51.100.2")])
    poll(a, [one, tunnel("Tunnel3", "203.0.113.9", "198.51.100.1", "down")])
    lines_ = lambda: sorted((e["to"], e["label"], e["up"], len(e["details"])) for e in topology.build(conn, "ipsec")["edges"])
    need(lines_() == [("dev:%d" % b, "IPsec up", True, 2), ("ghost:peer:203.0.113.9", "IPsec down", False, 1)], "ipsec lines: %r" % lines_(), p)
    poll(b, [tunnel("Tunnel1", "198.51.100.1", "198.51.100.2", "down")])
    need(("dev:%d" % b, "IPsec down", False, 2) in lines_(), "one end down must draw the line down: %r" % lines_(), p)
    need(not [e for e in topology.build(conn, "lldp,bgp")["edges"] if e["layer"] == "ipsec"], "?layer= must leave IPsec out", p)
    # two tunnels between the same pair, matched by their addresses, not by their order
    _put_iface(conn, a, "Lo1", "198.51.100.11")
    _put_iface(conn, b, "Lo1", "198.51.100.12")
    conn.commit()
    poll(a, [one, tunnel("Tunnel9", "198.51.100.12", "198.51.100.11", "down")])
    poll(b, [tunnel("Tunnel9", "198.51.100.11", "198.51.100.12", "down"), tunnel("Tunnel1", "198.51.100.1", "198.51.100.2")])
    ends = sorted((e["label"], sorted(d["tunnel"] for d in e["details"])) for e in topology.build(conn, "ipsec")["edges"])
    need(ends == [("IPsec down", ["Tunnel9", "Tunnel9"]), ("IPsec up", ["Tunnel1", "Tunnel1"])], "two tunnels between one pair: %r" % ends, p)

    # ---- the API names the peer's device when exactly one owns the address, and stores nothing
    aliases = conn.execute("SELECT COUNT(*) FROM device_aliases").fetchone()[0]
    client = m["appmod"].app.test_client()
    rows = {(r["hostname"], r["name"]): r for r in client.get("/api/vpn").get_json()}
    need(rows[("a", "Tunnel1")]["peer_device_id"] == b and rows[("a", "Tunnel1")]["peer_hostname"] == "b", "peer not resolved: %r" % rows[("a", "Tunnel1")], p)
    third = add_device(conn, "192.0.2.3", "c")
    _put_iface(conn, third, "Lo0", "198.51.100.2")
    conn.commit()
    rows = {(r["hostname"], r["name"]): r for r in client.get("/api/vpn?device_id=%d" % a).get_json()}
    need(rows[("a", "Tunnel1")]["peer_device_id"] is None and len(rows) == 2, "an address on two devices must name none: %r" % rows, p)
    need(client.get("/api/vpn?device_id=x").status_code == 400, "a bad device_id must be 400", p)
    # a management address that sits on interfaces of two devices names neither of them
    _put_iface(conn, b, "Gi9", "192.0.2.2")
    _put_iface(conn, third, "Gi9", "192.0.2.2")
    conn.commit()
    poll(a, [one, tunnel("Tunnel8", "192.0.2.2", "198.51.100.1")])
    shared = [r for r in client.get("/api/vpn?device_id=%d" % a).get_json() if r["name"] == "Tunnel8"]
    need(shared and shared[0]["peer_device_id"] is None, "an ambiguous management address was resolved: %r" % shared, p)
    need(conn.execute("SELECT COUNT(*) FROM device_aliases WHERE value LIKE '198.51.100.%'").fetchone()[0] == 0
         and conn.execute("SELECT COUNT(*) FROM device_aliases").fetchone()[0] >= aliases, "a peer or interface address became an alias", p)
    need("peer_device_id" not in [r[1] for r in conn.execute("PRAGMA table_info(vpn_tunnels)")], "the peer's device must not be stored", p)
    found = client.get("/api/find?q=198.51.100.2").get_json()
    need(any(s["key"] == "vpn" and s["rows"] for s in found["sections"]), "Find must list a VPN peer address", p)
    poll(a, [])
    need(count() == 0, "a real 'no tunnels' answer must clear the rows", p)
    conn.close()
    return p


@check("R59", "Compare: a link whose state changed is 'changed' (not gone plus new), only shown layers count, and nothing is saved while a compare or snapshot is shown")
def _():
    p = []
    page = read("topo/templates/topology.html")
    need('src="/static/compare.js"' in page and "function buildCompare" not in page, "topology.html must use static/compare.js", p)
    writes = re.findall(r"fetch\('/api/topology/positions'", page)
    need(len(writes) == 2, "expected two position writes (save, clear), found %d: guard a new one and extend this check" % len(writes), p)
    node = shutil.which("node")
    if not node:
        if p:
            return p
        raise Skip("no node: static/compare.js was not run")

    def function_of(name):
        m = re.search(r"^function %s\((?:[^\n]*\}$|.*?^\})" % name, page, re.M | re.S)
        return m.group(0) if m else ""
    guards = "\n".join(function_of(n) for n in ("readOnlyView", "savePositions", "rearrange"))
    script = r"""
const c = require(__PATH__);
const node = (id) => ({ id: id, label: id, ghost: false, reachable: 1 });
const link = (from, to, layer, label, up) => ({ from: from, to: to, layer: layer, label: label, up: up });
const older = { taken_at: 't1', positions: {}, nodes: [node('a'), node('b'), node('c'), node('old')],
  edges: [link('a', 'b', 'bgp', 'BGP Established', true), link('a', 'b', 'ipsec', 'IPsec up', true), link('a', 'c', 'ospf', 'OSPF FULL', true),
          link('a', 'old', 'lldp', 'x - y', true)] };
const newer = { taken_at: 't2', positions: {}, nodes: [node('a'), node('b'), node('c'), node('new')],
  edges: [link('a', 'b', 'bgp', 'BGP Idle', false), link('a', 'b', 'ipsec', 'IPsec down', false), link('a', 'c', 'ospf', 'OSPF FULL', true),
          link('a', 'new', 'lldp', 'p - q', true)] };
const out = {};
const all = c.buildCompare(older, newer, x => x);
out.edges = all.edges.map(e => e.layer + ' ' + e.to + ' ' + e.cmp).sort();
out.nodes = all.nodes.map(n => n.id + ' ' + n.cmp).sort();
out.goneKey = c.edgeKey(all.edges.find(e => e.cmp === 'gone')).endsWith('|gone');
const only = c.buildCompare(older, newer, m => Object.assign({}, m, { edges: m.edges.filter(e => e.layer === 'ospf') }));
out.hidden = only.edges.map(e => e.cmp);
out.same = only.nodes.filter(n => n.id === 'b').map(n => n.cmp);

let viewSnap = null, comparing = false, treeOn = false, sent = 0;
const cmpOn = () => comparing, toast = () => {}, confirm = () => true;
const network = { getPositions: () => ({}) };
const fetch = () => { sent++; const p = { then: () => p, catch: () => p }; return p; };
__GUARDS__
savePositions(['a']); out.live = sent;
for (const mode of ['compare', 'snapshot']) {
  sent = 0; comparing = mode === 'compare'; viewSnap = mode === 'snapshot' ? {} : null;
  savePositions(['a']); rearrange(); out[mode] = sent;
}
console.log(JSON.stringify(out));
""".replace("__PATH__", json.dumps(os.path.abspath("topo/static/compare.js"))).replace("__GUARDS__", guards)
    tmp = os.path.join(TMP, "r59.js")
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(script)
    r = subprocess.run([node, tmp], capture_output=True, text=True)
    if r.returncode != 0:
        return p + ["node failed: %s" % r.stderr.strip()[:300]]
    got = json.loads(r.stdout)
    need(got["edges"] == ["bgp b changed", "ipsec b changed", "lldp new added", "lldp old gone", "ospf c same"], "links: %r" % got["edges"], p)
    need(got["nodes"] == ["a changed", "b changed", "c same", "new added", "old gone"], "nodes: %r" % got["nodes"], p)
    need(got["goneKey"], "a gone link needs its own id", p)
    need(got["hidden"] == ["same"] and got["same"] == ["same"], "a hidden layer's changes must not count: %r %r" % (got["hidden"], got["same"]), p)
    need(got["live"] == 1, "the live map must still save places", p)
    need(got["compare"] == 0 and got["snapshot"] == 0, "places were written while read-only: %r" % got, p)
    return p


@check("R60", "colours: every CSS variable a page uses exists, and every theme and colour layout defines the whole palette")
def _():
    p = []
    strip = lambda s: re.sub(r"/\*.*?\*/", "", s, flags=re.S)

    def blocks(path):
        for m in re.finditer(r"([^{}]+)\{([^{}]*)\}", strip(read(path))):
            yield " ".join(m.group(1).split()), set(re.findall(r"(--[\w-]+)\s*:", m.group(2)))
    theme = list(blocks("topo/static/theme.css"))
    palette = theme[0][1]
    need(len(theme) >= 5 and "--bg" in palette, "theme.css: no palette found", p)
    for path in ("topo/static/theme.css", "topo/static/layout.css"):
        for sel, names in blocks(path):
            if "--bg" in names and palette - names:
                p.append("%s %s misses %s" % (path, sel[-60:], " ".join(sorted(palette - names))))
    shared = set(re.findall(r"(--[\w-]+)\s*:", strip(read("topo/static/layout.css")))) | palette
    for f in sorted(glob.glob("topo/templates/*.html") + glob.glob("topo/static/*.js") + glob.glob("topo/static/*.css")):
        src = strip(read(f))
        local = set(re.findall(r"(--[\w-]+)\s*:", src)) | set(re.findall(r"setProperty\('(--[\w-]+)'", src))
        used = set(re.findall(r"var\(\s*(--[\w-]+)\s*\)", src)) | set(re.findall(r"themeColor\('(--[\w-]+)'", src))
        used |= set(re.findall(r"'(--(?:green|red|orange|pink|yellow|blue|cyan|purple|gray))'", src))
        for name in sorted(used - shared - local):
            p.append("%s uses %s, which no stylesheet defines" % (f, name))
    return p


@check("R61", "a command the device does not know is 'not supported': not a failure, skipped for a day (not on Poll now), nothing deleted; every task keeps its last result")
def _():
    p = []
    m, conn = fresh_db()
    ssh, poller, config = m["ssh"], m["poller"], m["config"]
    from app import platforms, pollerr
    show = platforms.IOS["commands"]["vpn"]
    invalid = "          ^\n% Invalid input detected at '^' marker."

    # ---- only IOS saying it does not know the VPN command counts
    answers = {}

    class _Conn:
        def send_command(self, cmd, **kw):
            return answers.get(cmd, "")

        def disconnect(self):
            pass

    def over_ssh(task, dev):
        real_connect = ssh.ConnectHandler
        ssh.ConnectHandler = lambda **kw: _Conn()
        try:
            return list(ssh.run_tasks(dev, {"username": "u", "password": "p", "secret": ""}, (task,)))[0]
        finally:
            ssh.ConnectHandler = real_connect
    router = {"mgmt_ip": "192.0.2.9", "platform": "cisco_ios", "role": "router"}
    answers[show] = invalid
    got = over_ssh("vpn", router)
    need(not got[1] and (got[3] or "").startswith(pollerr.UNSUPPORTED) and show in got[3], "an unknown VPN command: %r" % (got,), p)
    answers[show] = "% Authorization failed."
    got = over_ssh("vpn", router)
    need(not got[1] and not (got[3] or "").startswith(pollerr.UNSUPPORTED), "another '%%' answer is a failure: %r" % (got,), p)
    answers[platforms.IOS["commands"]["vlans"]] = invalid
    got = over_ssh("vlans", dict(router, role="switch"))
    need(not got[1] and not (got[3] or "").startswith(pollerr.UNSUPPORTED), "other tasks still fail on it: %r" % (got,), p)

    # ---- the poller: skip, keep the rows, ask again later and on Poll now
    dev = add_device(conn, "192.0.2.1", "old-router")
    conn.execute("INSERT INTO vpn_tunnels (device_id, name, peer_ip, status, last_seen) VALUES (?, 'Tunnel1', '198.51.100.2', 'up', '2026-01-01 00:00:00')", (dev,))
    conn.commit()
    why = pollerr.unsupported(show, "no crypto feature")
    asked = []
    reply = {"version": (True, None, {}), "lldp": (True, None, []), "vpn": (False, why, None)}

    def fake(device, creds, tasks=None):
        asked.append(tasks)
        for name in ("version", "lldp", "vpn"):
            if tasks is None or name in tasks:
                ok, error, parsed = reply[name]
                yield name, ok, "", error, parsed
    status = lambda: {r["task"]: dict(r) for r in conn.execute("SELECT * FROM task_status WHERE device_id = ?", (dev,))}
    device = lambda: conn.execute("SELECT fail_count, last_poll_error FROM devices WHERE id = ?", (dev,)).fetchone()
    real_run = ssh.run_tasks
    ssh.run_tasks = fake
    try:
        res = poller._poll_device(dev)
        need(res["vpn"].get("unsupported") and status()["vpn"]["state"] == "unsupported" and status()["version"]["state"] == "ok",
             "first poll: %r %r" % (res, status()), p)
        need(tuple(device()) == (0, ""), "an unsupported task must not mark the poll as failing: %r" % (tuple(device()),), p)
        first = status()["vpn"]["at"]
        res = poller._poll_device(dev)
        need(asked[-1] is not None and "vpn" not in asked[-1] and "version" in asked[-1], "it must not be asked again: %r" % (asked[-1],), p)
        need(res.get("vpn", {}).get("skipped") and status()["vpn"]["at"] == first, "a skipped task keeps its status: %r" % res.get("vpn"), p)
        poller.poll_now(dev)
        need(asked[-1] is None, "Poll now must ask for everything: %r" % (asked[-1],), p)
        conn.execute("UPDATE task_status SET at = datetime('now', '-25 hours') WHERE task = 'vpn'")
        conn.commit()
        poller._poll_device(dev)
        need(asked[-1] is None, "after the recheck time it must be asked again: %r" % (asked[-1],), p)
        keep = config.UNSUPPORTED_RECHECK_H
        config.UNSUPPORTED_RECHECK_H = 0
        poller._poll_device(dev)
        need(asked[-1] is None, "0 hours must ask on every poll", p)
        config.UNSUPPORTED_RECHECK_H = keep
        need(conn.execute("SELECT COUNT(*) FROM vpn_tunnels WHERE device_id = ?", (dev,)).fetchone()[0] == 1,
             "an unsupported answer deleted stored tunnels", p)

        # ---- a failed task is shown, with when it last worked
        good = status()["lldp"]["last_ok_at"]
        reply["lldp"] = (False, "the command for lldp did not finish in time", None)
        poller.poll_now(dev)
        row = status()["lldp"]
        need(row["state"] == "failed" and row["last_ok_at"] == good and good and "did not finish" in row["error"], "failed task: %r" % row, p)
        client = m["appmod"].app.test_client()
        listed = {d["id"]: d for d in client.get("/api/devices").get_json()}[dev]
        need(listed["failed_tasks"] == ["lldp"] and listed["fail_count"] == 0, "device list: %r" % listed.get("failed_tasks"), p)
        one = client.get("/api/devices/%d" % dev).get_json()
        need({t["task"]: t["state"] for t in one["tasks"]} == {"version": "ok", "lldp": "failed", "vpn": "unsupported"}, "device tasks: %r" % one.get("tasks"), p)
        need(one.get("failed_tasks") == ["lldp"], "one device (the map card reads it): %r" % one.get("failed_tasks"), p)
        reply["lldp"] = (True, None, [])
        poller.poll_now(dev)
        need(status()["lldp"]["state"] == "ok" and status()["lldp"]["error"] == "", "a good poll must clear it: %r" % status()["lldp"], p)

        # ---- a task that is no longer asked for does not stay behind
        ssh.run_tasks = lambda *x, **k: iter([("version", True, "", None, {})])
        poller.poll_now(dev)
        need(list(status()) == ["version"], "stale task rows: %r" % list(status()), p)
    finally:
        ssh.run_tasks = real_run
    client.delete("/api/devices/%d" % dev)
    need(conn.execute("SELECT COUNT(*) FROM task_status").fetchone()[0] == 0, "task results survived their device", p)

    # ---- the pages do not call an unsupported task a failure, and do not call a partly failed poll ok
    for page, text in (("devices.html", "!data.results[task].unsupported"), ("topology.html", "!res.data.results[t].unsupported"),
                       ("device.html", "r.unsupported ? ':not supported'"), ("dashboard.html", "failed_tasks")):
        need(text in read("topo/templates/" + page), "%s: missing %r" % (page, text), p)
    conn.close()
    return p


def _mapgeo(script):
    """Run a node script against static/mapgeo.js; it prints a JSON list of problems."""
    node = shutil.which("node")
    if not node:
        raise Skip("no node: static/mapgeo.js was not run")
    path = os.path.abspath("topo/static/mapgeo.js").replace("\\", "/")
    tmp = os.path.join(TMP, "mapgeo_check.js")
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write("const g = require(%s);\nconst bad = [];\nconst need = (ok, why) => { if (!ok) { bad.push(why); } };\n" % json.dumps(path)
                 + script + "\nconsole.log(JSON.stringify(bad));\n")
    r = subprocess.run([node, tmp], capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        return ["static/mapgeo.js did not run: " + r.stderr.strip()[:200]]
    return json.loads(r.stdout.strip().splitlines()[-1])


@check("R62", "AS areas: boxes of different AS do not meet unless their nodes do, a map without overlap keeps one box per AS, and no node is lost")
def _():
    p = []
    page = read("topo/templates/topology.html")
    need('src="/static/mapgeo.js"' in page and "asAreas(items, 2 * AS_PAD, others)" in page and "drawnAsAreas()" in page,
         "topology.html must draw the AS areas from asAreas in static/mapgeo.js", p)
    need("others.push(asRect(pos[id]))" in page, "the AS areas must be told where the nodes with no AS are", p)
    p += _mapgeo(r"""
const at = (id, asn, x, y) => ({ id: id, asn: asn, rect: { left: x - 55, right: x + 55, top: y - 32, bottom: y + 50 } });
const check = (name, items, wanted) => {
  const parts = g.asAreas(items, 20);
  const ids = [].concat(...parts.map((q) => q.ids)).sort();
  need(JSON.stringify(ids) === JSON.stringify(items.map((i) => i.id).sort()), name + ': every node must be in exactly one box');
  parts.forEach((q) => q.ids.forEach((id) => {
    const it = items.find((i) => i.id === id);
    need(String(it.asn) === String(q.asn), name + ': a node is in the box of another AS');
    need(it.rect.left >= q.box.left && it.rect.right <= q.box.right && it.rect.top >= q.box.top && it.rect.bottom <= q.box.bottom, name + ': a box does not hold its node');
  }));
  if (wanted !== undefined) { need(parts.length === wanted, name + ': expected ' + wanted + ' boxes, got ' + parts.length); }
  return parts;
};
const clash = (parts) => parts.some((a) => parts.some((b) => String(a.asn) !== String(b.asn) && g.rectsMeet(a.box, b.box, 20)));
check('apart', [at('a', 1, 0, 0), at('b', 1, 900, 0), at('c', 2, 0, 900), at('d', 2, 900, 900)], 2);
// AS 2 has one node beside each end of AS 1's triangle: one box for AS 2 would cover AS 1
const mixed = [at('a', 1, -340, -40), at('b', 1, 340, -40), at('c', 1, 0, 270), at('u7', 2, 560, 90), at('u8', 2, 60, 460)];
const m = check('far apart', mixed, 3);
need(!clash(m), 'boxes of two AS still meet');
need(m.filter((q) => String(q.asn) === '1').length === 1, 'the AS that did not have to be split was split');
// two nodes that touch cannot be separated; the far node of that AS must not make it worse, and it must finish
const touch = check('touching', [at('a', 1, 0, 0), at('b', 2, 40, 0), at('a2', 1, 1000, 0)]);
need(touch.length <= 3, 'touching nodes');
check('same place', [at('a', 1, 0, 0), at('a2', 1, 0, 0), at('b', 2, 0, 0), at('b2', 2, 0, 0)]);
// two AS interleaved in a row end up as boxes that do not meet
need(!clash(check('interleaved', [0, 1, 2, 3, 4, 5].map((i) => at('n' + i, i % 2, i * 300, 0)))), 'interleaved AS still meet');
// another AS sits between the 2nd and 3rd node of a row: the first split (at the wider gap) was not needed and is undone
const row = check('row', [at('a', 1, 0, 0), at('b', 1, 900, 0), at('c', 1, 1200, 0), at('z', 2, 1050, 0)], 3);
need(row.some((q) => q.ids.join() === 'a,b'), 'two parts that need not be apart were not joined again: ' + row.map((q) => q.ids.join('+')));
// found on the mock lab in Compare: one router is 1 px too close to a far-apart AS. That touch cannot be helped, and it
// must not bring the big box back over the other routers
const near = check('near miss', [at('d1', 65000, -340, -40), at('d2', 65000, 340, -40), at('d3', 65000, 0, 270),
  at('u7', 64501, 469, -23), at('u8', 64501, 31, 396)], 3);
need(near.filter((q) => String(q.asn) === '64501').length === 2 && near.some((q) => q.ids.length === 3), 'near miss: ' + near.map((q) => q.asn + ':' + q.ids.join('+')));
need(g.asAreas([], 20).length === 0, 'an empty map');
// a node with no AS between two nodes of one AS: the box is split round it, and it gets no box of its own
const plain = at('x', 0, 500, 0).rect, pair = [at('a', 1, 0, 0), at('b', 1, 1000, 0)];
const round = g.asAreas(pair, 20, [plain]);
need(round.length === 2 && round.every((q) => String(q.asn) === '1' && !g.rectsMeet(q.box, plain, 0)), 'an AS box covers a node with no AS: ' + round.map((q) => q.ids.join()));
need(g.asAreas(pair, 20, [at('y', 0, 500, 900).rect]).length === 1, 'a node with no AS far away split the box');
""")
    return p


@check("R63", "an unknown node seen by several devices is moved only when it is far outside them, and always to a place inside, so a second look leaves it")
def _():
    p = []
    page = read("topo/templates/topology.html")
    need("sharedOutliers(edges, pos, box, inSite)" in page and "sharedCandidates(g.owners, pos, box)" in page
         and "var box = deviceBox(pos, UNKNOWN_OUT);" in page, "tuckUnknown must use mapgeo.js for shared unknown nodes", p)
    need("layoutMode === 'site' ? siteRects(pos)" in page, "By site must keep unknown nodes out of the site boxes", p)
    p += _mapgeo(r"""
const pos = { 'dev:1': { x: 0, y: 0 }, 'dev:2': { x: 800, y: 0 }, 'dev:3': { x: 400, y: 200 },
  'ghost:far': { x: 400, y: 900 }, 'ghost:near': { x: 400, y: 440 }, 'ghost:one': { x: 400, y: 1500 },
  'ghost:mixed': { x: -900, y: 900 }, 'ghost:other': { x: -900, y: 950 }, 'subnet:x': { x: 0, y: 2000 } };
const e = (a, b) => ({ from: a, to: b });
const edges = [e('dev:1', 'ghost:far'), e('ghost:far', 'dev:2'), e('dev:1', 'ghost:near'), e('dev:2', 'ghost:near'),
  e('dev:1', 'ghost:one'), e('dev:1', 'ghost:one'), e('dev:1', 'ghost:mixed'), e('ghost:other', 'ghost:mixed'), e('dev:1', 'subnet:x'), e('dev:2', 'subnet:x')];
const box = g.deviceBox(pos, 250);
need(box.left === -250 && box.right === 1050 && box.top === -250 && box.bottom === 450, 'the box is around the devices only: ' + JSON.stringify(box));
const out = g.sharedOutliers(edges, pos, box);
need(JSON.stringify(out.map((o) => o.id)) === '["ghost:far"]', 'only the far unknown node seen by several devices may move: ' + out.map((o) => o.id));
const places = g.sharedCandidates(out[0].owners, pos, box);
need(places.length > 20 && places.every((c) => g.inBox(box, c)), 'every candidate must be inside the box');
need(places[0].far === 0 && places[0].x === 400 && places[0].y === 0, 'the rings are around the middle of the devices that see it');
places.forEach((c) => { const moved = Object.assign({}, pos, { 'ghost:far': c });
  if (g.sharedOutliers(edges, moved, g.deviceBox(moved, 250)).length) { need(false, 'a moved node would move again'); } });
need(g.deviceBox({ 'ghost:far': { x: 1, y: 1 } }, 250) === null && g.sharedOutliers(edges, pos, null).length === 0, 'no device: nothing moves');
// By site: a node inside the box of devices moves too when its place is refused (a site box), and only then
const all = () => true, none = () => false;
const wide = { left: -1e6, right: 1e6, top: -1e6, bottom: 1e6 };
need(g.sharedOutliers(edges, pos, wide, none).length === 0, 'a node in an allowed place inside the box moved');
need(g.sharedOutliers(edges, pos, wide, all).length > 0, 'a node in a refused place inside the box did not move');
""")
    return p


@check("R64", "the map name of a device is only a label: the hostname, identity, peer matching and device type stay, bad names are refused, and it is not offered on an old or compared map")
def _():
    p = []
    m, conn = fresh_db()
    from app import history, topology
    client = m["appmod"].app.test_client()
    dev = add_device(conn, "192.0.2.1", "edge-rtr")
    other = add_device(conn, "192.0.2.2", "core-rtr")
    conn.commit()
    url = "/api/devices/%d/display-name" % dev
    node = lambda: [n for n in topology.build(conn)["nodes"] if n["device_id"] == dev][0]
    row = lambda: dict(conn.execute("SELECT hostname, key, display_name FROM devices WHERE id = ?", (dev,)).fetchone())
    aliases = lambda: sorted(tuple(r) for r in conn.execute("SELECT kind, value, device_id FROM device_aliases"))
    before, known, kind = row(), aliases(), node()["device_type"]
    need(node()["label"] == "edge-rtr" == node()["hostname"], "no map name: the label is the hostname", p)
    r = client.put(url, json={"name": "  Core Switch Firewall  "})
    need(r.status_code == 200 and node()["label"] == "Core Switch Firewall" and node()["hostname"] == "edge-rtr", "rename: %r %r" % (r.status_code, node()), p)
    need(row()["hostname"] == before["hostname"] and row()["key"] == before["key"] and aliases() == known, "a map name changed the identity: %r" % row(), p)
    need(node()["device_type"] == kind, "words in a map name must not change the device type: %r" % node()["device_type"], p)
    ctx = dict(topology.lldp_context(conn), names=topology.name_owners(conn))
    need(topology.resolve_lldp(ctx, other, None, None, None, "Core Switch Firewall")[0] is None, "a neighbor was matched by a map name", p)
    need(topology.resolve_lldp(ctx, other, None, None, None, "edge-rtr")[0] == dev, "the hostname must still match", p)
    for bad in ({"name": "x" * 65}, {"name": "a\nb"}, {"name": 7}, {}):
        need(client.put(url, json=bad).status_code == 400, "accepted %r" % bad, p)
    need(row()["display_name"] == "Core Switch Firewall", "a refused name changed the stored one", p)
    need(client.put("/api/devices/99999/display-name", json={"name": "a"}).status_code == 404, "an unknown device must be a 404", p)
    client.put(url, json={"name": ""})
    need(node()["label"] == "edge-rtr" and row()["display_name"] == "", "an empty name goes back to the hostname", p)
    # An unknown node: named through /api/topology/names, and what was seen stays in hostname.
    _put_adj(conn, dev, "bgp", "203.0.113.9")
    conn.commit()
    gid = "ghost:peer:203.0.113.9"
    ghost = lambda: [n for n in topology.build(conn)["nodes"] if n["id"] == gid][0]
    put = lambda body: client.put("/api/topology/names", json=body)
    shape = history._shape(topology.build(conn))
    r = put({"target": gid, "name": " ISP router "})
    need(r.status_code == 200 and ghost()["label"] == "ISP router" and ghost()["hostname"] == "203.0.113.9", "unknown node rename: %r %r" % (r.status_code, ghost()), p)
    need(history._shape(topology.build(conn)) == shape, "a map name alone counts as a map change", p)
    need(aliases() == known, "a map name of an unknown node became an alias", p)
    for bad in ({"target": "dev:%d" % dev, "name": "a"}, {"target": gid, "name": "x" * 65}, {"target": gid, "name": "a\nb"}, {"name": "a"}, {"target": gid}):
        need(put(bad).status_code == 400, "accepted %r" % bad, p)
    need(ghost()["label"] == "ISP router", "a refused name changed the stored one", p)
    put({"target": gid, "name": ""})
    need(ghost()["label"] == "203.0.113.9", "an empty name goes back to the address", p)
    page = read("topo/templates/topology.html")
    need("(node.ghost || (node.device_id !== null && node.device_id !== undefined)) && !readOnlyView(); }" in page and "disabled: !canRename(node)" in page,
         "topology.html: Rename must be off for subnets and on an old or compared map", p)
    need("all.filter(function (n) { return devMatches(n, q); })" in page, "topology.html: the Unknown list must still find a renamed node by its address", p)
    need("(n.hostname || '').toLowerCase().indexOf(q)" in page, "topology.html: the device search must still find a renamed device by hostname", p)
    conn.close()
    return p


@check("R65", "Shuffle picks layouts fairly: on the timer and on a page load after the pick ran out, every layout can come up (the viewer's own too) and never the last one again")
def _():
    node = shutil.which("node")
    if not node:
        raise Skip("no node: static/theme.js was not run")
    script = "const head = %s;\nconst late = '';\n" % json.dumps(read("topo/static/theme.js")) + r"""
const vm = require('vm');
const bad = [];
let now = 1e12;
const KEY = 'confetti-topo-theme-shuffle';
function openPage(store, layouts) {
  const attrs = {};
  let timer = null;
  const quiet = () => {};
  const el = { getAttribute: (k) => (k in attrs ? attrs[k] : null), setAttribute: (k, v) => { attrs[k] = v; },
               removeAttribute: (k) => { delete attrs[k]; } };
  const ctx = {
    document: { documentElement: el, getElementById: () => null, querySelector: () => null, querySelectorAll: () => [],
                addEventListener: quiet, dispatchEvent: quiet, body: null, readyState: 'loading' },
    localStorage: { getItem: (k) => (k in store ? store[k] : null), setItem: (k, v) => { store[k] = String(v); },
                    removeItem: (k) => { delete store[k]; } },
    matchMedia: () => ({ matches: false, addEventListener: quiet }),
    setTimeout: (fn) => { timer = fn; return 1; }, clearTimeout: quiet, setInterval: quiet, Event: function () {},
    Date: { now: () => now }, Math, JSON, console, fetch: () => new Promise(quiet), addEventListener: quiet,
    location: {}, navigator: {},
  };
  ctx.window = ctx;
  vm.createContext(ctx);
  vm.runInContext(head, ctx);
  if (layouts && late) { vm.runInContext(late, ctx); }
  return { layout: () => attrs['data-layout'] || 'classic', fire: () => { const f = timer; timer = null; f(); } };
}
const expire = (store) => { now = JSON.parse(store[KEY]).until + 1; };
function judge(name, seen, repeats) {
  ['classic', 'retro95', 'msdos'].forEach((l) => { if (!seen[l]) { bad.push(name + ': ' + l + ' is never picked'); } });
  if (repeats) { bad.push(name + ': the same layout twice in a row, ' + repeats + ' times'); }
}
function run(name, own, step) {
  const store = { 'confetti-topo-theme': 'shuffle', 'confetti-topo-layout': own };
  let page = openPage(store, true), was = page.layout(), repeats = 0;
  const seen = {};
  for (let i = 0; i < 600; i++) {
    page = step(store, page);
    const shown = page.layout();
    seen[shown] = true;
    if (shown === was) { repeats++; }
    was = shown;
  }
  judge(name, seen, repeats);
}
run('timer', 'classic', (store, page) => { expire(store); page.fire(); return page; });
for (const own of ['classic', 'msdos']) {
  run('page load, own layout ' + own, own, (store) => { expire(store); return openPage(store, true); });
}
console.log(JSON.stringify(bad));
"""
    tmp = os.path.join(TMP, "shuffle_check.js")
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(script)
    r = subprocess.run([node, tmp], capture_output=True, text=True, timeout=120)
    if r.returncode != 0:
        return ["static/theme.js did not run: " + r.stderr.strip()[:300]]
    return json.loads(r.stdout.strip().splitlines()[-1])


@check("R66", "an unknown LLDP neighbor with a known device's name is only flagged: nothing is stored or matched, and the Dashboard asks before adding it")
def _():
    p = []
    m, conn = fresh_db()
    from app import lldp_crawl as crawl
    ssh = m["ssh"]
    did = add_device(conn, "192.0.2.1", "r1")
    other = add_device(conn, "192.0.2.2", "SW-9.example.net")

    def nb(ip, name, port):
        return dict(local_if=port, remote_chassis=port, remote_sysname=name, remote_port="Gi0/1", remote_mgmt_ip=ip)
    ssh.apply_result(conn, did, "lldp", [nb("192.0.2.50", "sw-9.lab.local", "Gi1"), nb("192.0.2.51", "new-box", "Gi2"),
                                          nb("192.0.2.52", "", "Gi3"), nb("192.0.2.53", "192.0.2.99", "Gi4")])
    add_device(conn, "192.0.2.3", "192.0.2.3")
    conn.commit()
    before = conn.total_changes
    got = {u["ip"]: u.get("same_name") for u in crawl.unknown_neighbors(conn)}
    need(conn.total_changes == before, "reading the unknown neighbors wrote to the database", p)
    need(got.get("192.0.2.50") == [{"id": other, "hostname": "SW-9.example.net"}],
         "a known device with the same short name is not reported: %r" % got.get("192.0.2.50"), p)
    for ip, why in (("192.0.2.51", "a new name"), ("192.0.2.52", "an empty name"), ("192.0.2.53", "an IP address as a name")):
        need(got.get(ip) == [], "%s must flag no device: %r" % (why, got.get(ip)), p)
    row = conn.execute("SELECT remote_device_id FROM lldp_neighbors WHERE remote_mgmt_ip = '192.0.2.50'").fetchone()
    need(row["remote_device_id"] is None, "a name match was stored as the neighbor's device", p)
    need(conn.execute("SELECT COUNT(*) FROM device_aliases WHERE value = '192.0.2.50'").fetchone()[0] == 0,
         "a name match was stored as an alias", p)
    conn.close()
    page = read("topo/templates/dashboard.html")
    body = page[page.find("function adoptNeighbor("):]
    ask, send = body.find("confirm("), body.find("/api/lldp/adopt")
    need("same_name" in body[:ask] and 0 <= ask < send, "the Dashboard must ask before it adds a neighbor with a known name", p)
    return p


@check("R67", "dashgrid.js: columns are counted without the widgets' own sizes, a window resize sorts an Auto sort layout again, a size the viewer set is never sorted away")
def _():
    # Constraint 49. A span saved on a wide window adds grid columns of its own on a narrow one; counting them left the
    # dashboard broken after a window resize.
    p = []
    js = read("topo/static/dashgrid.js")

    def func(name):
        a = js.find("function %s(" % name)
        b = js.find("\n    }\n", a)
        return js[a:b] if a >= 0 else ""

    cols = func("columns")
    off, count = cols.find("style.gridColumn = ''"), cols.find("gridTemplateColumns")
    need(0 <= off < count, "columns() must take the widgets' own sizes off before it counts the grid's columns", p)
    need("autoSort()" in func("refit") and "state.auto" in func("refit"), "refit() must sort an Auto sort layout again", p)
    need("setTimeout(refit" in js, "a window resize must call refit()", p)
    need("state.auto = false" in func("takeOver"), "moving or resizing must end Auto sort's hold on the layout", p)
    need(js.count("takeOver();") >= 3, "move, resize and double-click must all call takeOver()", p)
    need("changed && state.auto" in js, "folding a widget may sort again only while the layout is Auto sort's own", p)
    need("state.base" in func("autoSort"), "Auto sort must start from the order before the first sort", p)
    return p


@check("R67-sync", "dashgrid.js is byte-identical in confetti-traffic and confetti-topo")
def _():
    repo = os.path.join(ROOT, "..", "confetti-traffic")
    if not os.path.isdir(repo):
        raise Skip("%s is not next to this repo, cannot compare" % repo)
    theirs = os.path.join(repo, "hub", "static", "dashgrid.js")
    mine = os.path.join(ROOT, "topo", "static", "dashgrid.js")
    if not os.path.exists(theirs):
        return ["%s does not exist" % theirs]
    return [] if _lf_bytes(mine) == _lf_bytes(theirs) else ["%s differs from %s" % (mine, theirs)]


@check("R68", "a degraded AS: only eBGP sessions count, the answer is the same whatever layers are shown, a session is down if either end says so, nothing is stored")
def _():
    # Constraint 50.
    p = []
    m, conn = fresh_db()
    from app import topology
    a, b, c = (add_device(conn, "192.0.2.%d" % n, name) for n, name in ((1, "a"), (2, "b"), (3, "c")))

    def adj(dev, ip, local_as, remote_as, peer=None, state="Established", proto="bgp"):
        conn.execute("INSERT INTO adjacencies (device_id, proto, peer_ip, peer_device_id, remote_as, local_as, state, "
                     "last_seen) VALUES (?, ?, ?, ?, ?, ?, ?, '2026-01-01 00:00:00')",
                     (dev, proto, ip, peer, remote_as, local_as, state))
    adj(a, "192.0.2.2", 65001, 65002, b)
    adj(b, "192.0.2.1", 65002, 65001, a)
    adj(a, "198.51.100.1", 65001, 64999)           # eBGP to an unknown peer
    adj(b, "192.0.2.3", 65002, 65002, c)           # iBGP
    adj(c, "192.0.2.2", 65002, 65002, b)
    adj(a, "198.51.100.9", None, None, state="DOWN", proto="ospf")
    conn.commit()

    def health(layer=None):
        return topology.build(conn, layer)["as_status"]

    def put(state, where, *args):
        conn.execute("UPDATE adjacencies SET state = ? WHERE " + where, (state,) + args)
        conn.commit()

    def h(ebgp, down=0, state="ok", devices=0, devices_down=0):
        return {"ebgp": ebgp, "down": down, "state": state, "devices": devices, "devices_down": devices_down}

    def ok(n, devices):
        return h(n, devices=devices)
    healthy = {"65001": ok(2, 1), "65002": ok(1, 2), "64999": ok(1, 0)}

    def reach(value, *ids):
        for i in ids:
            conn.execute("UPDATE devices SET reachable = ? WHERE id = ?", (value, i))
        conn.commit()
    need(health() == healthy, "all up: %r" % health(), p)
    put("Idle", "device_id = ? AND proto = 'bgp' AND remote_as = 65002", c)
    need(health()["65002"] == ok(1, 2), "an iBGP session that is down must not degrade the AS: %r" % health(), p)
    put("Idle", "device_id = ? AND peer_device_id = ?", b, a)   # one end only
    want = {"65001": h(2, 1, "degraded", 1), "65002": h(1, 1, "degraded", 2), "64999": ok(1, 0)}
    before = conn.total_changes
    for layer in (None, "bgp", "lldp", "ospf", "none"):
        need(health(layer) == want, "layer %r: %r" % (layer, health(layer)), p)
    need(conn.total_changes == before, "building the map wrote to the database", p)
    hidden = topology.build(conn, "lldp")
    need(not hidden["edges"] and not [n for n in hidden["nodes"] if n["ghost"]],
         "with BGP hidden the AS health must add no link and no unknown node", p)
    # The other end alone, then flapping alone.
    put("Established", "proto = 'bgp'")
    put("Idle", "device_id = ? AND peer_device_id = ?", a, b)
    need(health() == want, "only the lower id's row down: %r" % health(), p)
    put("Established", "proto = 'bgp'")
    conn.execute("UPDATE adjacencies SET flapping = 1 WHERE proto = 'bgp'")
    conn.commit()
    need(health() == healthy, "flapping must not degrade an AS: %r" % health(), p)
    # Red: eBGP down and every known device of the AS does not answer ping (NULL = not checked is not down).
    reach(0, b, c)
    need(health()["65002"] == h(1, 0, "ok", 2, 2), "devices down with eBGP up must draw nothing: %r" % health(), p)
    put("Idle", "device_id = ? AND peer_device_id = ?", a, b)
    need(health()["65002"] == h(1, 1, "down", 2, 2), "all devices down and eBGP down is red: %r" % health(), p)
    need(health("lldp")["65002"]["state"] == "down", "red must not depend on the layers shown", p)
    need(health()["65001"]["state"] == "degraded", "an AS whose device was not checked is not red: %r" % health(), p)
    reach(1, c)
    need(health()["65002"] == h(1, 1, "degraded", 2, 1), "one device still up is orange: %r" % health(), p)
    reach(None, c)
    need(health()["65002"]["state"] == "degraded", "a device not checked is not down: %r" % health(), p)
    put("Idle", "peer_ip = ?", "198.51.100.1")
    need(health()["64999"] == h(1, 1, "degraded"), "an AS of unknown peers only is never red: %r" % health(), p)
    page = read("topo/templates/topology.html")
    need("asStatus = (!comparing && data.as_status) || {};" in page, "topology.html: no AS mark while comparing", p)
    need("ctx.strokeStyle = themeColor(bad ? asColour(bad)" in page and "ctx.fillStyle = themeColor(bad ? asColour(bad)" in page
         and "return h.state === 'down' ? '--red' : '--orange';" in page
         and page.count("asRow(info, node.asn)") == 2,
         "topology.html: the AS box and the node card must show a degraded AS orange and a down AS red", p)
    need("title.text + (bad && part === asHover ? ' ' + asHealthWhy(bad) : '')" in page,
         "topology.html: an AS box must give the reason only while it is pointed at", p)
    conn.close()
    return p


@check("R69", "parallel links run close together, one lane each at any length, and link labels are placed so they cover no other label or node")
def _():
    # Constraint 51.
    node = shutil.which("node")
    if not node:
        raise Skip("no node: static/mapgeo.js was not run")
    script = "const geo = require(%s);\n" % json.dumps(os.path.abspath("topo/static/mapgeo.js")) + r"""
const bad = [];
const GAP = 18;
const layers = ['lldp', 'bgp', 'ospf', 'ipsec', 'default', 'connected', 'lldp'];
// Seven links between the same two nodes, some stored the other way round.
const links = layers.map((l, i) => ({ id: 'e' + i, layer: l, from: i % 3 ? 'dev:1' : 'dev:2', to: i % 3 ? 'dev:2' : 'dev:1' }));
const lanes = geo.laneOffsets(links, GAP);
const side = (e) => (e.from === 'dev:1' ? 1 : -1) * lanes[e.id];     // seen from one end of the pair
const got = links.map(side).sort((a, b) => a - b);
if (JSON.stringify(got) !== JSON.stringify([-3, -2, -1, 0, 1, 2, 3].map((n) => n * GAP))) { bad.push('lanes of seven links: ' + got); }
const shuffled = geo.laneOffsets(links.slice().reverse(), GAP);
if (links.some((e) => shuffled[e.id] !== lanes[e.id])) { bad.push('a lane must not depend on the order the links arrive in'); }
if (geo.laneOffsets([links[0]], GAP)[links[0].id] !== 0 || geo.laneSmooth(0, 300) !== false) { bad.push('one link must be straight'); }
// The curve vis draws (its own formula, written out here) has its middle where the lane says, at any length and direction.
function visMiddle(a, b, s) {
  const dx = b.x - a.x, C = a.y - b.y, R = Math.hypot(dx, C), g = s.roundness, cw = s.type === 'curvedCW';
  const e = (Math.atan2(C, dx) + ((cw ? g : -g) * 0.5 + 0.5) * Math.PI) % (2 * Math.PI), d = (g * 0.5 + 0.5) * R;
  const via = { x: a.x + d * Math.sin(e), y: a.y + d * Math.cos(e) };
  return { x: 0.25 * a.x + 0.5 * via.x + 0.25 * b.x, y: 0.25 * a.y + 0.5 * via.y + 0.25 * b.y };
}
for (const [bx, by] of [[200, 0], [900, 0], [0, 500], [-300, -400], [2500, 100]]) {
  const a = { x: 0, y: 0 }, b = { x: bx, y: by }, len = Math.hypot(bx, by);
  for (const off of [GAP, -GAP, 3 * GAP, -3 * GAP]) {
    const s = geo.laneSmooth(off, len), m = visMiddle(a, b, s), mine = geo.curvePoint(a, b, s, 0.5);
    const away = (m.x * by - m.y * bx) / len;      // signed distance from the straight line
    const want = Math.min(Math.abs(off), 0.32 * len) * Math.sign(off);
    if (Math.abs(away - want) > 1) { bad.push('length ' + Math.round(len) + ', lane ' + off + ': vis draws it ' + away.toFixed(1)); }
    if (Math.hypot(mine.x - m.x, mine.y - m.y) > 0.01) { bad.push('curvePoint differs from the curve vis draws'); }
  }
}
// Labels: seven 150 x 14 labels that all want the same point, beside a node. None may cover another or the node.
const spots = [{ x: 0, y: 0 }];
for (let k = 1; k < 12; k++) { spots.push({ x: 0, y: -k * 16 }, { x: 0, y: k * 16 }); }
const nodeBox = { left: -20, right: 20, top: -20, bottom: 20 };
const placed = geo.placeLabels([0, 1, 2, 3, 4, 5, 6].map((i) => ({ id: 'l' + i, w: 150, h: 14, spots: spots })), [nodeBox]);
const boxes = Object.keys(placed).map((k) => placed[k]);
const over = (a, b) => a.left < b.right && a.right > b.left && a.top < b.bottom && a.bottom > b.top;
if (boxes.length !== 7) { bad.push('a label was not placed'); }
boxes.forEach((a, i) => {
  if (over(a, nodeBox)) { bad.push('a label covers a node'); }
  boxes.slice(i + 1).forEach((b) => { if (over(a, b)) { bad.push('two labels cover each other'); } });
});
// With no free spot the least covered one is taken, and the label is still there.
const full = geo.placeLabels([{ id: 'x', w: 10, h: 10, spots: [{ x: 0, y: 0 }, { x: 22, y: 0 }] }], [nodeBox]);
if (!full.x || full.x.left !== 17) { bad.push('no free spot: the least covered one must be taken'); }
// A label asking for a gap moves on from a spot that only just clears the first one, and is placed with no roomy spot.
const two = (spots2) => geo.placeLabels([{ id: 'a', w: 100, h: 14, gap: 14, spots: [{ x: 0, y: 0 }] },
                                          { id: 'b', w: 100, h: 14, gap: 14, spots: spots2 }], []);
const g = two([{ x: 0, y: 16 }, { x: 0, y: 40 }]);
if (g.b.top - g.a.bottom < 14) { bad.push('labels must stand a gap apart where there is a spot for it'); }
const far = two([{ x: 0, y: 16 }, { x: 0, y: 17 }, { x: 0, y: 18 }, { x: 0, y: 19 }, { x: 0, y: 20 }, { x: 0, y: 21 }, { x: 0, y: 22 }, { x: 0, y: 400 }]);
if (far.b.top !== 9) { bad.push('a gap is not worth a label far from its line'); }
const tight = two([{ x: 0, y: 16 }]);
if (!tight.b || tight.b.top !== 9) { bad.push('with no roomy spot the free one is taken'); }
console.log(JSON.stringify([...new Set(bad)]));
"""
    tmp = os.path.join(TMP, "lanes_check.js")
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(script)
    r = subprocess.run([node, tmp], capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        return ["static/mapgeo.js did not run: " + r.stderr.strip()[:300]]
    p = json.loads(r.stdout.strip().splitlines()[-1])
    page = read("topo/templates/topology.html")
    need("return withLanes(bundleEdges.concat(" in page, "topology.html: the links must get their lanes", p)
    need("setTimeout(fitLanes, 0)" in page, "topology.html: the lanes must be fitted again when nodes move", p)
    need("network.on('afterDrawing', drawLinkLabels)" in page and "label: '',                  // the page draws" in page,
         "topology.html: the page, not vis, must draw the link labels", p)
    need("it.gap = it.size + 4;" in page, "topology.html: link labels must ask for a gap", p)
    need("placeLabels(items, nodes.concat(titleRects(pos), groupTagRects, screenWalls()))" in page, "topology.html: labels must keep off nodes and area titles", p)
    need("labelAt(params.pointer.canvas)" in page, "topology.html: a click on a label must pick its link", p)
    return p


@check("R70", "on a big map: the names asked for stay readable, a search fades the links, an opened bundle can be closed, and Labels Off hides bundle counts")
def _():
    # Constraint 52.
    node = shutil.which("node")
    if not node:
        raise Skip("no node: the page's functions were not run")
    page = read("topo/templates/topology.html")

    def fn(name):
        m = re.search(r"^function %s\(.*?^}\n" % name, page, re.M | re.S) or re.search(r"^function %s\([^\n]*}\n" % name, page, re.M)
        return m.group(0) if m else "function %s() { throw new Error('missing: %s'); }\n" % (name, name)

    script = "".join(fn(n) for n in ("edgeOpacity", "unknownLink", "wantedNames", "syncNameTags", "bundleKey",
                                     "openBundleOf", "closeBundle", "bundleEdge")) + r"""
const bad = [];
var UNKNOWN_FADE = 0.4, LINK_AWAY = 0.12, NAME_TAGS_MAX = 60, NAME_READ_PX = 10, HIDDEN_NAME = 'rgba(0,0,0,0)';
var BUNDLE_FAINT = 0.35, hoveredEdge = null, lldpLabels = {}, restLabels = {};
var hoveredNode = null, selected = null, searchText = '', searchHit = {}, selNear = {}, taggedNames = [], nameBackup = {};
var expandedBundles = {}, labelMode = 'default', dimmed = 0;
const nodeSite = { 'dev:1': 'a', 'dev:2': 'a', 'dev:3': 'b', 'dev:4': 'b' };
function siteOf(id) { return nodeSite[id] === undefined ? null : nodeSite[id]; }
function focusId() { return selected; }
function devSearchText() { return searchText; }
function cmpOn() { return false; }
function bundleOn() { return true; }
function themeColor() { return '#000'; }
function lineScale() { return 1; }
function closeLinkPanel() {}
function dimMap() { dimmed++; }
const store = {};
['dev:1', 'dev:2', 'dev:3', 'dev:4'].forEach((id) => { store[id] = { id: id, label: id, font: { color: 'ink', size: 14, strokeWidth: 4 } }; });
const nodeSet = { get: (id) => (id === undefined ? Object.values(store) : store[id]), update: (list) => list.forEach((u) => Object.assign(store[u.id], u)) };
var scale = 0.4;
const network = { getScale: () => scale, redraw: () => {} };
// A search fades every link but a match's, also when nothing matches.
searchText = 'x'; searchHit = { 'dev:1': true };
if (edgeOpacity('dev:1', 'dev:2') !== 1 || edgeOpacity('dev:3', 'dev:1') !== 1) { bad.push('a search match keeps its links clear'); }
if (edgeOpacity('dev:2', 'dev:3') !== LINK_AWAY) { bad.push('a search must fade the other links'); }
searchHit = {};
if (edgeOpacity('dev:1', 'dev:2') !== LINK_AWAY) { bad.push('a search with no match fades every link'); }
searchText = '';
if (edgeOpacity('dev:2', 'dev:3') !== 1) { bad.push('with no search the links are clear'); }
// Names: selected, pointed at, matches and the selected node's neighbours; drawn by the page only where vis's is too small.
selected = 'dev:1'; selNear = { 'dev:1': true, 'dev:2': true }; hoveredNode = 'dev:3'; searchHit = { 'dev:4': true };
const names = wantedNames();
if (JSON.stringify(names) !== JSON.stringify(['dev:1', 'dev:3', 'dev:4', 'dev:2'])) { bad.push('names wanted: ' + names); }
syncNameTags();                      // 14 units at 40 % zoom is 5.6 px: too small
if (taggedNames.length !== 4 || store['dev:2'].font.color !== HIDDEN_NAME) { bad.push('a name too small to read must be drawn by the page'); }
scale = 1; syncNameTags();           // 14 px: vis's own name is readable again
if (taggedNames.length !== 0 || store['dev:2'].font.color !== 'ink' || store['dev:2'].font.strokeWidth !== 4) { bad.push('the vis name must come back as it was'); }
// An opened bundle can be closed again.
expandedBundles = {};
const key = bundleKey('b', 'a'), link = { from: 'dev:1', to: 'dev:3', layer: 'bgp' };
if (openBundleOf(link) !== null) { bad.push('a closed bundle has nothing to close'); }
expandedBundles[key] = true;
if (openBundleOf(link) !== key || openBundleOf({ from: 'dev:1', to: 'dev:2' }) !== null) { bad.push('only a link between the two sites belongs to the bundle'); }
closeBundle(key);
if (expandedBundles[key] || !dimmed) { bad.push('Close bundle must bundle the links again and redraw'); }
// Labels Off also hides the bundle count.
const list = [link, { from: 'dev:2', to: 'dev:4', layer: 'ipsec' }];
if (bundleEdge(key, list).mapLabel.indexOf('2 links') !== 0) { bad.push('a bundle shows its count'); }
labelMode = 'off';
if (bundleEdge(key, list).mapLabel !== '') { bad.push('Labels Off must hide the bundle count'); }
console.log(JSON.stringify(bad));
"""
    tmp = os.path.join(TMP, "bigmap_check.js")
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(script)
    r = subprocess.run([node, tmp], capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        return ["the topology page's functions did not run: " + r.stderr.strip()[-300:]]
    p = json.loads(r.stdout.strip().splitlines()[-1])
    dim = fn("dimMap")
    need(0 <= dim.find("findSearchNear()") < dim.find("toVisEdges("), "topology.html: the matches must be known before the links are drawn", p)
    need("if (searchHit[e.from] || searchHit[e.to]) { return true; }" in page, "topology.html: a match's links are never bundled", p)
    need("items = tags.concat(arrive, items);" in page, "topology.html: the asked-for names must be placed with the link labels", p)
    need("size = Math.max(NAME_MIN, 2 * Math.ceil(NAME_PX / network.getScale() / 2))" in page,
         "topology.html: a name tag must stay readable however far the map is zoomed out", p)
    need("close.onclick = function () { closeBundle(opened); };" in page, "topology.html: the link card needs Close bundle", p)
    need("label: 'Close bundle: ' + bundleName(k)" in page, "topology.html: the right-click menu needs Close bundle", p)
    return p


@check("R71", "Combine links merges only healthy links of one pair; a down or flapping link keeps its own line, also in a site bundle")
def _():
    # Constraint 53.
    node = shutil.which("node")
    if not node:
        raise Skip("no node: the page's functions were not run")
    page = read("topo/templates/topology.html")

    def fn(name):
        m = re.search(r"^function %s\(.*?^}\n" % name, page, re.M | re.S) or re.search(r"^function %s\([^\n]*}\n" % name, page, re.M)
        return m.group(0) if m else "function %s() { throw new Error('missing: %s'); }\n" % (name, name)

    geo = os.path.join(ROOT, "topo", "static", "mapgeo.js")
    script = "const { combineLinks } = require(%s);\n" % json.dumps(geo)
    script += "".join(fn(n) for n in ("combineOn", "protocolName", "protocolList", "layerColors", "protocolTags", "combinedEdge")) + r"""
const bad = [];
function e(id, from, to, layer, more) { return Object.assign({ id: id, from: from, to: to, layer: layer, up: true }, more || {}); }
const links = [e('a', 'dev:1', 'dev:2', 'lldp', { up: null }), e('b', 'dev:2', 'dev:1', 'bgp', { bgp_type: 'ibgp' }),
               e('c', 'dev:1', 'dev:2', 'ospf', { up: false }), e('d', 'dev:1', 'dev:2', 'bgp', { flapping: true }),
               e('f', 'dev:1', 'dev:2', 'connected'), e('g', 'dev:1', 'dev:2', 'connected'),
               e('h', 'dev:1', 'dev:3', 'ospf'), e('i', 'dev:1', 'dev:3', 'ipsec', { up: false })];
const out = combineLinks(links), groups = Object.values(out.groups);
const ids = (list) => list.map((x) => x.id).sort().join();
if (groups.length !== 1 || ids(groups[0]) !== 'a,b,f,g') { bad.push('one line for the healthy links of a pair, whichever way round: ' + JSON.stringify(groups.map(ids))); }
if (ids(out.kept) !== 'c,d,h,i') { bad.push('down, flapping and single links keep their own line: ' + ids(out.kept)); }
var labelMode = 'default', hoveredEdge = null, selectedLink = null, lldpLabels = {}, combinedMembers = {}, compare = false, on = 'active';
function cmpOn() { return compare; }
function trafficOn() { return false; }
var restLabels = {}, focus = null, treeCrowded = false;
function focusId() { return focus; }
const document = { getElementById: () => ({ className: on }) };
function themeColor(name) { return name; }
function lineScale() { return 1; }
function unknownLink() { return false; }
function edgeOpacity() { return 1; }
if (!combineOn()) { bad.push('the switched-on button combines'); }
compare = true;
if (combineOn()) { bad.push('Compare never combines'); }
compare = false; on = '';
if (combineOn()) { bad.push('the switched-off button must not combine'); }
let line = combinedEdge('k', groups[0]);
if (line.color.color !== '--text-dim' || line.dashes !== false) { bad.push('a combined line is solid and neutral, never the look of a down or flapping link'); }
const tags = 'LLDP  iBGP  NET x2';
if (line.mapLabel !== tags || line.tagText !== tags || lldpLabels['combined|k'] !== undefined) { bad.push('the tags show at rest: ' + line.mapLabel); }
if (line.tags.map((t) => t.colour).join() !== '--cyan,--yellow,--orange') { bad.push('each tag has its own link colour: ' + line.tags.map((t) => t.colour)); }
for (const quiet of [() => { labelMode = 'hover'; }, () => { focus = 'dev:1'; }, () => { treeCrowded = true; }]) {
  labelMode = 'default'; focus = null; treeCrowded = false; hoveredEdge = null; quiet();
  if (combinedEdge('k', groups[0]).mapLabel !== '' || lldpLabels['combined|k'] !== tags) { bad.push('quiet labels: the tags wait for the pointer'); }
  hoveredEdge = 'combined|k';
  if (combinedEdge('k', groups[0]).mapLabel !== tags) { bad.push('pointing at the line must show the tags'); }
}
labelMode = 'off';
if (combinedEdge('k', groups[0]).mapLabel !== '' || lldpLabels['combined|k'] !== undefined) { bad.push('Labels Off hides the protocols'); }
console.log(JSON.stringify(bad));
"""
    tmp = os.path.join(TMP, "combine_check.js")
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(script)
    r = subprocess.run([node, tmp], capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        return ["the combine functions did not run: " + r.stderr.strip()[-300:]]
    p = json.loads(r.stdout.strip().splitlines()[-1])
    need("e.up === false || e.flapping || e.from === focus" in page, "topology.html: a site bundle must not take in a down or flapping link", p)
    draw = fn("toVisEdges")
    need("if (combineOn()) {" in draw and "var combined = combineLinks(edges);" in draw and "edges = combined.kept;" in draw,
         "topology.html: the links left after bundling are combined, and only the kept ones are drawn singly", p)
    need('id="combine-btn" aria-pressed="false"' in page, "topology.html: Combine links is a toolbar button, off by default", p)
    need("showCombinedPanel(link)" in page, "topology.html: a click on a combined line must list its links", p)
    return p


def _page_node(names, body, tmp_name, geo_names=()):
    """Run functions of the topology page (and of mapgeo.js) in node; body pushes what is wrong onto `bad`."""
    node = shutil.which("node")
    if not node:
        raise Skip("no node: the page's functions were not run")
    page = read("topo/templates/topology.html")

    def fn(name):
        m = re.search(r"^function %s\([^\n]*}\n" % name, page, re.M) or re.search(r"^function %s\(.*?^}\n" % name, page, re.M | re.S)
        return m.group(0) if m else "function %s() { throw new Error('missing: %s'); }\n" % (name, name)

    geo = os.path.join(ROOT, "topo", "static", "mapgeo.js")
    script = "const geo = require(%s);\n" % json.dumps(geo)
    script += "".join("const %s = geo.%s || (() => { throw new Error('missing: %s'); });\n" % (g, g, g) for g in geo_names)
    script += "const bad = [];\nfunction trafficOn() { return false; }\n" + "".join(fn(n) for n in names) + body + "\nconsole.log(JSON.stringify(bad));\n"
    tmp = os.path.join(TMP, tmp_name)
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(script)
    r = subprocess.run([node, tmp], capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        return page, ["the functions did not run: " + r.stderr.strip()[-300:]]
    return page, json.loads(r.stdout.strip().splitlines()[-1])


@check("R72", "a big map's layouts keep a branch together, wrap wide rows, put a node with no AS under its AS, and bend links round nodes")
def _():
    # Constraint 54.
    page, p = _page_node(("treeCols", "treePositions", "autoRoot", "sitePositions", "placeSubnets", "nodeSiteOf", "newSiteBlocks",
                          "siteSlot", "asRect", "unionRect", "lrSubGap"), r"""
var TREE_GAPX = 170, TREE_GAPY = 160, TREE_SUBGAP = 110, BIG_MAP = 20, CHAR_W = 0.6;
var SITE_GAP = 260, SITE_MAXW = 2400, SITE_COLS = 4, SITE_ROOM = 40, SITE_ROW = 6, SITE_PAD = 34, network = null;
const treeRows = geo.treeRows, homeGroups = geo.homeGroups, bowOffsets = geo.bowOffsets;
const node = (id) => ({ id: id, label: id });
const link = (a, b) => ({ from: a, to: b });
// a node linked to both branches sits between them, whichever reached it first
const both = treePositions({ nodes: ['r', 'a', 'b', 'p', 'q', 's'].map(node),
    edges: [link('r', 'a'), link('r', 'b'), link('a', 'p'), link('a', 'q'), link('b', 'p'), link('b', 's')] }, 'r');
if (!(both.q.x < both.p.x && both.p.x < both.s.x)) { bad.push('a row follows the mean of the linked nodes above, not only the parent'); }
// a row stands under the nodes it links to, not evenly round the middle: one child of the right hand node is under it
const lone = treePositions({ nodes: ['r', 'a', 'b', 'c', 'x'].map(node), edges: [link('r', 'a'), link('r', 'b'), link('r', 'c'), link('c', 'x')] }, 'r');
if (lone.x.x !== lone.c.x) { bad.push('an only child stands under its parent: ' + lone.x.x + ' / ' + lone.c.x); }
// two linked nodes of a row: a node between them that is linked to one of them at most stands outside the pair
const pair = treePositions({ nodes: ['r', 'a', 'm', 'z'].map(node), edges: [link('r', 'a'), link('r', 'm'), link('r', 'z'), link('a', 'z')] }, 'r');
if (pair.m.x > pair.a.x && pair.m.x < pair.z.x) { bad.push('a node with no link to the pair must not stand between them'); }
// a line bends off the name under a node it does not connect
const nameHalf = { a: 40, b: 40, n: 60 };
const byOwnName = bowOffsets([{ id: 'e', from: 'a', to: 'b' }], { a: { x: 0, y: 0 }, b: { x: 600, y: 0 }, n: { x: 300, y: -36 } }, undefined, nameHalf);
if (!byOwnName.e) { bad.push('a line over a name must bend'); }
// a subnet dot does not come to lie on a node of another row
const net = { nodes: [{ id: 'dev:1', site: 'a' }, { id: 'dev:2', site: 'a' }, { id: 'dev:3', site: 'a' }, { id: 'subnet:x', device_type: 'subnet' }],
              edges: [link('dev:1', 'subnet:x'), link('dev:2', 'subnet:x')] };
const at3 = { 'dev:1': { x: 0, y: 0 }, 'dev:2': { x: 0, y: 0 }, 'dev:3': { x: 85, y: 80 } };
placeSubnets(net, at3);
if (Math.abs(at3['subnet:x'].x - 85) < 100 && Math.abs(at3['subnet:x'].y - 80) < 70) { bad.push('a subnet dot lies on a node: ' + JSON.stringify(at3['subnet:x'])); }
// three nodes under the outermost parent: the row does not stick out past the widest one
const narrowRow = treePositions({ nodes: ['r', 'a', 'b', 'c', 'c1', 'c2', 'c3'].map(node), edges: [link('r', 'a'), link('r', 'b'), link('r', 'c'), link('c', 'c1'), link('c', 'c2'), link('c', 'c3')] }, 'r', { leftRight: true });
if (Math.max(...Object.values(narrowRow).map((q) => q.y)) > Math.max(narrowRow.a.y, narrowRow.b.y, narrowRow.c.y)) { bad.push('left to right: a column under its parents must not be longer than the longest one: ' + JSON.stringify(narrowRow)); }
// two branches: the names would interleave them, the parents must not
const small = { nodes: ['r', 'a', 'b', 'a2', 'b1', 'a1', 'b2'].map(node),
                edges: [link('r', 'a'), link('r', 'b'), link('a', 'a2'), link('b', 'b1'), link('a', 'a1'), link('b', 'b2')] };
const at = treePositions(small, 'r');
if (Math.max(at.a1.x, at.a2.x) >= Math.min(at.b1.x, at.b2.x)) { bad.push('a row must follow the nodes above, so a branch stays together'); }
if (new Set(['a1', 'a2', 'b1', 'b2'].map((i) => at[i].y)).size !== 1) { bad.push('a small map keeps a row on one line'); }
// left to right: a hop is a column further right, siblings share it, a branch stays together (by y)
const lr = treePositions(small, 'r', { leftRight: true, gapX: 100, gapY: 260 });
if (!(lr.r.x < lr.a.x && lr.a.x < lr.a1.x && lr.a.x === lr.b.x && lr.a1.x === lr.b2.x)) { bad.push('left to right: one column per hop, root on the left'); }
if (Math.max(lr.a1.y, lr.a2.y) >= Math.min(lr.b1.y, lr.b2.y)) { bad.push('left to right: a branch must stay together'); }
if (new Set(Object.values(lr).map((q) => q.x + ',' + q.y)).size !== 7) { bad.push('left to right: two nodes got one place'); }
// a big map: forty nodes under one root
const kids = Array.from({ length: 40 }, (_, i) => 'k' + (100 + i));
const big = { nodes: ['r'].concat(kids).map(node), edges: kids.map((k) => link('r', k)) };
const wide = treePositions(big, 'r');
const xs = kids.map((k) => wide[k].x);
if (Math.max(...xs) - Math.min(...xs) > 12 * TREE_GAPX) { bad.push('a wide row must wrap'); }
const places = new Set(kids.map((k) => wide[k].x + ',' + wide[k].y));
if (places.size !== kids.length) { bad.push('two nodes got one place'); }
const byY = {};
kids.forEach((k) => { (byY[wide[k].y] = byY[wide[k].y] || []).push(wide[k].x); });
if (Object.keys(byY).length < 3) { bad.push('a big map staggers and wraps its rows'); }
// a node with no AS: under the AS it links to most, also through another such node; with no link, by its site
const asOf = { 'dev:1': 1, 'dev:2': 2, 'dev:3': 2 };
const home = homeGroups(['dev:7', 'dev:8', 'dev:9'], [link('dev:7', 'dev:2'), link('dev:7', 'dev:3'), link('dev:7', 'dev:1'),
    link('dev:8', 'dev:7')], asOf, (id) => ({ 'dev:9': 'x', 'dev:1': 'x', 'dev:2': 'y', 'dev:3': 'y' })[id]);
if (String(home['dev:7']) !== '2' || String(home['dev:8']) !== '2' || String(home['dev:9']) !== '1') { bad.push('home AS: ' + JSON.stringify(home)); }
// left to right: a wrapped column is shifted by at least a name's width, so neighbours' names do not meet
if (lrSubGap({ nodes: [node('a'), node('b')] }) !== 210) { bad.push('short names: a wrapped left to right column shifts by 210'); }
if (lrSubGap({ nodes: [node('a'), node('x'.repeat(30))] }) < 30 * 0.6 * 14) { bad.push('a long name needs a wider shift'); }
// nodes that have no place start under the placed ones, in rows, none on another; nothing placed = nothing seeded
const seeds = geo.seedBelow(['n2', 'n1', 'n3'], [{ x: 0, y: 0 }, { x: 300, y: 500 }]);
if (Object.values(seeds).some((q) => q.y <= 500) || seeds.n1.x !== 0) { bad.push('new nodes start under the placed map, at its left edge: ' + JSON.stringify(seeds)); }
if (new Set(Object.values(seeds).map((q) => q.x + ',' + q.y)).size !== 3) { bad.push('two new nodes got one start place'); }
if (Object.keys(geo.seedBelow(['n1'], [])).length) { bad.push('nothing is placed: nothing is seeded'); }
// settled new devices that sit on each other or on a placed node are spread clear; placed nodes and a free one never move
const crowd = { p: { x: 0, y: 0 }, n1: { x: 10, y: 5 }, n2: { x: 12, y: 8 }, far: { x: 2000, y: 2000 } };
const spread = geo.spreadFree(['n1', 'n2', 'far'], crowd);
const clashing = (a, b) => Math.abs(a.x - b.x) < 160 && Math.abs(a.y - b.y) < 85;
if (spread.p || spread.far) { bad.push('spreadFree moved a node that was placed or already clear'); }
if (['p', 'n1', 'n2'].some((a, i, l) => l.slice(i + 1).some((b) => clashing(crowd[a], crowd[b])))) { bad.push('spreadFree left two nodes on each other: ' + JSON.stringify(crowd)); }
if (crowd.p.x !== 0 || crowd.p.y !== 0) { bad.push('spreadFree moved a node not in ids'); }
// a link along a tree column keeps off the names (its own ends' too) when it knows their widths
const nameLine = { a: { x: 0, y: 0 }, b: { x: 0, y: 130 } }, halves = { a: 45, b: 45 };
const bent = bowOffsets([{ id: 'ab', from: 'a', to: 'b' }], nameLine, 'x', halves).ab;
const smoothAb = geo.laneSmooth(bent, 130, geo.ROW_MAX_R);   // drawn with the row cap, as the page does
let onName = false;
for (let t = 1; t < 60; t++) {
    const q = geo.curvePoint(nameLine.a, nameLine.b, smoothAb, t / 60);
    ['a', 'b'].forEach((id) => { if (Math.abs(q.x - nameLine[id].x) < halves[id] && q.y > nameLine[id].y + 22 && q.y < nameLine[id].y + 50) { onName = true; } });
}
if (onName || Math.abs(bent) < 70) { bad.push('a link along a column must keep off the names of its ends: bend ' + bent); }
// a link through a node bends, both directions of a pair together; a clear link stays straight; nothing is moved
const pos = { a: { x: 0, y: 0 }, m: { x: 200, y: 0 }, b: { x: 400, y: 0 }, c: { x: 0, y: 300 } };
const kept = JSON.stringify(pos);
const bows = bowOffsets([{ id: 'one', from: 'a', to: 'b' }, { id: 'two', from: 'b', to: 'a' }, { id: 'free', from: 'a', to: 'c' }], pos);
if (!bows.one) { bad.push('a link through a node must bend round it'); }
if (bows.two !== -bows.one) { bad.push('the links of a pair must bend by the same amount, to the same side'); }
if (bows.free !== 0) { bad.push('a link with nothing in the way stays straight'); }
if (JSON.stringify(pos) !== kept) { bad.push('bending must move no node'); }
// a tree row (or column, left to right): a link between two nodes of one row always bends off it; elsewhere nothing changes
const grid = { a: { x: 0, y: 0 }, b: { x: 0, y: 130 }, c: { x: 300, y: 0 } };
const col = bowOffsets([{ id: 'ab', from: 'a', to: 'b' }], grid, 'x');
if (!col.ab || Math.abs(col.ab) < 70) { bad.push('a link along a tree column must bend 70 px or more: ' + col.ab); }
const rowBow = bowOffsets([{ id: 'ac', from: 'a', to: 'c' }], grid, 'y');
if (!rowBow.ac || Math.abs(rowBow.ac) < 70) { bad.push('a link along a tree row must bend 70 px or more: ' + rowBow.ac); }
if (bowOffsets([{ id: 'ab', from: 'a', to: 'b' }], grid).ab !== 0) { bad.push('outside a tree layout a clear link stays straight'); }
if (bowOffsets([{ id: 'ac', from: 'a', to: 'c' }], grid, 'x').ac !== 0) { bad.push('a link across the rows of a tree stays straight when clear'); }
// By site: whole new sites come as blocks under the map, and a full row of a known site wraps
const dev = (i, site, x, y) => Object.assign({ id: 'dev:' + i, label: 'd' + i, site: site }, x === undefined ? {} : { x: x, y: y });
const old = [dev(1, 'lab', 0, 0), dev(2, 'lab', 170, 0)];
const fresh = Array.from({ length: 12 }, (_, i) => dev(10 + i, 'a'));
const data = { nodes: old.concat(fresh), edges: fresh.slice(1).map((n) => link('dev:10', n.id)) };
const blocks = newSiteBlocks(data);
if (Object.keys(blocks).length !== 12) { bad.push('every device of a new site gets a place'); }
if (new Set(Object.values(blocks).map((q) => q.y)).size < 3) { bad.push('a new site must not be one long row'); }
if (Object.values(blocks).some((q) => q.y <= 0)) { bad.push('new sites go under the map'); }
if (old[0].x !== 0 || blocks['dev:1']) { bad.push('a placed device must not move'); }
const row = Array.from({ length: SITE_ROW }, (_, i) => dev(30 + i, 'a', i * 170, 0));
const next = siteSlot({ nodes: row.concat([dev(40, 'a')]), edges: [] }, dev(40, 'a'), {});
if (!(next.y > 0 && next.x === 0)) { bad.push('a full row must wrap: ' + JSON.stringify(next)); }
""", "place_check.js")
    need("opt.near = adj;" in page, "topology.html: a tree row must know what each node links to", p)
    need("var added = newSiteBlocks(data);" in page and "added[n.id] || siteSlot(data, n, added)" in page,
         "topology.html: a By site load must place whole new sites as blocks", p)
    need("homeGroups(" in page, "topology.html: Tidy AS areas must put a node with no AS under its AS", p)
    need("if (groups[asn].some(function (id) { return id.indexOf('dev:') === 0; })) { return; }" in page,
         "topology.html: an AS seen only on unknown nodes gets no block of its own", p)
    need("var bows = bowOffsets(items, pos, bowAlong(), nameHalves());" in page and "bows = bowOffsets(all, pos, bowAlong(), nameHalves());" in page,
         "topology.html: the links must bend at first draw and again when nodes move", p)
    need("spreadSeeded();" in page and "seeded = free.map(" in page and "seeded = newFree.filter(isDeviceItem)" in page,
         "topology.html: new Free devices must be spread clear of other nodes after they settle", p)
    need("subGap: lrSubGap(data)" in page, "topology.html: a left to right tree shifts wrapped columns by the width of a name", p)
    need("seedBelow(free.map(" in page and "seedBelow(newFree.filter(isDeviceItem)" in page,
         "topology.html: devices with no place start under the placed map, on first draw and when added later", p)
    need("seedAt(it, start[it.id], data.edges)" in page and "item.physics = false" in page,
         "topology.html: a new Free device with no shown link must stay under the map, not be pushed far off", p)
    need("stagger: data.nodes.length > BIG_MAP }, options" in page, "topology.html: only a big map staggers its rows", p)
    need("bowOffsets(items, pos, bowAlong()" in page and "bowOffsets(all, pos, bowAlong()" in page,
         "topology.html: both bend passes must know the tree row (bowAlong), so a link along a row bends off it", p)
    need("if (treeCrowded && !group && e.up !== false && !e.flapping) { hoverOnly = true; }" in page,
         "topology.html: a crowded tree shows only problem labels until pointed at", p)
    need("if (isTreeMode() && asNoChoice())" in page and "!(layoutMode === 'site' || (isTreeMode() && devs > BIG_MAP))" in page,
         "topology.html: AS areas start off in a big tree unless this browser chose", p)
    need("nodeSite[n.id] = Object.keys(sites)[0];" in page, "topology.html: a subnet dot of one site sits in that site's box", p)
    need("LAYOUT_MODES.indexOf(linked) >= 0" in page and "url.searchParams.set('layout', layoutMode)" in page,
         "topology.html: ?layout= must be checked against the known layouts, and a pick must update the address bar", p)
    need("layoutMode === 'tree-lr' ? { leftRight: true" in page and 'value="tree-lr"' in page,
         "topology.html: the Layout dropdown must offer a left to right tree and pass it to treePositions", p)
    return p


@check("R73", "a card lists problems first, follows its link through a state change without losing typing, and the map moves clear of it")
def _():
    # Constraint 55.
    page, p = _page_node(("edgeLabel", "linkRank", "linkProblem", "linksByState", "sameEnds", "linkAgain", "cardBusy", "keepClear"), r"""
var labelMode = 'default', hoveredEdge = null, selectedLink = null, lldpLabels = {}, restLabels = {}, focus = null, CARD_CLEAR = 140, treeCrowded = false;
function edgeKey(e) { return [e.from, e.to, e.layer, e.label].join('|'); }
function focusId() { return focus; }
const e = (layer, label, more) => Object.assign({ from: 'dev:1', to: 'dev:2', layer: layer, label: label, up: true }, more || {});
const ok = e('bgp', 'ok'), flap = e('bgp', 'flap', { flapping: true }), down = e('ospf', 'down', { up: false });
if (linksByState([ok, flap, down]).map((x) => x.label).join() !== 'down,flap,ok') { bad.push('down first, then flapping, then the rest'); }
if (linkProblem(down) !== 'DOWN' || linkProblem(flap) !== 'FLAPPING' || linkProblem(ok) !== '') { bad.push('a problem is marked'); }
if (edgeLabel(ok) !== 'ok') { bad.push('with nothing selected a BGP label shows'); }
focus = 'dev:1';
if (edgeLabel(ok) !== '') { bad.push('a healthy link of the selected device speaks on hover only'); }
if (edgeLabel(down) !== 'down' || edgeLabel(flap) !== 'flap FLAPPING') { bad.push('a problem label stays'); }
hoveredEdge = edgeKey(ok);
if (edgeLabel(ok) !== 'ok') { bad.push('pointing at it shows the label'); }
// a crowded tree: healthy labels wait for the pointer, problems stay, nothing selected
focus = null; hoveredEdge = null; treeCrowded = true;
if (edgeLabel(ok) !== '' || edgeLabel(down) !== 'down' || edgeLabel(flap) !== 'flap FLAPPING') { bad.push('a crowded tree shows problem labels only'); }
hoveredEdge = edgeKey(ok);
if (edgeLabel(ok) !== 'ok') { bad.push('a crowded tree shows a label when pointed at'); }
treeCrowded = false; hoveredEdge = edgeKey(ok);
// the same link after its state changed: another label, so another id
const before = { from: 'dev:1', to: 'dev:2', layer: 'ipsec', key: 'dev:1|dev:2|ipsec|IPsec down', at: 1 };
const rawData = { edges: [e('ipsec', 'IPsec up'), e('ipsec', 'IPsec 2 up'), e('bgp', 'x')] };
const again = linkAgain(before);
if (!again || again.label !== 'IPsec 2 up') { bad.push('the card must find its link by ends, protocol and position: ' + JSON.stringify(again)); }
if (linkAgain({ from: 'dev:5', to: 'dev:6', layer: 'ipsec', key: '', at: 0 }) !== null) { bad.push('a link that is gone is gone'); }
// typing is never thrown away
let active = null;
const document = { get activeElement() { return active; }, getElementById: (id) => panels[id] };
const field = { tagName: 'TEXTAREA', type: 'textarea' };
const box = { dataset: {}, contains: (x) => x === field, style: { display: 'none' } };
if (cardBusy(box)) { bad.push('an untouched card may be drawn again'); }
active = field;
if (!cardBusy(box)) { bad.push('a card being typed in must be left alone'); }
active = null; box.dataset.dirty = '1';
if (!cardBusy(box)) { bad.push('a card with unsaved text must be left alone'); }
// the view moves clear of an open card, and only then; the zoom stays
const panels = { 'node-panel': { style: { display: 'block' }, getBoundingClientRect: () => ({ right: 312, bottom: 700 }) },
                 'link-panel': { style: { display: 'none' } } };
let moves = [];
const network = { body: { container: { getBoundingClientRect: () => ({ left: 0, top: 180 }) } }, canvasToDOM: (q) => q,
                  getViewPosition: () => ({ x: 0, y: 0 }), getScale: () => 0.5, moveTo: (o) => moves.push(o) };
keepClear({ x: 900, y: 100 });
if (moves.length) { bad.push('a node clear of the card needs no move'); }
keepClear({ x: 100, y: 100 });
if (moves.length !== 1 || !(moves[0].position.x < 0) || moves[0].scale !== undefined) { bad.push('a covered node: move the view, keep the zoom: ' + JSON.stringify(moves)); }
""", "card_check.js")
    need("refreshCards();   // an open card shows what this answer says" in page, "topology.html: a refresh must redraw an open card", p)
    need("else if (link && link.indexOf('bundle|') !== 0) { keepClear(linkMiddle(link)); }" in page,
         "topology.html: a click must move the map clear of the card it opens", p)
    need("legendW = Math.max(legendW, card.offsetWidth + 24);" in page, "topology.html: Fit must leave room for an open card", p)
    need("var mine = linksByState(" in page, "topology.html: the device card lists problems first", p)
    need("panel.dataset.dirty = '1';" in page, "topology.html: typing in a card must mark it", p)
    return p


@check("R74", "a big map's first view hides nothing that holds it together, and its site bundles and combined lines say what they are")
def _():
    # Constraint 56.
    page, p = _page_node(("bundleEdge", "combinedEdge", "protocolName", "protocolList", "layerColors", "protocolTags"), r"""
function focusId() { return null; }
var treeCrowded = false;
const cutOffWithout = geo.cutOffWithout;
const l = (from, to, layer) => ({ from: from, to: to, layer: layer, up: true });
const start = ['lldp', 'bgp', 'ipsec'];
if (!cutOffWithout([l('dev:1', 'dev:2', 'bgp'), l('dev:2', 'dev:3', 'ospf')], start, 'ospf')) { bad.push('a device held by OSPF only is cut off without it'); }
if (!cutOffWithout([l('dev:1', 'dev:2', 'lldp'), l('dev:3', 'dev:4', 'lldp'), l('dev:2', 'dev:3', 'ospf')], start, 'ospf')) { bad.push('two halves joined by OSPF only are cut apart without it'); }
if (cutOffWithout([l('dev:1', 'dev:2', 'bgp'), l('dev:1', 'dev:2', 'ospf')], start, 'ospf')) { bad.push('OSPF that adds no connection stays hidden'); }
var BUNDLE_FAINT = 0.35, labelMode = 'default', hoveredEdge = null, selectedLink = null, lldpLabels = {}, restLabels = {}, combinedMembers = {};
function themeColor(name) { return name; }
function lineScale() { return 1; }
function unknownLink() { return false; }
function edgeOpacity() { return 1; }
function siteOf(id) { return id < 'dev:3' ? 'a' : 'b'; }
const two = [l('dev:1', 'dev:3', 'bgp'), l('dev:2', 'dev:4', 'ipsec')];
let band = bundleEdge('a|b', two);
if (band.dashes !== false || !(band.faint < 1) || !(band.color.opacity < 1) || !(band.width >= 4)) { bad.push('a bundle is a wide, faint, solid band'); }
if (band.mapLabel !== '2 links' || restLabels[band.id] !== '2 links') { bad.push('at rest a bundle says only its count: ' + band.mapLabel); }
hoveredEdge = band.id;
if (bundleEdge('a|b', two).mapLabel !== '2 links (1 bgp, 1 ipsec)') { bad.push('pointing at a bundle says what is in it'); }
// a combined line keeps the default route's arrow, unless two default routes point at each other
const one = combinedEdge('k', [l('dev:1', 'dev:2', 'lldp'), l('dev:2', 'dev:1', 'default')]);
if (!one.arrows.to.enabled || one.from !== 'dev:2' || one.to !== 'dev:1') { bad.push('the arrow must point as the default route does'); }
if (combinedEdge('k', [l('dev:1', 'dev:2', 'default'), l('dev:2', 'dev:1', 'default')]).arrows.to.enabled) { bad.push('two default routes against each other have no arrow'); }
""", "firstview_check.js")
    need("if (cutOffWithout(rawData.edges, start, 'ospf')) { start.push('ospf'); }" in page,
         "topology.html: a big map's first visit must show OSPF when it is needed", p)
    need("if (!combinePicked()) { setLayerButton(document.getElementById('combine-btn'), true); }" in page,
         "topology.html: Combine links is on for a big map with no saved choice", p)
    need("sitePositions(allLinks ? groupUnknown(hideFiltered(allLinks)) : data)" in page and "fetch('/api/topology').then(" in page,
         "topology.html: By site places must come from every link", p)
    need("full && siteLinks === null && !readOnlyView()" in page, "topology.html: History and Compare are laid out from what they show", p)
    need("opacity: alpha * (e.faint || 1)" in page, "topology.html: selecting or searching must keep a bundle faint", p)
    return p


@check("R75", "site and AS titles keep apart, the MS-DOS (blue) variant tells the kinds of link apart, and Neon Green keeps one hue")
def _():
    # Constraint 57.
    page, p = _page_node(("siteTitle", "downDashes"), r"""
const rectsMeet = geo.rectsMeet;
var SITE_PAD = 34, AS_PAD = 10, SITE_HEAD_MAX = 160, CHAR_W = 0.6;
function titleSize(t, base) { return base; }
const nodes = { left: 0, top: 0, right: 400, bottom: 200 };
// the AS box round the same nodes: its title sits on its top edge
const asTitle = (left, boxTop) => ({ left: left - AS_PAD + 6, right: left + 120, top: boxTop - AS_PAD - 10, bottom: boxTop - AS_PAD + 10 });
let t = siteTitle('lab', nodes, [asTitle(0, 0)]);
if (rectsMeet(t.rect, asTitle(0, 0), 0)) { bad.push('the site title must be clear of the AS title under it'); }
// an unknown node's AS box reaching above the site's own nodes
t = siteTitle('lab', nodes, [asTitle(-20, -30), asTitle(200, 0)]);
if (rectsMeet(t.rect, asTitle(-20, -30), 0) || rectsMeet(t.rect, asTitle(200, 0), 0)) { bad.push('the site title must go above a higher AS title too'); }
if (siteTitle('lab', nodes, []).head !== 14) { bad.push('with no AS title in the way a site box needs no extra room'); }
const attrs = { 'data-layout': 'msdos' };
const document = { documentElement: { getAttribute: (n) => attrs[n] || null } };
if (!Array.isArray(downDashes())) { bad.push('DOS Blue draws a down link with its own, longer dash'); }
attrs['data-variant'] = 'green';
if (downDashes() !== true) { bad.push('Neon Green keeps the usual dash'); }
""", "titles_check.js")
    need("var place = siteTitle(title, b, asTitles)" in page and "out.push(siteTitle(site || 'No site', boxes[site], asTitles).rect);" in page,
         "topology.html: the site title drawn and the one labels keep off must be the same", p)
    need("dashes: e.up === false ? downDashes()" in page, "topology.html: a down link must take its dashes from downDashes()", p)
    css = read("topo/static/layout.css")
    m = re.search(r':root\[data-layout="msdos"\]:not\(\[data-variant="green"\]\) \{(.*?)\}', css, re.S)
    need(bool(m), "layout.css: DOS Blue needs its own link colours, and Neon Green must not take them", p)
    if m:
        got = dict(re.findall(r"--(cyan|blue|green|purple|pink|red):\s*(#[0-9a-fA-F]{6})", m.group(1)))
        need(len(got) == 6 and len({v.lower() for v in got.values()}) == 6,
             "layout.css: LLDP, OSPF, default route, eBGP, IPsec and down need six different colours: %s" % got, p)
    return p


@check("R76", "Occurred (est.) comes only from a timer the poll already read, never replaces the poll time, and stays empty when no timer says")
def _():
    # Constraint 58.
    p = []
    m, conn = fresh_db()
    ssh, events = m["ssh"], m["events"]
    from datetime import datetime, timedelta, timezone

    def when(seconds_ago):
        return (datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)).strftime("%Y-%m-%d %H:%M:%S")
    cols = {r[1] for r in conn.execute("PRAGMA table_info(events)")}
    need({"est_at", "est_source"} <= cols, "db.init_db must add events.est_at and est_source: %r" % sorted(cols), p)
    if not {"est_at", "est_source"} <= cols:
        return p
    did = add_device(conn, "192.0.2.10", "h1")
    peer = "198.51.100.1"

    def poll(state, up):
        ssh.apply_result(conn, did, "bgp", [{"peer_ip": peer, "state": state, "uptime": up, "remote_as": 65001,
                                             "local_as": 65000, "prefixes": 1}])
        conn.commit()
    poll("Idle", "00:10:00")                                   # first poll: a baseline, no event
    conn.execute("INSERT INTO poll_history (device_id, transport, task, ok, started_at, received_at) VALUES (?, 'ssh', 'bgp', 1, ?, ?)",
                 (did, when(600), when(600)))
    conn.commit()
    poll("Established", "00:03:00")                            # up for 3 minutes, last good poll 10 minutes ago
    ev = conn.execute("SELECT at, est_at, est_source FROM events WHERE kind = 'bgp_state'").fetchone()
    need(ev is not None and ev["est_at"] is not None, "a BGP state change with an Up/Down timer must carry est_at", p)
    if ev is not None and ev["est_at"] is not None:
        gap = (datetime.strptime(ev["at"], "%Y-%m-%d %H:%M:%S") - datetime.strptime(ev["est_at"], "%Y-%m-%d %H:%M:%S")).total_seconds()
        need(170 <= gap <= 195, "est_at must be the poll time minus the 3 minute timer, got %s s" % gap, p)
        need(ev["est_source"] == "BGP Up/Down timer", "est_source must name the timer: %r" % ev["est_source"], p)
    # A timer older than the last good poll is not about this change (it would have been seen then); junk and 'never' say nothing.
    for text in ("05:00:00", "never", "junk", None):
        need(events.est_from_age(conn, did, "bgp", text) is None, "est_from_age(%r) must be None" % (text,), p)
    need(events.est_from_age(conn, did, "bgp", "00:01:00") is not None, "a timer newer than the last good poll must give an estimate", p)
    events.emit(conn, did, "interface_down", "warning", "h1 Gi1: down", "up -> down")
    row = conn.execute("SELECT est_at, est_source FROM events WHERE kind = 'interface_down'").fetchone()
    need(row["est_at"] is None and row["est_source"] == "", "an event with no timer must have no estimate", p)
    conn.commit()
    api = m["appmod"].app.test_client().get("/api/events?hours=24&limit=50").get_json()
    state = [e for e in api if e["kind"] == "bgp_state"]
    need(state and state[0]["est_at"] and state[0]["est_at"].endswith("Z") and state[0]["at"] != state[0]["est_at"],
         "/api/events must give est_at (ISO) beside the unchanged poll time: %r" % (state[:1],), p)
    need(all(e["est_at"] is None for e in api if e["kind"] == "interface_down"), "/api/events: no timer, no est_at", p)
    src = read("topo/app/events.py")
    need("send_command" not in src and "ConnectHandler" not in src, "events.py must not talk to a device", p)
    page = read("topo/templates/changes.html")
    need("Occurred (est.)" in page and "estCell(" in page, "changes.html must show the Occurred (est.) column", p)

    # The other two callers: a route that is new (its age) and an IPsec tunnel that is up (its uptime).
    from app.parsers import ios
    rt = add_device(conn, "192.0.2.20", "rt")
    rows = ios.parse_routes(read(SAMPLES + "ios_route_17_3.txt"))
    ssh.apply_result(conn, rt, "routes", rows)             # first poll: a baseline
    conn.execute("INSERT INTO poll_history (device_id, transport, task, ok, started_at, received_at) VALUES (?, 'ssh', 'routes', 1, ?, ?)",
                 (rt, when(600), when(600)))
    conn.commit()
    ssh.apply_result(conn, rt, "routes", rows + [dict(rows[0], prefix="198.51.100.0/24", age="00:02:00")])
    conn.commit()
    ev = conn.execute("SELECT at, est_at, est_source FROM events WHERE kind = 'routes_changed' AND device_id = ?", (rt,)).fetchone()
    need(ev is not None and ev["est_at"] is not None and ev["est_source"] == "route age",
         "a routes_changed event with a new route must carry est_at from the route age: %r" % (tuple(ev) if ev else None,), p)
    vp = add_device(conn, "192.0.2.21", "vp")

    def tunnel(peer, uptime):
        return {"name": "Tunnel1", "peer_ip": peer, "interface": "Tunnel1", "local_ip": "198.51.100.1", "vrf": "", "ike_version": "2",
                "ike_state": "up", "ipsec_state": "up", "status": "up", "state": "UP-ACTIVE", "encryption": "x",
                "selectors": "", "packets_in": 1, "packets_out": 2, "bytes_in": None, "bytes_out": None, "uptime": uptime}
    ssh.apply_result(conn, vp, "vpn", [tunnel("198.51.100.2", "00:09:00")])      # baseline
    conn.execute("INSERT INTO poll_history (device_id, transport, task, ok, started_at, received_at) VALUES (?, 'ssh', 'vpn', 1, ?, ?)",
                 (vp, when(600), when(600)))
    conn.commit()
    ssh.apply_result(conn, vp, "vpn", [tunnel("198.51.100.2", "00:09:00"), tunnel("198.51.100.9", "00:04:00")])
    conn.commit()
    ev = conn.execute("SELECT est_at, est_source FROM events WHERE kind = 'vpn_added' AND device_id = ?", (vp,)).fetchone()
    need(ev is not None and ev["est_at"] is not None and ev["est_source"] == "IPsec SA uptime",
         "a vpn_added event for an up tunnel must carry est_at from its uptime: %r" % (tuple(ev) if ev else None,), p)
    conn.close()
    return p


@check("R76-limit", "Recent changes load limit: 1000 by default, set on Settings (500-10000, all or nothing), /api/events never sends more than it")
def _():
    # A display setting kept in `settings`; nothing else changes.
    p = []
    m, conn = fresh_db()
    c = m["appmod"].app.test_client()
    did = add_device(conn, "192.0.2.30", "lim")
    for i in range(700):
        conn.execute("INSERT INTO events (at, device_id, kind, severity, subject, detail) VALUES (?, ?, 'interface_down', 'info', ?, '')", (m["db"].sqlite_now(), did, "lim Gi%d: down" % i))
    conn.commit()
    need((c.get("/api/settings/events-limit").get_json() or {}).get("limit") == 1000, "the default load limit must be 1000", p)
    for bad in (499, 10001, "x", True, None, 600.5):
        r = c.put("/api/settings/events-limit", json={"limit": bad})
        need(r.status_code == 400, "a limit of %r must be a 400, got %s" % (bad, r.status_code), p)
    need(c.put("/api/settings/events-limit", data="nope").status_code == 400, "a body that is not JSON must be a 400", p)
    need((c.get("/api/settings/events-limit").get_json() or {}).get("limit") == 1000, "a refused value must change nothing", p)
    need(len(c.get("/api/events?hours=24&limit=5000").get_json()) == 700, "with the default 1000, 700 events must all come back", p)
    need(c.put("/api/settings/events-limit", json={"limit": 500}).status_code == 200, "PUT 500", p)
    need(len(c.get("/api/events?hours=24&limit=5000").get_json()) == 500, "/api/events must not send more than the set limit", p)
    need(c.put("/api/settings/events-limit", json={"limit": 10000}).status_code == 200
         and len(c.get("/api/events?hours=24&limit=5000").get_json()) == 700, "a raised limit must let all 700 through", p)
    conn.execute("UPDATE settings SET value = 'junk' WHERE key = 'events_load_limit'")
    conn.commit()
    need((c.get("/api/settings/events-limit").get_json() or {}).get("limit") == 1000, "a damaged stored value must fall back to 1000", p)
    conn.execute("UPDATE settings SET value = '50000' WHERE key = 'events_load_limit'")
    conn.commit()
    need((c.get("/api/settings/events-limit").get_json() or {}).get("limit") == 1000, "a stored value outside 500-10000 must fall back to 1000", p)
    need("/api/settings/events-limit" in read("topo/templates/changes.html"), "changes.html must read the limit from Settings", p)
    need("events-limit" in read("topo/templates/settings.html"), "settings.html must have the load limit field", p)
    conn.close()
    return p


@check("R77", "poll modes: manual, paused and a fixed pause only change what the poller claims (lock and backoff untouched), a pause ends by itself, one event per change, Collect now is refused while paused")
def _():
    # Constraint 59.
    p = []
    m, conn = fresh_db()
    poller = m["poller"]

    class FakePool:
        def __init__(self):
            self.ids = []

        def submit(self, fn, did):
            self.ids.append(did)

    def tick():
        pool = FakePool()
        poller._tick(pool)
        return pool.ids

    def reset(**dev):
        conn.execute("UPDATE devices SET poll_state = 'idle', poll_requested_at = ?, fail_count = ?, next_poll_at = ?, enabled = 1",
                     (dev.get("req", ""), dev.get("fail", 0), dev.get("due", "2000-01-01 00:00:00")))
        conn.commit()
    a = add_device(conn, "192.0.2.1", "a")
    need(poller.get_mode(conn) == {"mode": "continuous", "until": ""}, "the default mode must be continuous", p)
    reset()
    need(tick() == [a], "continuous must claim a due device", p)
    # paused: nothing is claimed, a request is left set for after the pause
    poller.set_mode(conn, "paused")
    conn.commit()
    reset(req="2026-01-01 00:00:00")
    need(tick() == [], "paused must claim nothing, not even a requested device", p)
    row = conn.execute("SELECT poll_state, poll_requested_at FROM devices WHERE id = ?", (a,)).fetchone()
    need(row["poll_state"] == "idle" and row["poll_requested_at"] != "", "a pause must leave the device idle with its request set: %r" % (tuple(row),), p)
    poller.set_mode(conn, "paused")
    conn.commit()
    need(conn.execute("SELECT COUNT(*) FROM events WHERE kind = 'poll_mode_changed'").fetchone()[0] == 1,
         "asking for the mode that is on must not add an event", p)
    # manual: only a requested, healthy device
    poller.set_mode(conn, "manual")
    conn.commit()
    reset()
    need(tick() == [], "manual must not claim a device that is only due", p)
    reset(req="2026-01-01 00:00:00")
    need(tick() == [a], "manual must claim a requested device", p)
    reset(req="2026-01-01 00:00:00", fail=2)
    need(tick() == [], "manual must not bypass the backoff of a failing device (constraint 14)", p)
    # fixed: nothing claimed, then it ends by itself with one event
    poller.set_mode(conn, "fixed", 5)
    conn.commit()
    reset()
    need(poller.get_mode(conn)["mode"] == "fixed" and tick() == [], "a fixed pause must claim nothing", p)
    conn.execute("UPDATE settings SET value = '2000-01-01 00:00:00' WHERE key = ?", (poller.UNTIL_KEY,))
    conn.commit()
    before = conn.execute("SELECT COUNT(*) FROM events WHERE kind = 'poll_mode_changed'").fetchone()[0]
    reset()
    need(tick() == [a], "a fixed pause that ran out must be continuous again", p)
    need(conn.execute("SELECT COUNT(*) FROM events WHERE kind = 'poll_mode_changed'").fetchone()[0] == before + 1,
         "the end of a fixed pause is one event", p)
    need(conn.execute("SELECT COUNT(*) FROM events WHERE kind = 'poll_mode_changed' AND device_id IS NOT NULL").fetchone()[0] == 0,
         "a polling mode event belongs to no device", p)
    # The lock and the backoff are not the mode's business: while paused, a poll asked for by hand (Poll now) still
    # releases the per-device lock and backs off after a failure, and a good poll clears the failure count.
    ssh = m["ssh"]
    poller.set_mode(conn, "paused")
    conn.commit()
    real_run = ssh.run_tasks

    def poll_with(fn):
        ssh.run_tasks = fn
        conn.execute("UPDATE devices SET poll_state = 'running', fail_count = 0, next_poll_at = '' WHERE id = ?", (a,))
        conn.commit()
        try:
            try:
                poller._poll_device(a)
            except RuntimeError:
                pass   # the collector blew up on purpose: the lock must still be released
        finally:
            ssh.run_tasks = real_run
        return conn.execute("SELECT poll_state, fail_count, next_poll_at FROM devices WHERE id = ?", (a,)).fetchone()

    def boom(*x, **k):
        raise RuntimeError("collector blew up")
    row = poll_with(lambda *x, **k: iter([("version", False, "", "no answer", None)]))
    need(row["poll_state"] == "idle" and row["fail_count"] == 1 and row["next_poll_at"] > m["db"].sqlite_now(),
         "while paused a failed poll must release the lock and back off: %r" % (tuple(row),), p)
    row = poll_with(boom)
    need(row["poll_state"] == "idle" and row["fail_count"] == 1, "while paused a poll that raised must still release the lock: %r" % (tuple(row),), p)
    row = poll_with(lambda *x, **k: iter([("version", True, "", None, {})]))
    need(row["poll_state"] == "idle" and row["fail_count"] == 0, "while paused a good poll must clear the failure count: %r" % (tuple(row),), p)
    poller.set_mode(conn, "continuous")
    conn.commit()
    # the API
    c = m["appmod"].app.test_client()
    put = lambda body: c.put("/api/poller/mode", json=body)  # noqa: E731
    need(put({"mode": "nope"}).status_code == 400 and put({"mode": "fixed"}).status_code == 400
         and put({"mode": "fixed", "minutes": 0}).status_code == 400, "a bad mode or minutes must be a 400", p)
    b = add_device(conn, "192.0.2.2", "b")
    conn.execute("UPDATE devices SET fail_count = 2, next_poll_at = '2999-01-01 00:00:00' WHERE id = ?", (b,))
    conn.execute("UPDATE devices SET enabled = 1, poll_requested_at = '' WHERE id = ?", (a,))
    conn.commit()
    need(put({"mode": "paused"}).status_code == 200, "PUT /api/poller/mode paused", p)
    refused = c.post("/api/poller/collect-now")
    need(refused.status_code == 409 and (refused.get_json() or {}).get("mode") == "paused" and "T" not in (refused.get_json() or {}).get("error", "T"),
         "Collect now must be refused while paused, with a text that holds no raw time: %r" % (refused.get_json(),), p)
    need(conn.execute("SELECT COUNT(*) FROM devices WHERE poll_requested_at != ''").fetchone()[0] == 0, "a refused Collect now must request nothing", p)
    trig = importlib.import_module("app.syslog_trigger")
    sc = _syslog_core()
    trig._last_request.clear()
    need(trig.maybe_request(conn, sc.parse("<189>Nov 18 10:15:02 R1 %LINK-3-UPDOWN: Interface Gi1, changed state to down", "192.0.2.1"), min_s=30) is None,
         "a syslog message must not ask for a poll while paused", p)
    need(put({"mode": "continuous"}).status_code == 200, "PUT /api/poller/mode continuous", p)
    r = c.post("/api/poller/collect-now")
    need(r.status_code == 200 and r.get_json() == {"queued": 1, "in_backoff": 1}, "Collect now must queue the healthy device and name the one in backoff: %r" % r.get_json(), p)
    row = conn.execute("SELECT fail_count, next_poll_at FROM devices WHERE id = ?", (b,)).fetchone()
    need(tuple(row) == (2, "2999-01-01 00:00:00"), "Collect now must not touch a failing device's backoff: %r" % (tuple(row),), p)
    st = c.get("/api/poller/status").get_json()
    need({"mode", "polling_now", "failing", "last_tick_at", "next_tick_at", "poller_running", "ping_enabled", "syslog_enabled"} <= set(st), "/api/poller/status: %r" % sorted(st), p)
    need("topo_poller_paused" in c.get("/metrics").get_data(as_text=True), "/metrics must have topo_poller_paused", p)
    conn.close()
    return p


@check("R78", "a write sent from another site's page is refused (403), with and without a token; same-origin, no-Origin and GET requests are not")
def _():
    # Constraint 60.
    p = []
    m, conn = fresh_db()
    conn.close()
    c = m["appmod"].app.test_client()
    evil = {"Origin": "http://evil.example"}
    for origin in ("http://evil.example", "null", "http://localhost:9999"):
        r = c.post("/api/discover/sweep", data='{"cidr": "x"}', content_type="text/plain", headers={"Origin": origin})
        need(r.status_code == 403, "POST with Origin %s answered %d" % (origin, r.status_code), p)
    for method, path in (("put", "/api/settings/links"), ("delete", "/api/topology/positions"), ("post", "/api/backup/restore")):
        r = getattr(c, method)(path, headers=evil)
        need(r.status_code == 403, "%s %s from another site answered %d" % (method.upper(), path, r.status_code), p)
    for headers in ({"Origin": "http://localhost"}, {}):
        r = c.post("/api/discover/sweep", json={}, headers=headers)
        need(r.status_code == 400, "a same-origin or script POST was stopped: %r answered %d" % (headers, r.status_code), p)
    need(c.get("/api/health", headers=evil).status_code == 200, "a GET with a foreign Origin was refused", p)
    cfg = m["config"]
    old = cfg.AUTH_TOKEN
    cfg.AUTH_TOKEN = "r78-token"
    try:
        r = c.post("/api/discover/sweep", json={}, headers=dict(evil, Authorization="Bearer r78-token"))
        need(r.status_code == 403, "with a token set, another site's POST answered %d" % r.status_code, p)
    finally:
        cfg.AUTH_TOKEN = old
    return p


@check("R79", "Overview pages: three types in the menu (Settings still last), a bad type is a 404, the page only reads, the search matches both names of a device and its peer, column filters and chips combine")
def _():
    # Constraint 61.
    p = []
    m, conn = fresh_db()
    conn.close()
    c = m["appmod"].app.test_client()
    for kind in ("vpn", "bgp", "ospf"):
        need(c.get("/overview/" + kind).status_code == 200, "GET /overview/%s did not answer 200" % kind, p)
    need(c.get("/overview/nope").status_code == 404, "an unknown overview type was not a 404", p)
    html = c.get("/overview/bgp").get_data(as_text=True)
    need(html.find('href="/overview/vpn" class="btn-nav tools-nav"') > 0
         and html.find('href="/overview/ospf" class="btn-nav tools-nav"') < html.find('href="/settings" class="btn-nav"'),
         "the Overview entries are not in the menu before Settings", p)
    need('class="btn-nav-current">BGP peers' in html, "the open Overview page is not marked as the current one", p)
    page = read("topo/templates/overview.html") + read("topo/static/overview.js")
    need(not re.search(r"method\s*:\s*['\"](POST|PUT|DELETE|PATCH)", page, re.I) and "localStorage" not in page,
         "an Overview page writes to the server or stores something (constraint 61)", p)
    node = shutil.which("node")
    if not node:
        raise Skip("no node: static/overview.js was not run (the other parts passed)")
    script = r"""
const o = require(%s);
const devices = [{ id: 1, hostname: 'core-a', display_name: 'Core East' }, { id: 2, hostname: 'edge-b', display_name: '' }];
const vpn = [{ device_id: 1, name: 'T1', peer_ip: '10.0.0.2', peer_device_id: 2, status: 'up', ike_state: 'up', packets_in: 5, packets_out: 6 },
             { device_id: 2, name: 'T1', peer_ip: '10.0.0.1', peer_device_id: 1, status: 'down', ike_state: 'down', packets_in: null, packets_out: null }];
const adj = [{ device_id: 1, proto: 'bgp', peer_ip: '10.0.0.2', peer_device_id: 2, remote_as: 65001, local_as: 65001, state: 'Established', flapping: false },
             { device_id: 1, proto: 'bgp', peer_ip: '192.0.2.9', remote_as: 65009, local_as: 65001, state: 'Idle', flapping: true },
             { device_id: 1, proto: 'ospf', peer_ip: '10.0.0.2', area: '0', state: 'FULL/DR' }];
const bad = [];
const rows = o.buildRows('vpn', devices, vpn);
const hit = (kind, rs, st) => rs.filter((r) => o.matches(kind, r, Object.assign({ q: '', chip: '', cols: {} }, st))).length;
if (rows.length !== 2) bad.push('vpn rows: ' + rows.length);
if (hit('vpn', rows, { q: 'core east' }) !== 2) bad.push('the map name must match the device and the row that has it as its peer');
if (hit('vpn', rows, { q: 'EDGE-B' }) !== 2) bad.push('the hostname search ignores case, and also finds the peer side');
if (hit('vpn', rows, { q: 'core 10.0.0.2' }) !== 1) bad.push('every word must match, in any order');
if (hit('vpn', rows, { chip: 'down' }) !== 1 || hit('vpn', rows, { chip: 'down', q: 'core' }) !== 1) bad.push('a chip and a search are both needed');
if (hit('vpn', rows, { chip: 'up', cols: { status: 'down' } }) !== 0) bad.push('a chip and a column filter are both needed');
if (hit('vpn', rows, { cols: { peer_ip: '10.0.0.1' } }) !== 1) bad.push('a text column filter is contains');
if (hit('vpn', rows, { cols: { status: 'Up' } }) !== 1) bad.push('a select column filter is the whole value, case ignored');
const b = o.buildRows('bgp', devices, adj);
if (b.length !== 2) bad.push('bgp rows must leave out OSPF: ' + b.length);
if (hit('bgp', b, { chip: 'ibgp' }) !== 1 || hit('bgp', b, { chip: 'ebgp' }) !== 1 || hit('bgp', b, { chip: 'flapping' }) !== 1) bad.push('bgp type and flapping chips');
if (o.buildRows('ospf', devices, adj).length !== 1) bad.push('ospf rows must leave out BGP');
if (o.chipCounts('bgp', b).notup !== 1) bad.push('chip counts');
console.log(JSON.stringify(bad));
""" % json.dumps(os.path.join(ROOT, "topo", "static", "overview.js"))
    tmp = os.path.join(TMP, "r79.js")
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(script)
    r = subprocess.run([node, tmp], capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        p.append("overview.js did not run: " + r.stderr.strip()[-300:])
    else:
        p += json.loads(r.stdout.strip().splitlines()[-1])
    return p


@check("R80", "the base layout is one server setting: Standard by default, Modern only from Settings, a bad value is a 400, every page carries it, and the header list has no Modern")
def _():
    # Constraint 62.
    p = []
    m, conn = fresh_db()
    conn.close()
    c = m["appmod"].app.test_client()
    url = "/api/settings/base-layout"
    need(c.get(url).get_json()["layout"] == "standard", "the default base layout is not standard", p)
    need('data-base-layout="standard"' in c.get("/").get_data(as_text=True), "a page does not carry data-base-layout", p)
    for bad in ({"layout": "classic"}, {"layout": "retro95"}, {"layout": ""}, {"layout": 1}, {}, [], "modern"):
        need(c.put(url, json=bad).status_code == 400, "accepted %r" % (bad,), p)
    need(c.get(url).get_json()["layout"] == "standard", "a refused value changed the setting", p)
    need(c.put(url, json={"layout": "modern"}).status_code == 200, "modern was refused", p)
    need('data-base-layout="modern"' in c.get("/settings").get_data(as_text=True), "the page does not say modern after the setting", p)
    c.put(url, json={"layout": "standard"})
    need('data-base-layout="standard"' in c.get("/devices").get_data(as_text=True), "standard was not restored", p)
    js = read("topo/static/theme.js")
    need("['modern'" not in js, "static/theme.js: Modern is back in the header Layout list", p)
    node = shutil.which("node")
    if not node:
        raise Skip("no node: static/theme.js applyLayout was not run (the other parts passed)")
    script = "const head = %s;\n" % json.dumps(js) + r"""
const vm = require('vm');
const bad = [];
function page(base, saved) {
  const attrs = { 'data-base-layout': base };
  const store = saved ? { 'confetti-topo-layout': saved } : {};
  const quiet = () => {};
  const el = { getAttribute: (k) => (k in attrs ? attrs[k] : null), setAttribute: (k, v) => { attrs[k] = v; },
               removeAttribute: (k) => { delete attrs[k]; } };
  const ctx = { document: { documentElement: el, getElementById: () => null, querySelector: () => null, querySelectorAll: () => [],
                            addEventListener: quiet, dispatchEvent: quiet, body: null, readyState: 'loading' },
    localStorage: { getItem: (k) => (k in store ? store[k] : null), setItem: (k, v) => { store[k] = String(v); }, removeItem: quiet },
    matchMedia: () => ({ matches: false, addEventListener: quiet }), setTimeout: quiet, clearTimeout: quiet, setInterval: quiet,
    Event: function () {}, Date, Math, JSON, console, fetch: () => new Promise(quiet), addEventListener: quiet, location: {}, navigator: {} };
  ctx.window = ctx;
  vm.createContext(ctx);
  vm.runInContext(head, ctx);
  return { shown: () => attrs['data-layout'] || 'standard', store, run: (s) => vm.runInContext(s, ctx) };
}
if (page('modern', null).shown() !== 'modern') bad.push('no saved layout with base modern must show modern');
if (page('modern', 'classic').shown() !== 'modern') bad.push('Standard picked with base modern must show modern');
if (page('modern', 'modern').shown() !== 'modern') bad.push('an old saved modern with base modern must show modern');
if (page('standard', 'modern').shown() !== 'standard') bad.push('an old saved modern with base standard must show Standard');
if (page('standard', null).shown() !== 'standard') bad.push('base standard must show Standard');
if (page('modern', 'retro95').shown() !== 'retro95') bad.push('Retro 95 must win over base modern');
if (page('modern', 'msdos').shown() !== 'msdos') bad.push('Terminal must win over base modern');
const pg = page('modern', null);
pg.run("setLayout('classic')");
if (pg.store['confetti-topo-layout'] !== 'classic') bad.push('Standard on a modern base must be saved as classic, not modern: ' + pg.store['confetti-topo-layout']);
console.log(JSON.stringify(bad));
"""
    tmp = os.path.join(TMP, "r80.js")
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(script)
    r = subprocess.run([node, tmp], capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        p.append("static/theme.js did not run: " + r.stderr.strip()[-300:])
    else:
        p += json.loads(r.stdout.strip().splitlines()[-1])
    return p


@check("R81", "a tree layout with AS areas on keeps nodes with no AS out of an AS box and pushes neighbouring AS boxes of one row apart: only along the row (column), no overlap, a second run changes nothing")
def _():
    # Constraint 63.
    page, p = _page_node(("asRect",), r"""
const AS_PAD = 10;
const keep = geo.keepOutOfAs, areas = geo.asAreas, meet = geo.rectsMeet;
const clone = (o) => JSON.parse(JSON.stringify(o));
const rects = (pos) => Object.keys(pos).map((id) => [id, asRect(pos[id])]);
// three routers of AS 1 (one above, two below); a node between the two below and one beside the top router sit inside the box,
// one far under it and another AS are clear
const base = { r1: { x: 0, y: 0 }, r2: { x: -170, y: 160 }, r3: { x: 170, y: 160 }, fw: { x: 0, y: 160 }, x: { x: 170, y: 0 },
               sw: { x: 0, y: 420 }, o: { x: 900, y: 0 } };
const asOf = { r1: 1, r2: 1, r3: 1, o: 2 };
function check(vertical) {
  const tag = vertical ? 'column: ' : 'row: ';
  const pos = vertical ? Object.fromEntries(Object.entries(base).map(([k, q]) => [k, { x: q.y, y: q.x }])) : clone(base);
  const before = clone(pos);
  const moved = keep(pos, asOf, asRect, { pad: AS_PAD, vertical: vertical });
  const members = Object.keys(asOf);
  if (members.some((id) => pos[id].x !== before[id].x || pos[id].y !== before[id].y)) bad.push(tag + 'a node with an AS moved');
  if (Object.keys(moved).sort().join() !== 'fw,x') bad.push(tag + 'only the nodes inside the box move: ' + Object.keys(moved));
  if (pos.sw.x !== before.sw.x || pos.sw.y !== before.sw.y) bad.push(tag + 'a clear node moved');
  ['fw', 'x'].forEach((id) => {
    if (vertical ? pos[id].x !== before[id].x : pos[id].y !== before[id].y) bad.push(tag + id + ' left its ' + (vertical ? 'column' : 'row'));
  });
  const items = members.map((id) => ({ id: id, asn: asOf[id], rect: asRect(pos[id]) }));
  const boxes = areas(items, 2 * AS_PAD).map((a) => a.box);
  Object.keys(pos).filter((id) => !(id in asOf)).forEach((id) => {
    if (boxes.some((b) => meet(asRect(pos[id]), b, AS_PAD))) bad.push(tag + id + ' is still in an AS box');
  });
  const all = rects(pos);
  all.forEach(([a, ra], i) => all.slice(i + 1).forEach(([b, rb]) => { if (meet(ra, rb, 0)) bad.push(tag + a + ' and ' + b + ' overlap'); }));
  if (Object.keys(keep(pos, asOf, asRect, { pad: AS_PAD, vertical: vertical })).length) bad.push(tag + 'a second run moved nodes');
}
check(false);
check(true);
// no node has an AS: nothing is moved
const none = clone(base);
if (Object.keys(keep(none, {}, asRect, { pad: AS_PAD })).length || JSON.stringify(none) !== JSON.stringify(base)) bad.push('no AS: nothing may move');
// one AS around everything: a node that cannot get clear within the cap stays where it is
const huge = { a: { x: -1500, y: 0 }, b: { x: 1500, y: 0 }, mid: { x: 0, y: 0 } };
if (Object.keys(keep(huge, { a: 1, b: 1 }, asRect, { pad: AS_PAD, max: 700 })).length || huge.mid.x !== 0) bad.push('a node with no free place within the cap must stay');
// a node on the middle of the box goes to the nearer side, a tie to the right
const mid = { l: { x: -300, y: 0 }, r: { x: 300, y: 0 }, c: { x: 0, y: 0 } };
keep(mid, { l: 1, r: 1 }, asRect, { pad: AS_PAD });
if (mid.c.x <= 300) bad.push('a node in the middle must leave the box, to the right on a tie: ' + mid.c.x);
// two single-node AS boxes side by side in a row, 170 apart (a drawn box is 180 wide): they are pushed apart along the row,
// everything after them in that row moves with them, the row above and the ones before do not
const sep = geo.separateAsBoxes;
const row = { a: { x: 0, y: 0 }, b: { x: 170, y: 0 }, tail: { x: 340, y: 0 }, up: { x: 170, y: -160 }, same: { x: 500, y: 0 } };
const rowAs = { a: 1, b: 2, same: 2 };
function boxesMeet(pos, as) {
  const items = Object.keys(as).map((id) => ({ id: id, asn: as[id], rect: asRect(pos[id]) }));
  const parts = areas(items, 2 * AS_PAD);
  return parts.some((p, i) => parts.slice(i + 1).some((q) => String(p.asn) !== String(q.asn) && meet(p.box, q.box, 2 * AS_PAD)));
}
for (const vertical of [false, true]) {
  const tag = vertical ? 'column sep: ' : 'row sep: ';
  // a column is closer than a row: a node is 82 tall, so 85 apart is what a left to right column looks like
  const pos = vertical ? Object.fromEntries(Object.entries(row).map(([k, q]) => [k, { x: q.y, y: q.x / 2 }])) : clone(row);
  const before = clone(pos), along = vertical ? 'y' : 'x', across = vertical ? 'x' : 'y';
  if (!boxesMeet(pos, rowAs)) bad.push(tag + 'the sample must start with overlapping boxes');
  const done = sep(pos, rowAs, asRect, { pad: AS_PAD, vertical: vertical });
  if (boxesMeet(pos, rowAs)) bad.push(tag + 'two neighbouring AS boxes still overlap');
  if (Object.keys(done).sort().join() !== 'b,same,tail') bad.push(tag + 'b and what follows it on its line move: ' + Object.keys(done));
  if (Object.keys(pos).some((k) => pos[k][across] !== before[k][across])) bad.push(tag + 'a node left its row');
  if (pos.a[along] !== before.a[along] || pos.up[along] !== before.up[along]) bad.push(tag + 'a node before the pair or in another row moved');
  if (pos.same[along] - pos.b[along] !== before.same[along] - before.b[along]) bad.push(tag + 'the row after the pair keeps its spacing');
  if (Object.keys(sep(pos, rowAs, asRect, { pad: AS_PAD, vertical: vertical })).length) bad.push(tag + 'a second run moved nodes');
}
// one AS twice in a row, or a box that spans two rows, is left alone
const same = { a: { x: 0, y: 0 }, b: { x: 170, y: 0 } };
if (Object.keys(sep(same, { a: 1, b: 1 }, asRect, { pad: AS_PAD })).length) bad.push('boxes of one AS are never pushed apart');
// a box that spans two rows is never pulled: the one-line neighbour moves, away from it (right of it, or left of it)
const spanL = { a: { x: 0, y: 0 }, a2: { x: 0, y: 160 }, b: { x: 170, y: 0 } };
const doneL = sep(spanL, { a: 1, a2: 1, b: 2 }, asRect, { pad: AS_PAD });
if (Object.keys(doneL).join() !== 'b' || spanL.b.x <= 170 || spanL.a.x !== 0 || spanL.a2.x !== 0) bad.push('a one-line box right of a two-row box moves right alone: ' + JSON.stringify(spanL));
const spanR = { a: { x: 0, y: 0 }, b: { x: 170, y: 0 }, b2: { x: 170, y: 160 } };
const doneR = sep(spanR, { a: 1, b: 2, b2: 2 }, asRect, { pad: AS_PAD });
if (Object.keys(doneR).join() !== 'a' || spanR.a.x >= 0 || spanR.b.x !== 170 || spanR.b2.x !== 170) bad.push('a one-line box left of a two-row box moves left alone: ' + JSON.stringify(spanR));
const both2 = { a: { x: 0, y: 0 }, a2: { x: 0, y: 160 }, b: { x: 170, y: 0 }, b2: { x: 170, y: 160 } };
if (Object.keys(sep(both2, { a: 1, a2: 1, b: 2, b2: 2 }, asRect, { pad: AS_PAD })).length) bad.push('two boxes that both span rows are left alone');
if (Object.keys(sep(clone(row), {}, asRect, { pad: AS_PAD })).length) bad.push('no AS: nothing may move');
// random tree-like maps: a push never puts more nodes with an AS into another AS's box, never leaves the row, and a second run is quiet
let seed = 7;
const rnd = (n) => { seed = (seed * 1103515245 + 12345) % 2147483648; return seed % n; };
const inOthers = (pos, as) => {
  const items = Object.keys(as).map((id) => ({ id: id, asn: as[id], rect: asRect(pos[id]) }));
  let n = 0;
  areas(items, 2 * AS_PAD).forEach((part) => items.forEach((it) => { if (String(it.asn) !== String(part.asn) && meet(it.rect, part.box, AS_PAD)) n++; }));
  return n;
};
// found on a real 83-device map: pushing the right box apart would carry a node of AS 65103 into the box of AS 65104,
// so the pair is left as it is (the guard in separateAsBoxes)
const tight = { a: { x: 467.5, y: 760 }, b: { x: 425, y: 650 }, c: { x: 595, y: 650 }, d: { x: 637.5, y: 760 }, e: { x: 807.5, y: 760 }, f: { x: 935, y: 650 } };
const tightAs = { a: 3, b: 3, c: 4, d: 4, e: 4, f: 4 };
const tightWas = inOthers(tight, tightAs);
sep(tight, tightAs, asRect, { pad: AS_PAD });
if (inOthers(tight, tightAs) > tightWas) bad.push('a push put a node of one AS into the box of another');
for (let t = 0; t < 150 && bad.length < 5; t++) {
  const pos = {}, as = {}, count = 6 + rnd(8), used = new Set();
  for (let i = 0; i < count; i++) {
    let x, y;
    do { x = (rnd(9) - 4) * 170 + (rnd(2) ? 85 : 0); y = rnd(3) * 160; } while (used.has(x + ',' + y));
    used.add(x + ',' + y);
    pos['n' + i] = { x: x, y: y };
    if (rnd(4)) as['n' + i] = 1 + rnd(3);
  }
  const start = clone(pos), vertical = t % 2 === 1;
  if (vertical) Object.keys(pos).forEach((k) => { pos[k] = { x: start[k].y, y: start[k].x / 2 }; });
  const orig = clone(pos), was = inOthers(pos, as);
  sep(pos, as, asRect, { pad: AS_PAD, vertical: vertical });
  if (inOthers(pos, as) > was) bad.push('trial ' + t + ': a push put more nodes into another AS box');
  if (Object.keys(pos).some((k) => pos[k][vertical ? 'x' : 'y'] !== orig[k][vertical ? 'x' : 'y'])) bad.push('trial ' + t + ': a node left its row');
  if (Object.keys(sep(pos, as, asRect, { pad: AS_PAD, vertical: vertical })).length) bad.push('trial ' + t + ': a second run moved nodes');
}
""", "r81.js", ("keepOutOfAs", "asAreas", "rectsMeet", "separateAsBoxes"))
    load = re.search(r"^function load\(\).*?^}\n", page, re.M | re.S)
    toggle = re.search(r"^function toggleAsAreas\(.*?^}\n", page, re.M | re.S)
    live = lambda text: re.sub(r"//[^\n]*", "", text)   # a line commented out is not a call
    need(len(re.findall(r"\bkeepOutOfAs\(", live(page))) == 1 and len(re.findall(r"\bseparateAsBoxes\(", live(page))) == 1,
         "topology.html: keepOutOfAs and separateAsBoxes must each be called once, for a tree layout (not By site or Free)", p)
    body = live(load.group(0)) if load else ""
    need("if (tree && asAreasOn()) {" in body and "separateAsBoxes(tree, asOf, asRect, asOpt);" in body and "keepOutOfAs(tree, asOf, asRect, asOpt);" in body
         and body.index("separateAsBoxes(") < body.index("keepOutOfAs(") < body.index("data.nodes = data.nodes.map(function (n) { return Object.assign({}, n, tree[n.id]); });"),
         "topology.html: load() must move the nodes out of the AS boxes in the tree places, and only with AS areas on", p)
    need(bool(toggle) and "if (treeOn) { load(); return; }" in live(toggle.group(0)), "topology.html: toggling AS areas in a tree layout must lay it out again", p)
    need("(asAreasOn() ? 'as' : '')" in (re.search(r"^function treeKey\(.*?^}\n", page, re.M | re.S) or [""])[0],
         "topology.html: treeKey must hold the AS areas state, or the toggle keeps the old places", p)
    return p


# ============================================================ live tier (a real server)


def run_live():
    """Start the real server (serve.py) from a temp copy on free ports and
    drive it over HTTP and UDP."""
    import json
    import urllib.request
    desc = LIVE[0][1]
    work = os.path.join(TMP, "live")
    shutil.copytree("topo", work, ignore=shutil.ignore_patterns(
        "topo.db*", "__pycache__", "*.pyc", "topo.env"))
    port = free_port()
    syslog_port = free_port()
    env = dict(os.environ, TOPO_PORT=str(port), TOPO_SYSLOG_PORT=str(syslog_port),
               TOPO_DB_PATH=os.path.join(work, "live.db"), PYTHONDONTWRITEBYTECODE="1",
               TOPO_POLL_TICK_S="3600")
    log = open(os.path.join(TMP, "live.log"), "w")
    proc = subprocess.Popen([sys.executable, "serve.py"], cwd=work, env=env, stdout=log, stderr=log)
    problems = []
    base = "http://127.0.0.1:%d" % port

    def get(path):
        with urllib.request.urlopen(base + path, timeout=5) as r:
            return r.status, r.read()
    try:
        deadline = time.time() + 30
        while time.time() < deadline:
            if proc.poll() is not None:
                raise RuntimeError("server exited early: " + open(os.path.join(TMP, "live.log")).read()[-300:])
            try:
                get("/api/health")
                break
            except Exception:
                time.sleep(0.3)
        else:
            raise RuntimeError("server never answered /api/health")
        health = json.loads(get("/api/health")[1])
        need(health.get("poller_running") is True, "poller is not running", problems)
        need(health.get("reach_running") is True, "ICMP checker is not running", problems)
        need(b"topo_up 1" in get("/metrics")[1], "/metrics does not answer", problems)
        for url in PAGES + ("/configs/", "/static/theme.css"):
            code = get(url)[0]
            need(code == 200, "GET %s -> %s" % (url, code), problems)
        req = urllib.request.Request(base + "/api/devices", method="POST",
                                     data=json.dumps({"hostname": "regress1", "mgmt_ip": "192.0.2.77"}).encode(),
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=5) as r:
            need(r.status == 201, "POST /api/devices -> %s" % r.status, problems)
        need(b"regress1" in get("/api/devices")[1], "new device missing from GET /api/devices", problems)
        graph = json.loads(get("/api/topology")[1])
        need(any(n["label"] == "regress1" for n in graph.get("nodes", [])), "new device missing from /api/topology", problems)
        # syslog: a real UDP datagram is stored, parsed, served and not passed on as a pulled row
        need(health.get("syslog_listening") is True, "the syslog listener is not bound", problems)
        udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        udp.sendto(b"<189>123: SW1: *Sep  8 12:00:00.123 UTC: %LINK-3-UPDOWN: Interface Gi2, changed state to down",
                   ("127.0.0.1", syslog_port))
        udp.close()
        rows = []
        for _ in range(25):
            rows = json.loads(get("/api/syslog?minutes=5")[1])
            if rows:
                break
            time.sleep(0.2)
        need(rows and rows[0]["host"] == "SW1" and rows[0]["mnemonic"] == "%LINK-3-UPDOWN" and rows[0]["origin"] == "local",
             "UDP syslog was not stored and parsed: %r" % (rows,), problems)
        pulled = json.loads(get("/api/syslog?after_id=0&origin=local")[1])
        need(pulled and pulled[0].get("raw") and len(pulled[0].get("msg_hash", "")) == 40, "after_id must return raw and msg_hash", problems)
        need(rows and "raw" not in rows[0] and "msg_hash" not in rows[0], "the page API must not return raw or msg_hash", problems)
        need(json.loads(get("/api/syslog?after_id=0&origin=traffic")[1]) == [], "origin=traffic returned local rows", problems)
        need(b"topo_syslog_received_total 1" in get("/metrics")[1], "/metrics does not count the stored message", problems)
        results.append(("FAIL" if problems else "PASS", "R20", desc, problems))
    except Exception as e:
        results.append(("FAIL", "R20", desc, ["live tier crashed: %r" % e]))
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        log.close()


# ============================================================ run

def tree_state():
    """{path: (size, mtime)} of every file in the repo. A run must not add, remove or change one. Left out: git's own
    files, ruff's cache, and what a dev server on the same checkout writes while the gate runs."""
    out = {}
    for folder, dirs, files in os.walk("."):
        rel = os.path.relpath(folder, ".").replace(os.sep, "/")
        dirs[:] = [d for d in dirs if d not in (".git", ".ruff_cache") and not (rel == "topo" and d == "backups")]
        for name in files:
            path = name if rel == "." else rel + "/" + name
            if path.startswith("topo/topo.db") or path == ".claude/settings.local.json":
                continue
            try:
                st = os.stat(path)
            except OSError:
                continue
            out[path] = (st.st_size, st.st_mtime_ns)
    return out


before = tree_state()
if STATIC_ONLY:
    for cid, desc in LIVE:
        results.append(("NOT RUN", cid, desc, ["--static"]))
else:
    try:
        run_live()
    except Exception as e:
        results.append(("FAIL", "R20", "live tier", ["crashed: %r" % e]))
after = tree_state()
if after != before:
    results.append(("FAIL", "clean", "the run changed files in the tree",
                    sorted(k for k in set(before) | set(after) if before.get(k) != after.get(k))[:20]))
@check("R82", "a device added with no platform is stored as unknown, only pinged and never polled; the hub import keeps its platform")
def _():
    # Constraint 64.
    p = []
    m, conn = fresh_db()
    from app import reach, topology
    client = m["appmod"].app.test_client()
    r = client.post("/api/devices", json={"mgmt_ip": "192.0.2.50"})
    d = r.get_json()
    need(r.status_code in (200, 201) and (d["role"], d["vendor"], d["platform"]) == ("unknown",) * 3, "new device: %r" % d, p)
    node = m["identity"].ingest(conn, [("mgmt_ip", "192.0.2.51")], {"role": "node", "vendor": "alpine", "platform": "confetti_node"}, "confetti")
    conn.commit()
    platform = conn.execute("SELECT platform FROM devices WHERE id = ?", (node,)).fetchone()[0]
    need(platform == "confetti_node", "the hub import lost its platform: %r" % platform, p)
    for path in ("poll", "credentials/test"):
        a = client.post("/api/devices/%d/%s" % (d["id"], path))
        need(a.status_code == 400 and "platform" in a.get_json()["error"], "%s of an unknown platform: %r" % (path, a.status_code), p)
    need("AND platform != 'unknown'" in read("topo/app/poller.py"), "the poller claims an unknown platform", p)
    state = client.post("/api/poller/collect-now").status_code
    asked = conn.execute("SELECT poll_requested_at FROM devices WHERE id = ?", (d["id"],)).fetchone()[0]
    need(state == 200 and asked == "", "Collect now asked an unknown platform: %r %r" % (state, asked), p)
    seen = []
    reach.run_cycle(ping=lambda ip: seen.append(ip) or True)
    need("192.0.2.50" in seen, "an unknown device is not pinged: %r" % seen, p)
    conn.execute("UPDATE devices SET fail_count = 3, last_poll_error = 'x' WHERE id = ?", (d["id"],))
    conn.commit()
    client.put("/api/devices/%d" % d["id"], json={"platform": "unknown"})
    row = conn.execute("SELECT fail_count, last_poll_error FROM devices WHERE id = ?", (d["id"],)).fetchone()
    need(tuple(row) == (0, ""), "an old poll failure stayed: %r" % (tuple(row),), p)
    need(topology.device_type("unknown", "", "access-switch-1", "cisco_ios") == "switch", "role unknown with a platform: the switch guess is lost", p)
    need(topology.device_type("unknown", "", "edge-box", "unknown") == "host", "an unknown device is drawn as a router", p)
    conn.close()
    return p


@check("R83", "a web page only gives a guess: it fills vendor and role where unknown, never platform, GET only and never to another host, only while polling is Continuous; the sweep finds web hosts")
def _():
    # Constraint 65.
    p = []
    m, conn = fresh_db()
    from app import webident
    from app.collectors import sweep
    client = m["appmod"].app.test_client()
    page = lambda title="", body="", server="": [{"url": "http://192.0.2.60/", "status": 200, "title": title, "server": server, "realm": "", "body": body}]
    linksys, panos, generic = page("Linksys Smart Wi-Fi"), page("Login", "<script>window.Pan.st.st.st1 = 'x';</script>"), page("Welcome to nginx!", server="nginx")
    for pages, vendor, role in ((linksys, "linksys", "router"), (panos, "paloalto", "firewall")):
        rule, _page = webident.match(pages)
        need(rule and (rule["vendor"], rule["role"]) == (vendor, role), "no rule for %s: %r" % (vendor, rule), p)
    need(webident.match(generic) == (None, None), "a generic page was identified", p)
    dev = client.post("/api/devices", json={"mgmt_ip": "192.0.2.60"}).get_json()["id"]
    row = lambda: client.get("/api/devices/%d" % dev).get_json()
    webident.identify(conn, dev, fetcher=lambda ip: linksys)
    d = row()
    need((d["vendor"], d["role"], d["platform"]) == ("linksys", "router", "unknown"), "guess not filled, or platform set: %r" % d, p)
    need(d["web_guess"]["filled"] == ["vendor", "role"], "the filled fields are not marked: %r" % d["web_guess"], p)
    listed = [x for x in client.get("/api/devices").get_json() if x["id"] == dev][0]
    need(listed["web_guess"]["product"] == "Linksys Wi-Fi router", "the device list has no guess", p)
    webident.identify(conn, dev, fetcher=lambda ip: [])
    need(row()["vendor"] == "linksys" and row()["web_guess"]["product"], "no answer lost the earlier guess", p)
    webident.identify(conn, dev, fetcher=lambda ip: generic)
    d = row()
    need((d["vendor"], d["role"], d["web_guess"]["product"]) == ("unknown", "unknown", None), "a page with no match must say Unknown: %r" % d, p)
    client.put("/api/devices/%d" % dev, json={"vendor": "acme"})
    webident.identify(conn, dev, fetcher=lambda ip: linksys)
    d = row()
    need(d["vendor"] == "acme" and d["web_guess"]["filled"] == ["role"], "an operator's vendor was overwritten: %r" % d, p)
    client.put("/api/devices/%d" % dev, json={"role": "router"})
    need(row()["web_guess"]["filled"] == [], "an edited field is still marked as a guess", p)
    asked = []
    class Session:
        def get(self, url, **kw):
            asked.append((url, kw.get("allow_redirects")))
            class R:
                status_code, headers = 302, {"Location": "http://203.0.113.5/"}
                def iter_content(self, n):
                    return iter([b""])
                def close(self):
                    pass
            return R()
    real = webident.requests.Session
    webident.requests.Session = Session
    try:
        webident.fetch("192.0.2.60")
    finally:
        webident.requests.Session = real
    need(asked == [("http://192.0.2.60/", False), ("https://192.0.2.60/", False)], "followed a redirect off the device: %r" % asked, p)
    conn.execute("UPDATE devices SET web_guess = '' WHERE id = ?", (dev,))
    conn.commit()
    need(webident.due(conn) == [dev], "an unidentified device is not due: %r" % webident.due(conn), p)
    for mode in ("manual", "paused"):
        client.put("/api/poller/mode", json={"mode": mode})
        need(webident.due(conn) == [], "web pages are read in %s mode" % mode, p)
    client.put("/api/poller/mode", json={"mode": "continuous"})
    need(sweep.SWEEP_PORTS == (22, 80, 443), "the sweep misses web hosts: %r" % (sweep.SWEEP_PORTS,), p)
    seen = {"192.0.2.61": linksys, "192.0.2.62": generic}
    real_probe, real_fetch = sweep._probe, webident.fetch
    sweep._probe, webident.fetch = lambda ip: str(ip), lambda ip: seen[ip]
    try:
        a = client.post("/api/discover/sweep", json={"cidr": "192.0.2.61/32"}).get_json()
        b = client.post("/api/discover/sweep", json={"cidr": "192.0.2.62/32"}).get_json()
        need(len(a["device_ids"]) == 1 and a["skipped_unknown"] == [], "an identified host was not added: %r" % a, p)
        need(client.get("/api/devices/%d" % a["device_ids"][0]).get_json()["vendor"] == "linksys", "the swept host has no guess", p)
        need(b["device_ids"] == [] and b["skipped_unknown"] == ["192.0.2.62"], "an unknown host was added by default: %r" % b, p)
        c = client.post("/api/discover/sweep", json={"cidr": "192.0.2.62/32", "add_unknown": True}).get_json()
        need(len(c["device_ids"]) == 1, "add_unknown did not add it: %r" % c, p)
    finally:
        sweep._probe, webident.fetch = real_probe, real_fetch
    conn.close()
    return p


@check("R84", "an unknown node linked to a device is drawn as that device and can be unlinked, without an alias; a merge takes the address along; the sweep skips an address a device already has")
def _():
    # Constraint 66.
    p = []
    m, conn = fresh_db()
    from app import topology, webident
    from app.collectors import sweep
    client = m["appmod"].app.test_client()
    fw = add_device(conn, "192.0.2.1", "fw")
    rtr = add_device(conn, "192.0.2.2", "rtr")
    _put_adj(conn, rtr, "bgp", "203.0.113.7")
    _put_iface(conn, fw, "loopback.1", "192.0.2.85")
    conn.commit()
    gid = "ghost:peer:203.0.113.7"
    aliases = lambda: sorted(tuple(r) for r in conn.execute("SELECT kind, value, device_id FROM device_aliases"))
    known = aliases()
    built = lambda: topology.build(conn)
    ids = lambda: [n["id"] for n in built()["nodes"]]
    ends = lambda: sorted((e["from"], e["to"]) for e in built()["edges"] if e["layer"] == "bgp")
    put = lambda body: client.put("/api/topology/links", json=body).status_code
    need(put({"target": gid, "device_id": fw}) == 200 and gid not in ids(), "the unknown node is still drawn", p)
    need(ends() == [("dev:%d" % rtr, "dev:%d" % fw)], "the session does not end on the device: %r" % ends(), p)
    need(aliases() == known, "a map link became an alias", p)
    need(put({"target": gid, "device_id": rtr}) == 200 and ends() == [], "a link to itself must draw nothing: %r" % ends(), p)
    need(put({"target": gid, "device_id": None}) == 200 and gid in ids(), "unlink did not bring the node back", p)
    for bad in ({"target": "dev:1", "device_id": fw}, {"target": gid, "device_id": 9999}, {"target": gid, "device_id": "1"}):
        need(put(bad) in (400, 404), "accepted %r" % bad, p)
    real_probe, real_fetch = sweep._probe, webident.fetch
    sweep._probe, webident.fetch = lambda ip: str(ip), lambda ip: []
    try:
        a = client.post("/api/discover/sweep", json={"cidr": "192.0.2.85/32", "add_unknown": True}).get_json()
        need(a["device_ids"] == [] and a["on_known_device"] == ["192.0.2.85"], "an interface address was added as a device: %r" % a, p)
    finally:
        sweep._probe, webident.fetch = real_probe, real_fetch
    extra = client.post("/api/devices", json={"mgmt_ip": "203.0.113.7"}).get_json()["id"]
    need([n["unknown"] for n in built()["nodes"] if n["id"] == "dev:%d" % extra] == [True], "an unknown device is not marked", p)
    need(client.post("/api/devices/%d/merge" % fw, json={"loser_id": extra}).status_code == 200, "merge failed", p)
    need("dev:%d" % extra not in ids() and gid not in ids(), "the merged address is still its own node", p)
    pinged = add_device(conn, "203.0.113.20", "gateway")
    _put_adj(conn, rtr, "ospf", "203.0.113.20", "FULL")
    conn.commit()
    need("ghost:peer:203.0.113.20" not in ids() and any(e["to"] == "dev:%d" % pinged for e in built()["edges"]),
         "an address that is a device's management IP is still an unknown node", p)
    client.delete("/api/devices/%d" % fw)
    need(conn.execute("SELECT COUNT(*) FROM node_links").fetchone()[0] == 0, "links stayed after the device was deleted", p)
    page = read("topo/templates/topology.html")
    need("if (cameBack && !newFree.length) { tuckUnknown(); }" in page,
         "topology.html: an unknown node shown again with an old place must be moved back by its device", p)
    need("disabled: !canLink(node)" in page and "!readOnlyView() && node.device_type !== 'subnet'" in page,
         "topology.html: linking must be off on an old or compared map and for subnets", p)
    conn.close()
    return p


@check("R85", "a poll sets the hostname only where none was typed and the box was left ticked")
def _():
    # Constraint 67.
    p = []
    m, conn = fresh_db()
    client = m["appmod"].app.test_client()
    for i, (body, want) in enumerate((({}, "polled"), ({"hostname": "typed"}, "typed"),
                                      ({"hostname_auto": False}, "mgmt:192.0.2.3"))):
        body["mgmt_ip"] = "192.0.2.%d" % (i + 1)
        did = client.post("/api/devices", json=body).get_json()["id"]
        m["identity"].observe(conn, did, [("hostname", "polled%d" % i)], {}, source="poll")
        conn.commit()
        got = conn.execute("SELECT hostname FROM devices WHERE id = ?", (did,)).fetchone()[0]
        need(got == ("polled%d" % i if want == "polled" else want), "%r: hostname is %r" % (body, got), p)
    conn.close()
    return p


@check("R86", "with SSH and SNMP on one device SSH wins per task, SNMP fills only what SSH did not answer, and a failure deletes nothing")
def _():
    # Constraint 68.
    p = []
    m, conn = fresh_db()
    from app import poller
    client = m["appmod"].app.test_client()
    add = lambda n, **body: client.post("/api/devices", json=dict(body, mgmt_ip="192.0.2.%d" % n))
    for n, body, want in ((1, {"poll_ssh": True}, ("cisco_ios", 0)), (2, {"poll_snmp": True}, ("snmp", 0)),
                          (3, {"poll_ssh": True, "poll_snmp": True}, ("cisco_ios", 1)), (4, {}, ("unknown", 0))):
        got = add(n, **body).get_json()
        need((got["platform"], got["also_snmp"]) == want, "%r gave %r" % (body, (got["platform"], got["also_snmp"])), p)
    need(add(5, poll_ssh="yes").status_code == 400, "a text flag was accepted", p)
    did = conn.execute("SELECT id FROM devices WHERE mgmt_ip = '192.0.2.3'").fetchone()[0]
    need(client.put("/api/devices/%d" % did, json={"also_snmp": 2}).status_code == 400, "also_snmp 2 was accepted", p)

    def fake(name):
        def run(device, creds, *a):
            for task in ("version", "interfaces"):
                if not up[name]:
                    yield task, False, None, name + " failed", None
                elif task == "version":
                    yield task, True, "", None, {"os_version": "1", "model": None, "serial": None,
                                                 "hostname_hint": "rtr" if name == "ssh" else "rtr.lab.test"}
                else:
                    yield task, True, "", None, [{"name": name, "description": "", "admin_status": "up", "oper_status": "up",
                                                  "ip": None, "prefix_len": None, "network": None, "speed": None,
                                                  "duplex": None, "mtu": None, "input_errors": None, "crc_errors": None,
                                                  "mac": "0000.0000.0001" if name == "ssh" else None}]
        return run

    real = poller.ssh_collector.run_tasks, poller.snmp_collector.run_tasks
    poller.ssh_collector.run_tasks, poller.snmp_collector.run_tasks = fake("ssh"), fake("snmp")
    names = lambda: [r[0] for r in conn.execute("SELECT name FROM interfaces WHERE device_id = ?", (did,))]
    try:
        for ssh_up, snmp_up, want, fails in ((True, True, "ssh", 0), (False, True, "snmp", 0), (False, False, "snmp", 1),
                                             (True, False, "ssh", 0)):
            up = {"ssh": ssh_up, "snmp": snmp_up}
            conn.execute("UPDATE interfaces SET last_seen = '2026-01-01 00:00:00'")   # as if from an earlier poll
            conn.commit()
            res = poller.poll_now(did)
            label = "ssh %s, snmp %s" % (ssh_up, snmp_up)
            need(names() == [want], "%s: stored interfaces are %r" % (label, names()), p)
            need(res["interfaces"]["ok"] == (ssh_up or snmp_up), "%s: task result %r" % (label, res["interfaces"]), p)
            count = conn.execute("SELECT fail_count FROM devices WHERE id = ?", (did,)).fetchone()[0]
            need(count == fails, "%s: fail_count is %d" % (label, count), p)
            host = conn.execute("SELECT hostname FROM devices WHERE id = ?", (did,)).fetchone()[0]
            need(host == "rtr", "%s: hostname is %r" % (label, host), p)
            why = conn.execute("SELECT error FROM task_status WHERE device_id = ? AND task = 'version'", (did,)).fetchone()[0]
            need(("snmp failed" in why) == (ssh_up and not snmp_up), "%s: version note is %r" % (label, why), p)
        row = dict(name="ssh", description="", ip=None, prefix_len=None, network=None, admin_status="up",
                   oper_status="up", speed=None, duplex=None, mtu=None)
        from app.collectors import ssh
        ssh._apply_interfaces(conn, did, [dict(row, mac="0000.0000.0001")], "2026-01-02 00:00:00")
        ssh._apply_interfaces(conn, did, [row], "2026-01-03 00:00:00")
        need(conn.execute("SELECT mac FROM interfaces WHERE device_id = ?", (did,)).fetchone()[0] == "0000.0000.0001",
             "a poll without a MAC erased it", p)
    finally:
        poller.ssh_collector.run_tasks, poller.snmp_collector.run_tasks = real
    from app.collectors import snmp
    asked = []

    def answer(tool, community, version, host, *oids, **kw):
        asked.append((tool, community))
        if community != "second":
            raise snmp.SnmpError("SNMP request timed out")
        return ""

    real_run, snmp._run = snmp._run, answer
    try:
        got = {r[0]: r[1] for r in snmp.run_tasks({"mgmt_ip": "192.0.2.3"}, {"snmp_community": "first, second"})}
        need(got == {"version": True, "interfaces": True, "lldp": False}, "the second community was not used: %r" % got, p)
        need([c for t, c in asked if t == "snmpget"][:2] == ["first", "second"], "tried %r" % asked[:3], p)
        need({c for t, c in asked if t.endswith("walk")} == {"second"}, "walks used the wrong community", p)
        got = [r[1] for r in snmp.run_tasks({"mgmt_ip": "192.0.2.3"}, {"snmp_community": "first,third"})]
        need(got == [False, False, False], "no community answered, got %r" % got, p)
    finally:
        snmp._run = real_run
    conn.close()
    return p


@check("R87", "SNMP reads serial, model, interface details and LLDP neighbors; a device without the LLDP MIB deletes nothing")
def _():
    # Constraint 69. The fixtures have the shape of real walks, with made-up values.
    p = []
    from app.collectors import snmp
    from app import pollerr
    text = sample("snmp_extra.txt")
    pairs = snmp.parse_pairs(text)
    need(snmp.parse_entity(pairs, pairs, pairs) == ("FAKE0000001", "CSR1000V"), "entity: %r" % (snmp.parse_entity(pairs, pairs, pairs),), p)
    rows = snmp.parse_lldp(pairs, pairs, pairs)
    need(rows == [{"local_if": "Gi1", "remote_chassis": "0000.5e00.5301", "remote_port": "Gi0/7", "remote_sysname": "lab-sw-1",
                   "remote_mgmt_ip": "192.0.2.2", "remote_descr": "Cisco IOS Software", "remote_port_descr": "uplink"},
                  {"local_if": "Gi2", "remote_chassis": "0000.5e00.5302", "remote_port": "0000.5e00.5303",
                   "remote_sysname": "lab-node-1", "remote_mgmt_ip": None, "remote_descr": None, "remote_port_descr": "eth0"}],
         "lldp: %r" % rows, p)
    walks = {c: pairs for c in (snmp.IF_DESCR, snmp.IF_ADMIN, snmp.IF_OPER, snmp.IF_MTU, snmp.IF_SPEED, snmp.IF_IN_ERRORS,
                                snmp.IF_ALIAS, snmp.IP_IFINDEX, snmp.IP_MASK, snmp.IF_MAC, snmp.IF_HC_IN, snmp.IF_HC_OUT,
                                snmp.IF_HIGH_SPEED, snmp.IF_DUPLEX, snmp.IF_CRC)}
    got = snmp.parse_interfaces(walks)[0]
    need([got[k] for k in ("mac", "in_bytes", "out_bytes", "speed", "duplex", "crc_errors")]
         == ["0000.5e00.5310", 5000000000, 42, "1000Mb/s", "Full", 0], "interface: %r" % got, p)
    for col in (snmp.IF_MAC, snmp.IF_HC_IN, snmp.IF_DUPLEX):
        walks[col] = {}
    got = snmp.parse_interfaces(walks)[0]
    need(got["mac"] is None and got["in_bytes"] is None and got["duplex"] is None, "a missing column: %r" % got, p)

    real = snmp._run
    snmp._run = lambda *a, **k: ""                  # answers, but has no MIB at all
    try:
        res = {r[0]: r for r in snmp.run_tasks({"mgmt_ip": "192.0.2.1"}, {"snmp_community": "x"})}
        need(not res["lldp"][1] and res["lldp"][3].startswith(pollerr.UNSUPPORTED), "no LLDP MIB: %r" % (res["lldp"],), p)
    finally:
        snmp._run = real
    return p


@check("R88", "SNMP rates come from two readings of the same counters; a link shows the rate of its port")
def _():
    # Constraint 70. RFC 2863: octets * 8 / time; a discontinuity or restart gives no rate.
    p = []
    m, conn = fresh_db()
    from app import topology
    from app.collectors import ssh
    did = add_device(conn, "192.0.2.1", "a")
    base = dict(name="GigabitEthernet1", description="", ip=None, prefix_len=None, network=None, admin_status="up",
                oper_status="up", speed="1000Mb/s", duplex=None, mtu=None, input_errors=0, crc_errors=0)
    at = [0]

    def poll(ticks, inb, outb, src="snmp", disc="0"):
        at[0] += 1
        row = dict(base, in_bytes=inb, out_bytes=outb)
        if src == "snmp":
            row.update(src=src, ticks=ticks, discontinuity=disc)
        ssh._apply_interfaces(conn, did, [row], "2026-01-01 00:%02d:00" % at[0])
        conn.commit()
        return tuple(conn.execute("SELECT in_bps, out_bps FROM interfaces WHERE device_id = ?", (did,)).fetchone())

    need(poll(1000, 1000, 1000) == (None, None), "one reading gave a rate", p)
    need(poll(11000, 1000 + 1250000, 1000 + 2500000) == (100000, 200000), "100 s of octets", p)
    need(poll(12000, 9999999, 9999999) == (100000, 200000), "10 s later: the last rate should stay", p)
    need(poll(21000, 1000 + 2500000, 1000 + 5000000) == (100000, 200000), "the short reading moved the baseline", p)
    need(poll(500, 5000000, 6000000) == (None, None), "a restart (uptime fell) gave a rate", p)
    need(poll(10500, 6250000, 7250000) == (100000, 100000), "after a restart", p)
    need(poll(20500, 100, 100) == (None, None), "a smaller counter gave a rate", p)
    need(poll(30500, 200, 200, disc="25000") == (None, None), "a counter discontinuity gave a rate", p)
    need(poll(40500, 10 ** 14, 10 ** 14, disc="25000") == (None, None), "faster than the port was shown", p)
    poll(None, 5 * 10 ** 14, 1, src="cli")
    need(poll(50500, 6 * 10 ** 14, 2, disc="25000") == (None, None), "a rate across two collectors", p)
    rows = conn.execute("SELECT at, in_bytes, out_bytes, input_errors, crc_errors, src FROM interface_stats ORDER BY id").fetchall()
    rates = ssh.rates(rows)
    need(not {r[0][-5:] for r in rates} & {"10:00", "11:00"}, "the graph mixes collectors: %r" % rates[-2:], p)
    need(ssh.rates(rows, 10 ** 9)[-1][1:] == (None, None), "the graph shows a rate above the port speed", p)
    mixed = [{"input_errors": 5, "src": "cli"}, {"input_errors": 900, "src": "snmp"}, {"input_errors": 903, "src": "snmp"}]

    class Row(dict):
        pass
    need(ssh.growth([Row(r) for r in mixed], "input_errors") == 3, "error growth counted a change of collector", p)

    other = add_device(conn, "192.0.2.2", "b")
    _put_lldp(conn, did, "Gi1", "b", "Gi9", remote_id=other)
    conn.execute("UPDATE interfaces SET in_bps = 5000, out_bps = 7000, last_seen = datetime('now')")
    edge = [e for e in topology.build(conn)["edges"] if e["layer"] == "lldp"][0]
    need([(t["port"], t["in_bps"], t["out_bps"], t["speed_bps"], t["shared"]) for t in edge.get("traffic", [])]
         == [("GigabitEthernet1", 5000, 7000, 10 ** 9, False)] and "ports" not in edge, "link traffic: %r" % edge, p)
    _put_lldp(conn, did, "Gi1", "c", "Gi8")
    need(all(t["shared"] for e in topology.build(conn)["edges"] for t in e.get("traffic", [])), "a port with two neighbors is shared", p)
    conn.execute("UPDATE interfaces SET last_seen = datetime('now', '-1 day')")
    need(not any("traffic" in e for e in topology.build(conn)["edges"]), "an old rate was shown", p)
    need([topology.speed_bps(x) for x in ("100Mbps", "10Gb/s", "10000 bps", "auto", None)]
         == [10 ** 8, 10 ** 10, 10000, None, None], "speed text", p)
    conn.close()
    return p


@check("R89", "an unknown node can be added as a device from the map: address from what was seen, SSH ticked, then linked")
def _():
    # Constraint 71.
    page, p = _page_node(("canAdd", "addDefaults", "isIpv4", "addBody"), r"""
var compare = false;
function readOnlyView() { return compare; }
const peer = { id: 'ghost:peer:192.0.2.9', label: '192.0.2.9', hostname: '192.0.2.9', ghost: true };
const lldp = { id: 'ghost:lldp:sw-9', label: 'sw-9', hostname: 'sw-9', ghost: true };
if (!canAdd(peer) || canAdd({ id: 'dev:1', ghost: false, unknown: true }) || canAdd({ id: 'subnet:x', ghost: false, device_type: 'subnet' })) { bad.push('only an unknown node can be added'); }
compare = true;
if (canAdd(peer)) { bad.push('nothing is added from an old or compared map'); }
const edges = [{ layer: 'bgp', from: 'dev:1', to: lldp.id, details: [{ remote_mgmt_ip: '203.0.113.1' }] },
               { layer: 'lldp', from: 'dev:1', to: lldp.id, details: [{ remote_mgmt_ip: null }, { remote_mgmt_ip: '192.0.2.7' }] }];
if (addDefaults(peer, []).ip !== '192.0.2.9' || addDefaults(peer, []).name !== '') { bad.push('a peer node gives its address and no name'); }
if (addDefaults(lldp, edges).ip !== '192.0.2.7') { bad.push('an LLDP node gives the advertised address: ' + addDefaults(lldp, edges).ip); }
if (addDefaults(Object.assign({}, lldp, { label: 'core' }), []).name !== 'core') { bad.push('a map name is kept'); }
if (!isIpv4('192.0.2.1') || isIpv4('192.0.2.300') || isIpv4('router1') || isIpv4('')) { bad.push('address check'); }
if (JSON.stringify(addBody(lldp, '192.0.2.7', '', true, false)) !== '{"mgmt_ip":"192.0.2.7","poll_ssh":true,"poll_snmp":false}') { bad.push('a polled device is named by its poll'); }
if (addBody(lldp, '192.0.2.7', '', false, false).hostname !== 'sw-9' || 'hostname' in addBody(peer, '192.0.2.9', '', false, false)) { bad.push('ping only: the LLDP name, never an address as name'); }
""", "add_check.js")
    need("var ssh = tick('Poll SSH', true), snmp = tick('Poll SNMP', false);" in page, "topology.html: SSH is ticked when the form opens", p)
    need("send('/api/topology/links', 'PUT', { target: node.id, device_id: id })" in page, "topology.html: the node must be linked to the new device", p)
    need("disabled: !canAdd(node)" in page, "topology.html: the right-click menu item", p)
    return p


@check("R90", "a device's own link types: hiding wins, then showing, then the toolbar; a subnet and unknown nodes follow")
def _():
    # Constraint 72.
    page, p = _page_node(("ownLayer", "wantedLayers", "applyNodeLayers"), r"""
var partial = false;
function lldpPartial() { return partial; }
var nodeLayers = { 'dev:1': { lldp: true, connected: true }, 'dev:2': { bgp: false } };
const node = (id, extra) => Object.assign({ id: id }, extra || {});
const data = { positions: { a: 1 }, nodes: [node('dev:1'), node('dev:2'), node('dev:3'), node('subnet:x', { device_type: 'subnet' }),
                       node('ghost:lldp:a', { ghost: true }), node('ghost:peer:b', { ghost: true })],
  edges: [{ layer: 'lldp', from: 'dev:1', to: 'dev:3' }, { layer: 'lldp', from: 'dev:2', to: 'ghost:lldp:a' },
          { layer: 'bgp', from: 'dev:2', to: 'ghost:peer:b' }, { layer: 'bgp', from: 'dev:1', to: 'dev:3' },
          { layer: 'connected', from: 'dev:1', to: 'subnet:x' }, { layer: 'connected', from: 'dev:3', to: 'subnet:x' }] };
const out = applyNodeLayers(data, ['bgp']);
const links = out.edges.map(e => e.layer + ' ' + e.from + ' ' + e.to).join('|');
if (links !== 'lldp dev:1 dev:3|bgp dev:1 dev:3|connected dev:1 subnet:x|connected dev:3 subnet:x') { bad.push('links: ' + links); }
const ids = out.nodes.map(n => n.id).join(' ');
if (ids !== 'dev:1 dev:2 dev:3 subnet:x') { bad.push('a node without a link goes, a device stays: ' + ids); }
if (out.positions.a !== 1) { bad.push('the rest of the answer is kept'); }
if (wantedLayers(['bgp']).join() !== 'bgp,lldp,connected') { bad.push('layers asked for: ' + wantedLayers(['bgp']).join()); }
partial = true;
nodeLayers = {};
if (wantedLayers(['bgp']).join() !== 'bgp,lldp') { bad.push('Partial needs the cables: ' + wantedLayers(['bgp']).join()); }
const cables = () => applyNodeLayers(data, ['bgp']).edges.filter(e => e.layer === 'lldp').map(e => e.from + ' ' + e.to).join('|');
// dev:1, dev:2 and dev:3 have BGP: no cable. Without the default BGP nobody does, and an unknown node never counts.
if (cables() !== '') { bad.push('Partial: a device with another link shows no cable: ' + cables()); }
data.edges.push({ layer: 'lldp', from: 'dev:1', to: 'dev:4' });
data.nodes.push(node('dev:4'));
if (cables() !== 'dev:1 dev:4') { bad.push('Partial: a device with no other link shows its cable: ' + cables()); }
nodeLayers = { 'dev:4': { lldp: false } };
if (cables() !== '') { bad.push('Partial: a device that switched cables off keeps them off'); }
""", "nodelayers_check.js")
    need("network.on('afterDrawing', drawNodeLayerMarks)" in page, "topology.html: a device with its own link types must be marked", p)
    need("own link types on " in page, "topology.html: the FILTERED box must say so", p)
    need("label: 'Link types\\u2026'" in page and "disabled: !isDevice },\n            { label: 'Rename" in page.replace("\r", ""), "topology.html: the right-click item", p)
    return p


@check("R91", "a tree uses the spare height, AS titles find a corner clear of the nodes, Ctrl+F finds a device")
def _():
    # Constraint 73.
    page, p = _page_node(("treeStretch", "asTitleSpot", "treeRoom"), r"""
var AS_PAD = 10, CHAR_W = 0.6, TREE_STRETCH_MAX = 1.75, TREE_EDGE_W = 180, TREE_EDGE_H = 140;
const wide = { a: { x: 0, y: 0 }, b: { x: 900, y: 0 }, c: { x: 0, y: 400 } };
const f = treeStretch(wide, false, 1100, 1000);
if (!(f > 1.5 && f <= 1.75)) { bad.push('a wide tree in a high window spreads its rows: ' + f); }
var FIT_PAD = 30, FIT_FILL = 0.95;
const fitOf = (w) => Math.min(1, FIT_FILL * 1100 / (w + TREE_EDGE_W + 60), FIT_FILL * 1000 / (400 + TREE_EDGE_H + 60));
const room = treeRoom(wide, false, 1100, 1000);
if (!(room >= 800 && fitOf(room) >= fitOf(900) - 1e-9)) { bad.push('a row may grow only as far as the zoom stays: ' + room); }
const sepGap = (opt) => { const at = { a: { x: 0, y: 0 }, b: { x: 190, y: 0 } };
    geo.separateAsBoxes(at, { a: 1, b: 2 }, (q) => ({ left: q.x - 80, right: q.x + 80, top: q.y - 32, bottom: q.y + 50 }), opt); return at.b.x - at.a.x; };
if (!(sepGap({ pad: 10, room: 1000 }) > sepGap({ pad: 10 }) + 100 && sepGap({ pad: 10, room: 100 }) === sepGap({ pad: 10 }))) {
    bad.push('AS boxes stand further apart only where there is room'); }
if (treeStretch(wide, false, 1100, 500) !== 1) { bad.push('no spare height, no stretch'); }
if (treeStretch({ a: { x: 0, y: 0 } }, false, 1100, 1000) !== 1) { bad.push('one row is left alone'); }
function rectsMeet(a, b, m) { return a.left < b.right + m && b.left < a.right + m && a.top < b.bottom + m && b.top < a.bottom + m; }
const part = { box: { left: 0, right: 200, top: 100, bottom: 200 } }, title = { size: 10, text: 'AS 65000' };
const free = asTitleSpot(part, title, []);
if (free.left !== -4 || free.top !== 82) { bad.push('top left when nothing is in the way: ' + JSON.stringify(free)); }
const node = { left: -10, right: 60, top: 70, bottom: 110 };
if (rectsMeet(asTitleSpot(part, title, [node]), node, 0)) { bad.push('the title moves off a node'); }
""", "r91.js")
    need("network.on('afterDrawing', drawAsTitles)" in page and "size: iconHalf(n)," in page, "topology.html: titles over links, icon sizes", p)
    need("SERVER_TYPES = ['linux', 'host']" in page and "? 16 : 24)) * iconScale()" in page, "topology.html: Linux server and other host icons are smaller than network devices", p)
    need("String(ev.key).toLowerCase() !== 'f'" in page and 'id="icon-size-sel"' in page, "topology.html: Ctrl+F and the Size list", p)
    need("data.edges.length > CROWDED_LINKS * devCount" in page, "topology.html: a crowded map combines links unless chosen", p)
    return p


@check("R92", "a link into a device reached on two addresses says which one, at the right end; one address says nothing")
def _():
    # Constraint 74.
    page, p = _page_node((), r"""
const names = { 'dev:1': 'sw', 'dev:2': 'rtr', 'dev:3': 'fw' };
const def = (id, from, ip) => ({ id: id, from: from, to: 'dev:1', layer: 'default', details: [{ reported_by: names[from], next_hop: ip }] });
if (arrivalTags([def('a', 'dev:2', '192.0.2.1'), def('b', 'dev:3', '192.0.2.1')], names).length) { bad.push('one address: no tag'); }
const two = arrivalTags([def('a', 'dev:2', '198.51.2.2'), def('b', 'dev:3', '198.51.253.1')], names);
if (two.map((t) => t.node + ' ' + t.text).join() !== 'dev:1 .2.2,dev:1 .253.1') { bad.push('two addresses: short tags: ' + JSON.stringify(two)); }
const far = arrivalTags([def('a', 'dev:2', '10.0.0.1'), def('b', 'dev:3', '192.0.2.1')], names);
if (far.map((t) => t.text).join() !== '10.0.0.1,192.0.2.1') { bad.push('nothing shared: the whole address'); }
// A session reported by the 'to' end names the address of the 'from' end.
const ses = (id, by, ip) => ({ id: id, from: 'dev:2', to: 'dev:3', layer: 'bgp', details: [{ reported_by: by, peer_ip: ip }] });
const peer = arrivalTags([ses('s', 'fw', '198.51.100.1'), ses('t', 'fw', '198.51.100.5'), ses('u', 'rtr', '203.0.113.1')], names);
if (peer.map((t) => t.node).join() !== 'dev:2,dev:2') { bad.push('the address belongs to the end that did not report it: ' + JSON.stringify(peer)); }
""", "r92.js", geo_names=("arrivalTags",))
    need("arrivalItems(ctx, pos)" in page and "items = tags.concat(arrive, items);" in page, "topology.html: the address tags must be placed", p)
    need("hit.at ? String(hit.e.id) : hit.id" in page, "topology.html: a click on a tag picks its link", p)
    return p


@check("R93", "after a tree layout moves a node out of an AS box, the row under it follows, so links do not cross")
def _():
    # Constraint 63.
    page, p = _page_node((), r"""
const pos = { p: { x: -380, y: 0 }, q: { x: -170, y: 0 }, r: { x: -170, y: 200 }, s: { x: 0, y: 200 }, t: { x: 170, y: 200 }, lone: { x: 400, y: 200 } };
const links = [{ from: 'q', to: 'r' }, { from: 'q', to: 's' }, { from: 'p', to: 't' }];
followAbove(pos, { q: 65000 }, links, false);
if (!(pos.t.x === -170 && pos.r.x === 0 && pos.s.x === 170)) { bad.push('the row must take the order of the nodes above: ' + JSON.stringify(pos)); }
if (pos.lone.x !== 400 || pos.p.x !== -380 || pos.q.x !== -170) { bad.push('nodes with nothing above, and the rows above, stay'); }
if (Object.keys(followAbove(pos, { q: 65000 }, links, false)).length) { bad.push('a second run moved nodes'); }
const lr = { p: { x: 0, y: -100 }, q: { x: 0, y: 100 }, a: { x: 200, y: -100 }, b: { x: 200, y: 100 } };
followAbove(lr, {}, [{ from: 'p', to: 'b' }, { from: 'q', to: 'a' }], true);
if (!(lr.b.y === -100 && lr.a.y === 100)) { bad.push('left to right: the column follows'); }
""", "r93.js", geo_names=("followAbove",))
    need("followAbove(tree, asOf, data.edges, layoutMode === 'tree-lr');" in page, "topology.html: the rows below must follow", p)
    return p


@check("R94", "devices connected the same way get one box and one line; a problem, an AS or a node in the way keeps them apart")
def _():
    # Constraint 75.
    page, p = _page_node((), r"""
const n = (id, asn) => ({ id: id, asn: asn });
const e = (from, to, extra) => Object.assign({ from: from, to: to, layer: 'lldp' }, extra || {});
const nodes = [n('dev:1'), n('dev:2'), n('dev:3'), n('dev:4'), n('dev:5'), n('dev:6', 65000), n('dev:7', 65000), n('ghost:x')];
const two = [e('dev:1', 'dev:2'), e('dev:1', 'dev:3')];
const g = sameWay(nodes, two);
if (g.length !== 1 || g[0].ids.join() !== 'dev:2,dev:3' || g[0].links['dev:1'].length !== 2) { bad.push('two alike must be one group: ' + JSON.stringify(g)); }
if (sameWay(nodes, [two[0], e('dev:1', 'dev:3', { up: false })]).length) { bad.push('a down link keeps its own line'); }
if (sameWay(nodes, two.concat(e('dev:4', 'dev:3'))).length) { bad.push('a device with one link more is not alike'); }
if (sameWay(nodes, [e('dev:1', 'dev:2'), e('dev:1', 'dev:3', { layer: 'ospf' })]).length) { bad.push('another link type is not alike'); }
if (sameWay(nodes, [e('dev:2', 'dev:1', { layer: 'default' }), e('dev:1', 'dev:3', { layer: 'default' })]).length) { bad.push('routes the other way are not alike'); }
if (sameWay(nodes, [e('dev:1', 'dev:6'), e('dev:1', 'dev:7')]).length) { bad.push('a device with an AS has its AS box'); }
const at = (x) => ({ left: x, right: x + 40, top: 0, bottom: 40 });
if (!groupBox(['a', 'b'], { a: at(0), b: at(100), c: at(400) }, 10)) { bad.push('members side by side get a box'); }
if (groupBox(['a', 'b'], { a: at(0), b: at(200), c: at(100) }, 10)) { bad.push('no box round a node that is no member'); }
const end = boxEdge({ x: 50, y: -100 }, { left: 0, right: 100, top: 0, bottom: 40 });
if (end.x !== 50 || end.y !== 0) { bad.push('the line ends on the edge of the box: ' + JSON.stringify(end)); }
""", "r94.js", geo_names=("sameWay", "groupBox", "boxEdge"))
    need("applyGroups();" in page and "drawGroups(ctx);" in page and "groupLineAt(params.pointer.canvas)" in page,
         "topology.html: the groups must be worked out, drawn and clickable", p)
    need("if (e.hidden || !e.mapLabel" in page, "topology.html: a hidden link has no label", p)
    return p


shutil.rmtree(TMP, ignore_errors=True)

results.sort(key=lambda r: (len(r[1]), r[1]))
fails = [r for r in results if r[0] == "FAIL"]
gaps = [r for r in results if r[0] == "NOT RUN"]
for status, cid, desc, detail in results:
    print("%-8s %-6s %s" % (status, cid, desc))
    if status != "PASS" or VERBOSE:
        for d in detail:
            print("           " + d)
verdict = "BLOCKED" if fails else ("CLEAR WITH GAPS" if gaps else "CLEAR")
print("\n%s - %d checks, %d failed, %d not run" % (verdict, len(results), len(fails), len(gaps)))
sys.exit(1 if fails else 0)
