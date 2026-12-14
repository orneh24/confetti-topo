# Topology mapping: design and lessons

Notes on how the topology map works (Flask + SQLite + vis.js). They were written in the former confetti-butler and
moved here with the feature on 2026-10-14; they are meant to let another project rebuild the same thing
without reading this repo. Code references are to confetti-topo, for orientation only. Where this repo
went beyond the original notes (interface-IP peer resolution, one edge per session) the text says so.

## 1. What it does

It draws a graph of the network from what the devices say about themselves:

- **LLDP** gives physical links (cables): "my port Gi1 sees device X port Gi2".
- **BGP** and **OSPF** give logical links (sessions): "I have a peer at 10.0.0.2, state Established".
- **IPsec** gives encrypted tunnels: "my Tunnel100 to 192.0.2.87 is up" (section 8.1).

The server logs in to each device over SSH, runs read-only `show` commands, parses the text with
regex, stores rows, and serves one JSON graph that the browser draws. Nothing is configured on
the device. Devices need no agent.

Flow: `poll -> parse -> two tables -> /api/topology -> vis.js`.

## 2. Data collected

| Layer | IOS / IOS-XE command | What it tells you |
|---|---|---|
| LLDP | `show lldp neighbors detail` | local port, neighbor chassis id, system name, port id, port description, advertised management IP |
| LLDP (old IOS only) | `show lldp neighbors` | the table that maps a neighbor to a local port (see 6.3) |
| BGP | `show bgp summary` | neighbor IP, remote AS, state, prefixes received, uptime |
| OSPF | `show ip ospf neighbor` | neighbor address, state, local interface |
| IPsec | `show crypto session detail`, `show crypto ipsec sa` | tunnels, state, addresses, algorithms, counters |

Verified on real IOS-XE 17.3 and 15.4 routers. Do not trust a command name from documentation:
check it on a real device first (see 6.1).

**Palo Alto PAN-OS** (platform `paloalto_panos`) is asked over the XML API, not SSH: `type=op` with a `<show>` command,
after one `keygen` per poll (details and quirks in the `panos-xml-api` skill). Checked on a PA-VM, PAN-OS 11.1.10-h1.

| Layer | `cmd` (XML) | What it tells you |
|---|---|---|
| Version | `<show><system><info/></system></show>` | hostname, model, serial, software version |
| Interfaces | `<show><interface>all</interface></show>` | `ifnet`: addresses and zone; `hw`: link state, speed, duplex |
| LLDP | `<show><lldp><neighbors>all</neighbors></lldp></show>` | per local port: chassis id, port id, port description, system name, management address |
| BGP | `<show><routing><protocol><bgp><peer/></bgp></protocol></routing></show>` and `...<bgp><summary/>...` | peers, remote AS, state, prefixes, uptime; the summary adds the router's own AS |
| OSPF | `<show><routing><protocol><ospf><neighbor/></ospf></protocol></routing></show>` | neighbor address, state, area |
| IPsec | `<show><vpn><flow></flow></vpn></show>` and five helpers | tunnels, state, addresses, algorithms, counters |

## 3. Storage (two tables are enough)

```sql
lldp_neighbors (
  id, device_id -> devices ON DELETE CASCADE,
  local_if, remote_chassis, remote_sysname, remote_port, remote_mgmt_ip,
  remote_descr,              -- the LLDP system description (up to 200 characters)
  remote_port_descr,         -- the neighbor's port description; shown instead of a port id that is only a MAC
  remote_device_id,          -- NULL = neighbor not matched to a known device
  last_seen,
  UNIQUE(device_id, local_if, remote_port))

adjacencies (
  id, device_id -> devices ON DELETE CASCADE,
  proto,                     -- 'bgp' | 'ospf'
  peer_ip, peer_device_id,   -- NULL = peer not matched to a known device
  remote_as,                 -- the peer's AS
  local_as,                  -- this router's own AS (`local AS number` in `show bgp summary`); NULL until polled
  area, state, uptime, prefixes, local_if, last_seen,
  UNIQUE(device_id, proto, peer_ip))
```

`remote_device_id` and `peer_device_id` are plain integers, not foreign keys, on purpose: they may
point at a device that is later merged or deleted. When two device records are merged, re-point
these columns at the survivor; when one is deleted, set them to NULL (the neighbor then becomes a
ghost again).

Upsert each row with `ON CONFLICT(...) DO UPDATE`, stamping `last_seen = now` (the poll's own
timestamp, one value for the whole poll).

## 4. Collection rules

1. **One SSH session per device per poll**, several tasks on it. Commit each task on its own, so an
   LLDP timeout never throws away interface data already collected.
2. **Remove what the poll did not see.** After upserting, run
   `DELETE ... WHERE device_id = ? AND last_seen <> now` (adjacencies also `AND proto = ?`).
   Without this a removed cable or peer stays on the map forever.
3. **Empty is a real answer.** `% LLDP is not enabled` or "no BGP" must parse to an empty list and
   still count as a successful task (delete the old rows). Only a transport failure (timeout, bad
   login) is a failed task, and it must not delete anything.
4. **A down peer is still listed** (`Active`, `Idle`) so it stays on the map. Only a peer removed
   from the config disappears. Keep `Idle (Admin)` as the state text: the "(Admin)" part says the
   peer was shut down on purpose (a regex that takes only the first word loses it).
5. **Do not map the same cable twice** (see 5.2) and do not drop unresolved neighbors (see 5.1).
6. Skip devices you cannot log in to (for example test hosts that are not routers). Run polls in a
   thread pool with a per-device lock so a hung device is never queued twice; back off on failure.
7. **First poll emits no change events.** If you also log events (peer down, neighbor lost), compare
   old and new rows in the same transaction, and stay silent until the task has succeeded once;
   otherwise adding a device creates one event per neighbor.

## 5. Building the graph (`GET /api/topology`)

Returns `{nodes: [...], edges: [...]}` in the shape vis.js wants. Optional `?layer=lldp|bgp|ospf|ipsec|default|connected`
(or a comma list such as `lldp,bgp`) limits the edges to those sources; the default overlays all six on the same nodes.

**Nodes:** one per known device: `id "dev:<id>"`, `label` = hostname, `group` = role,
`reachable` (ping state, optional), `ghost: false`.

**Edges:** `{from, to, layer, label, up?, details}`. `details` is a list with one report per end that saw the
link (`reported_by` plus the fields that end stored: LLDP ports, chassis, mgmt IP, `matched_by` (null, `chassis` or `name`: how the far end was identified), `local_port_state` (that end's oper status for its local port, null when no interface matches); BGP/OSPF neighbor, state, uptime,
prefixes, area, AS). `up` is `false` on a BGP/OSPF edge that is not Established/FULL and on an LLDP cable where either end
reports its local port as not up (names compared with the type spelled out, `Gi1` = `GigabitEthernet1`; a port that matches no polled
interface is unknown, not down). The page shows it in a card when you click a link.
- LLDP label: `"<local port> - <remote port>"`.
- OSPF label: `"ospf FULL"`; `up = (state == FULL)`.
- BGP label: `"eBGP AS65001 - AS65002 Established"` or `"iBGP AS65001 Established"`; `up = (state == Established)`.
  `bgp_type` on the edge is `"ibgp"` (same AS at both ends), `"ebgp"` (different) or null (an end's AS is unknown:
  the label is then `"bgp AS65002 Established"`). A router's own AS is its `local_as`; a router with none yet
  takes the `remote_as` another router names for it (`topology.bgp_as_numbers`). A node carries it as `asn`;
  a ghost BGP peer gets the `remote_as` of the row that points at it.
- Degraded AS (`as_status`, `topology._as_health`): per AS, `ebgp` = drawn eBGP sessions with that AS at one end
  (unknown peers included), `down` = those not up; `devices` / `devices_down` = known devices of the AS and those not
  answering ping. `state` = `ok` (no eBGP down) / `degraded` (orange) / `down` (red: eBGP down and all its devices down;
  not checked is not down, an AS with no known device is never red). Query time only,
  the same whatever `layer` asks for; flapping, iBGP and OSPF do not count. The page draws an orange or red AS box titled with the
  state, adds the reason while the box is pointed at, and shows it on the node card; not in Compare, and not for a snapshot taken without it.

### 5.1 Ghost nodes

A neighbor or peer that cannot be matched to a known device is **not dropped**. It becomes a ghost
node: `id "ghost:lldp:<sysname|chassis>"` or `"ghost:peer:<ip>"`, `ghost: true`, drawn as a dashed
circle. An edge to nowhere looks like a bug; a ghost reads as "something is out there". Use one
shared ghost id per peer IP across BGP and OSPF, since the same router peering both ways is one box.

**Layout is saved on the server.** The page lets physics place only the nodes that have no saved place,
then switches physics off so the map stands still. Dragged and settled places go to the `node_positions`
table (`PUT /api/topology/positions`, keyed by the node id above) and come back as `x`/`y` on each node in
`GET /api/topology`, so every viewer sees the same map. Right-click the background and choose **Re-arrange**
(`DELETE /api/topology/positions`) to start over.

**Unknown nodes are grouped per router.** When two or more ghosts have links to one known device only, the
page draws them as one `group:dev:<id>` node ("N unknown", one "N links" edge). It is not in the API
graph; its place is stored under that id and returned in `positions`. Double-click opens the group; the
router's menu has "Group unknown nodes". A ghost linked to two routers (a shared peer IP) is never grouped.
An LLDP link's label (the port pair) is drawn only on hover or when the link is selected.

Links between the same two nodes run close side by side, one lane each, whatever their length. vis draws no link
label: the page puts each one on its own line (a mark in the line's colour), moved along or beside the line so it
covers no other label, node or area title (`static/mapgeo.js` `laneOffsets`, `laneSmooth`, `placeLabels`).

The names of the selected node, its neighbours, the node pointed at and search matches stay readable at any zoom: where
vis's name would be too small, the page draws it, placed like a link label. A search also fades the links that do not
touch a match. An opened site bundle is closed from the link card or the right-click menu.

On a big map, layouts order each row by the nodes it links to above, wrap and stagger wide rows, and bend a link round a
node in its way (`treeRows`, `bowOffsets`; no node moves). With a device selected, only its down and flapping links keep a
label on screen. A card lists problems first, is drawn again after a refresh (its link is found by ends and protocol,
because the label holds the state), is left alone while it holds unsaved typing, and the view moves clear of it. A big
map's first visit adds OSPF when a device would be cut off without it, and By site places come from every layer.

**Combine links** (a toolbar button, off by default) draws one line for the healthy links between the same two nodes.
Down and flapping links keep their own lines. Point at the line for the protocols; click it for each link. It is on by
itself on a big map until the browser saves a choice. A site bundle is a wide faint band, so it cannot be taken for a link.

### 5.2 Draw each cable (and session) once

When both ends are known devices, both report the same cable, so you get two LLDP rows. Key a
device-to-device link as `frozenset({(device_id, local_if), (remote_device_id, port_text(remote_port, remote_port_descr))})` (a port id that is only a MAC counts as its port description) and
skip the second one. If the two sides spell a port differently (`Gi1` vs `GigabitEthernet1`) the
keys differ and both edges are kept. That is deliberate: a duplicate line is safer than hiding a
real parallel link. Do not de-duplicate ghost links.

BGP and OSPF sessions have the same problem: once peers resolve to devices (section 6), both routers report
the same session. confetti-topo groups them by (protocol, the two devices) and draws one edge from the lower
device id to the higher, down if either end is not Established / FULL, showing the first state that is not.
Two real sessions between the same pair (loopback and link address) are paired by position, Established
first; that is wrong only if the two ends list them in a different order.

## 6. Resolving "who is that neighbor?" (the hard part)

The map only joins up when a neighbor row is matched to a device record. How:

- **LLDP: match the management IP the neighbor advertises** (the `IP:` line under "Management
  Addresses") against your table of known management IPs. Keep a table of *every identifier ever
  seen* for a device (an alias table: kind + value -> device), not only its current IP, so a device
  that was re-addressed still matches.
- **BGP/OSPF: match `peer_ip` the same way**, but expect misses. A peer IP is usually a loopback
  or a point-to-point link address, not the management IP. confetti-topo therefore also reads each
  device's interface addresses (`show interfaces`) and, at query time, resolves a still-unmatched peer (or
  LLDP neighbor) to the one device that owns that address. An address on two devices (HSRP/VRRP, a reused
  lab IP) stays a ghost, a device's own address never resolves to itself, and the poller's stored match
  wins. Do **not** store these addresses as identity aliases: a re-addressed interface would permanently
  claim a device. NULL (ghost) is a normal result for peers outside your lab, not a bug.
- Do not use the LLDP chassis id for matching unless you can learn your own chassis id (see 6.1). confetti-topo
  therefore leaves it off by default. Two **optional** switches on the Settings page turn on, for a neighbor
  that is still unresolved: a chassis ID equal to a device's management MAC (stored in `devices.mgmt_mac`; only
  PAN-OS reports it, in `show system info`), and a system name equal to a hostname (case and domain suffix
  ignored). Both need exactly one matching device, never match the reporting device, lose to the poller's match
  and to an interface-IP match, and are not stored as identity. Found on a lab firewall that a switch reported
  with a chassis ID and name but no management address: the cable was drawn twice, once to a ghost.

### 6.1 Verify every command on real hardware

Found the hard way on IOS-XE 17.3:
- `show lldp local-info` is invalid syntax.
- `show lldp entry local` is **not** "show my own LLDP data": it looks up a neighbor named "local"
  and returns nothing. No command shows a device its own LLDP chassis id (it is the base MAC and
  appears in no `show version` / `inventory` output). That is why matching is by management IP.

### 6.2 LLDP detail output quirks

Blocks are separated by a line of 10+ dashes. Use one small regex per field
(`^Chassis id:`, `^Port id:`, `^Port Description:`, `^System Name:`, `^Local Intf:`, `IP:\s*a.b.c.d`) instead of one big
pattern; a missing field then gives `None` and the rest still parses. A neighbor with no system
name is normal: fall back to chassis id for the label.

### 6.3 Older IOS omits `Local Intf:` in the detail output

IOS-XE 3.x / 15.4 prints no local interface in `show lldp neighbors detail`. Fix: also run
`show lldp neighbors` (the table) and fill the gap. The table's first column is a fixed 20
characters and can run straight into the next one (`LAB-RTR-C.lab.locGi1`), so split by the
**header's column position**, not by whitespace. Match a detail row to a table row when the Port ID
is equal and the table's Device ID is a prefix of the system name (it may be truncated) or equals
the chassis id. Require exactly one match; drop rows that still have no local interface (it is part
of the unique key).

## 7. Parsing notes (regex only)

Regex was chosen over TextFSM/ntc-templates to avoid one more package to install on a small Linux
image. Fixtures: save real, sanitized output next to the tests (`dev/samples/`) and test parsers
against them.

- BGP summary row: `neighbor  version  AS  msgrcvd  msgsent  tblver  inq  outq  up/down  State/PfxRcd`.
  If the last column is a number the session is Established and the number is the prefix count;
  otherwise it is the state word (`Idle`, `Active`, `Idle (Admin)`).
- OSPF row: `neighbor-id  pri  state  dead-time  address  interface`. State looks like `FULL/BDR`;
  keep only the part before `/`. Use the **address** column as the peer IP, not the router id.
- Compute interface networks yourself (a few lines of integer maths) if you also want IP maths.

## 8. Optional extras that fit the same data

- **Crawl:** an LLDP neighbor that advertises a management IP nobody owns can be added as a new
  device (inventory only, polling **off** until an operator gives it credentials), then the ghost
  becomes a real node and its own neighbors appear on its first poll. Offer it as a list with an
  "Add" button first; auto-adding should be an opt-in setting. Add it through the same identity
  function as every other discovery path, so duplicates are caught.
- **State colouring:** red outline on a node that stops answering ping (an ICMP checker thread
  sets `devices.reachable`); BGP/OSPF edges that are not Established/FULL, and LLDP cables with a local port reported down, drawn red and dashed.
- **Events:** peer state change, peer added/removed, neighbor added/removed, from the same apply
  step that already holds the old rows.

### 8.1 IPsec tunnels

- Store one row per (device, tunnel name, peer address). Do not store which device the peer is: look it up when the map is
  built, with the same rule as BGP peers (an address held by exactly one device).
- Two ends of one tunnel mirror each other: A's local and peer address are B's peer and local address. Pair them that way
  first, so two tunnels between the same pair stay apart. Draw one line, up only if every report says up.
- "No tunnels" and "I do not understand this answer" must be different results. IOS-XE 17.3.8a answers nothing at all with
  no VPN; IOS 15.4 without crypto answers `% Invalid input`. Only the first may clear stored rows.
- IKE up with no IPsec SA (`UP-IDLE`) is not a working tunnel.
- A peer behind NAT is seen by its outside address and stays unknown.
- Never read a configuration or a key command for this. Commands and sources: the `ipsec-vpn` skill.

## 9. The browser side (vis-network)

- Vendor the library (no CDN) and keep vanilla JS with no build step.
- The vendored copy is vis-network 10.1.5. To update it, run `npm pack vis-network@<version>` in an empty folder and copy
  `package/standalone/umd/vis-network.min.js` (the standalone build, with vis-data and the global `vis`) and
  `package/dist/dist/vis-network.min.css` into `topo/static/vendor/vis-network/`. Then test every map layout in a browser.
- vis.js draws on a canvas, so it needs literal colour strings, not CSS variables. Read the
  current theme's colours into JS each time the graph is built, and rebuild on a theme change.
- Fetch `/api/topology` every ~20 s. **Update the data sets in place** (`DataSet.update` plus
  `remove` of ids that disappeared) instead of creating a new `vis.Network`; rebuilding resets
  layout and zoom on every refresh. Give edges a stable id (`from|to|layer|label`) so updates match.
- Nodes: boxes for devices, dots for ghosts. Edge colour per layer (LLDP, BGP, OSPF) plus the red
  dashed "down" style. An iBGP session is a thin yellow line, an eBGP session a thick purple one (`--purple` in
  theme.css; the MS-DOS layout has one hue, so there eBGP differs by width only). An **AS areas** toggle
  (`confetti-topo-as-areas`, a look setting) draws a dashed box labelled `AS <n>` behind the nodes of each AS, on vis's
  `beforeDrawing`; it shows only while BGP is shown. A box is sized from the node places and a fixed size (not
  `getBoundingBox`, which grows with the selection outline), and its title sits on the top edge. The legend starts closed
  (`confetti-topo-legend-open`). One box around an AS whose nodes are far apart covers other AS areas, so where two would
  meet an AS is drawn as several boxes with the same label (`static/mapgeo.js` `asAreas`; no node moves). The boxes are also split round nodes that have no AS, which get no box. Rejoin the parts
  only when the joined box covers no more of another AS (a small tolerance): "meets nothing new" let one unavoidable touch
  bring the big box back.
  An unknown node seen by several devices is easily placed far away by physics and then makes the whole map small. It is
  moved back from outside the box around the devices (By site: also out of a site box) to a place inside it, so it moves once. In By site every unknown node keeps out of the site boxes of other sites (these are shared saved
  places). **Fit** has a menu to zoom to the devices only or to one layer. Zoomed out, device names grow as far as there is room beside them, and links to unknown nodes are faded until a node is pointed at or selected. A device with no site of its own is grouped under its BGP AS, so By site shows different AS as different sites. A device or an unknown node can be given its own name on the map (right-click, Rename on map); it is a label only. A device nothing else identified gets a guess from its web page (vendor and role, marked as a guess). An LLDP port id that is only a MAC address (Linux lldpd) is labelled with the port
  description when there is one (`topology.port_text`); the cable key uses it too, so a Linux host's MAC port id and its port name are one cable. LLDP / BGP / OSPF toggle buttons (independent, remembered in `confetti-topo-layers`, a FILTERED marker while any is off) pass `?layer=` as a comma list. An independent **Unknown nodes** toggle
  (remembered in `confetti-topo-hide-unknown`) hides ghost nodes and their edges in the browser only; it is not
  sent as `?layer=`, and the FILTERED marker shows while it is off too.
  Each known device is drawn as an icon above its name by type (`topology.device_type`: router, switch, firewall,
  linux for `platform='linux'` (the penguin), host for another non-router role; a `router` role is read as switch or firewall from model/hostname words; ghosts get a "?", unless the LLDP system description (`lldp_neighbors.remote_descr`) says Linux and names no network vendor: then a ghost or known device is drawn as a Linux server). A small vendor mark sits to the right of the icon for Cisco, Palo Alto, Juniper and HPE
  and its name (`devices.vendor`; `VENDOR_MARKS` and `VENDOR_NAMES` in topology.html, add a vendor to both).
  Clicking a node opens a card (device details from `GET /api/devices/<id>`, its links) with a **Hide this node**
  checkbox: the node and its edges leave the map in the browser only, remembered in `confetti-topo-hidden-nodes`. The **Device icons** toggle in the Show: bar (`confetti-topo-device-icons`, a look setting, not a filter) turns all icons off, and the **Vendor icons** toggle (`confetti-topo-vendor-icons`) turns only the vendor mark and name off. A **Hide icon** checkbox under it draws that node as the old plain
  box/dot instead (`confetti-topo-hidden-icons`).
  Right-clicking a node opens a menu: **Focus on device** (first item; also a **Focus on this device** button at the end of the node card), open device page, hide this node, copy name, copy IP, show only this node's links or "+1" (also the links of its neighbors)
  (a FILTERED marker, not remembered), and poll now (asks first; SSH `show` commands only). Right-clicking empty
  canvas offers Show all and Reset view (and Stop focus while a focus is set).
  **Focus on device** makes that device the master (HQ / datacenter): the map is laid out as a tree from it, one row per
  hop over the links that are shown, the master on top with a yellow border, nodes with no path in rows at the bottom.
  It is a view setting of this browser (`confetti-topo-master`), and the tree places are never saved to
  `node_positions`; Tidy AS areas and Re-arrange are off while it is set. Stop focus brings the saved places back.
- Physics: `barnesHut` with `gravitationalConstant -4000`, `springLength 140` worked for a lab-size
  graph. Double-click a device node to open its detail page (ghosts have no page).
- Empty state: show a plain message ("no devices yet") and destroy the network object.
- A Devices list on the right with a search box (name, management IP or AS; Enter selects the first match, Escape clears):
  non-matching devices fade to 0.2 opacity on the map and the match's linked devices to 0.6.
- "Changed 24h" toggle (off by default): a yellow glow and a hover title around devices with a change event in the last 24 h
  (`/api/events?hours=24`). "Export PNG" and "Export JSON" download the map. The History dropdown shows a past map (snapshots kept when the map changes, `/api/topology/snapshots`) read-only, with a banner of what changed since.
- Include a legend: node colours, ghost meaning, one swatch per link layer, the red dashed style.

## 10. Pitfalls (each one happened or nearly did)

1. Command names assumed from docs but invalid on the real OS (6.1).
2. A silent merge of two devices because an IP was reused. Prefer a visible conflict to a guess.
3. Hiding unresolved neighbors, which makes the map look incomplete instead of "unknown".
4. Deleting rows on a *failed* poll (timeout) — only a successful poll may delete.
5. Treating "LLDP not enabled" as a failure, which backs the device off and hides its other data.
6. Drawing every cable twice, or hiding a real second cable by de-duplicating too eagerly.
7. Timestamps: store one format (`YYYY-MM-DD HH:MM:SS`) and compare strings only in that format;
   mixing it with ISO-8601 (`T`) makes every same-day row look newer.
8. Giving the poller devices that are not routers (test hosts), which fail every `show` command.
9. A rebuilt vis.js network on each refresh (layout jumps).
10. Missing a BGP flap because the poll is every few minutes: a state compare sees "Established" at both polls. The Up/Down
    timer going backwards is the sign that the session dropped in between (`app/flap.py`, constraint 22).

## 11. Test checklist for a new build

- Two devices that see each other: exactly one LLDP edge.
- A neighbor with an unknown management IP: one ghost node, dashed.
- A neighbor with no advertised IP: still a ghost, labelled by system name or chassis id.
- LLDP cable whose local interface is oper down: red dashed, the link card shows `local port state: down`.
- BGP peer shut down: stays on the map as `Idle (Admin)`, drawn red dashed. Peer removed from the
  config: disappears after the next successful poll.
- LLDP turned off on a device: its neighbors disappear, other tasks stay OK.
- Old IOS (15.4) output without `Local Intf:`: local interface filled from the table.
- Timeout during the LLDP task: nothing deleted, other tasks' data kept.
- First poll of a new device: no events.
- Both ends of an IPsec tunnel polled: one line; shut one end: the line turns red. A tunnel to an unknown peer: a ghost.
- Merge two device records: edges re-point to the survivor; delete one: edges become ghosts.
- Refresh while zoomed in: view does not reset.

## 12. Not done / limits

- IOS / IOS-XE (SSH) and PAN-OS (XML API) only. Other vendors need their own commands and
  parsers, each verified on a real device first.
- PAN-OS: IPv4 only; no Panorama or HA state; only the default listing of BGP/OSPF is read, and the same peer address
  in two virtual routers keeps one row. LLDP rows are unique per local port and remote port name, so two neighbors
  that name their port alike on one firewall port overwrite each other (seen in the lab).
- LLDP only, no CDP. L2: VLANs, trunks, the spanning-tree summary and the MAC table (switches only); no per-port STP roles.
- BGP/OSPF peers outside the lab (and peers behind an address two devices share) show as ghosts.
