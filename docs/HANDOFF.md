# confetti-topo — handoff

## Readable map, link types per device, LLDP Partial (2026-12-14)

- Hierarchical spreads into the window, AS titles sit over links, icon Size list, Ctrl+F, link types per device,
  LLDP Partial, Device ID on the card (constraints 72, 73; R90, R91). Checked by a browser sweep on the production map
  (tree layouts only) and the mock lab. Left: in Free, a never-arranged map can still have AS boxes over each other,
  and places saved at Medium can touch with Large icons (Re-arrange or drag).

## Add an unknown node as a device, tighter toolbar (2026-12-14)

- Topology: right-click an unknown node, or its card, "Add as managed device..." (constraint 71, R89). Verified in a
  browser on the mock lab (all four map layouts; Standard, Retro 95, Terminal; History) and on real hardware: a BGP
  peer (IOS 15.4) added from the map was polled with no failed task. Compare was not tried in the browser.
- Toolbar: the Look group stays on one row at 1280 and 1366 px; "Hierarchical (left to right)" is now "Left to right",
  "Bundle site links" is "Bundle sites".

## SNMP data, link traffic and combined-link tags (2026-12-14)

Constraints 69 and 70, checks R87 and R88 (R71 extended, shown red without its change; R87 and R88 were not). New columns
`interfaces.counter_base`, `interface_stats.src` (added in place).

Changed: SNMP collects serial, model, interface MAC, byte counters, speed, duplex, CRC and LLDP; a Traffic toggle on the
map; combined lines are tagged per kind of link; tags and rates grow when zoomed out.

Real hardware (a copy of the dev database, lab devices): SNMP serial, model, MAC, speed, duplex and LLDP matched SSH; an
SNMP rate was within 1.5 % of the switch's CLI byte counters. Chrome: Hierarchical, left to right, Free, By site (mock),
Standard, Modern, Retro 95, Terminal.

Not done: PAN-OS has no traffic (XML API has no counters); bundled site lines show no rate; a VM upgrade was not run.

## UX pass over all pages (2026-12-08)

Commit `49380cd` (confetti-traffic `a5e588d` for the shared `confetti-links.js`), pushed to `main`. Browser only plus small
API additions; no new device command, no schema change. R35 and R72 extended (both shown red without their fix; the two
`load()` wiring lines added to R72 afterwards were not).

Changed: map history ignores a session's state word; role shows switch / firewall where the stored role is `router`;
Conflicts shows device names with "Keep <name>"; ping checker "off"; IPAM /32 "host" and last analysis time; device page
order, Poll results folded when nothing failed; Settings order; map card grouped by neighbor, Escape; By site places new
sites as blocks and wraps rows of 6; Back to live fits again; two-line Subject and Notes; readable times; Traffic button.

Expect: one "no change in nodes or links" map history entry after the update; a browser with a saved device page layout
keeps its old order until Reset layout; long By site rows already saved stay until By site is picked again.

Tested in Chrome on the dev database (read-only; By site not used) and a 64-device mock lab: every page, the three map
layouts, and a sample of themes and page layouts. A conflict merge on the mock only.
Not tested: Syslog "Load older"; real Export downloads; dashboard column chooser, lock, reset and dragging; saving settings;
database restore; Poll now / Collect now; MS-DOS row cursor keys; a new device added to an existing By site site (check
only); the VM. The final README images were not looked at except by the leak scan (GIF frames sampled).
Open: the image run reported wrong colours and squashed frames in the demo GIF (not verified), and a red syslog dot when
UDP 514 is busy. Branch `roadmap-streaming` is one commit behind `main`.

## Map: the rest of the large-map findings (2026-12-01)

Constraints 54-57, checks R72-R75, each proven red in a scratch copy.
50-device scratch lab, Chrome, 1600x1000, Classic, all layers, Combine links on, zoom after Fit / links through nodes:

| Layout | Before | After |
|---|---|---|
| By site | 39 % / 19 | 43 % / 0 |
| Free (after Tidy AS areas) | 32 % / 40 | 50 % / 1 |
| Hierarchical | 23 % / 34 | 56 % / 3 |

Tested: all three layouts, Focus, History, Compare, PNG export (captured in the page), Lines Small / Large, device icons
off, Modern, Retro 95, MS-DOS both colours, first visit with empty browser storage, the small mock lab.
Not tested: touch and phone sizes (by rule), real devices (the change is browser only).
Changed from the plan: AS titles on the bottom edge ran into device names, so the site box grows instead.
Saved places move only on Tidy AS areas, Re-arrange or picking By site again.

## Map: Combine links (2026-12-01)

Constraint 53, check R71. Same scratch lab, all layers on: By site 221 lines -> 114 bundled (up to 6 per pair -> 2);
Free and Hierarchical 271 -> 134. Not tested: History, PNG export, Lines Small / Large, Modern, Retro 95.

## Map: big-map fixes (2026-12-01)

Constraint 52, check R70: names asked for stay readable, a search fades links, Close bundle, Labels Off hides bundle
counts. Tested in Chrome on a 50-device scratch lab (branch routers on BGP, no OSPF): By site, Free, Hierarchical.
Not tested: History, Compare, PNG export, link hover, Lines Small / Large, device icons off, Modern, Retro 95.
Still open from the large-map review: Hierarchical and Free layouts on big maps; rows of
overlapping lines in By site; Focus view fit and page scrollbar; a node card can cover the selected device; AS box
titles over site titles; By site without OSPF can look disconnected; bundle look; link card order; MS-DOS line colours.

## Map: degraded AS, close parallel links, label placement (2026-12-01)

Constraints 50-51, checks R68-R69. Tested in Chrome on the mock lab and a scratch copy of the dev database: Free,
Hierarchical and By site (Classic page layout). Not tested: History, PNG export, Retro 95 and MS-DOS. Not handled: lines
can cross names and labels; node names and box titles can overlap each other.

## Map: readability, all three layouts, Name on map (2026-11-27)

Readability pass, then Free, Hierarchical and By site tested in Chrome. Mock labs: one site and several sites, all three
layouts. Real dev map: Free and Hierarchical only (By site saves places); saved places unchanged. Fixed: names piling up
(room limit, also in Compare), unreadable site titles and bundle counts, a new By site device landing in a neighbour's box,
subnet dots far from their devices. New: Name on map (constraint 46, R64, column `devices.display_name`); database backup
from before the column: `topo-web-20261126-230640.db`. Not changed: in By site a straight link between two sites can run
through a router that sits in the same row.

## Map: split AS boxes, Fit menu, shared unknown nodes (2026-11-25)

`static/mapgeo.js`, constraints 44-45, checks R62-R63. Real dev map: the five unknown nodes seen by several devices moved
(saved places; devices unchanged; a reload wrote nothing). Drawn size 2119 x 1081 -> 1787 x 553, Fit about 16 % larger (the
map is limited by its width). "Devices only" did not change. Database backup from before: `topo-pre-mapfit-*`. The real map
had no meeting AS boxes, so the split was checked on the mock lab (Compare) only.

## IPsec VPN on the map, test and tooling pass (2026-11-25)

New `vpn` poll task, `vpn_tunnels` table, IPsec map layer, device box, dashboard / Find / Recent changes (CLAUDE.md "IPsec VPN
tunnels", constraint 40). Compare logic moved to `static/compare.js`. New checks R58-R60; the gate was cleaned up (CRLF failure,
checks leaking settings, checks that could pass without testing anything). Device page times are shown in the viewer's format.

Verified on real devices (dev machine, through the app): one IKEv1 tunnel between an IOS-XE 17.3.2 router and a PA-VM on PAN-OS
11.1; stored values matched the raw output, each end resolved to the other, one line on the map. IOS-XE 17.3.8a without a VPN
answers empty (stored as no tunnels). IOS 15.4 refuses the command: since 2026-11-25 that task is "not supported"
(constraint 43, R61; polled on the real 15.4 router: other tasks ok, no poll error). Each task's latest result is on the
device page (table `task_status`).
Browser (mock lab): Dark and Light, Classic, Retro 95 and MS-DOS.

Not verified on real devices: a tunnel that is down, IKEv2, an inside VRF, crypto maps, more than one tunnel, a firewall with no
tunnels, Panorama, other PAN-OS versions. `ios_crypto_session_not_captured.txt` is written from Cisco's documented layout.
Not done: the lab VM is not updated; the `theme.css` / `layout.css` change (`--pink`) is not copied to confetti-traffic.

## Topology page: compare two versions (2026-11-25)

New Compare row on the Topology page (CLAUDE.md, "Topology history"), browser only. Also added the missing `--orange` theme colour
(the Connected layer was drawn blue) and stopped node drags in History view from saving places. Checked in Chrome on the mock lab and
on the dev machine's real database (22 nodes), Rainbow and Dark themes, Classic layout.

Not verified then: Retro 95 and MS-DOS layouts. confetti-traffic was not checked for the `theme.css` change. (The missing check
and the R15 failure on a CRLF checkout were fixed in the work above.)

## Database restore validated on the lab VM (2026-11-22)

The lab VM (Alpine, updated with `topo-update.sh -y <dir>` from an older build without the merged tables; 6 devices) was put on this build and
the backup/restore was run there:
- **Web:** a Settings download, a marker map note, then a restore of that download: the note was gone, `topo-pre-restore-*.db` was saved,
  the server kept the same process (no restart) and the next poll ran and released its lock. A non-database upload was refused (400), a
  download by a path name was 404 and a GET download 405.
- **Old schema:** a nightly backup from 2026-11-16 (13 tables, no `config_versions`, no `map_notes`) restored through the web upgraded in
  place: notes could be saved, `interfaces.in_bps` / `out_bps` were added, every page answered 200.
- **`topo-db.sh`:** `backup`, `backup <file>`, `list`, `env` (no secret values; `TOPO_SSH_USERNAME` is exported, passwords are not), a junk file
  refused, `restore` without `-y` and a closed stdin cancelled, `restore -y` stopped and started the service and came back healthy with the data.
- **Bug found and fixed:** backup copies kept the live database's WAL mode, so opening one (a restore check) left `-wal`/`-shm` files beside it,
  in the backups folder and next to the file given to `topo-db.sh restore`. Backups are now written in rollback-journal mode (`backup.make`,
  `topo-db.sh backup_to`), the web restore removes its upload's side files, and `topo-db.sh restore` checks a copy. R53 now checks the mode and
  that a restore leaves nothing behind. Re-run on the VM after the fix: no leftovers from either path.

Not verified: polling after the restore against a real router with a working login (the VM has no router login stored; every device has
been failing authentication since 2026-11-18, before this change). The nightly `topo-backup.sh` and `topo-update.sh` still write WAL-mode
copies (harmless now: both restore paths clean up after reading one). The lab VM's `topo.db` was mode 0644 before the first restore; a
restore leaves it 0600.

## Butler retired as a peer (2026-11-22)

Removed the Butler URL (Settings, `url_butler`), its header button, the syslog pull from butler, the `butler` origin name in `syslog_core.PEERS`,
and the "Butler" label (Classic's second row is now Tools). The shared files (`syslog_core.py`, `syslog_pull.py`, `syslog_cases.json`,
`confetti-links.js`, `ctxmenu.js`, `dashgrid.js`) were changed the same way in `../confetti-traffic` (working tree there, not committed). The lab
router notes moved into this project's memory, and `network-config-validation` and `network-interface-health` were copied from butler's skills.
Old `settings` rows and syslog rows with origin `butler` stay in a deployed database and are harmless.

## Butler import removed (2026-11-22)

Removed `POST /api/discover/butler`, `collectors/butler.py`, the Devices page import form, the scheduled source (`TOPO_DISCOVERY_BUTLER_URL`) and the
import test in R24. Kept: the Butler URL on Settings, its header button and the syslog pull from butler. Existing `device_sources` rows with source
`butler` stay as they are. Menu order and the `tools_routes.py` rename were done the same day.

## Merge of confetti-butler (2026-11-21)

confetti-butler's functionality was ported into this project, which keeps its name, service, paths and `TOPO_*` variables. `../confetti-butler`
was not touched, and no butler database import exists (decided with the user).

- **Ported (same code, `BUTLER_*` → `TOPO_*`):** `rendering.py`, `drift.py`, `ipam.py`, `alerts.py`, `collectors/snmp.py`, `collectors/vcenter.py`;
  the `config` task and error-counter history in `collectors/ssh.py`; `parse_running_config`; the `snmp` platform; the routes as `app/tools_routes.py`
  (a Blueprint); pages `ipam.html`, `templates_editor.html` (+ `static/vendor/codemirror`), `alerts.html`; the device-page boxes (template, SNMP credentials,
  drift, config history and diff, interface errors); the Template column on Devices; SNMP defaults on Settings; butler's extra `/metrics` lines
  (`topo_interface_*_errors`, `topo_alert_*`, `topo_ipam_findings`, `topo_syslog_rows`).
- **Schema (additive, on an existing `topo.db`):** tables `ipam_findings`, `templates`, `template_versions`, `template_vars`, `config_versions`,
  `interface_stats`, `alert_rules`; columns `devices.template_name` / `drift_status`, `credentials.snmp_community` / `snmp_version`,
  `interfaces.input_errors` / `crc_errors`, `events.alerted` (existing events are marked alerted, so nothing old is sent).
- **Menu:** Classic shows Alerts, IPAM and Templates as a second row (`.nav-row-tools`, label Tools; first named Butler, renamed 2026-11-22); the other layouts list them with the rest.
- **Not ported:** the Packer template, `firstboot.initd`, butler's setup/update scripts (topo has its own), the butler-only agents and skills.
- **Constraints 27..33 and checks R43..R50** are new (butler's checks, adapted); R15, R19 and R28 were extended (eleven tasks, the SNMP platform,
  SNMP credentials), and R6/R20 list the new pages. `python dev/regress.py` → `CLEAR`, 51 checks including the live tier.
- **Verified:** the gate, and the mock lab (`scripts/seed_mock_lab.py` now has a template, two backups per router with one drifted, error history, an
  IPAM overlap, an alert rule and syslog) over HTTP and in a browser.
- **Not verified:** the `config` task, drift and error counters on a real router; SNMP against a real device; an alert webhook or mail delivered to a
  real target; the vCenter import; an upgrade of a deployed VM (`topo-update.sh`) with the new schema; `net-snmp-tools` in `build-topo.sh` on a real Alpine VM.

## What this session did (2026-10-14)

Split the topology mapping out of confetti-butler into this project. The plan and the answers behind it:

- **Fully standalone.** Own inventory, identity ladder, credentials, discovery, ICMP checker, SSH poller, LLDP
  crawl, events and graph UI. No runtime link to butler.
- **Copied from butler, then trimmed:** `identity.py`, `poller.py`, `reach.py`, `discovery.py`,
  `lldp_crawl.py`, `events.py`, `metrics.py`, `collectors/{ssh,sweep,seedfile,confetti}.py`,
  `parsers/ios.py`, the base page, themes and layouts, the build, update, backup and setup scripts, the
  container files, and the regression harness. Left behind: IPAM, config templates and drift, running-config
  backup, alerting, SNMP, vCenter discovery, interface error history, Packer, the lab-butler migration.
- **New:** syslog (UDP receiver, `/syslog` page, early-poll trigger, pull from butler and traffic: `syslog_core.py`, `syslog_server.py`,
  `syslog_trigger.py`, `syslog_pull.py`, constraints 24-26), `app/topology.py` (the graph moved out of `app.py`), interface-IP peer resolution
  (constraint 12), one edge for a session both routers report, `GET /api/lldp-neighbors`, the
  `?device_id=` filter on `/api/adjacencies`, a per-device LLDP and BGP/OSPF section on the device page,
  `interfaces` polled for addresses only.
- **Regression gate:** `python dev/regress.py` → `CLEAR`, 26 checks including the live tier. R12, R13 and R14
  are new; each was proven red by reverting its logic in a scratch copy.
- **Agents and skills** in `.claude/`: the three reference skills (`cisco-ios-patterns`,
  `netmiko-ssh-automation`, `network-bgp-diagnostics`) copied from butler; `confetti-topo-api`, `-dev-run`,
  `-add-platform`, `-lab-validation`, `-release`, `-ui` adapted; agents `leak-scanner`, `lab-validator`,
  `dashboard-ui-checker`, `readme-image-capturer`. `regression-gate`, `docs-drift-checker`,
  `confetti-interop-checker` and the skills `alpine-appliance` and `constraint-regression` are global.
- Local `git init`, nothing committed, no remote.

## Topology page: layout, grouping, labels (2026-10-19)

Saved layout (`node_positions`), "N unknown" groups, LLDP labels on hover, and the Butler/Traffic import
accepting a bare IP (`http://` added, `collectors/__init__.py` `base_url`). Checked in a browser on the mock
lab only; the 18-node real graph was not judged. A real mouse drag, the group's Expand menu item and the
group tooltip rendering were not exercised. R20 covers the positions API; no check covers the grouping or
the bare-IP import (both are page or collector behaviour).

## What is verified

- The regression suite, including a real server started from a temp copy and driven over HTTP.
- The pages and the graph in Chromium against the mock lab (`scripts/capture_readme.py`, a manual screenshot
  pass): no console errors, ghosts, red-dashed down sessions, red outline on a silent device, interface-IP
  peer resolution, one line per session.
- The IOS parsers and the BGP `Idle (Admin)` fixture, inherited from butler (where they were checked on real
  IOS-XE 17.3 and 15.4 routers).

## What is NOT verified — check before relying on it

- **No real router has been polled by confetti-topo.** Run the `lab-validator` agent: TOPOLOGY-MAPPING.md
  section 11, plus peers resolving through interface IPs and a one-edge session on `/topology`.
- **`build-topo.sh`, the OpenRC scripts, `topo-update.sh`, the nightly backup
  have not run on an Alpine VM.** They are renamed copies of butler's, which have. The user plans a new
  Alpine VM on port 80.
- **Settings page (2026-10-19):** `/settings` sets the default SSH credentials (DB) and applies or removes
  per-device credentials in bulk; R28 covers it. Checked over HTTP in the mock container and with the Flask test
  client; the page was not yet looked at in a browser, and no real router has used these credentials.
- **Container (2026-10-19):** the image builds from `container/Dockerfile` and `docker-compose.dev.yml` (mock
  profile) runs healthy on Docker 29.8; topology API, `/metrics` and a restart that keeps the DB were checked. The
  production `docker-compose.yml` (port 80) was not run, and the lab profile was only checked for health and an
  empty device list.
- Alerting (rules on events and syslog, webhook/mail) is ported but not tried against a real target (see the 2026-11-21 section).
- Pairing of two sessions between the same pair of routers is by position (Established first). Wrong only if
  the two ends list them in a different order.
- On Windows `ping` can exit 0 on a "host unreachable" reply, so the ICMP checker misreads fake addresses
  there (use `TOPO_PING_ENABLED=false` for mock labs). Alpine and Linux `ping` are fine.

## Aligned with confetti-butler and confetti-traffic (2026-10-14)

Ported butler's update flow (`topo-update.sh [-y]` runs `build-topo.sh --update`, `TOPO_STAGE_DIR`), the
`BUILD` id and login hints, `set-static-ip` with DNS/hostname, the setup wizard, apk-warning-on-update, the sysctl pin, `resolv.conf` clean-up and the "Make it rain!" label.
**Not run on a VM yet** (`sh -n` and the regression gate only).

## SSH server switched from Dropbear to OpenSSH (2026-10-14)

Same change as confetti-butler (see its HANDOFF): `build-topo.sh` `switch_ssh_server()` installs `sshd` +
`openssh-sftp-server`, keeps root password login, converts the Dropbear ed25519 host key and removes Dropbear only
after sshd runs. R27 checks it. Logic tested in an `alpine:3.24` container with real `dropbear` / `sshd` binaries and
a fake `rc-service`. **Not run on a VM** (the topo build and update scripts have not run on one at all yet).
