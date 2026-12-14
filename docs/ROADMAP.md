# confetti-topo — roadmap

Ideas only. Nothing here is built until the user picks it.

## Near term
- **Validate on real routers** (`lab-validator`) and on a fresh Alpine VM; then update HANDOFF.
- **Check the features that came from the former butler on real hardware** (merged 2026-11-21): drift on a real router (a
  template assigned to it) and SNMP against a real `snmpd`. Neither has run against the lab yet.

## To do (left from the 2026-11-25 feature list)
- **VPN syslog poll trigger:** poll a device early when one of its tunnels changes (constraint 25,
  `syslog_trigger.TOPOLOGY_MNEMONICS`). Needs real CRYPTO messages from the lab devices first; none has been seen.
- **VPN cases not seen on real gear:** a tunnel that is down (shut one end of the lab tunnel), then IKEv2. Also an inside VRF,
  crypto maps, more than one tunnel and a firewall with no tunnels. The device changes are manual: the app never writes to
  a device. Capture with `dev/capture_output.py` (skill `ipsec-vpn`).

## Topology
- **Routing table follow-ups:** IPv6 (checked 2026-11-03: the lab has one IPv6 route on one router and none on another, so there is no real table to build from yet) and a cap on a very large table; validate ECMP against a real router (the
  fixture `ios_route_not_captured.txt` is not a capture).
- **Routing table docs:** add the `routes` task to `docs/TOPOLOGY-MAPPING.md` (commands table, `routes` schema) and run
  `docs-drift-checker`.
- **IOS 15.2 `vrf *` check:** confirm whether the Catalyst 3560 switch answers `show ip route vrf *` or uses the `show ip route`
  fallback.
- **CDP** next to LLDP (many Cisco switches speak only CDP). Checked 2026-11-03: `show cdp neighbors detail` answers `% CDP is not enabled` on every reachable lab IOS device, so there is no real output to build a parser from. Enable CDP on one lab switch first, capture, then add it (merge into the lldp task, never duplicate a cable that LLDP already shows).
- **L2 view, rest:** per-port spanning-tree roles (VLANs, trunks, the spanning-tree summary and the MAC table are done: the `vlans`, `trunks`, `stp` and `mac` tasks, switches only). Each needs its own command, verified on a real switch first.
- **Pair parallel sessions properly** by the local address of each session instead of by position.
- **History, rest:** snapshots keep the shape only when it changes, so a link that flaps within one interval is not seen.
- **Label crowding:** LLDP and Connected labels show only on hover or selection, and the Labels dropdown can make every
  label hover-only or hide them; BGP/OSPF labels and the vendor mark can still overlap on a dense map in the default mode.
- **Default / Connected layers, docs:** describe them in `docs/TOPOLOGY-MAPPING.md` (limits: RIB only, IPv4 only) and run
  `docs-drift-checker`.
- **Down-links badge:** a small "N links down" badge by the FILTERED marker; clicking it selects the first down link, so a red
  link on a big map is easy to find.
- **Keyboard shortcuts** on the topology page: `F` to fit, `/` to focus the device search. Today only the
  search box handles keys, and Escape closes an open card.
- **Shorter legend:** it is long and covers the left of the map; fold it into Devices / Links sections that open one at a time.
- **Selection outline** is a wide rectangle that includes the vendor mark. A tighter outline around the icon alone
  would look better.
- **Real vendor marks** (Fortinet, Arista, Aruba, ...): an unknown vendor now gets a grey letter chip and its name; add a brand mark to `VENDOR_MARKS` and `VENDOR_NAMES` in topology.html when wanted.

## Recent changes, polling and look (follow-ups, 2026-12-01)
The eight ideas from 2026-12-01 are built (see CLAUDE.md, constraints 58 and 59). Left over:
- **Occurred (est.)** for more kinds: OSPF has no timer; interface changes could use `show interfaces` last-flap text (not parsed).

## Platforms
- **PAN-OS** (XML API) is done and polled on a real PA-VM (11.1); to do: other versions, Panorama, more than the
  default virtual router, and LLDP rows that tell two neighbors with the same port name apart.
- **Junos**, then others. Follow the `confetti-topo-add-platform` skill: real output first.
- **SNMP for LLDP, topology and bandwidth usage**, for devices without SSH (today `snmp` reads only name, description and
  interfaces): LLDP neighbors from LLDP-MIB, so they show as cables on the map; what else of the topology SNMP can give
  (BGP4-MIB, OSPF-MIB, routes), to decide per MIB; traffic rates and graphs from IF-MIB `ifHCInOctets` / `ifHCOutOctets`.
  Each needs real output from a device first.

## Operations
- **Stream changes to stdout and logtail:** a method to send changes out as they happen. To decide first: what counts as a
  change (the `events` rows, or more), what "logtail" means here (the Logtail log service, or a log that another tool tails),
  and the line format. Send an event only after its transaction commits (`events.emit()` does not commit, constraint 11), a
  slow or failing receiver must not delay the poller, and no secrets may be in the output.
- **Link load on the map:** colour or thicken an LLDP link by its port's traffic rate (the rates are stored since 2026-11-22, `interfaces.in_bps`).
- **Traffic on PAN-OS:** byte counters from `<show><counter><interface>`; IOS only today (SNMP: see Platforms).
- **Authentication, follow-up:** `TOPO_AUTH_TOKEN` gives one shared token (no users, no TLS). Per-user accounts and HTTPS would be next.
- **vCenter import**: the API route is ported, it has no page and was never tested against a real vCenter.
- **Docker version of the app:** a supported container release. A `container/Dockerfile` and `docker-compose.yml` already exist
  (dev and mock profiles, no OpenRC), but they are not a finished product. To decide first: how it is published (an image
  registry or build from source), where the database lives (a volume, mode 0600), how syslog UDP 514 and the poller reach the
  network (host networking or published ports), how the image is updated (replaces `topo-update.sh`), and how backups work.
  Keep device access read-only (checks R19 and R30), and test on a real Docker host against the lab.
