// The Overview pages (/overview/vpn, /bgp, /ospf): what a row is, which columns a type has, and the live filters.
// Pure functions, no DOM, so dev/regress.py (R79) runs them in node. The page is templates/overview.html.
// A row's cells are plain text; the page draws them. Nothing here is stored anywhere (constraint 61).
(function () {
    function low(s) { return String(s === null || s === undefined ? '' : s).toLowerCase(); }

    // Both names a device has: its hostname and the "Name on map" (devices.display_name). Friendly-name search matches either.
    function names(dev) { return dev ? [dev.hostname, dev.display_name].filter(Boolean) : []; }
    function shown(dev) {
        if (!dev) { return ''; }
        return dev.display_name && dev.display_name !== dev.hostname ? dev.hostname + ' (' + dev.display_name + ')' : (dev.hostname || '');
    }

    function bgpType(r) {
        if (r.remote_as === null || r.remote_as === undefined || r.local_as === null || r.local_as === undefined) { return ''; }
        return r.remote_as === r.local_as ? 'iBGP' : 'eBGP';
    }

    // select: true = the column filter is a list of the values seen (state words), else "contains".
    var KINDS = {
        vpn: {
            title: 'VPN tunnels', api: '/api/vpn',
            columns: [
                { key: 'device', label: 'Device' }, { key: 'name', label: 'Tunnel' }, { key: 'interface', label: 'Interface' },
                { key: 'local_ip', label: 'Local IP' }, { key: 'peer_ip', label: 'Peer IP' }, { key: 'peer', label: 'Peer device' },
                { key: 'vrf', label: 'VRF' }, { key: 'ike_version', label: 'IKE', select: true },
                { key: 'ike_state', label: 'IKE state', select: true }, { key: 'ipsec_state', label: 'IPsec state', select: true },
                { key: 'status', label: 'Status', select: true, pill: true }, { key: 'uptime', label: 'Uptime' },
                { key: 'packets', label: 'Packets in / out' },
            ],
            chips: [
                { key: 'up', label: 'Up', test: function (r) { return low(r.cells.status) === 'up'; } },
                { key: 'down', label: 'Down', bad: true, test: function (r) { return low(r.cells.status) !== 'up'; } },
            ],
            cells: function (r, dev, peer) {
                return {
                    device: shown(dev), name: r.name, interface: r.interface, local_ip: r.local_ip, peer_ip: r.peer_ip,
                    peer: shown(peer), vrf: r.vrf, ike_version: r.ike_version, ike_state: r.ike_state, ipsec_state: r.ipsec_state,
                    status: r.status, uptime: r.uptime,
                    packets: r.packets_in === null && r.packets_out === null ? '' : (r.packets_in || 0) + ' / ' + (r.packets_out || 0),
                };
            },
        },
        bgp: {
            title: 'BGP peers', api: '/api/adjacencies', proto: 'bgp',
            columns: [
                { key: 'device', label: 'Device' }, { key: 'peer_ip', label: 'Peer IP' }, { key: 'peer', label: 'Peer device' },
                { key: 'remote_as', label: 'Remote AS' }, { key: 'local_as', label: 'Local AS' },
                { key: 'type', label: 'Type', select: true }, { key: 'state', label: 'State', select: true, pill: true },
                { key: 'uptime', label: 'Up / down' }, { key: 'prefixes', label: 'Prefixes' },
                { key: 'flapping', label: 'Flapping', select: true, pill: true },
            ],
            chips: [
                { key: 'established', label: 'Established', test: function (r) { return low(r.cells.state) === 'established'; } },
                { key: 'notup', label: 'Not established', bad: true, test: function (r) { return low(r.cells.state) !== 'established'; } },
                { key: 'flapping', label: 'Flapping', bad: true, test: function (r) { return r.cells.flapping === 'flapping'; } },
                { key: 'ibgp', label: 'iBGP', test: function (r) { return r.cells.type === 'iBGP'; } },
                { key: 'ebgp', label: 'eBGP', test: function (r) { return r.cells.type === 'eBGP'; } },
            ],
            cells: function (r, dev, peer) {
                return {
                    device: shown(dev), peer_ip: r.peer_ip, peer: shown(peer), remote_as: r.remote_as === null ? '' : String(r.remote_as),
                    local_as: r.local_as === null ? '' : String(r.local_as), type: bgpType(r), state: r.state, uptime: r.uptime || '',
                    prefixes: r.prefixes === null || r.prefixes === undefined ? '' : String(r.prefixes), flapping: r.flapping ? 'flapping' : '',
                };
            },
        },
        ospf: {
            title: 'OSPF neighbors', api: '/api/adjacencies', proto: 'ospf',
            columns: [
                { key: 'device', label: 'Device' }, { key: 'peer_ip', label: 'Neighbor' }, { key: 'peer', label: 'Neighbor device' },
                { key: 'area', label: 'Area', select: true }, { key: 'interface', label: 'Interface' },
                { key: 'state', label: 'State', select: true, pill: true }, { key: 'uptime', label: 'Up' },
            ],
            chips: [
                { key: 'full', label: 'Full', test: function (r) { return /^full/i.test(r.cells.state); } },
                { key: 'notfull', label: 'Not full', bad: true, test: function (r) { return !/^full/i.test(r.cells.state); } },
            ],
            cells: function (r, dev, peer) {
                return { device: shown(dev), peer_ip: r.peer_ip, peer: shown(peer), area: r.area || '', interface: r.local_if || '',
                         state: r.state, uptime: r.uptime || '' };
            },
        },
    };

    // devices: /api/devices; data: the type's API answer. Returns rows {id, device_id, peer_device_id, cells, hay}.
    // hay = everything the friendly-name search looks at: both names of the device and of its peer, then every cell.
    function buildRows(kind, devices, data) {
        var k = KINDS[kind], byId = {};
        devices.forEach(function (d) { byId[d.id] = d; });
        return data.filter(function (r) { return !k.proto || r.proto === k.proto; }).map(function (r, i) {
            var dev = byId[r.device_id], peer = byId[r.peer_device_id], cells = k.cells(r, dev, peer);
            var hay = names(dev).concat(names(peer), Object.keys(cells).map(function (c) { return cells[c]; })).join(' \n').toLowerCase();
            return { id: i, device_id: r.device_id, peer_device_id: r.peer_device_id || null, cells: cells, hay: hay };
        });
    }

    // st = {q: 'text', chip: 'down' | '', cols: {column key: text or the chosen value}}. All of it must match (AND).
    function matches(kind, row, st) {
        var k = KINDS[kind];
        if (st.chip) {
            var chip = k.chips.filter(function (c) { return c.key === st.chip; })[0];
            if (chip && !chip.test(row)) { return false; }
        }
        var q = low(st.q).trim();
        if (q && q.split(/\s+/).some(function (w) { return row.hay.indexOf(w) < 0; })) { return false; }   // every word, any order
        return k.columns.every(function (c) {
            var v = st.cols && st.cols[c.key];
            if (v === undefined || v === '') { return true; }
            return c.select ? low(row.cells[c.key]) === low(v) : low(row.cells[c.key]).indexOf(low(v).trim()) >= 0;
        });
    }

    function chipCounts(kind, rows) {
        var out = {};
        KINDS[kind].chips.forEach(function (c) { out[c.key] = rows.filter(c.test).length; });
        return out;
    }

    var api = { KINDS: KINDS, buildRows: buildRows, matches: matches, chipCounts: chipCounts };
    if (typeof module !== 'undefined') { module.exports = api; } else { window.overview = api; }
})();
