"""Database helpers shared by app.py, poller.py, reach.py and identity.py.

Split out of app.py because several non-Flask modules (the poller thread,
the ICMP checker, identity resolution) need a connection without importing
Flask machinery.
"""

import sqlite3
from datetime import datetime, timezone

from flask import g

from . import config
from . import syslog_core


def get_db():
    """Get a database connection for the current Flask request."""
    if "db" not in g:
        g.db = connect()
    return g.db


def connect():
    """Open a new connection with the pragmas every writer must set.

    busy_timeout first: journal_mode itself can contend with another writer,
    so setting the timeout after it would leave that one statement
    unprotected. See config.BUSY_TIMEOUT_MS — this file has several writers
    (Flask, the poller's thread pool, the ICMP checker, the discovery timer).
    """
    db = sqlite3.connect(config.DB_PATH)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA busy_timeout={:d}".format(config.BUSY_TIMEOUT_MS))
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA foreign_keys=ON")
    return db


def close_db(exc=None):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_db():
    """Create tables if they don't exist. Safe to call on every startup."""
    db = connect()
    db.executescript("""
        CREATE TABLE IF NOT EXISTS devices (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            key             TEXT NOT NULL UNIQUE,
            hostname        TEXT NOT NULL,
            mgmt_ip         TEXT,
            vendor          TEXT NOT NULL DEFAULT 'cisco',
            platform        TEXT NOT NULL DEFAULT 'cisco_ios',
            model           TEXT,
            serial          TEXT,
            os_version      TEXT,
            role            TEXT NOT NULL DEFAULT 'router',
            site            TEXT NOT NULL DEFAULT '',
            enabled         INTEGER NOT NULL DEFAULT 1,
            poll_interval_s INTEGER NOT NULL DEFAULT 300,
            next_poll_at    TEXT NOT NULL DEFAULT '',
            poll_state      TEXT NOT NULL DEFAULT 'idle',
            fail_count      INTEGER NOT NULL DEFAULT 0,
            first_seen      TEXT NOT NULL,
            last_seen       TEXT NOT NULL,
            last_poll_ok    TEXT,
            reachable       INTEGER,
            last_ping_at    TEXT,
            ping_fail       INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS idx_devices_next_poll ON devices(enabled, poll_state, next_poll_at);

        -- Every identifier ever observed for a device, across every ingest
        -- path. This is what lets identity.py recognise "the same box" seen
        -- twice under two different names. See identity.py for the merge rule.
        CREATE TABLE IF NOT EXISTS device_aliases (
            device_id  INTEGER NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
            kind       TEXT NOT NULL,
            value      TEXT NOT NULL,
            first_seen TEXT NOT NULL,
            PRIMARY KEY (kind, value)
        );
        CREATE INDEX IF NOT EXISTS idx_aliases_device ON device_aliases(device_id);

        -- Which ingest path(s) have seen this device. Many rows per device —
        -- a device found by both a subnet sweep and a seed file is one devices
        -- row with two device_sources rows.
        CREATE TABLE IF NOT EXISTS device_sources (
            device_id  INTEGER NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
            source     TEXT NOT NULL,
            ref        TEXT NOT NULL DEFAULT '',
            first_seen TEXT NOT NULL,
            last_seen  TEXT NOT NULL,
            PRIMARY KEY (device_id, source, ref)
        );

        -- Written when an ingest path's identifiers match more than one
        -- existing device. Ambiguity is never auto-resolved — see
        -- identity.py. An operator resolves these from /conflicts.
        CREATE TABLE IF NOT EXISTS merge_conflicts (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            seen_at     TEXT NOT NULL,
            source      TEXT NOT NULL,
            candidate   TEXT NOT NULL,
            device_ids  TEXT NOT NULL,
            detail      TEXT,
            resolved    INTEGER NOT NULL DEFAULT 0
        );

        -- Per-device override of the environment's default credentials.
        -- Plaintext in v1 — topo.db must be 0600.
        CREATE TABLE IF NOT EXISTS credentials (
            device_id      INTEGER PRIMARY KEY REFERENCES devices(id) ON DELETE CASCADE,
            username       TEXT,
            password       TEXT,
            enable_secret  TEXT,
            updated_at     TEXT NOT NULL
        );

        -- Server-wide settings set from the UI (default SSH credentials). Plaintext in v1,
        -- same as credentials. Sits between a device's own row and the TOPO_SSH_* env.
        CREATE TABLE IF NOT EXISTS settings (
            key         TEXT PRIMARY KEY,
            value       TEXT,
            updated_at  TEXT NOT NULL
        );

        -- What each device reports about its own interfaces. The topology
        -- uses the addresses to resolve a BGP/OSPF peer IP to a device.
        CREATE TABLE IF NOT EXISTS interfaces (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            device_id     INTEGER NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
            name          TEXT NOT NULL,
            description   TEXT NOT NULL DEFAULT '',
            ip            TEXT,
            prefix_len    INTEGER,
            network       TEXT,
            vrf           TEXT NOT NULL DEFAULT 'default',
            admin_status  TEXT,
            oper_status   TEXT,
            speed         TEXT,
            duplex        TEXT,
            mtu           INTEGER,
            last_seen     TEXT NOT NULL,
            UNIQUE(device_id, name)
        );
        CREATE INDEX IF NOT EXISTS idx_if_ip ON interfaces(ip);

        CREATE TABLE IF NOT EXISTS lldp_neighbors (
            id               INTEGER PRIMARY KEY AUTOINCREMENT,
            device_id        INTEGER NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
            local_if         TEXT NOT NULL,
            remote_chassis   TEXT,
            remote_sysname   TEXT,
            remote_port      TEXT,
            remote_mgmt_ip   TEXT,
            remote_device_id INTEGER,
            remote_descr     TEXT,
            remote_port_descr TEXT,
            last_seen        TEXT NOT NULL,
            UNIQUE(device_id, local_if, remote_port)
        );

        CREATE TABLE IF NOT EXISTS adjacencies (
            id             INTEGER PRIMARY KEY AUTOINCREMENT,
            device_id      INTEGER NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
            proto          TEXT NOT NULL,
            peer_ip        TEXT NOT NULL,
            peer_device_id INTEGER,
            remote_as      INTEGER,
            local_as       INTEGER,
            area           TEXT,
            state          TEXT NOT NULL,
            uptime         TEXT,
            prefixes       INTEGER,
            local_if       TEXT,
            last_seen      TEXT NOT NULL,
            UNIQUE(device_id, proto, peer_ip)
        );
        CREATE INDEX IF NOT EXISTS idx_adj_state ON adjacencies(state);

        -- One row per change of a BGP peer seen by a poll (flap.py); aged out, only the flap window matters.
        CREATE TABLE IF NOT EXISTS bgp_changes (
            id        INTEGER PRIMARY KEY AUTOINCREMENT,
            device_id INTEGER NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
            peer_ip   TEXT NOT NULL,
            at        TEXT NOT NULL,
            kind      TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_bgp_changes ON bgp_changes(device_id, peer_ip, at);

        -- Append-only, age-pruned like confetti-traffic's results table. One row
        -- per poll task (version/interfaces/lldp/bgp/ospf), not per device —
        -- a device's LLDP task failing must not hide that its interfaces task
        -- just succeeded.
        CREATE TABLE IF NOT EXISTS poll_history (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            device_id    INTEGER NOT NULL,
            transport    TEXT NOT NULL,
            task         TEXT NOT NULL,
            ok           INTEGER NOT NULL,
            duration_ms  INTEGER,
            error        TEXT,
            output       TEXT,
            started_at   TEXT NOT NULL,
            received_at  TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_poll_received ON poll_history(received_at);
        CREATE INDEX IF NOT EXISTS idx_poll_device ON poll_history(device_id, task);

        -- The latest result of each task of a device (poll_history is pruned and keeps every poll).
        -- state: ok | failed | unsupported. at = when the device was last asked.
        CREATE TABLE IF NOT EXISTS task_status (
            device_id   INTEGER NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
            task        TEXT NOT NULL,
            state       TEXT NOT NULL,
            error       TEXT NOT NULL DEFAULT '',
            at          TEXT NOT NULL,
            last_ok_at  TEXT NOT NULL DEFAULT '',
            PRIMARY KEY (device_id, task)
        );

        -- State changes seen by the poller (see events.py). Age-pruned.
        CREATE TABLE IF NOT EXISTS events (
            id        INTEGER PRIMARY KEY AUTOINCREMENT,
            at        TEXT NOT NULL,
            device_id INTEGER REFERENCES devices(id) ON DELETE CASCADE,
            kind      TEXT NOT NULL,
            severity  TEXT NOT NULL,
            subject   TEXT NOT NULL,
            detail    TEXT NOT NULL DEFAULT ''
        );
        CREATE INDEX IF NOT EXISTS idx_events_at ON events(at);
        CREATE INDEX IF NOT EXISTS idx_events_device ON events(device_id, at);

        -- A device's IPv4 routing table. kind is 'rib' or 'fib'; one row per next hop (ECMP).
        -- Text columns use '' not NULL so the UNIQUE key works.
        CREATE TABLE IF NOT EXISTS routes (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            device_id  INTEGER NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
            vrf        TEXT NOT NULL DEFAULT 'default',
            kind       TEXT NOT NULL DEFAULT 'rib',
            prefix     TEXT NOT NULL,
            protocol   TEXT NOT NULL DEFAULT '',
            next_hop   TEXT NOT NULL DEFAULT '',
            interface  TEXT NOT NULL DEFAULT '',
            distance   INTEGER,
            metric     INTEGER,
            age        TEXT,
            flags      TEXT,
            last_seen  TEXT NOT NULL,
            UNIQUE(device_id, vrf, kind, prefix, next_hop, interface)
        );
        CREATE INDEX IF NOT EXISTS idx_routes_device ON routes(device_id, vrf, kind);

        -- A switch's VLANs (show vlan brief). ports is the device's own text, e.g. 'Gi0/1, Gi0/2'.
        CREATE TABLE IF NOT EXISTS vlans (
            device_id  INTEGER NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
            vlan_id    INTEGER NOT NULL,
            name       TEXT NOT NULL DEFAULT '',
            status     TEXT NOT NULL DEFAULT '',
            ports      TEXT NOT NULL DEFAULT '',
            last_seen  TEXT NOT NULL,
            PRIMARY KEY (device_id, vlan_id)
        );

        -- A switch's trunk ports (show interfaces trunk). allowed / active are the device's own VLAN lists, e.g. '1,10-12'.
        CREATE TABLE IF NOT EXISTS trunks (
            device_id     INTEGER NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
            port          TEXT NOT NULL,
            mode          TEXT NOT NULL DEFAULT '',
            encapsulation TEXT NOT NULL DEFAULT '',
            status        TEXT NOT NULL DEFAULT '',
            native_vlan   INTEGER,
            allowed       TEXT NOT NULL DEFAULT '',
            active        TEXT NOT NULL DEFAULT '',
            last_seen     TEXT NOT NULL,
            PRIMARY KEY (device_id, port)
        );

        -- A switch's spanning-tree summary (show spanning-tree summary): one row per switch.
        CREATE TABLE IF NOT EXISTS stp (
            device_id      INTEGER PRIMARY KEY REFERENCES devices(id) ON DELETE CASCADE,
            mode           TEXT NOT NULL DEFAULT '',
            root_for       TEXT NOT NULL DEFAULT '',
            blocking_vlans TEXT NOT NULL DEFAULT '',
            instances      INTEGER NOT NULL DEFAULT 0,
            last_seen      TEXT NOT NULL
        );

        -- IPsec VPN tunnels (the vpn task), one row per tunnel and peer. status is up / down; state is the
        -- device's own word (UP-ACTIVE, active ...). The peer's device is not stored: it is looked up when asked.
        CREATE TABLE IF NOT EXISTS vpn_tunnels (
            device_id   INTEGER NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
            name        TEXT NOT NULL,
            peer_ip     TEXT NOT NULL,
            interface   TEXT NOT NULL DEFAULT '',
            local_ip    TEXT NOT NULL DEFAULT '',
            vrf         TEXT NOT NULL DEFAULT '',
            ike_version TEXT NOT NULL DEFAULT '',
            ike_state   TEXT NOT NULL DEFAULT '',
            ipsec_state TEXT NOT NULL DEFAULT '',
            status      TEXT NOT NULL DEFAULT '',
            state       TEXT NOT NULL DEFAULT '',
            encryption  TEXT NOT NULL DEFAULT '',
            selectors   TEXT NOT NULL DEFAULT '',
            packets_in  INTEGER,
            packets_out INTEGER,
            bytes_in    INTEGER,
            bytes_out   INTEGER,
            uptime      TEXT NOT NULL DEFAULT '',
            last_seen   TEXT NOT NULL,
            UNIQUE (device_id, name, peer_ip)
        );

        -- Whole-map snapshots (history.py), one per change of shape. data is the /api/topology answer.
        CREATE TABLE IF NOT EXISTS topology_snapshots (
            id       INTEGER PRIMARY KEY AUTOINCREMENT,
            taken_at TEXT NOT NULL,
            shape    TEXT NOT NULL,
            data     TEXT NOT NULL
        );

        -- Learned MAC addresses on a switch (show mac address-table, dynamic entries only).
        CREATE TABLE IF NOT EXISTS mac_table (
            device_id INTEGER NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
            vlan      TEXT NOT NULL,
            mac       TEXT NOT NULL,
            port      TEXT NOT NULL DEFAULT '',
            last_seen TEXT NOT NULL,
            PRIMARY KEY (device_id, vlan, mac)
        );

        -- Where each node sits on the topology page, shared by every viewer.
        -- node_id is the graph id ('dev:5', 'ghost:lldp:sw1'), not a devices FK.
        CREATE TABLE IF NOT EXISTS node_positions (
            node_id    TEXT PRIMARY KEY,
            x          REAL NOT NULL,
            y          REAL NOT NULL,
            updated_at TEXT NOT NULL
        );

        -- An operator's note on a map node or link (circuit ID, provider, ticket), shown on its card and in the JSON
        -- export. target is the graph id of a node ('dev:5', 'ghost:peer:10.0.0.1') or 'edge:' + the page's edge key
        -- (from|to|layer|label). Free text from the operator; never an identity.
        CREATE TABLE IF NOT EXISTS map_notes (
            target     TEXT PRIMARY KEY,
            note       TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        -- The operator's name for an unknown node of the topology map (node_id 'ghost:...'), which has no devices row to hold
        -- display_name. A label only; never an identity.
        CREATE TABLE IF NOT EXISTS node_names (
            node_id    TEXT PRIMARY KEY,
            name       TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        -- The operator's "this unknown node is that device" (node_id 'ghost:...'). Map only; never an identity alias.
        CREATE TABLE IF NOT EXISTS node_links (
            node_id    TEXT PRIMARY KEY,
            device_id  INTEGER NOT NULL,
            updated_at TEXT NOT NULL
        );

        -- Syslog from devices (same table and parser as confetti-traffic;
        -- see syslog_core.py). The origin, origin_id and msg_hash columns and their indexes
        -- are added by syslog_core.migrate() below.
        CREATE TABLE IF NOT EXISTS syslog (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            received_at TEXT NOT NULL,
            source_ip   TEXT NOT NULL,
            host        TEXT,
            facility    INTEGER,
            severity    INTEGER,
            mnemonic    TEXT,
            device_time TEXT,
            message     TEXT,
            raw         TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_syslog_received ON syslog(received_at);
        CREATE INDEX IF NOT EXISTS idx_syslog_host ON syslog(host);
        CREATE INDEX IF NOT EXISTS idx_syslog_source_ip ON syslog(source_ip);

        -- IPAM findings, config templates, running-config
        -- backups and interface error history.
        -- Rebuilt wholesale by each POST /api/ipam/analyze run.
        CREATE TABLE IF NOT EXISTS ipam_findings (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            checked_at TEXT NOT NULL,
            kind       TEXT NOT NULL,
            a          TEXT NOT NULL,
            b          TEXT,
            detail     TEXT
        );

        CREATE TABLE IF NOT EXISTS templates (
            name       TEXT PRIMARY KEY,
            body       TEXT NOT NULL,
            note       TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL,
            version    INTEGER NOT NULL DEFAULT 1
        );
        -- Append-only: a bad edit must be recoverable.
        CREATE TABLE IF NOT EXISTS template_versions (
            id       INTEGER PRIMARY KEY AUTOINCREMENT,
            name     TEXT NOT NULL,
            version  INTEGER NOT NULL,
            body     TEXT NOT NULL,
            saved_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_template_versions_name ON template_versions(name);

        -- Operator-set values a template needs that polled facts cannot give.
        CREATE TABLE IF NOT EXISTS template_vars (
            device_id INTEGER NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
            key       TEXT NOT NULL,
            value     TEXT NOT NULL,
            PRIMARY KEY (device_id, key)
        );

        -- Running-config backups: one row per distinct config, not per poll.
        -- The body is stored raw (it is the backup); the API masks secrets.
        CREATE TABLE IF NOT EXISTS config_versions (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            device_id   INTEGER NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
            sha256      TEXT NOT NULL,
            body        TEXT NOT NULL,
            captured_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_config_device ON config_versions(device_id, id);

        -- Error-counter history per interface: a row when the counters change, plus an hourly heartbeat. Age-pruned.
        CREATE TABLE IF NOT EXISTS interface_stats (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            device_id    INTEGER NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
            name         TEXT NOT NULL,
            at           TEXT NOT NULL,
            input_errors INTEGER,
            crc_errors   INTEGER,
            in_bytes     INTEGER,
            out_bytes    INTEGER
        );
        CREATE INDEX IF NOT EXISTS idx_ifstats ON interface_stats(device_id, name, id);
        CREATE INDEX IF NOT EXISTS idx_ifstats_at ON interface_stats(at);
    """)
    syslog_core.migrate(db)
    # CREATE TABLE IF NOT EXISTS never adds a column to a table that exists already.
    if "remote_descr" not in [r[1] for r in db.execute("PRAGMA table_info(lldp_neighbors)")]:
        db.execute("ALTER TABLE lldp_neighbors ADD COLUMN remote_descr TEXT")
    if "remote_port_descr" not in [r[1] for r in db.execute("PRAGMA table_info(lldp_neighbors)")]:
        db.execute("ALTER TABLE lldp_neighbors ADD COLUMN remote_port_descr TEXT")
    if "local_as" not in [r[1] for r in db.execute("PRAGMA table_info(adjacencies)")]:
        db.execute("ALTER TABLE adjacencies ADD COLUMN local_as INTEGER")
    if "flapping" not in [r[1] for r in db.execute("PRAGMA table_info(adjacencies)")]:
        db.execute("ALTER TABLE adjacencies ADD COLUMN flapping INTEGER NOT NULL DEFAULT 0")
    if "mac" not in [r[1] for r in db.execute("PRAGMA table_info(interfaces)")]:
        db.execute("ALTER TABLE interfaces ADD COLUMN mac TEXT")
    if "mgmt_mac" not in [r[1] for r in db.execute("PRAGMA table_info(devices)")]:
        db.execute("ALTER TABLE devices ADD COLUMN mgmt_mac TEXT")
    # Set by syslog_trigger when a device's syslog says the topology changed: poll it early.
    if "poll_requested_at" not in [r[1] for r in db.execute("PRAGMA table_info(devices)")]:
        db.execute("ALTER TABLE devices ADD COLUMN poll_requested_at TEXT NOT NULL DEFAULT ''")
    # Columns for templates, drift, SNMP and error history.
    if "template_name" not in [r[1] for r in db.execute("PRAGMA table_info(devices)")]:
        db.execute("ALTER TABLE devices ADD COLUMN template_name TEXT REFERENCES templates(name) ON DELETE SET NULL")
    # Why the last poll failed (pollerr.py); empty after a good poll.
    if "last_poll_error" not in [r[1] for r in db.execute("PRAGMA table_info(devices)")]:
        db.execute("ALTER TABLE devices ADD COLUMN last_poll_error TEXT NOT NULL DEFAULT ''")
    # What the hub says about a Confetti Traffic node: clock state, update state (collectors/hub.py).
    if "hub_info" not in [r[1] for r in db.execute("PRAGMA table_info(devices)")]:
        db.execute("ALTER TABLE devices ADD COLUMN hub_info TEXT NOT NULL DEFAULT ''")
    if "web_guess" not in [r[1] for r in db.execute("PRAGMA table_info(devices)")]:   # JSON, webident.py
        db.execute("ALTER TABLE devices ADD COLUMN web_guess TEXT NOT NULL DEFAULT ''")
    if "drift_status" not in [r[1] for r in db.execute("PRAGMA table_info(devices)")]:
        db.execute("ALTER TABLE devices ADD COLUMN drift_status TEXT")
    if "snmp_community" not in [r[1] for r in db.execute("PRAGMA table_info(credentials)")]:
        db.execute("ALTER TABLE credentials ADD COLUMN snmp_community TEXT")
    if "snmp_version" not in [r[1] for r in db.execute("PRAGMA table_info(credentials)")]:
        db.execute("ALTER TABLE credentials ADD COLUMN snmp_version TEXT NOT NULL DEFAULT '2c'")
    if "input_errors" not in [r[1] for r in db.execute("PRAGMA table_info(interfaces)")]:
        db.execute("ALTER TABLE interfaces ADD COLUMN input_errors INTEGER")
    if "crc_errors" not in [r[1] for r in db.execute("PRAGMA table_info(interfaces)")]:
        db.execute("ALTER TABLE interfaces ADD COLUMN crc_errors INTEGER")
    # Traffic: the device's own load average on each interface, and byte counters per sample (rates between samples).
    have = [r[1] for r in db.execute("PRAGMA table_info(interfaces)")]
    for col in ("in_bps", "out_bps"):
        if col not in have:
            db.execute("ALTER TABLE interfaces ADD COLUMN {} INTEGER".format(col))
    have = [r[1] for r in db.execute("PRAGMA table_info(interface_stats)")]
    for col in ("in_bytes", "out_bytes"):
        if col not in have:
            db.execute("ALTER TABLE interface_stats ADD COLUMN {} INTEGER".format(col))
    # The name a device is shown with on the topology map (operator's choice; '' = its hostname). Never an identity.
    if "display_name" not in [r[1] for r in db.execute("PRAGMA table_info(devices)")]:
        db.execute("ALTER TABLE devices ADD COLUMN display_name TEXT NOT NULL DEFAULT ''")
    # An estimate of when a change really happened, from a device timer (events.est_from_age); `at` stays the poll time.
    have = [r[1] for r in db.execute("PRAGMA table_info(events)")]
    if "est_at" not in have:
        db.execute("ALTER TABLE events ADD COLUMN est_at TEXT")
    if "est_source" not in have:
        db.execute("ALTER TABLE events ADD COLUMN est_source TEXT NOT NULL DEFAULT ''")
    # 0 = the operator's hostname (or none wanted): a poll never changes it.
    if "hostname_auto" not in [r[1] for r in db.execute("PRAGMA table_info(devices)")]:
        db.execute("ALTER TABLE devices ADD COLUMN hostname_auto INTEGER NOT NULL DEFAULT 1")
    # 1 = ask over SNMP too; SNMP fills only what the platform's own collector did not answer.
    if "also_snmp" not in [r[1] for r in db.execute("PRAGMA table_info(devices)")]:
        db.execute("ALTER TABLE devices ADD COLUMN also_snmp INTEGER NOT NULL DEFAULT 0")
    # Which collector read the counters (cli or snmp: their counters differ), and SNMP's last reading for the rate.
    if "counter_base" not in [r[1] for r in db.execute("PRAGMA table_info(interfaces)")]:
        db.execute("ALTER TABLE interfaces ADD COLUMN counter_base TEXT")
    if "src" not in [r[1] for r in db.execute("PRAGMA table_info(interface_stats)")]:
        db.execute("ALTER TABLE interface_stats ADD COLUMN src TEXT NOT NULL DEFAULT 'cli'")
    db.execute("CREATE INDEX IF NOT EXISTS idx_if_network ON interfaces(network)")
    db.commit()
    db.close()


def get_setting(conn, key):
    """A value from the settings table, or None."""
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return row[0] if row else None


def set_setting(conn, key, value):
    """Upsert one settings row. The caller commits."""
    conn.execute(
        "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
        (key, value, sqlite_now()))


def sqlite_now():
    """UTC timestamp in SQLite's own comparable format: 'YYYY-MM-DD HH:MM:SS'.

    Everything that leaves a device or another system arrives in ISO-8601 or
    some other shape. Comparing that against datetime('now', ...) is a string
    comparison in which 'T' (0x54) sorts above ' ' (0x20), so any same-day
    row would pass any window. Every table here stamps its own timestamps in
    this format instead, and filters on that. See confetti-traffic CLAUDE.md
    constraints 2 and 18 — this bug bit them twice.
    """
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def iso(sqlite_ts):
    """Render a stored 'YYYY-MM-DD HH:MM:SS' UTC value as ISO-8601 with Z.

    Browsers parse a space-separated timestamp as *local* time, which would
    skew every "how long ago" display by the viewer's UTC offset.
    """
    return sqlite_ts.replace(" ", "T") + "Z" if sqlite_ts else sqlite_ts


def sqlite_ts_arg(value):
    """Normalise an ISO-8601 or SQLite timestamp argument for comparison.

    Accepts either shape a caller might hand in (including our own iso()
    output coming back from a drill-down link) and normalises inward, rather
    than string-comparing mixed formats — the same trap sqlite_now() exists
    to avoid. Returns None for anything that isn't a timestamp, so the caller
    drops the bound rather than comparing against garbage.
    """
    if not value:
        return None
    v = value.strip()
    if v.endswith("Z"):
        v = v[:-1]
    try:
        parsed = datetime.fromisoformat(v.replace(" ", "T"))
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed.strftime("%Y-%m-%d %H:%M:%S")


def like_arg(value):
    r"""Wrap a substring search for LIKE, escaping its wildcards.

    Without this a search for "100%" or "GigabitEthernet0_1" silently
    matches far more than the caller typed.
    """
    escaped = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return "%{}%".format(escaped)
