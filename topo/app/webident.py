"""A guess at what an unidentified device is, from the web page it shows (constraint 65).

Only GET http://ip/ and https://ip/: no login, no credentials, no form, redirects only to the same address. The page is
untrusted text: it is matched against web_fingerprints.RULES and only its title (cut) is kept. The guess may fill `vendor`
and `role` where they are "unknown"; it never sets `platform`, so nothing starts polling or logging in.
"""

import ipaddress
import json
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urljoin, urlsplit

import requests
import urllib3

from . import config, db, poller
from .web_fingerprints import RULES

TIMEOUT_S = 5
MAX_BYTES = 200_000
MAX_HOPS = 3
TICK_S = 30
FILLABLE = ("vendor", "role")

_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)
_REFRESH_RE = re.compile(r"""<meta[^>]+http-equiv=["']?refresh["']?[^>]*content=["']\s*\d+\s*;\s*url=['"]?([^"'>]+)""", re.I)
_NOSCRIPT_RE = re.compile(r"<noscript\b.*?</noscript>", re.I | re.S)

_start_lock = threading.Lock()
_thread = None


def _get(session, url):
    """(status, headers, body) with the body cut at MAX_BYTES and the whole read at about TIMEOUT_S."""
    r = session.get(url, timeout=TIMEOUT_S, verify=False, allow_redirects=False, stream=True)
    try:
        body, deadline = b"", time.monotonic() + TIMEOUT_S
        for chunk in r.iter_content(8192):
            body += chunk
            if len(body) >= MAX_BYTES or time.monotonic() > deadline:
                break
        return r.status_code, r.headers, body[:MAX_BYTES].decode("utf-8", "replace")
    finally:
        r.close()


def fetch(ip):
    """Every page the device shows on port 80 and 443, redirects to itself included. [] = nothing answered."""
    address = ipaddress.ip_address(ip)   # ValueError for anything that is not a plain IP
    host = "[{}]".format(ip) if address.version == 6 else ip
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)   # management pages are self-signed
    session = requests.Session()
    session.trust_env = False   # never through a proxy from the environment
    pages = []
    for scheme in ("http", "https"):
        url = "{}://{}/".format(scheme, host)
        for _ in range(MAX_HOPS + 1):
            try:
                status, headers, body = _get(session, url)
            except (requests.RequestException, urllib3.exceptions.HTTPError, OSError):
                break
            title = _TITLE_RE.search(body)
            pages.append({"url": url, "status": status, "title": " ".join(title.group(1).split())[:100] if title else "",
                          "server": headers.get("Server", ""), "body": body,
                          "realm": (re.findall(r'realm="([^"]*)"', headers.get("WWW-Authenticate", "")) or [""])[0]})
            refresh = _REFRESH_RE.search(_NOSCRIPT_RE.sub("", body))
            target = headers.get("Location") if 300 <= status < 400 else (refresh.group(1) if refresh else None)
            if not target:
                break
            url = urljoin(url, target.strip())
            if urlsplit(url).scheme not in ("http", "https") or urlsplit(url).hostname != str(ip).lower():
                break   # never follow a device off to another host
    return pages


def match(pages):
    """(rule, page) of the first rule one of the pages meets, else (None, None)."""
    for rule in RULES:
        for page in pages:
            if all(re.search(rx, page.get(field, ""), re.I) for field, rx in rule["match"].items()):
                return rule, page
    return None, None


def load(text):
    """The stored devices.web_guess as a dict ({} when empty or unreadable)."""
    try:
        return json.loads(text) if text else {}
    except ValueError:
        return {}


def guess_of(device):
    """The stored guess for the API and the pages, or None. "filled" keeps only the fields that still hold the guess."""
    guess = load(device.get("web_guess"))
    if not guess:
        return None
    guess["filled"] = [f for f in guess.get("filled", ()) if device.get(f) == guess.get(f)]
    return guess


def identify(conn, device_id, fetcher=fetch):
    """Read the device's page and store the guess. Commits. Returns the stored dict, or None for a device with no IP."""
    row = conn.execute("SELECT mgmt_ip FROM devices WHERE id = ?", (device_id,)).fetchone()
    try:
        ipaddress.ip_address((row["mgmt_ip"] if row else "") or "")
    except ValueError:
        return None
    pages = fetcher(row["mgmt_ip"])   # no transaction is open while the network is slow

    row = conn.execute("SELECT vendor, role, web_guess FROM devices WHERE id = ?", (device_id,)).fetchone()
    old = load(row["web_guess"])
    now = db.iso(db.sqlite_now())
    updates = {}
    if not pages:   # keep what an earlier answer said
        guess = dict(old, checked_at=now, no_answer=True)
    else:
        rule, page = match(pages)
        shown = page or next((p for p in pages if p["title"]), pages[0])
        # A value an earlier guess filled, and nobody changed since, is taken back before the new guess is applied.
        current = {f: ("unknown" if f in old.get("filled", ()) and row[f] == old.get(f) else row[f]) for f in FILLABLE}
        guess = {"checked_at": now, "url": shown["url"], "title": shown["title"], "product": rule and rule["product"],
                 "filled": []}
        for field in FILLABLE:
            value = current[field]
            if rule:
                guess[field] = rule[field]
                if value == "unknown":
                    value = rule[field]
                    guess["filled"].append(field)
            if value != row[field]:
                updates[field] = value
    updates["web_guess"] = json.dumps(guess)
    conn.execute("UPDATE devices SET {} WHERE id = :id".format(", ".join("{0} = :{0}".format(k) for k in updates)),
                 dict(updates, id=device_id))
    conn.commit()
    return guess


def due(conn):
    """Ids of the devices to look at now: not identified (platform unknown, or never a good poll and failing), not asked
    within TOPO_WEB_IDENT_RECHECK_H, and only while polling is Continuous (constraint 59)."""
    mode = poller.get_mode(conn)["mode"]
    conn.commit()   # get_mode may have ended a fixed pause
    if mode != "continuous":
        return []
    before = db.iso(conn.execute("SELECT datetime('now', ?)",
                                 ("-{} hours".format(config.WEB_IDENT_RECHECK_H),)).fetchone()[0])
    rows = conn.execute("SELECT id, web_guess FROM devices WHERE enabled = 1 AND role != 'node' AND COALESCE(mgmt_ip, '') != '' "
                        "AND (platform = 'unknown' OR (last_poll_ok IS NULL AND fail_count > 0))").fetchall()
    return [r["id"] for r in rows if load(r["web_guess"]).get("checked_at", "") <= before]


def _one(device_id):
    conn = db.connect()
    try:
        identify(conn, device_id)
    except Exception as exc:   # one odd page must not stop the others
        print("webident: device {}: {}".format(device_id, exc))
    finally:
        conn.close()


def _loop():
    with ThreadPoolExecutor(max_workers=4) as pool:
        while True:
            try:
                conn = db.connect()
                try:
                    ids = due(conn)
                finally:
                    conn.close()
                list(pool.map(_one, ids))
            except Exception as exc:
                print("webident: {}".format(exc))
            time.sleep(TICK_S)


def start():
    """Start the background thread once; does nothing when TOPO_WEB_IDENT_ENABLED is off."""
    global _thread
    with _start_lock:
        if config.WEB_IDENT_ENABLED and _thread is None:
            _thread = threading.Thread(target=_loop, name="webident", daemon=True)
            _thread.start()
