"""confetti-topo — device inventory and topology map (LLDP, BGP, OSPF).

Unlike confetti-traffic's hub/app/app.py, which keeps nearly everything in one
file, a section that outgrows a screenful moves to its own module under app/
(identity.py, topology.py, poller.py, collectors/, parsers/) and app.py keeps
only the @app.route wiring for it.
"""

import json
import os
import tempfile
import shutil
import subprocess
import time
from urllib.parse import urlparse

from flask import Flask, jsonify, render_template, request, Response, send_file

from . import auth
from . import backup
from . import tools_routes
from . import config
from . import db
from . import discovery
from . import drift
from . import events
from . import find as find_mod
from . import identity
from . import lldp_crawl
from . import metrics
from . import poller
from . import reach
from . import syslog_pull
from . import syslog_server
from . import topology
from . import webident
from . import platforms
from .collectors import confetti
from .collectors import panos as panos_collector
from .collectors import ssh as ssh_collector
from .collectors import seedfile
from .collectors import sweep as sweep_collector

app = Flask(
    __name__,
    template_folder=os.path.join(os.path.dirname(__file__), "..", "templates"),
    static_folder=os.path.join(os.path.dirname(__file__), "..", "static"),
)


auth.register(app)
app.register_blueprint(tools_routes.bp)   # IPAM, templates, config backups, drift, vCenter


@app.context_processor
def _auth_flag():
    return {"auth_on": bool(config.AUTH_TOKEN)}


@app.context_processor
def _open_conflicts():
    """Unresolved identity conflicts, for the menu: "Conflicts (N)" highlighted, or moved to the end when there are none."""
    try:
        n = db.get_db().execute("SELECT COUNT(*) FROM merge_conflicts WHERE resolved = 0").fetchone()[0]
    except Exception:
        n = 0          # the menu must never break a page
    return {"open_conflicts": n}


BASE_LAYOUT_KEY = "ui_base_layout"
BASE_LAYOUTS = ("standard", "modern")


def base_layout(conn):
    """The look every browser starts with: Standard (the default) or Modern. Retro 95 and Terminal are per browser and win."""
    try:
        v = db.get_setting(conn, BASE_LAYOUT_KEY)
    except Exception:
        return "standard"          # a page must never break on this
    return v if v in BASE_LAYOUTS else "standard"


@app.context_processor
def _base_layout():
    return {"base_layout": base_layout(db.get_db())}


@app.teardown_appcontext
def _close_db(exc):
    db.close_db(exc)


# ---------------------------------------------------------------------------
# Clock
#
# Ported from confetti-traffic's /api/time. Poll-history windows and event
# timestamps depend on the server's clock being
# disciplined, same reasoning as confetti-traffic's hub.
# ---------------------------------------------------------------------------

CHRONY_TIMEOUT_S = 3
LOCAL_REFID_PREFIX = "7F7F"


def parse_chrony_tracking(text):
    """Parse `chronyc tracking` output. Returns None if unrecognised."""
    fields = {}
    for line in text.splitlines():
        key, sep, value = line.partition(":")
        if sep:
            fields[key.strip().lower()] = value.strip()

    if "stratum" not in fields and "reference id" not in fields:
        return None

    try:
        stratum = int(fields.get("stratum", ""))
    except ValueError:
        stratum = None

    offset = None
    system_time = fields.get("system time", "")
    parts = system_time.split()
    if parts:
        try:
            offset = float(parts[0])
            if "slow" in system_time:
                offset = -offset
        except ValueError:
            offset = None

    refid = fields.get("reference id", "")
    source = None
    if "(" in refid and ")" in refid:
        source = refid[refid.index("(") + 1:refid.rindex(")")].strip() or None
    if not source:
        source = refid.split()[0] if refid.split() else None

    return {
        "stratum": stratum,
        "system_offset_s": offset,
        "synced": fields.get("leap status", "").lower() == "normal",
        "local_only": refid.upper().startswith(LOCAL_REFID_PREFIX),
        "source": source,
    }


@app.route("/api/time", methods=["GET"])
def api_time():
    """Server clock plus chrony tracking state. Never 500s."""
    out = {"utc": db.iso(db.sqlite_now()), "chrony": None}

    if shutil.which("chronyc") is None:
        out["reason"] = "chronyc not installed"
        return jsonify(out)

    try:
        proc = subprocess.run(
            ["chronyc", "-n", "tracking"],
            capture_output=True, text=True, timeout=CHRONY_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired:
        out["reason"] = "chronyc timed out"
        return jsonify(out)
    except OSError as exc:
        out["reason"] = "chronyc failed: {}".format(exc.__class__.__name__)
        return jsonify(out)

    if proc.returncode != 0:
        out["reason"] = (proc.stderr or proc.stdout or "chronyd not responding").strip()[:120]
        return jsonify(out)

    tracking = parse_chrony_tracking(proc.stdout)
    if tracking is None:
        out["reason"] = "unrecognised chronyc output"
        return jsonify(out)

    out["chrony"] = tracking
    return jsonify(out)


# ---------------------------------------------------------------------------
# Self-health
#
# Ported from confetti-traffic's /api/health. Same never-500 discipline: every
# metric and every service check is independently guarded, and this is
# routinely exercised on a non-Alpine dev box where rc-service doesn't exist.
# ---------------------------------------------------------------------------

def _service_status(name):
    """Query one OpenRC service via `rc-service <name> status`."""
    if shutil.which("rc-service") is None:
        return {"status": None, "detail": "rc-service not installed"}
    try:
        proc = subprocess.run(
            ["rc-service", name, "status"],
            capture_output=True, text=True, timeout=config.HEALTH_SERVICE_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired:
        return {"status": None, "detail": "rc-service timed out"}
    except OSError as exc:
        return {"status": None, "detail": "rc-service failed: {}".format(exc.__class__.__name__)}

    out = (proc.stdout or proc.stderr or "").strip()
    if proc.returncode == 0:
        return {"status": "up", "detail": out[:120] or "started"}
    return {"status": "down", "detail": out[:120] or "not running"}


def _load_avg():
    try:
        one, five, fifteen = os.getloadavg()
        return {"1m": one, "5m": five, "15m": fifteen}
    except (OSError, AttributeError):
        return None


def _memory_info():
    try:
        fields = {}
        with open("/proc/meminfo", "r") as fh:
            for line in fh:
                key, _, rest = line.partition(":")
                rest = rest.strip()
                if rest.endswith("kB"):
                    rest = rest[:-2].strip()
                try:
                    fields[key] = int(rest)
                except ValueError:
                    pass
        total = fields.get("MemTotal")
        available = fields.get("MemAvailable")
        if total is None or available is None:
            return None
        used = total - available
        pct = round(used / total * 100, 1) if total else None
        return {"total_kb": total, "available_kb": available, "used_kb": used, "used_pct": pct}
    except OSError:
        return None


def _disk_info():
    try:
        directory = os.path.dirname(os.path.abspath(config.DB_PATH)) or "."
        usage = shutil.disk_usage(directory)
        pct = round(usage.used / usage.total * 100, 1) if usage.total else None
        return {
            "path": directory,
            "total_bytes": usage.total,
            "used_bytes": usage.used,
            "free_bytes": usage.free,
            "used_pct": pct,
        }
    except OSError:
        return None


def _uptime_s():
    try:
        with open("/proc/uptime", "r") as fh:
            return float(fh.read().split()[0])
    except (OSError, ValueError, IndexError):
        return None


@app.route("/api/health", methods=["GET"])
def api_health():
    """Server self-health: services, load, memory, disk, uptime. Never 500s."""
    services = {}
    for name in config.HEALTH_SERVICES:
        try:
            services[name] = _service_status(name)
        except Exception as exc:
            services[name] = {"status": None, "detail": "check failed: {}".format(exc.__class__.__name__)}

    return jsonify({
        "checked_at": db.iso(db.sqlite_now()),
        "services": services,
        "poller_running": poller.is_running(),
        "reach_running": reach.is_running(),
        "ping_enabled": config.PING_ENABLED,
        "syslog_listening": syslog_server.is_listening(),
        "discovery": discovery.status(),
        "load_avg": _load_avg(),
        "memory": _memory_info(),
        "disk": _disk_info(),
        "uptime_s": _uptime_s(),
    })


@app.route("/metrics", methods=["GET"])
def metrics_endpoint():
    """Prometheus text format, built from the database at scrape time."""
    return Response(metrics.render(db.get_db()), mimetype="text/plain; version=0.0.4")


# ---------------------------------------------------------------------------
# Pages
# ---------------------------------------------------------------------------

@app.route("/favicon.ico")
def favicon():
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 16 16">'
        '<rect width="16" height="16" rx="3" fill="#0d1117"/>'
        '<rect x="3" y="3" width="4" height="4" fill="#58a6ff"/>'
        '<rect x="9" y="3" width="4" height="4" fill="#58a6ff"/>'
        '<rect x="3" y="9" width="4" height="4" fill="#58a6ff"/>'
        '<rect x="9" y="9" width="4" height="4" fill="#3fb950"/>'
        "</svg>"
    )
    return Response(svg, mimetype="image/svg+xml")


@app.route("/")
def dashboard():
    return render_template("dashboard.html")


@app.route("/devices")
def devices_page():
    return render_template("devices.html")


@app.route("/devices/<int:device_id>")
def device_page(device_id):
    return render_template("device.html", device_id=device_id)


@app.route("/syslog")
def syslog_page():
    # The empty page shows how to point a router here; the port is the one this server listens on.
    return render_template("syslog.html", syslog_port=config.SYSLOG_PORT, syslog_enabled=config.SYSLOG_ENABLED)


@app.route("/changes")
def changes_page():
    return render_template("changes.html")


@app.route("/conflicts")
def conflicts_page():
    return render_template("conflicts.html")


@app.route("/settings")
def settings_page():
    return render_template("settings.html")


@app.route("/topology")
def topology_page():
    return render_template("topology.html")


@app.route("/find")
def find_page():
    return render_template("find.html", q=request.args.get("q", "")[:200])


@app.route("/api/find", methods=["GET"])
def api_find():
    """Where is this IP / MAC / prefix / device? ?q=. Read-only, query time only (app/find.py)."""
    q = (request.args.get("q") or "").strip()[:200]
    if not q:
        return jsonify({"error": "q is required"}), 400
    return jsonify(find_mod.find(db.get_db(), q))


@app.route("/api/route-lookup", methods=["GET"])
def api_route_lookup():
    """Follow ?ip= hop by hop from ?device_id= over the stored routes (?vrf=, default 'default'). Query time only
    (app/find.py route_path, constraint 37): no device command, nothing written."""
    try:
        device_id = int(request.args.get("device_id", ""))
    except ValueError:
        return jsonify({"error": "device_id is required"}), 400
    try:
        return jsonify(find_mod.route_path(db.get_db(), device_id, request.args.get("ip", ""),
                                           (request.args.get("vrf") or "default").strip()[:64]))
    except ValueError as e:
        return jsonify({"error": str(e)}), 400


# ---------------------------------------------------------------------------
# Devices
#
# The only writer of the devices table other than the poller (which only
# updates poll_state/next_poll_at/fail_count on rows that already exist) —
# every path that can create or enrich a device goes through identity.ingest
# so the four seeding sources named in the plan can never silently produce
# duplicate rows. See identity.py for the merge rule.
# ---------------------------------------------------------------------------

def device_row(r):
    d = dict(r)
    d["last_seen"] = db.iso(d["last_seen"])
    d["first_seen"] = db.iso(d["first_seen"])
    d["next_poll_at"] = db.iso(d["next_poll_at"]) if d["next_poll_at"] else ""
    d["last_poll_ok"] = db.iso(d["last_poll_ok"]) if d.get("last_poll_ok") else None
    if d.get("last_ping_at"):
        d["last_ping_at"] = db.iso(d["last_ping_at"])
    # The map's guess from these fields (a switch added with the default role "router" is still shown as a switch).
    d["device_type"] = topology.device_type(d.get("role"), d.get("model"), d.get("hostname"), d.get("platform"))
    d["web_guess"] = webident.guess_of(d)
    return d


@app.route("/api/devices", methods=["GET"])
def api_list_devices():
    conn = db.get_db()
    rows = conn.execute(
        """SELECT id, key, hostname, mgmt_ip, vendor, platform, model, serial,
                  os_version, role, site, display_name, enabled, poll_interval_s, next_poll_at,
                  poll_state, fail_count, last_poll_error, hub_info, first_seen, last_seen, last_poll_ok,
                  reachable, last_ping_at, template_name, drift_status, web_guess
           FROM devices ORDER BY role, hostname"""
    ).fetchall()
    failed = {}
    for r in conn.execute("SELECT device_id, task FROM task_status WHERE state = 'failed' ORDER BY rowid"):
        failed.setdefault(r["device_id"], []).append(r["task"])
    flapping = {r["device_id"]: r["n"] for r in conn.execute(
        "SELECT device_id, COUNT(*) AS n FROM adjacencies WHERE flapping = 1 GROUP BY device_id")}
    return jsonify([dict(device_row(r), failed_tasks=failed.get(r["id"], []), flapping=flapping.get(r["id"], 0)) for r in rows])


@app.route("/api/devices", methods=["POST"])
def api_add_device():
    """Manually add (or enrich, if it already exists) a device.

    A manual add still goes through identity.ingest, so adding a device by
    hand that a sweep already found under a different name updates that same
    row instead of creating a duplicate.
    """
    data = request.get_json(force=True, silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Body must be a JSON object"}), 400

    candidates = [
        (kind, data[kind])
        for kind in ("serial", "vmuuid", "mgmt_ip", "hostname")
        if data.get(kind)
    ]
    if not candidates:
        return jsonify({"error": "at least one of serial, vmuuid, mgmt_ip, hostname is required"}), 400

    interval = data.get("poll_interval_s")
    if interval is not None and not _valid_interval(interval):
        return jsonify({"error": INTERVAL_ERROR}), 400

    fields = {k: data.get(k) for k in identity.DEVICE_FIELDS}
    poll_ssh, poll_snmp = data.get("poll_ssh", False), data.get("poll_snmp", False)
    if type(poll_ssh) is not bool or type(poll_snmp) is not bool:
        return jsonify({"error": "poll_ssh and poll_snmp must be true or false"}), 400
    also_snmp = False
    if not data.get("platform") and (poll_ssh or poll_snmp):
        fields["platform"] = "cisco_ios" if poll_ssh else "snmp"
        also_snmp = poll_ssh and poll_snmp
    conn = db.get_db()
    try:
        device_id = identity.ingest(conn, candidates, fields, "manual")
    except identity.Conflict as exc:
        conn.commit()
        return jsonify({
            "error": "ambiguous device match",
            "device_ids": exc.device_ids,
            "resolve": "POST /api/devices/<survivor_id>/merge with {\"loser_id\": <id>}",
        }), 409

    if interval is not None:
        conn.execute("UPDATE devices SET poll_interval_s = ? WHERE id = ?", (interval, device_id))
    # A typed hostname wins over the polled one; an empty one is filled by the poll unless hostname_auto is false.
    if data.get("hostname") or data.get("hostname_auto") is False:
        conn.execute("UPDATE devices SET hostname_auto = 0 WHERE id = ?", (device_id,))
    if also_snmp:
        conn.execute("UPDATE devices SET also_snmp = 1 WHERE id = ?", (device_id,))
    conn.commit()

    row = conn.execute("SELECT * FROM devices WHERE id = ?", (device_id,)).fetchone()
    return jsonify(device_row(row)), 201


@app.route("/api/devices/<int:device_id>", methods=["GET"])
def api_get_device(device_id):
    conn = db.get_db()
    row = conn.execute("SELECT * FROM devices WHERE id = ?", (device_id,)).fetchone()
    if not row:
        return jsonify({"error": "not found"}), 404
    out = device_row(row)
    out["tasks"] = [{"task": t["task"], "state": t["state"], "error": t["error"], "at": db.iso(t["at"]),
                     "last_ok_at": db.iso(t["last_ok_at"]) if t["last_ok_at"] else None}
                    for t in conn.execute("SELECT * FROM task_status WHERE device_id = ? ORDER BY rowid", (device_id,))]
    out["failed_tasks"] = [t["task"] for t in out["tasks"] if t["state"] == "failed"]   # the map's node card
    out["aliases"] = [dict(a, first_seen=db.iso(a["first_seen"])) for a in conn.execute(
        "SELECT kind, value, first_seen FROM device_aliases WHERE device_id = ? ORDER BY kind", (device_id,)
    ).fetchall()]
    out["sources"] = [dict(s, first_seen=db.iso(s["first_seen"]), last_seen=db.iso(s["last_seen"])) for s in conn.execute(
        "SELECT source, ref, first_seen, last_seen FROM device_sources WHERE device_id = ? ORDER BY source",
        (device_id,),
    ).fetchall()]
    return jsonify(out)


@app.route("/api/devices/<int:device_id>/interfaces", methods=["GET"])
def api_device_interfaces(device_id):
    conn = db.get_db()
    rows = conn.execute(
        """SELECT name, description, ip, prefix_len, network, vrf, admin_status, oper_status,
                  speed, duplex, input_errors, crc_errors, mtu, in_bps, out_bps, last_seen
           FROM interfaces WHERE device_id = ? ORDER BY name""",
        (device_id,),
    ).fetchall()
    # Counter growth over the last 24h, from interface_stats samples.
    samples = {}
    for s in conn.execute(
            """SELECT name, input_errors, crc_errors, src FROM interface_stats
               WHERE device_id = ? AND at >= datetime('now', '-1 day') ORDER BY id""", (device_id,)):
        samples.setdefault(s["name"], []).append(s)
    out = []
    for r in rows:
        d = dict(r)
        d["last_seen"] = db.iso(d["last_seen"])
        mine = samples.get(d["name"], [])
        d["input_errors_24h"] = ssh_collector.growth(mine, "input_errors")
        d["crc_errors_24h"] = ssh_collector.growth(mine, "crc_errors")
        out.append(d)
    return jsonify(out)


@app.route("/api/vlans", methods=["GET"])
def api_vlans():
    """A switch's VLANs (show vlan brief). ?device_id=N is required."""
    device_id = request.args.get("device_id", type=int)
    if device_id is None:
        return jsonify({"error": "device_id is required"}), 400
    rows = db.get_db().execute(
        "SELECT vlan_id, name, status, ports, last_seen FROM vlans WHERE device_id = ? ORDER BY vlan_id", (device_id,)).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["last_seen"] = db.iso(d["last_seen"])
        out.append(d)
    return jsonify(out)


@app.route("/api/stp", methods=["GET"])
def api_stp():
    """A switch's spanning-tree summary (one object, or {} when none is stored). ?device_id=N is required."""
    device_id = request.args.get("device_id", type=int)
    if device_id is None:
        return jsonify({"error": "device_id is required"}), 400
    row = db.get_db().execute(
        "SELECT mode, root_for, blocking_vlans, instances, last_seen FROM stp WHERE device_id = ?", (device_id,)).fetchone()
    if row is None:
        return jsonify({})
    out = dict(row)
    out["last_seen"] = db.iso(out["last_seen"])
    return jsonify(out)


@app.route("/api/mac", methods=["GET"])
def api_mac():
    """Learned MAC addresses of a switch. ?device_id=N is required; ?q= keeps rows whose MAC, VLAN or port contains it."""
    device_id = request.args.get("device_id", type=int)
    if device_id is None:
        return jsonify({"error": "device_id is required"}), 400
    q = (request.args.get("q") or "").strip().lower()
    sql = "SELECT vlan, mac, port, last_seen FROM mac_table WHERE device_id = ?"
    args = [device_id]
    if q:
        sql += " AND (mac LIKE ? ESCAPE '\\' OR vlan LIKE ? ESCAPE '\\' OR LOWER(port) LIKE ? ESCAPE '\\')"
        args += [db.like_arg(q)] * 3
    sql += " ORDER BY CAST(vlan AS INTEGER), mac LIMIT 5000"
    conn = db.get_db()
    # A learned MAC that is the hardware address of an interface on exactly one other known device names that device.
    owners = {}
    for r in conn.execute("SELECT i.mac, i.device_id, i.name, d.hostname FROM interfaces i JOIN devices d ON d.id = i.device_id "
                          "WHERE i.mac IS NOT NULL AND i.mac <> '' AND i.device_id <> ?", (device_id,)):
        owners.setdefault(r["mac"], {})[r["device_id"]] = (r["hostname"], r["name"])
    out = []
    for r in conn.execute(sql, args):
        d = dict(r)
        d["last_seen"] = db.iso(d["last_seen"])
        own = owners.get(d["mac"])
        if own and len(own) == 1:
            dev_id, (host, intf) = list(own.items())[0]
            d.update(device_id=dev_id, device=host, interface=intf)
        else:
            d.update(device_id=None, device=None, interface=None)
        out.append(d)
    return jsonify(out)


@app.route("/api/trunks", methods=["GET"])
def api_trunks():
    """A switch's trunk ports (show interfaces trunk). ?device_id=N is required."""
    device_id = request.args.get("device_id", type=int)
    if device_id is None:
        return jsonify({"error": "device_id is required"}), 400
    rows = db.get_db().execute(
        "SELECT port, mode, encapsulation, status, native_vlan, allowed, active, last_seen FROM trunks "
        "WHERE device_id = ? ORDER BY port", (device_id,)).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["last_seen"] = db.iso(d["last_seen"])
        out.append(d)
    return jsonify(out)


@app.route("/api/vpn", methods=["GET"])
def api_vpn():
    """IPsec tunnels (the vpn task). ?device_id=N narrows them. peer_device_id / peer_hostname are looked up now."""
    device_id = request.args.get("device_id", type=int)
    if "device_id" in request.args and device_id is None:
        return jsonify({"error": "device_id must be a number"}), 400
    conn = db.get_db()
    names = {r["id"]: r["hostname"] for r in conn.execute("SELECT id, hostname FROM devices")}
    out = topology.vpn_tunnels(conn, device_id)
    for row in out:
        row["peer_hostname"] = names.get(row["peer_device_id"])
        row["last_seen"] = db.iso(row["last_seen"])
    return jsonify(out)


@app.route("/api/routes", methods=["GET"])
def api_routes():
    """A device's routing table. ?device_id=N is required; ?vrf=, ?kind=rib|fib and ?prefix= (substring) narrow it."""
    device_id = request.args.get("device_id", type=int)
    if device_id is None:
        return jsonify({"error": "device_id is required"}), 400
    sql = ("SELECT vrf, kind, prefix, protocol, next_hop, interface, distance, metric, age, flags, last_seen "
           "FROM routes WHERE device_id = ?")
    args = [device_id]
    if request.args.get("vrf"):
        sql += " AND vrf = ?"
        args.append(request.args["vrf"])
    if request.args.get("kind") in ("rib", "fib"):
        sql += " AND kind = ?"
        args.append(request.args["kind"])
    if request.args.get("prefix"):
        sql += " AND prefix LIKE ? ESCAPE '\\'"
        args.append(db.like_arg(request.args["prefix"]))
    rows = db.get_db().execute(sql + " ORDER BY vrf, kind, prefix, next_hop", args).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["last_seen"] = db.iso(d["last_seen"])
        out.append(d)
    return jsonify(out)


CREDENTIAL_FIELDS = ("username", "password", "enable_secret", "snmp_community", "snmp_version")
CREDENTIAL_SECRETS = ("password", "enable_secret", "snmp_community")


@app.route("/api/devices/<int:device_id>/credentials", methods=["GET"])
def api_get_device_credentials(device_id):
    """What the device page's credentials form needs — never the secrets
    themselves, only whether each one is set. Unset fields fall back to the
    TOPO_SSH_* environment defaults at poll time."""
    conn = db.get_db()
    if not conn.execute("SELECT 1 FROM devices WHERE id = ?", (device_id,)).fetchone():
        return jsonify({"error": "not found"}), 404
    row = conn.execute("SELECT * FROM credentials WHERE device_id = ?", (device_id,)).fetchone()
    out = {"username": row["username"] if row else None,
           "snmp_version": row["snmp_version"] if row else None,
           "updated_at": db.iso(row["updated_at"]) if row else None}
    for k in CREDENTIAL_SECRETS:
        out[k + "_set"] = bool(row and row[k])
    return jsonify(out)


@app.route("/api/devices/<int:device_id>/credentials", methods=["PUT"])
def api_device_credentials(device_id):
    """Per-device credential override. Plaintext in v1 — see config.py."""
    data = request.get_json(force=True, silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Body must be a JSON object"}), 400

    conn = db.get_db()
    if not conn.execute("SELECT 1 FROM devices WHERE id = ?", (device_id,)).fetchone():
        return jsonify({"error": "not found"}), 404

    # Only fields present in the body change: saving a new password must not
    # wipe the stored enable secret. Send "" to clear one.
    if not _set_credentials(conn, device_id, data):
        return jsonify({"error": "no credential fields in body", "fields": list(CREDENTIAL_FIELDS)}), 400
    conn.commit()
    return jsonify({"status": "ok", "device_id": device_id})


def _set_credentials(conn, device_id, data):
    """Write the credential fields present in data to one device's row.
    Returns False when there are none. Does not commit."""
    fields = [k for k in CREDENTIAL_FIELDS if k in data]
    if not fields:
        return False
    now = db.sqlite_now()
    conn.execute(
        "INSERT OR IGNORE INTO credentials (device_id, updated_at) VALUES (?, ?)",
        (device_id, now),
    )
    conn.execute(
        "UPDATE credentials SET {}, updated_at = ? WHERE device_id = ?".format(
            ", ".join("{} = ?".format(k) for k in fields)),
        [data[k] for k in fields] + [now, device_id],
    )
    return True


# Settings-page defaults: body field -> settings key -> env fallback in config.py.
SETTING_KEYS = {"username": "ssh_username", "password": "ssh_password", "enable_secret": "ssh_enable_secret",
                "snmp_community": "snmp_community", "snmp_version": "snmp_version"}
ENV_DEFAULTS = {"username": "DEFAULT_SSH_USERNAME", "password": "DEFAULT_SSH_PASSWORD",
                "enable_secret": "DEFAULT_SSH_SECRET", "snmp_community": "DEFAULT_SNMP_COMMUNITY",
                "snmp_version": "DEFAULT_SNMP_VERSION"}


@app.route("/api/settings/credentials", methods=["GET"])
def api_get_default_credentials():
    """The server-wide default credentials. Never returns a password or enable
    secret, only whether each is set and where the value in use comes from. The
    SNMP community saved on the Settings page is returned as text (the operator
    asked to see it); one from the environment is not."""
    conn = db.get_db()
    saved = {r["key"]: r for r in conn.execute("SELECT key, value, updated_at FROM settings")}
    out = {"updated_at": None}
    for field, key in SETTING_KEYS.items():
        row = saved.get(key)
        from_db = bool(row and row["value"])
        from_env = bool(getattr(config, ENV_DEFAULTS[field]))
        out[field + "_source"] = "settings" if from_db else ("env" if from_env else "none")
        if row and row["updated_at"] and (out["updated_at"] is None or row["updated_at"] > out["updated_at"]):
            out["updated_at"] = row["updated_at"]
    out["updated_at"] = db.iso(out["updated_at"]) if out["updated_at"] else None
    out["username"] = (saved.get("ssh_username") or {"value": None})["value"]
    out["username_env"] = config.DEFAULT_SSH_USERNAME
    out["snmp_version"] = (saved.get("snmp_version") or {"value": None})["value"]
    out["snmp_version_env"] = config.DEFAULT_SNMP_VERSION
    out["snmp_community"] = (saved.get("snmp_community") or {"value": ""})["value"] or ""
    for k in CREDENTIAL_SECRETS:
        out[k + "_set"] = out[k + "_source"] != "none"
    return jsonify(out)


@app.route("/api/settings/credentials", methods=["PUT"])
def api_put_default_credentials():
    """Partial update, like the per-device PUT: only fields in the body
    change, "" clears one (it then falls back to the environment)."""
    data = request.get_json(force=True, silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Body must be a JSON object"}), 400
    fields = [k for k in CREDENTIAL_FIELDS if k in data]
    if not fields:
        return jsonify({"error": "no credential fields in body", "fields": list(CREDENTIAL_FIELDS)}), 400
    conn = db.get_db()
    now = db.sqlite_now()
    for k in fields:
        conn.execute(
            "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
            (SETTING_KEYS[k], str(data[k]), now),
        )
    conn.commit()
    return jsonify({"status": "ok"})


LLDP_MATCH_KEYS = {"chassis": "lldp_match_chassis", "name": "lldp_match_name"}


@app.route("/api/settings/lldp-matching", methods=["GET"])
def api_get_lldp_matching():
    """The two optional LLDP neighbor matches (chassis ID = management MAC, system name = hostname)."""
    return jsonify(topology.lldp_matching(db.get_db()))


@app.route("/api/settings/lldp-matching", methods=["PUT"])
def api_put_lldp_matching():
    """Partial update: body {"chassis": bool, "name": bool}; only the fields given change."""
    data = request.get_json(force=True, silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Body must be a JSON object"}), 400
    fields = [k for k in LLDP_MATCH_KEYS if k in data]
    if not fields:
        return jsonify({"error": "no fields in body", "fields": list(LLDP_MATCH_KEYS)}), 400
    if any(not isinstance(data[k], bool) for k in fields):
        return jsonify({"error": "values must be true or false"}), 400
    conn = db.get_db()
    now = db.sqlite_now()
    for k in fields:
        conn.execute(
            "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
            (LLDP_MATCH_KEYS[k], "1" if data[k] else "0", now),
        )
    conn.commit()
    return jsonify(topology.lldp_matching(conn))


# Recent changes marks an item (peer, interface, port) as flapping when it changed `count` times or more within `window_min`
# minutes. Display only: the page works it out from the events it shows; nothing is stored or alerted.
FLAP_DISPLAY = {"count": ("flap_display_count", 3, 2, 100), "window_min": ("flap_display_window_min", 60, 1, 1440)}


def flap_display(conn):
    out = {}
    for name, (key, default, _lo, _hi) in FLAP_DISPLAY.items():
        try:
            out[name] = int(db.get_setting(conn, key) or default)
        except ValueError:
            out[name] = default
    return out


# How many changes Recent changes asks /api/events for (and the most that endpoint ever sends). The floor keeps the
# dashboard's own limit=200 whole.
EVENTS_LIMIT_KEY, EVENTS_LIMIT_DEFAULT, EVENTS_LIMIT_MIN, EVENTS_LIMIT_MAX = "events_load_limit", 1000, 500, 10000


def events_limit(conn):
    try:
        v = int(db.get_setting(conn, EVENTS_LIMIT_KEY) or EVENTS_LIMIT_DEFAULT)
    except ValueError:
        return EVENTS_LIMIT_DEFAULT
    return v if EVENTS_LIMIT_MIN <= v <= EVENTS_LIMIT_MAX else EVENTS_LIMIT_DEFAULT


@app.route("/api/settings/events-limit", methods=["GET"])
def api_get_events_limit():
    return jsonify({"limit": events_limit(db.get_db()), "min": EVENTS_LIMIT_MIN, "max": EVENTS_LIMIT_MAX})


@app.route("/api/settings/events-limit", methods=["PUT"])
def api_put_events_limit():
    """Body {"limit": 500-10000}; a bad value is a 400 and changes nothing."""
    data = request.get_json(force=True, silent=True)
    v = data.get("limit") if isinstance(data, dict) else None
    if isinstance(v, bool) or not isinstance(v, int) or not EVENTS_LIMIT_MIN <= v <= EVENTS_LIMIT_MAX:
        return jsonify({"error": "limit must be a whole number from {} to {}".format(EVENTS_LIMIT_MIN, EVENTS_LIMIT_MAX)}), 400
    conn = db.get_db()
    db.set_setting(conn, EVENTS_LIMIT_KEY, str(v))
    conn.commit()
    return jsonify({"limit": v, "min": EVENTS_LIMIT_MIN, "max": EVENTS_LIMIT_MAX})


@app.route("/api/settings/base-layout", methods=["GET"])
def api_get_base_layout():
    return jsonify({"layout": base_layout(db.get_db()), "choices": list(BASE_LAYOUTS)})


@app.route("/api/settings/base-layout", methods=["PUT"])
def api_put_base_layout():
    """Body {"layout": "standard"|"modern"}; anything else is a 400 and changes nothing."""
    data = request.get_json(force=True, silent=True)
    v = data.get("layout") if isinstance(data, dict) else None
    if v not in BASE_LAYOUTS:
        return jsonify({"error": "layout must be one of: " + ", ".join(BASE_LAYOUTS)}), 400
    conn = db.get_db()
    db.set_setting(conn, BASE_LAYOUT_KEY, v)
    conn.commit()
    return jsonify({"layout": v, "choices": list(BASE_LAYOUTS)})


@app.route("/api/settings/flap-display", methods=["GET"])
def api_get_flap_display():
    return jsonify(flap_display(db.get_db()))


@app.route("/api/settings/flap-display", methods=["PUT"])
def api_put_flap_display():
    """Partial update: body {"count": 2-100, "window_min": 1-1440}; all or nothing."""
    data = request.get_json(force=True, silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Body must be a JSON object"}), 400
    fields = [k for k in FLAP_DISPLAY if k in data]
    if not fields:
        return jsonify({"error": "no fields in body", "fields": list(FLAP_DISPLAY)}), 400
    for k in fields:
        _key, _default, lo, hi = FLAP_DISPLAY[k]
        v = data[k]
        if isinstance(v, bool) or not isinstance(v, int) or not lo <= v <= hi:
            return jsonify({"error": "{} must be a whole number from {} to {}".format(k, lo, hi)}), 400
    conn = db.get_db()
    for k in fields:
        db.set_setting(conn, FLAP_DISPLAY[k][0], str(data[k]))
    conn.commit()
    return jsonify(flap_display(conn))


# ---- Poll mode, Collect now and the status bar (constraint 59). Only decides what the poller claims; never
# touches a device, the per-device lock or the backoff.
_POLLABLE = "enabled = 1 AND (role != 'node' OR platform = 'confetti_node') AND platform != 'unknown'"
UNKNOWN_PLATFORM = "platform unknown: only ping checks this device; set its platform on the device page"


def _epoch_iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t)) if t else None


@app.route("/api/poller/mode", methods=["GET"])
def api_get_poller_mode():
    conn = db.get_db()
    out = poller.get_mode(conn)
    conn.commit()   # a fixed pause that ran out is written here
    return jsonify({"mode": out["mode"], "until": db.iso(out["until"]), "modes": list(poller.MODES)})


@app.route("/api/poller/mode", methods=["PUT"])
def api_put_poller_mode():
    """Body {"mode": continuous|manual|paused|fixed, "minutes": 1-1440 (fixed only)}. A real change is one event."""
    data = request.get_json(force=True, silent=True)
    if not isinstance(data, dict) or data.get("mode") not in poller.MODES:
        return jsonify({"error": "mode must be one of: " + ", ".join(poller.MODES)}), 400
    minutes = data.get("minutes")
    if data["mode"] == "fixed":
        if isinstance(minutes, bool) or not isinstance(minutes, int) or not 1 <= minutes <= 1440:
            return jsonify({"error": "minutes must be a whole number from 1 to 1440"}), 400
    conn = db.get_db()
    out = poller.set_mode(conn, data["mode"], minutes)
    conn.commit()
    return jsonify({"mode": out["mode"], "until": db.iso(out["until"]), "modes": list(poller.MODES)})


@app.route("/api/poller/collect-now", methods=["POST"])
def api_poller_collect_now():
    """Ask every pollable device for a poll on the next tick (poll_requested_at, the syslog trigger's way). A device
    that is failing keeps its backoff: the claim still needs fail_count = 0. Refused while paused."""
    conn = db.get_db()
    mode = poller.get_mode(conn)
    if not poller.requests_allowed(mode["mode"]):
        conn.commit()
        return jsonify({"error": "Polling is paused; switch the mode first", "mode": mode["mode"],
                        "until": db.iso(mode["until"]) if mode["until"] else None}), 409
    queued = conn.execute(
        "UPDATE devices SET poll_requested_at = ? WHERE {} AND fail_count = 0 AND poll_requested_at = ''".format(_POLLABLE),
        (db.sqlite_now(),)).rowcount
    in_backoff = conn.execute(
        "SELECT COUNT(*) FROM devices WHERE {} AND fail_count > 0".format(_POLLABLE)).fetchone()[0]
    conn.commit()
    return jsonify({"queued": queued, "in_backoff": in_backoff})


@app.route("/api/poller/status", methods=["GET"])
def api_poller_status():
    conn = db.get_db()
    mode = poller.get_mode(conn)
    conn.commit()
    one = lambda sql: conn.execute(sql.format(_POLLABLE)).fetchone()[0]   # noqa: E731
    last_poll = conn.execute("SELECT MAX(received_at) FROM poll_history").fetchone()[0]
    next_due = conn.execute(
        "SELECT MIN(next_poll_at) FROM devices WHERE {} AND next_poll_at != '' AND poll_state = 'idle'".format(_POLLABLE)
    ).fetchone()[0]
    return jsonify({
        "mode": mode["mode"], "until": db.iso(mode["until"]),
        "last_tick_at": _epoch_iso(poller.last_tick_at), "next_tick_at": _epoch_iso(poller.next_tick_at),
        "tick_s": config.POLL_TICK_S,
        "last_poll_at": db.iso(last_poll) if last_poll else None,
        "next_due_at": db.iso(next_due) if next_due else None,
        "polling_now": one("SELECT COUNT(*) FROM devices WHERE {} AND poll_state = 'running'"),
        "requested": one("SELECT COUNT(*) FROM devices WHERE {} AND poll_requested_at != ''"),
        "devices": one("SELECT COUNT(*) FROM devices WHERE {}"),
        "failing": one("SELECT COUNT(*) FROM devices WHERE {} AND fail_count > 0"),
        "poller_running": poller.is_running(), "reach_running": reach.is_running(),
        "ping_enabled": config.PING_ENABLED, "syslog_enabled": config.SYSLOG_ENABLED,
        "syslog_listening": syslog_server.is_listening(),
    })


# The other Confetti projects: a header shortcut each (static/confetti-links.js). A link target in the browser; the
# server connects to one only for the syslog pull (syslog_pull.py), and only if an operator switched that on for it.
# This app keeps the other two, so there is no url_topo here.
LINK_KEYS = {"traffic": "url_traffic"}


def clean_link(value):
    """A link target for the header shortcut. Returns the URL without a trailing slash, "" for "clear", or raises
    ValueError with the reason: http or https with a host, no user:password, no whitespace or markup characters."""
    if not isinstance(value, str):
        raise ValueError("must be text")
    value = value.strip()
    if not value:
        return ""
    if len(value) > 200 or any(c.isspace() or c in "<>\"'\\" for c in value):
        raise ValueError("not a URL")
    try:
        u = urlparse(value)
        u.port
    except ValueError:
        raise ValueError("not a URL")
    if u.scheme not in ("http", "https") or not u.hostname:
        raise ValueError("must start with http:// or https:// and have a host name")
    if u.username or u.password:
        raise ValueError("must not contain a user name or password")
    return value.rstrip("/")


def links_state(conn):
    state = {}
    for field, key in LINK_KEYS.items():
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        state[field] = (row[0] or "") if row else ""
    return state


@app.route("/api/settings/links", methods=["GET"])
def api_get_links():
    """URLs of the other Confetti projects, "" when not set. Not secrets."""
    return jsonify(links_state(db.get_db()))


@app.route("/api/settings/links", methods=["PUT"])
def api_put_links():
    """Partial update: body {"traffic": url}; "" clears it. All or nothing: a bad value changes nothing."""
    data = request.get_json(force=True, silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Body must be a JSON object"}), 400
    fields = [k for k in LINK_KEYS if k in data]
    if not fields:
        return jsonify({"error": "no fields in body", "fields": list(LINK_KEYS)}), 400
    clean = {}
    for k in fields:
        try:
            clean[k] = clean_link(data[k])
        except ValueError as e:
            return jsonify({"error": "%s: %s" % (k, e)}), 400
    conn = db.get_db()
    now = db.sqlite_now()
    for k, url in clean.items():
        if url != (db.get_setting(conn, LINK_KEYS[k]) or ""):
            conn.execute("DELETE FROM settings WHERE key = ?", ("syslog_cursor_" + k,))   # start from now again
        if url:
            conn.execute(
                "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                (LINK_KEYS[k], url, now),
            )
        else:
            conn.execute("DELETE FROM settings WHERE key = ?", (LINK_KEYS[k],))
    conn.commit()
    return jsonify(links_state(conn))


# Pull syslog from the other Confetti servers (syslog_pull.py, constraint 26). Off per server until switched on; a server
# needs its URL set above first. A topo token is not needed: traffic has no access token.
def syslog_pull_state(conn):
    servers = {}
    for name in LINK_KEYS:
        st = syslog_pull.status.get(name, {})
        cursor = db.get_setting(conn, "syslog_cursor_" + name)
        servers[name] = {
            "url": db.get_setting(conn, LINK_KEYS[name]) or "",
            "pull": db.get_setting(conn, "syslog_pull_" + name) == "1",
            "cursor": int(cursor) if cursor and cursor.isdigit() else None,
            "last_ok": st.get("last_ok", ""), "last_error": st.get("last_error", ""), "stored": st.get("stored", 0),
        }
    return {"servers": servers, "running": syslog_pull.is_running(), "interval_s": config.SYSLOG_PULL_INTERVAL_S}


# ---------------------------------------------------------------------------
# Database backup and restore (Settings page; app/backup.py, scripts/topo-db.sh)
# ---------------------------------------------------------------------------

RESTORE_MAX_BYTES = 1024 * 1024 * 1024


@app.route("/api/backup", methods=["GET"])
def api_backup_list():
    """The stored backups (nightly, pre-update, pre-restore, web), newest first. Names and sizes only."""
    return jsonify({"files": backup.listing()})


@app.route("/api/backup/download", methods=["POST"])
def api_backup_download():
    """{name} downloads that stored backup; no name makes a fresh one first. A POST, never a GET: the file holds the
    device credentials in plaintext, like topo.db."""
    data = request.get_json(force=True, silent=True) or {}
    if data.get("name"):
        path = backup.path_of(data["name"])
        if not path:
            return jsonify({"error": "no such backup"}), 404
    else:
        path = backup.make()
    return send_file(path, mimetype="application/vnd.sqlite3", as_attachment=True,
                     download_name=os.path.basename(path), max_age=0)


@app.route("/api/backup/env", methods=["GET"])
def api_backup_env():
    """The TOPO_* settings as topo.env lines, secrets left out."""
    return Response(backup.env_text(), mimetype="text/plain",
                    headers={"Content-Disposition": "attachment; filename=topo.env.export"})


@app.route("/api/backup/restore", methods=["POST"])
def api_backup_restore():
    """Upload a database (multipart field "file") and make it the live one. The upload is checked first and the current
    database is saved as topo-pre-restore-<time>.db; the server keeps running."""
    if request.content_length and request.content_length > RESTORE_MAX_BYTES:
        return jsonify({"error": "file too large"}), 413
    f = request.files.get("file")
    if not f:
        return jsonify({"error": "send the database as the multipart field 'file'"}), 400
    fd, tmp = tempfile.mkstemp(prefix="upload-", suffix=".tmp", dir=backup.backup_dir())
    os.close(fd)
    try:
        f.save(tmp)
        result = backup.restore(tmp)
    except backup.RestoreError as exc:
        return jsonify({"error": str(exc)}), 400
    finally:
        # Reading an upload that is in WAL mode creates -wal/-shm files beside it (seen on the lab VM).
        for leftover in (tmp, tmp + "-wal", tmp + "-shm"):
            try:
                os.remove(leftover)
            except OSError:
                pass
    return jsonify(dict(result, status="restored"))


@app.route("/api/settings/syslog-pull", methods=["GET"])
def api_get_syslog_pull():
    """Per other server: its URL, whether pulling is on, the cursor and the last result. No secrets."""
    return jsonify(syslog_pull_state(db.get_db()))


@app.route("/api/settings/syslog-pull", methods=["PUT"])
def api_put_syslog_pull():
    """Body {"traffic": {"pull": true}}. All or nothing. Switching a server on needs its URL set
    (Settings > other projects) and starts from its newest message; switching it off forgets the cursor."""
    data = request.get_json(force=True, silent=True)
    if not isinstance(data, dict) or not data:
        return jsonify({"error": "Body must be a JSON object like {\"traffic\": {\"pull\": true}}"}), 400
    conn = db.get_db()
    for name, body in data.items():
        if name not in LINK_KEYS:
            return jsonify({"error": "unknown server %r" % name, "servers": list(LINK_KEYS)}), 400
        if not isinstance(body, dict) or set(body) != {"pull"} or not isinstance(body["pull"], bool):
            return jsonify({"error": "%s: body must be {\"pull\": true or false}" % name}), 400
        if body["pull"] and not db.get_setting(conn, LINK_KEYS[name]):
            return jsonify({"error": "%s: set its URL first" % name}), 400
    for name, body in data.items():
        if body["pull"]:
            if db.get_setting(conn, "syslog_pull_" + name) != "1":
                db.set_setting(conn, "syslog_pull_" + name, "1")
        else:
            conn.execute("DELETE FROM settings WHERE key IN (?, ?)", ("syslog_pull_" + name, "syslog_cursor_" + name))
    conn.commit()
    return jsonify(syslog_pull_state(conn))


@app.route("/api/credentials", methods=["GET"])
def api_list_device_credentials():
    """Which devices have their own credentials row. No secrets."""
    rows = db.get_db().execute(
        """SELECT d.id, d.hostname, d.mgmt_ip, d.role, c.username, c.password, c.enable_secret,
                  c.snmp_community, c.snmp_version, c.updated_at
           FROM devices d LEFT JOIN credentials c ON c.device_id = d.id
           WHERE d.role != 'node' ORDER BY d.hostname"""
    ).fetchall()
    return jsonify([{
        "device_id": r["id"], "hostname": r["hostname"], "mgmt_ip": r["mgmt_ip"],
        "has_override": r["updated_at"] is not None,
        "username": r["username"],
        "password_set": bool(r["password"]), "enable_secret_set": bool(r["enable_secret"]),
        "snmp_community_set": bool(r["snmp_community"]), "snmp_version": r["snmp_version"],
        "updated_at": db.iso(r["updated_at"]) if r["updated_at"] else None,
    } for r in rows])


def _bulk_ids(data):
    """device_ids from a bulk body, or None when it is not a non-empty list of ints."""
    ids = data.get("device_ids") if isinstance(data, dict) else None
    if not isinstance(ids, list) or not ids or not all(isinstance(i, int) for i in ids):
        return None
    return sorted(set(ids))


def _missing_devices(conn, ids):
    found = {r["id"] for r in conn.execute(
        "SELECT id FROM devices WHERE id IN ({})".format(",".join("?" * len(ids))), ids)}
    return [i for i in ids if i not in found]


@app.route("/api/credentials/bulk", methods=["POST"])
def api_bulk_credentials():
    """Set the same credential fields on several devices in one transaction.
    An unknown device id applies nothing."""
    data = request.get_json(force=True, silent=True)
    ids = _bulk_ids(data)
    if ids is None:
        return jsonify({"error": "device_ids must be a non-empty list of device ids"}), 400
    if not any(k in data for k in CREDENTIAL_FIELDS):
        return jsonify({"error": "no credential fields in body", "fields": list(CREDENTIAL_FIELDS)}), 400
    conn = db.get_db()
    missing = _missing_devices(conn, ids)
    if missing:
        return jsonify({"error": "not found", "device_ids": missing}), 404
    for device_id in ids:
        _set_credentials(conn, device_id, data)
    conn.commit()
    return jsonify({"status": "ok", "updated": len(ids)})


@app.route("/api/credentials/clear", methods=["POST"])
def api_bulk_clear_credentials():
    """Remove the per-device override from several devices, so they use the defaults."""
    data = request.get_json(force=True, silent=True)
    ids = _bulk_ids(data)
    if ids is None:
        return jsonify({"error": "device_ids must be a non-empty list of device ids"}), 400
    conn = db.get_db()
    missing = _missing_devices(conn, ids)
    if missing:
        return jsonify({"error": "not found", "device_ids": missing}), 404
    conn.execute("DELETE FROM credentials WHERE device_id IN ({})".format(",".join("?" * len(ids))), ids)
    conn.commit()
    return jsonify({"status": "ok", "cleared": len(ids)})


@app.route("/api/devices/<int:device_id>/credentials/test", methods=["POST"])
def api_test_credentials(device_id):
    """Log in to one device with its stored credentials (device, then Settings, then env; the poller's order) and run
    the version task only: `show version`, the PAN-OS system info op, or the SNMP system group. Nothing is stored,
    no event is written and the poll schedule is not touched. Answers ok, or the login or command error."""
    conn = db.get_db()
    row = conn.execute("SELECT * FROM devices WHERE id = ?", (device_id,)).fetchone()
    if not row:
        return jsonify({"error": "not found"}), 404
    device = dict(row)
    if device["role"] == "node":
        return jsonify({"ok": False, "error": "role=node devices are never polled, so they have no login to test"}), 400
    if device["platform"] == "unknown":
        return jsonify({"ok": False, "error": UNKNOWN_PLATFORM}), 400
    creds = ssh_collector.resolve_credentials(conn, device_id)
    transport = platforms.get(device["platform"])["transport"]
    collector = panos_collector if transport == "xml_api" else ssh_collector
    started = time.monotonic()
    gen = collector.run_tasks(device, creds, tasks=("version",)) if transport != "snmp" else ssh_collector.run_tasks(device, creds)
    result = {"ok": False, "error": "no answer"}
    try:
        for task, ok, _output, error, parsed in gen:
            if task != "version":
                continue
            result = {"ok": bool(ok), "error": error}
            if ok and isinstance(parsed, dict):
                result["found"] = {k: parsed.get(k) for k in ("model", "os_version", "serial") if parsed.get(k)}
            break
    finally:
        gen.close()    # ends the session (the generator's finally disconnects)
    result.update(transport=transport, host=device["mgmt_ip"], username=creds["username"] if transport != "snmp" else None,
                  seconds=round(time.monotonic() - started, 1))
    return jsonify(result)


@app.route("/api/devices/<int:device_id>/poll", methods=["POST"])
def api_poll_device_now(device_id):
    """Poll a device immediately, inline on this request — see poller.poll_now."""
    conn = db.get_db()
    if not conn.execute("SELECT 1 FROM devices WHERE id = ?", (device_id,)).fetchone():
        return jsonify({"error": "not found"}), 404

    dev = conn.execute("SELECT role, platform FROM devices WHERE id = ?", (device_id,)).fetchone()
    if dev["role"] == "node" and dev["platform"] != "confetti_node":
        return jsonify({"error": "this node is not polled: only a node imported from a Confetti Traffic hub (platform confetti_node) is"}), 400

    if dev["platform"] == "unknown":
        return jsonify({"error": UNKNOWN_PLATFORM}), 400

    # The per-device lock: claim only an idle device, so this never polls beside the scheduled poll (constraint 14).
    claimed = conn.execute("UPDATE devices SET poll_state = 'running' WHERE id = ? AND poll_state = 'idle'", (device_id,))
    conn.commit()
    if not claimed.rowcount:
        return jsonify({"error": "a poll of this device is already running"}), 409
    # poll_now opens its own connection (it can run from the poller thread
    # pool too), so this request's db.get_db() connection must not be held
    # across it — commit above releases the lock this thread was holding.
    results = poller.poll_now(device_id)
    if results is None:
        return jsonify({"error": "not found"}), 404
    return jsonify({"status": "ok", "results": results})


DEVICE_EDITABLE = identity.DEVICE_FIELDS + ("enabled", "poll_interval_s", "template_name", "also_snmp")
INTERVAL_ERROR = "poll_interval_s must be a whole number of seconds, 30 or more"


def _valid_interval(value):
    # Anything else breaks the next_poll_at sum in poller._finish and leaves the device 'running'.
    return type(value) is int and 30 <= value <= 10 ** 7


@app.route("/api/devices/<int:device_id>", methods=["PUT"])
def api_update_device(device_id):
    """Authoritative operator edit — bypasses the identity ladder entirely.

    Unlike identity.ingest, an explicit PUT can blank a field (e.g. clearing
    a wrong site tag), so empty strings are accepted here rather than
    filtered out.
    """
    data = request.get_json(force=True, silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Body must be a JSON object"}), 400

    updates = {k: data[k] for k in DEVICE_EDITABLE if k in data}
    if not updates:
        return jsonify({"error": "no editable fields in body", "editable": list(DEVICE_EDITABLE)}), 400
    if "poll_interval_s" in updates and not _valid_interval(updates["poll_interval_s"]):
        return jsonify({"error": INTERVAL_ERROR}), 400
    if "also_snmp" in updates and updates["also_snmp"] not in (0, 1):
        return jsonify({"error": "also_snmp must be 0 or 1"}), 400

    conn = db.get_db()
    if not conn.execute("SELECT 1 FROM devices WHERE id = ?", (device_id,)).fetchone():
        return jsonify({"error": "not found"}), 404

    guess = webident.load(conn.execute("SELECT web_guess FROM devices WHERE id = ?", (device_id,)).fetchone()[0])
    if guess.get("filled"):   # what the operator sets is no longer a guess
        guess["filled"] = [f for f in guess["filled"] if f not in updates]
        conn.execute("UPDATE devices SET web_guess = ? WHERE id = ?", (json.dumps(guess), device_id))

    set_clause = ", ".join("{} = :{}".format(c, c) for c in updates)
    updates["id"] = device_id
    conn.execute("UPDATE devices SET {} WHERE id = :id".format(set_clause), updates)
    taken = identity.add_operator_aliases(conn, device_id, updates)
    if updates.get("platform") == "unknown":   # it is no longer polled, so an old poll failure must not stay on it
        conn.execute("UPDATE devices SET fail_count = 0, last_poll_error = '' WHERE id = ?", (device_id,))
        conn.execute("DELETE FROM task_status WHERE device_id = ?", (device_id,))
    if "template_name" in updates:
        drift.refresh(conn, device_id)
    conn.commit()
    row = conn.execute("SELECT * FROM devices WHERE id = ?", (device_id,)).fetchone()
    out = device_row(row)
    if taken:
        out["alias_warnings"] = [
            "{} {} already belongs to device {} — merge them if they are the same box".format(
                t["kind"], t["value"], t["device_id"])
            for t in taken
        ]
    return jsonify(out)


@app.route("/api/devices/<int:device_id>/identify", methods=["POST"])
def api_identify_device(device_id):
    """Guess what the device is from its web page now (webident.py): GET only, no login, platform never set."""
    conn = db.get_db()
    row = conn.execute("SELECT role FROM devices WHERE id = ?", (device_id,)).fetchone()
    if not row:
        return jsonify({"error": "not found"}), 404
    if row["role"] == "node":
        return jsonify({"error": "a node is identified by its hub, not by a web page"}), 400
    if webident.identify(conn, device_id) is None:
        return jsonify({"error": "the device has no management IP to open"}), 400
    return jsonify(device_row(conn.execute("SELECT * FROM devices WHERE id = ?", (device_id,)).fetchone()))


@app.route("/api/devices/<int:device_id>", methods=["DELETE"])
def api_delete_device(device_id):
    conn = db.get_db()
    cur = conn.execute("DELETE FROM devices WHERE id = ?", (device_id,))
    # Child tables cascade, but these three don't: poll_history has no FK,
    # and other devices' neighbor/peer rows only reference this one. Same
    # three tables identity.merge re-points. A NULLed reference re-renders
    # as a ghost node.
    conn.execute("DELETE FROM poll_history WHERE device_id = ?", (device_id,))
    conn.execute("UPDATE lldp_neighbors SET remote_device_id = NULL WHERE remote_device_id = ?",
                 (device_id,))
    conn.execute("UPDATE adjacencies SET peer_device_id = NULL WHERE peer_device_id = ?",
                 (device_id,))
    conn.execute("DELETE FROM node_positions WHERE node_id IN (?, ?)",
                 ("dev:{}".format(device_id), "group:dev:{}".format(device_id)))
    conn.execute("DELETE FROM node_links WHERE device_id = ?", (device_id,))
    conn.commit()
    if cur.rowcount == 0:
        return jsonify({"error": "not found"}), 404
    return jsonify({"status": "deleted", "id": device_id})


@app.route("/api/devices/<int:survivor_id>/merge", methods=["POST"])
def api_merge_device(survivor_id):
    """Fold another device into this one. Operator-invoked only — see identity.merge."""
    data = request.get_json(force=True, silent=True) or {}
    loser_id = data.get("loser_id")
    if not loser_id:
        return jsonify({"error": "loser_id is required"}), 400

    conn = db.get_db()
    try:
        identity.merge(conn, survivor_id, int(loser_id))
    except ValueError as exc:
        conn.rollback()
        return jsonify({"error": str(exc)}), 400
    conn.commit()
    row = conn.execute("SELECT * FROM devices WHERE id = ?", (survivor_id,)).fetchone()
    return jsonify(device_row(row))


@app.route("/api/conflicts", methods=["GET"])
def api_conflicts():
    """Unresolved identity conflicts, newest first — see /conflicts page."""
    conn = db.get_db()
    resolved = request.args.get("resolved", "0")
    rows = conn.execute(
        "SELECT id, seen_at, source, candidate, device_ids, detail, resolved "
        "FROM merge_conflicts WHERE resolved = ? ORDER BY seen_at DESC",
        (1 if resolved in ("1", "true") else 0,),
    ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["seen_at"] = db.iso(d["seen_at"])
        d["devices"] = []
        for did in [x.strip() for x in d["device_ids"].split(",") if x.strip().isdigit()]:
            dev = conn.execute("SELECT hostname, mgmt_ip FROM devices WHERE id = ?", (int(did),)).fetchone()
            d["devices"].append({"id": int(did), "gone": dev is None,
                                 "hostname": dev["hostname"] if dev else None, "mgmt_ip": dev["mgmt_ip"] if dev else None})
        out.append(d)
    return jsonify(out)


@app.route("/api/conflicts/<int:conflict_id>/dismiss", methods=["POST"])
def api_dismiss_conflict(conflict_id):
    """Mark a conflict resolved without merging. Needed for single-device
    conflicts (a serial changed under polling, an IP reused by a new box):
    there is no second device to merge, so merge can never clear them."""
    conn = db.get_db()
    cur = conn.execute("UPDATE merge_conflicts SET resolved = 1 WHERE id = ?", (conflict_id,))
    conn.commit()
    if cur.rowcount == 0:
        return jsonify({"error": "not found"}), 404
    return jsonify({"status": "dismissed", "id": conflict_id})


@app.route("/api/discover/seedfile", methods=["POST"])
def api_discover_seedfile():
    """Ingest devices from a YAML seed file. Body: {"path": "seed/devices.yaml"}."""
    data = request.get_json(force=True, silent=True) or {}
    path = data.get("path")
    if not path:
        return jsonify({"error": "path is required"}), 400
    if not os.path.isfile(path):
        return jsonify({"error": "file not found", "path": path}), 400

    conn = db.get_db()
    try:
        device_ids, conflicts = seedfile.load(conn, path)
    except Exception as exc:
        conn.rollback()
        return jsonify({"error": "failed to load seed file: {}".format(exc)}), 400
    conn.commit()
    return jsonify({"status": "ok", "ingested": len(device_ids), "device_ids": device_ids,
                     "conflicts": conflicts})


@app.route("/api/discover/sweep", methods=["POST"])
def api_discover_sweep():
    """Scan a CIDR for hosts with SSH or a web page. Body: {"cidr": "10.0.0.0/24", "add_unknown": false}.
    Without add_unknown, a new host is added only when its web page says what it is.
    A live network scan — runs only when explicitly invoked, never on a
    schedule."""
    data = request.get_json(force=True, silent=True) or {}
    cidr = data.get("cidr")
    if not cidr:
        return jsonify({"error": "cidr is required"}), 400

    conn = db.get_db()
    try:
        found, device_ids, conflicts, skipped, elsewhere = sweep_collector.sweep(conn, cidr, data.get("add_unknown") is True)
    except ValueError as exc:
        return jsonify({"error": "invalid cidr: {}".format(exc)}), 400
    conn.commit()
    return jsonify({"status": "ok", "hosts_found": len(found), "device_ids": device_ids,
                     "conflicts": conflicts, "skipped_unknown": skipped, "on_known_device": elsewhere})


@app.route("/api/discover/run", methods=["POST"])
def api_discover_run():
    """Run the configured scheduled-discovery sources now (TOPO_DISCOVERY_*)."""
    return jsonify({"status": "ok", "summary": discovery.run_once()})


@app.route("/api/discover/status", methods=["GET"])
def api_discover_status():
    return jsonify(discovery.status())


@app.route("/api/lldp/unknown", methods=["GET"])
def api_lldp_unknown():
    """LLDP neighbors advertising a management IP no known device owns."""
    return jsonify(lldp_crawl.unknown_neighbors(db.get_db()))


@app.route("/api/lldp/adopt", methods=["POST"])
def api_lldp_adopt():
    """Body: {"ip": "192.0.2.9", "hostname": "optional"}. Adds the neighbor as a
    device with polling off; enable it from its page once credentials are set."""
    data = request.get_json(force=True, silent=True) or {}
    ip = (data.get("ip") or "").strip()
    conn = db.get_db()
    device_id = lldp_crawl.adopt(conn, ip, (data.get("hostname") or "").strip(), "operator")
    if device_id is None:
        conn.rollback()
        return jsonify({"error": "not a usable IPv4 address, or it conflicts with an existing device"}), 400
    conn.commit()
    return jsonify({"status": "ok", "device_id": device_id}), 201


@app.route("/api/discover/confetti", methods=["POST"])
def api_discover_confetti():
    """Body: {"hub_url": "http://10.0.0.100"}. Imports confetti-traffic's node
    fleet as role='node' devices — see collectors/confetti.py."""
    data = request.get_json(force=True, silent=True) or {}
    hub_url = data.get("hub_url")
    if not hub_url:
        return jsonify({"error": "hub_url is required"}), 400

    conn = db.get_db()
    try:
        device_ids, conflicts = confetti.discover(conn, hub_url)
    except Exception as exc:
        return jsonify({"error": "confetti-traffic hub request failed: {}".format(exc)}), 502
    conn.commit()
    return jsonify({"status": "ok", "device_ids": device_ids, "conflicts": conflicts})


@app.route("/api/discover/traffic", methods=["POST"])
def api_discover_traffic():
    """Import the node fleet from the Confetti Traffic URL saved on the Settings page (no body)."""
    conn = db.get_db()
    try:
        device_ids, conflicts = discovery.import_traffic(conn)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception as exc:
        conn.rollback()
        return jsonify({"error": "confetti-traffic hub request failed: {}".format(exc)}), 502
    conn.commit()
    return jsonify({"status": "ok", "device_ids": device_ids, "conflicts": conflicts})


def traffic_import_state(conn):
    return {"url": db.get_setting(conn, "url_traffic") or "",
            "interval_min": discovery.traffic_interval_min(conn),
            "status": discovery.traffic_status()}


@app.route("/api/settings/traffic-import", methods=["GET"])
def api_get_traffic_import():
    return jsonify(traffic_import_state(db.get_db()))


@app.route("/api/settings/traffic-import", methods=["PUT"])
def api_put_traffic_import():
    """Body {"interval_min": 0 or 5..1440}. 0 = no automatic import. A bad value changes nothing."""
    data = request.get_json(force=True, silent=True)
    v = data.get("interval_min") if isinstance(data, dict) else None
    if isinstance(v, bool) or not isinstance(v, int) or not (v == 0 or 5 <= v <= 1440):
        return jsonify({"error": "interval_min must be 0 (off) or 5 to 1440 minutes"}), 400
    conn = db.get_db()
    db.set_setting(conn, discovery.TRAFFIC_INTERVAL_KEY, str(v))
    conn.commit()
    discovery.start()   # idempotent; starts the timer thread when the interval is now above 0
    return jsonify(traffic_import_state(conn))


@app.route("/api/events", methods=["GET"])
def api_events():
    """Change events from the poller (events.py), newest first.

    ?device_id=N, ?kind=, ?severity=info|warning|critical, ?hours=N (default
    168), ?limit=N (default 100, max = the Settings load limit, 1000 unless changed). Each row also carries type, change,
    item, before and after from events.describe().
    """
    args = request.args
    where = ["e.at >= datetime('now', ? || ' hours')"]
    try:
        hours = int(args.get("hours", "168"))
    except ValueError:
        hours = 168
    params = ["-{:d}".format(abs(hours))]
    for col, key in (("e.device_id", "device_id"), ("e.kind", "kind"), ("e.severity", "severity")):
        if args.get(key):
            where.append(col + " = ?")
            params.append(args[key])
    try:
        limit = max(1, min(int(args.get("limit", "100")), events_limit(db.get_db())))
    except ValueError:
        limit = 100
    rows = db.get_db().execute(
        """SELECT e.id, e.at, e.device_id, d.hostname, e.kind, e.severity, e.subject, e.detail,
                  e.est_at, e.est_source
           FROM events e LEFT JOIN devices d ON d.id = e.device_id
           WHERE {} ORDER BY e.id DESC LIMIT ?""".format(" AND ".join(where)),
        params + [limit],
    ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["at"] = db.iso(d["at"])
        d["est_at"] = db.iso(d["est_at"]) if d["est_at"] else None   # when it probably happened, from a device timer (constraint 58)
        d.update(events.describe(d["kind"], d["subject"], d["detail"], d["hostname"]))
        out.append(d)
    return jsonify(out)


# ---------------------------------------------------------------------------
# Syslog
#
# The receiver is syslog_server.py (started by serve.py); these routes only read what it stored.
# device_id is resolved here, at query time, against device_aliases and never stamped at insert, so
# a device added or re-addressed after a message arrived still correlates. Rows are text from
# anything that can reach UDP/514: rendered as text, never interpreted.
# ---------------------------------------------------------------------------

SYSLOG_MAX_LIMIT = 2000
SYSLOG_PULL_LIMIT = 500


def syslog_row(r, pulling):
    d = dict(r)
    d["received_at"] = db.iso(d["received_at"])
    if not pulling:
        d.pop("raw", None)
        d.pop("msg_hash", None)
    return d


@app.route("/api/syslog", methods=["GET"])
def api_syslog():
    """Stored syslog messages, newest first.

    ?minutes=N (default 60), or ?from=&to= for a pinned window (from/to win). Also ?host= (parsed
    hostname or source IP), ?severity=N, ?q= substring, ?limit=N, ?device_id=N.

    For another Confetti server pulling this one: ?after_id=N returns rows with id > N, oldest
    first, at most 500, each with raw and msg_hash, and ignores the time window. ?origin=local
    returns only messages this server received itself, so a pulled row is never passed on.
    """
    args = request.args
    where = []
    params = []

    after_id = None
    if args.get("after_id") not in (None, ""):
        try:
            after_id = max(0, int(args["after_id"]))
        except ValueError:
            return jsonify({"error": "after_id must be a number"}), 400
        where.append("s.id > ?")
        params.append(after_id)
    else:
        frm = db.sqlite_ts_arg(args.get("from"))
        to = db.sqlite_ts_arg(args.get("to"))
        if frm or to:
            if frm:
                where.append("s.received_at >= ?")
                params.append(frm)
            if to:
                where.append("s.received_at <= ?")
                params.append(to)
        else:
            try:
                minutes = int(args.get("minutes", "60"))
            except ValueError:
                minutes = 60
            where.append("s.received_at >= datetime('now', ? || ' minutes')")
            params.append("-{:d}".format(abs(minutes)))

    if args.get("origin"):
        where.append("s.origin = ?")
        params.append(args["origin"])

    host = args.get("host")
    if host:
        where.append("(s.host = ? OR s.source_ip = ?)")
        params.extend([host, host])

    device_id = args.get("device_id")
    if device_id:
        where.append("COALESCE(dia.device_id, dih.device_id) = ?")
        try:
            params.append(int(device_id))   # a text value never equals the integer id
        except ValueError:
            return jsonify({"error": "device_id must be a number"}), 400

    severity = args.get("severity")
    if severity not in (None, "", "all"):
        try:
            level = int(severity)
        except ValueError:
            level = None
        if level is not None:
            where.append("(s.severity <= ? OR s.severity IS NULL)")
            params.append(level)

    q = args.get("q")
    if q:
        where.append("(s.message LIKE ? ESCAPE '\\' OR s.mnemonic LIKE ? ESCAPE '\\' "
                     "OR s.raw LIKE ? ESCAPE '\\')")
        params.extend([db.like_arg(q)] * 3)

    cap = SYSLOG_PULL_LIMIT if after_id is not None else SYSLOG_MAX_LIMIT
    try:
        limit = int(args.get("limit", cap))
    except ValueError:
        limit = cap
    limit = max(1, min(limit, cap))

    sql = """SELECT s.id, s.received_at, s.source_ip, s.host, s.facility, s.severity,
                    s.mnemonic, s.device_time, s.message, s.origin, s.raw, s.msg_hash,
                    COALESCE(dia.device_id, dih.device_id) AS device_id
             FROM syslog s
             LEFT JOIN device_aliases dia ON dia.kind = 'mgmt_ip' AND dia.value = s.source_ip
             LEFT JOIN device_aliases dih ON dih.kind = 'hostname' AND dih.value = LOWER(s.host)"""
    if where:
        sql += " WHERE " + " AND ".join(where)
    if after_id is not None:
        sql += " ORDER BY s.id ASC LIMIT ?"      # a puller must never skip a row
    else:
        # id breaks ties: received_at has one-second resolution, and a flap can fit in one second.
        sql += " ORDER BY s.received_at DESC, s.id DESC LIMIT ?"
    params.append(limit)

    conn = db.get_db()
    rows = conn.execute(sql, params).fetchall()
    resp = jsonify([syslog_row(r, after_id is not None) for r in rows])
    # A server pulling from this one reads this to notice that this database was reset.
    resp.headers["X-Syslog-Max-Id"] = str(conn.execute("SELECT COALESCE(MAX(id), 0) FROM syslog").fetchone()[0])
    return resp


@app.route("/api/syslog/sources", methods=["GET"])
def api_syslog_sources():
    """Distinct senders with message counts, for the page's filter. Bounded to a window
    (?minutes=, default 1440) so it stays an indexed range."""
    try:
        minutes = abs(int(request.args.get("minutes", "1440")))
    except ValueError:
        minutes = 1440
    rows = db.get_db().execute(
        """SELECT COALESCE(NULLIF(host, ''), source_ip) AS name, COUNT(*) AS count
           FROM syslog WHERE received_at >= datetime('now', ? || ' minutes')
           GROUP BY name ORDER BY count DESC, name""",
        ("-{:d}".format(minutes),),
    ).fetchall()
    return jsonify([dict(r) for r in rows])


# ---------------------------------------------------------------------------
# Topology — built in topology.py, see its docstring for the ghost-node and
# draw-each-cable-once rules.
# ---------------------------------------------------------------------------

@app.route("/api/topology", methods=["GET"])
def api_topology():
    """?layer= limits the edges to one source or a comma list (lldp,bgp);
    default overlays every layer (topology.LAYERS) on the same device nodes."""
    return jsonify(topology.build(db.get_db(), request.args.get("layer")))


@app.route("/api/topology/snapshots", methods=["GET"])
def api_topology_snapshots():
    """Newest first: id, taken_at, node and link counts. ?limit= (default 100)."""
    limit = min(max(request.args.get("limit", 100, type=int), 1), 500)
    out = []
    for r in db.get_db().execute("SELECT id, taken_at, data FROM topology_snapshots ORDER BY id DESC LIMIT ?", (limit,)):
        d = json.loads(r["data"])
        out.append({"id": r["id"], "taken_at": db.iso(r["taken_at"]), "nodes": len(d["nodes"]), "edges": len(d["edges"])})
    return jsonify(out)


@app.route("/api/topology/snapshots/<int:snap_id>", methods=["GET"])
def api_topology_snapshot(snap_id):
    row = db.get_db().execute("SELECT taken_at, data FROM topology_snapshots WHERE id = ?", (snap_id,)).fetchone()
    if row is None:
        return jsonify({"error": "no such snapshot"}), 404
    data = json.loads(row["data"])
    data["taken_at"] = db.iso(row["taken_at"])
    return jsonify(data)


@app.route("/api/topology/positions", methods=["PUT"])
def api_topology_positions():
    """Body: {"positions": {"dev:5": {"x": 10, "y": -20}, ...}}. Saves where nodes sit on the page."""
    positions = (request.get_json(silent=True) or {}).get("positions")
    if not isinstance(positions, dict):
        return jsonify({"error": "positions must be an object"}), 400
    rows = []
    for node_id, p in positions.items():
        try:
            x, y = float(p["x"]), float(p["y"])
        except (TypeError, KeyError, ValueError):
            return jsonify({"error": "bad position for {}".format(node_id)}), 400
        if x != x or y != y or abs(x) == float("inf") or abs(y) == float("inf"):
            return jsonify({"error": "bad position for {}".format(node_id)}), 400
        rows.append((str(node_id)[:200], x, y, db.sqlite_now()))
    conn = db.get_db()
    conn.executemany(
        "INSERT INTO node_positions (node_id, x, y, updated_at) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(node_id) DO UPDATE SET x = excluded.x, y = excluded.y, updated_at = excluded.updated_at",
        rows)
    conn.commit()
    return jsonify({"status": "saved", "count": len(rows)})


@app.route("/api/topology/positions", methods=["DELETE"])
def api_topology_positions_clear():
    """Forget every saved position (the page's "Re-arrange")."""
    conn = db.get_db()
    conn.execute("DELETE FROM node_positions")
    conn.commit()
    return jsonify({"status": "cleared"})


DISPLAY_NAME_MAX = 64


def _map_name(name):
    """The stripped map name ("" = remove it), or None if it is not one line of at most DISPLAY_NAME_MAX characters."""
    if not isinstance(name, str) or len(name.strip()) > DISPLAY_NAME_MAX or not name.strip().isprintable():
        return None
    return name.strip()


BAD_NAME = "name must be one line of at most {} characters".format(DISPLAY_NAME_MAX)


@app.route("/api/devices/<int:device_id>/display-name", methods=["PUT"])
def api_device_display_name(device_id):
    """{name}: the name the topology map shows for this device; an empty name goes back to the hostname. One line of at
    most 64 characters. Only a label: the hostname, the device's identity and peer matching do not change."""
    name = _map_name((request.get_json(force=True, silent=True) or {}).get("name"))
    if name is None:
        return jsonify({"error": BAD_NAME}), 400
    conn = db.get_db()
    if not conn.execute("UPDATE devices SET display_name = ? WHERE id = ?", (name, device_id)).rowcount:
        return jsonify({"error": "not found"}), 404
    conn.commit()
    return jsonify({"status": "saved" if name else "removed", "name": name})


@app.route("/api/topology/links", methods=["PUT"])
def api_topology_link_put():
    """{target, device_id}: the unknown node `target` is that device; device_id null takes the link away again.
    It changes only what the map draws: nothing becomes an identity alias."""
    data = request.get_json(force=True, silent=True) or {}
    target, device_id = data.get("target"), data.get("device_id")
    if not isinstance(target, str) or not target.startswith("ghost:") or len(target) > 400:
        return jsonify({"error": "target must be the id of an unknown node (ghost:...)"}), 400
    conn = db.get_db()
    if device_id is None:
        conn.execute("DELETE FROM node_links WHERE node_id = ?", (target,))
    elif not isinstance(device_id, int) or not conn.execute("SELECT 1 FROM devices WHERE id = ?", (device_id,)).fetchone():
        return jsonify({"error": "device not found"}), 404
    else:
        conn.execute("INSERT OR REPLACE INTO node_links (node_id, device_id, updated_at) VALUES (?, ?, ?)",
                     (target, device_id, db.sqlite_now()))
    conn.commit()
    return jsonify({"status": "removed" if device_id is None else "linked"})


@app.route("/api/topology/names", methods=["PUT"])
def api_topology_name_put():
    """{target, name}: the map name of an unknown node ('ghost:...'); an empty name removes it. Same rules as a device's."""
    data = request.get_json(force=True, silent=True) or {}
    target, name = data.get("target"), _map_name(data.get("name"))
    if not isinstance(target, str) or not target.startswith("ghost:") or len(target) > 400:
        return jsonify({"error": "target must be the id of an unknown node (ghost:...)"}), 400
    if name is None:
        return jsonify({"error": BAD_NAME}), 400
    conn = db.get_db()
    if name:
        conn.execute("INSERT INTO node_names (node_id, name, updated_at) VALUES (?, ?, ?) "
                     "ON CONFLICT(node_id) DO UPDATE SET name = excluded.name, updated_at = excluded.updated_at",
                     (target, name, db.sqlite_now()))
    else:
        conn.execute("DELETE FROM node_names WHERE node_id = ?", (target,))
    conn.commit()
    return jsonify({"status": "saved" if name else "removed", "name": name})


NOTE_MAX = 2000


@app.route("/api/topology/notes", methods=["GET"])
def api_topology_notes():
    """Every map note: {target: {note, updated_at}}."""
    return jsonify({r["target"]: {"note": r["note"], "updated_at": db.iso(r["updated_at"])}
                    for r in db.get_db().execute("SELECT target, note, updated_at FROM map_notes")})


@app.route("/api/topology/notes", methods=["PUT"])
def api_topology_note_put():
    """{target, note}: set the note of one node or link; an empty note removes it. Plain text, at most 2000 characters."""
    data = request.get_json(force=True, silent=True) or {}
    target, note = data.get("target"), data.get("note", "")
    if not isinstance(target, str) or not target.strip() or len(target) > 400:
        return jsonify({"error": "target must be a node id or edge:<key>"}), 400
    if not isinstance(note, str) or len(note) > NOTE_MAX:
        return jsonify({"error": "note must be text of at most {} characters".format(NOTE_MAX)}), 400
    conn = db.get_db()
    if note.strip():
        conn.execute("INSERT INTO map_notes (target, note, updated_at) VALUES (?, ?, ?) "
                     "ON CONFLICT(target) DO UPDATE SET note = excluded.note, updated_at = excluded.updated_at",
                     (target, note.strip(), db.sqlite_now()))
    else:
        conn.execute("DELETE FROM map_notes WHERE target = ?", (target,))
    conn.commit()
    return jsonify({"status": "saved" if note.strip() else "removed"})


@app.route("/api/adjacencies", methods=["GET"])
def api_adjacencies():
    """BGP / OSPF sessions. ?device_id=N limits to one device. peer_device_id is
    the effective one: the poller's match, else a unique interface-IP match."""
    return jsonify(topology.adjacencies(db.get_db(), request.args.get("device_id")))


@app.route("/api/lldp-neighbors", methods=["GET"])
def api_lldp_neighbors():
    """LLDP neighbors. ?device_id=N limits to one device."""
    return jsonify(topology.lldp_neighbors(db.get_db(), request.args.get("device_id")))


# ---------------------------------------------------------------------------
# Startup
# ---------------------------------------------------------------------------

db.init_db()
