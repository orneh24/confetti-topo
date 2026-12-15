// Geometry of the topology map: the boxes of the AS areas, where a far-off shared unknown node may go, the lanes of
// parallel links, the places of link labels, the rows of a tree layout, the AS a node with none belongs under, how far
// a link bends round a node, whether hiding a layer cuts a device off, and keeping a node with no AS out of an AS box in a tree
// layout (and pushing two neighbouring AS boxes apart). No page or network access, so dev/regress.py runs it with node (R62, R63, R69, R71, R72, R74, R81). Only the topology page loads it.

function unionRect(a, b) {
    return { left: Math.min(a.left, b.left), top: Math.min(a.top, b.top), right: Math.max(a.right, b.right), bottom: Math.max(a.bottom, b.bottom) };
}

function rectsMeet(a, b, gap) {
    return a.left < b.right + gap && a.right > b.left - gap && a.top < b.bottom + gap && a.bottom > b.top - gap;
}

// The AS areas. items: [{id, asn, rect}], one per node that has an AS. Returns [{asn, box, ids}].
// One box per AS, unless boxes of two different AS would meet: then the box with the widest empty gap between its nodes
// is split there, until nothing meets or what still meets is single nodes. Parts of one AS that did not need to be
// apart are then joined again. No node moves. others: the rects of shown nodes that have no AS; the boxes are split and
// joined round them the same way, so a box does not cover a node that is not in its AS.
var JOIN_SLACK = 2000;   // px² of extra cover a join may add: a sliver along an edge that already touches
function asAreas(items, gap, others) {
    function make(members) {
        return { asn: members[0].asn, members: members, box: members.map(function (m) { return m.rect; }).reduce(unionRect) };
    }
    var byAs = {};
    items.slice().sort(function (a, b) { return a.id < b.id ? -1 : 1; }).forEach(function (it) {
        (byAs[it.asn] = byAs[it.asn] || []).push(it);
    });
    var parts = Object.keys(byAs).map(function (asn) { return make(byAs[asn]); });
    // Each node with no AS is a part of its own, shrunk by the padding it does not have, and is left out of the answer.
    (others || []).forEach(function (r, i) {
        var h = gap / 2, box = { left: r.left + h, right: r.right - h, top: r.top + h, bottom: r.bottom - h };
        parts.push(make([{ id: null, asn: '~' + i, rect: box }]));
    });

    function meets(p, q) { return String(p.asn) !== String(q.asn) && rectsMeet(p.box, q.box, gap); }

    // The widest gap between two neighboring node centres, along x or y, and the two halves it separates.
    function widest(part) {
        var best = null;
        [['left', 'right'], ['top', 'bottom']].forEach(function (axis) {
            function mid(m) { return (m.rect[axis[0]] + m.rect[axis[1]]) / 2; }
            var list = part.members.slice().sort(function (a, b) { return mid(a) - mid(b); });
            for (var i = 1; i < list.length; i++) {
                var size = mid(list[i]) - mid(list[i - 1]);
                if (!best || size > best.size) { best = { size: size, halves: [list.slice(0, i), list.slice(i)] }; }
            }
        });
        return best;
    }

    for (;;) {
        var pick = null;
        parts.forEach(function (p, i) {
            if (p.members.length < 2 || !parts.some(function (q) { return meets(p, q); })) { return; }
            var w = widest(p);
            if (!pick || w.size > pick.w.size) { pick = { i: i, w: w }; }
        });
        if (!pick) { break; }
        parts.splice(pick.i, 1, make(pick.w.halves[0]), make(pick.w.halves[1]));
    }

    // How much two boxes cover each other, each drawn gap/2 bigger than its nodes.
    function covered(p, q) {
        var w = Math.min(p.box.right, q.box.right) - Math.max(p.box.left, q.box.left) + gap;
        var h = Math.min(p.box.bottom, q.box.bottom) - Math.max(p.box.top, q.box.top) + gap;
        return w > 0 && h > 0 ? w * h : 0;
    }

    // Join two parts of one AS again when the joined box covers no more of any other AS than its two halves did. (Not "meets
    // nothing new": one touch that cannot be helped would then let the whole big box come back.)
    for (var joined = true; joined;) {
        joined = false;
        for (var i = 0; i < parts.length && !joined; i++) {
            for (var j = i + 1; j < parts.length && !joined; j++) {
                var a = parts[i], b = parts[j];
                if (String(a.asn) !== String(b.asn)) { continue; }
                var both = make(a.members.concat(b.members));
                if (parts.every(function (q) { return String(q.asn) === String(a.asn) || covered(both, q) <= covered(a, q) + covered(b, q) + JOIN_SLACK; })) {
                    parts.splice(j, 1);
                    parts[i] = both;
                    joined = true;
                }
            }
        }
    }
    return parts.filter(function (p) { return p.members[0].id !== null; }).map(function (p) {
        return { asn: p.asn, box: p.box, ids: p.members.map(function (m) { return m.id; }) };
    });
}

// The box around the known devices (node ids "dev:..."), grown by margin on every side; null with no device.
function deviceBox(pos, margin) {
    var box = null;
    Object.keys(pos).forEach(function (id) {
        if (id.indexOf('dev:') !== 0) { return; }
        var r = { left: pos[id].x, right: pos[id].x, top: pos[id].y, bottom: pos[id].y };
        box = box ? unionRect(box, r) : r;
    });
    return box && { left: box.left - margin, right: box.right + margin, top: box.top - margin, bottom: box.bottom + margin };
}

function inBox(box, p) { return p.x >= box.left && p.x <= box.right && p.y >= box.top && p.y <= box.bottom; }

// Unknown nodes that may be moved: seen by two or more nodes, all of them known devices, and lying outside box, or
// at a place bad(point) refuses (By site: inside a site box). Returns [{id, owners}].
function sharedOutliers(edges, pos, box, bad) {
    var links = {};
    edges.forEach(function (e) {
        [[e.from, e.to], [e.to, e.from]].forEach(function (p) {
            if (p[0].indexOf('ghost:') === 0) { (links[p[0]] = links[p[0]] || {})[p[1]] = true; }
        });
    });
    return Object.keys(links).sort().map(function (id) { return { id: id, owners: Object.keys(links[id]) }; }).filter(function (g) {
        return box && pos[g.id] && (!inBox(box, pos[g.id]) || (!!bad && bad(pos[g.id]))) && g.owners.length > 1 &&
            g.owners.every(function (o) { return o.indexOf('dev:') === 0 && !!pos[o]; });
    });
}

// Places to try for such a node: rings around the middle of the devices that see it, only those inside box. A place from
// this list is not outside the box, so the next run leaves the node there. Each has .far, its distance from that middle.
function sharedCandidates(owners, pos, box) {
    var cx = 0, cy = 0;
    owners.forEach(function (o) { cx += pos[o].x / owners.length; cy += pos[o].y / owners.length; });
    var out = [{ x: cx, y: cy, far: 0 }];
    var reach = Math.hypot(box.right - box.left, box.bottom - box.top);
    for (var r = 60; r <= reach && out.length < 600; r += 60) {
        for (var k = 0; k < 24; k++) {
            var p = { x: cx + r * Math.cos(k * Math.PI / 12), y: cy + r * Math.sin(k * Math.PI / 12), far: r };
            if (inBox(box, p)) { out.push(p); }
        }
    }
    return out;
}

// Parallel links. Each link between the same two nodes gets its own lane, gap px from the next, centred on the straight
// line. links: [{id, from, to, layer}]. Returns {id: offset}, signed for the link's own from -> to direction, so a link
// stored the other way round still gets its own lane. A single link, or the middle one, is 0 (straight).
var LANE_ORDER = ['combined', 'lldp', 'bgp', 'ospf', 'ipsec', 'default', 'connected'];
function laneOffsets(links, gap) {
    var pairs = {}, out = {};
    function key(e) { return LANE_ORDER.indexOf(e.layer) + ' ' + e.id; }
    links.forEach(function (e) {
        var k = e.from < e.to ? e.from + '|' + e.to : e.to + '|' + e.from;
        (pairs[k] = pairs[k] || []).push(e);
    });
    Object.keys(pairs).forEach(function (k) {
        var list = pairs[k].sort(function (a, b) { return key(a) < key(b) ? -1 : 1; });
        list.forEach(function (e, i) {
            var offset = (i - (list.length - 1) / 2) * gap;
            out[e.id] = offset && e.from > e.to ? -offset : offset;
        });
    });
    return out;
}

// "Combine links" (constraint 53): the healthy links between the same two nodes, whichever way round they are stored.
// A link that is down or flapping is never combined. Returns {kept: links drawn on their own, groups: {pair: [links]}};
// a pair with only one healthy link keeps it as it is.
function combineLinks(edges) {
    var groups = {}, kept = [];
    function pair(e) {
        return (e.from < e.to ? [e.from, e.to] : [e.to, e.from]).map(encodeURIComponent).join('|');
    }
    edges.forEach(function (e) {
        if (e.up === false || e.flapping) { kept.push(e); return; }
        var k = pair(e);
        (groups[k] = groups[k] || []).push(e);
    });
    Object.keys(groups).forEach(function (k) {
        if (groups[k].length < 2) { kept.push(groups[k][0]); delete groups[k]; }
    });
    return { kept: kept, groups: groups };
}

// Devices connected the same way (constraint 75): the same neighbours, the same link types, and for a default route the same
// direction. Left out: a device with an AS (it has its AS box), with no link, or with a link that is down or flapping (a
// problem keeps its own line). nodes: [{id, asn}]; edges: [{from, to, layer, up, flapping}]. Returns [{ids, links: {other
// node: [edges]}}] for 2 or more alike; a group next to a group already taken is left alone, so no line runs box to box.
function sameWay(nodes, edges) {
    var alike = {}, taken = {}, out = [];
    nodes.forEach(function (n) {
        if (String(n.id).indexOf('dev:') !== 0 || (n.asn !== null && n.asn !== undefined)) { return; }
        var own = edges.filter(function (e) { return e.from === n.id || e.to === n.id; });
        if (!own.length || own.some(function (e) { return e.up === false || e.flapping; })) { return; }
        var key = own.map(function (e) {
            var other = e.from === n.id ? e.to : e.from;
            return other + ' ' + e.layer + (e.layer === 'default' ? (e.from === n.id ? ' out' : ' in') : '');
        }).sort().join('|');
        (alike[key] = alike[key] || []).push(n.id);
    });
    Object.keys(alike).sort().forEach(function (key) {
        var ids = alike[key].sort(), links = {};
        if (ids.length < 2) { return; }
        edges.forEach(function (e) {
            var mine = ids.indexOf(e.from) >= 0 ? e.to : (ids.indexOf(e.to) >= 0 ? e.from : null);
            if (mine !== null) { (links[mine] = links[mine] || []).push(e); }
        });
        if (Object.keys(links).some(function (o) { return taken[o] || ids.indexOf(o) >= 0; })) { return; }
        ids.forEach(function (id) { taken[id] = true; });
        out.push({ ids: ids, links: links });
    });
    return out;
}

// The box round a group's nodes (rects: {id: rect}), or null when it would also hold, or touch, another node.
function groupBox(ids, rects, pad) {
    if (ids.some(function (id) { return !rects[id]; })) { return null; }
    var box = ids.map(function (id) { return rects[id]; }).reduce(unionRect);
    box = { left: box.left - pad, right: box.right + pad, top: box.top - pad, bottom: box.bottom + pad };
    var others = Object.keys(rects).some(function (id) { return ids.indexOf(id) < 0 && rectsMeet(rects[id], box, 0); });
    return others ? null : box;
}

// Where the straight line from a point to the middle of a box meets the box's edge.
function boxEdge(from, box) {
    var to = { x: (box.left + box.right) / 2, y: (box.top + box.bottom) / 2 }, dx = to.x - from.x, dy = to.y - from.y;
    var tx = dx > 0 ? (box.left - from.x) / dx : (dx < 0 ? (box.right - from.x) / dx : 0);
    var ty = dy > 0 ? (box.top - from.y) / dy : (dy < 0 ? (box.bottom - from.y) / dy : 0);
    var t = Math.max(0, Math.min(1, Math.max(tx, ty)));
    return { x: from.x + dx * t, y: from.y + dy * t };
}

// The places of a tree layout (Hierarchical, Focus, one site of By site). order: the ids in breadth-first order;
// depth[id]: hops from the root; parent[id]: the node that reached it. A row follows the mean x of the nodes above that a
// node links to (opt.near; else its parent), so a branch stays together. A wide row (more than opt.maxCols columns) is wrapped into sub-rows: neighbours go in turn into
// sub-row 0, 1, ..., each sub-row shifted by a share of the column width. With opt.stagger a row of 4 or more nodes has
// at least two sub-rows, so a link between two of them does not run through the nodes between them. Returns {id: {x, y}}.
var TREE_STAGGER_FROM = 4;
// Places in the given order, each as close to its wish as the others allow (least squares) with at least gaps[i] between
// place i - 1 and place i (gaps[0] is not used): nodes that wish for the same place end up round it. With half, no place is
// further than that from 0, as long as the gaps fit.
function placeInOrder(wishes, gaps, half) {
    var runs = [], at = [];   // {sum, n}: neighbours that stand their gaps apart, moved as one; at[i]: the gaps before i
    wishes.forEach(function (wish, i) {
        at.push(i ? at[i - 1] + gaps[i] : 0);
        var run = { sum: wish - at[i], n: 1 };
        while (runs.length && runs[runs.length - 1].sum / runs[runs.length - 1].n >= run.sum / run.n) {
            var left = runs.pop();
            run = { sum: left.sum + run.sum, n: left.n + run.n };
        }
        runs.push(run);
    });
    var long = at[at.length - 1] || 0, room = half === undefined ? Infinity : Math.max(half, long / 2), out = [];
    runs.forEach(function (run) {
        var first = Math.min(room - long, Math.max(-room, run.sum / run.n));
        for (var k = 0; k < run.n; k++) { out.push(first + at[out.length]); }
    });
    return out;
}
// Two linked nodes of one row are drawn with a line bent off the row. A node between them that hangs from the same place
// and is linked to one of the two at most would have that line over it: it stands outside the pair, on the side it links to.
function keepPairs(ids, near, above) {
    ids.slice().forEach(function (a) {
        (near[a] || []).forEach(function (b) {
            var from = ids.indexOf(a), to = ids.indexOf(b);
            if (to < from + 2 || above(a) !== above(b)) { return; }
            ids.slice(from + 1, to).forEach(function (id) {
                var toA = (near[id] || []).indexOf(a) >= 0, toB = (near[id] || []).indexOf(b) >= 0;
                if ((toA && toB) || above(id) !== above(a)) { return; }
                ids.splice(ids.indexOf(id), 1);
                ids.splice(toA ? ids.indexOf(a) : ids.indexOf(b) + 1, 0, id);
            });
        });
    });
}
function treeRows(order, depth, parent, name, opt) {
    var rows = [], pos = {}, y = 0;
    order.forEach(function (id) { (rows[depth[id]] = rows[depth[id]] || []).push(id); });
    function subRows(ids) { return Math.max(1, Math.ceil(ids.length / opt.maxCols), opt.stagger && ids.length >= TREE_STAGGER_FROM ? 2 : 1); }
    // opt.leftRight: a row (a column there) under its parents is not longer than the longest one, or the map is drawn
    // smaller. Top down there is room to spare sideways, and the limit would add crossings.
    var half = !opt.leftRight ? undefined : Math.max.apply(null, rows.filter(Boolean).map(function (ids) { return (ids.length - 1) / 2 * opt.gapX / subRows(ids); }).concat(0));
    rows.forEach(function (ids) {
        function above(id) {
            var xs = ((opt.near && opt.near[id]) || []).filter(function (o) { return pos[o]; }).map(function (o) { return pos[o].x; });
            if (xs.length) { return xs.reduce(function (a, b) { return a + b; }, 0) / xs.length; }
            return parent[id] !== undefined && pos[parent[id]] ? pos[parent[id]].x : 0;
        }
        ids.sort(function (a, b) { return above(a) - above(b) || (name(a) < name(b) ? -1 : (name(a) > name(b) ? 1 : 0)); });
        keepPairs(ids, (opt.near || {}), above);
        var subs = subRows(ids);
        var step = opt.gapX / subs;
        // A row below stands under the nodes it links to; a wrapped one is spread evenly round the middle.
        // opt.apart(a, b): room two neighbours need on top of the step (one is in an AS box, the other is not).
        var xs = subs === 1 && depth[ids[0]] ? placeInOrder(ids.map(above), ids.map(function (id, i) {
            return step + (i && opt.apart ? opt.apart(ids[i - 1], id) : 0);
        }), half) : null;
        ids.forEach(function (id, k) { pos[id] = { x: xs ? xs[k] : (k - (ids.length - 1) / 2) * step, y: y + (k % subs) * opt.subGap }; });
        y += (subs - 1) * opt.subGap + opt.gapY;
    });
    return pos;
}

// A tree layout with AS areas on (constraint 63): a node with no AS must not sit inside an AS box, or it reads as a member. The
// boxes are the ones the page draws (asAreas over the nodes that have an AS, which never move). Each node with no AS that
// meets a box (grown by pad + AS_KEEP_ROOM, room for the title) moves along its own row (opt.vertical: its column, for left
// to right) to the nearest place clear of every box and every other node, at most opt.max px; one that finds none stays.
// pos: {id: {x, y}} is changed in place; asOf: {id: AS}; rectOf(p): the node's box. Returns {id: {x, y}} for the nodes moved.
var AS_KEEP_ROOM = 24, AS_KEEP_STEP = 20;
function keepOutOfAs(pos, asOf, rectOf, opt) {
    var o = Object.assign({ pad: 10, vertical: false, max: 1500 }, opt || {});   // a 60-device map needs about 1250
    var ids = Object.keys(pos).sort(), moved = {};
    var items = ids.filter(function (id) { return asOf[id] !== undefined; })
        .map(function (id) { return { id: id, asn: asOf[id], rect: rectOf(pos[id]) }; });
    var boxes = asAreas(items, 2 * o.pad).map(function (p) { return p.box; });
    function at(id, d) { return o.vertical ? { x: pos[id].x, y: pos[id].y + d } : { x: pos[id].x + d, y: pos[id].y }; }
    function inBox(rect) { return boxes.some(function (b) { return rectsMeet(rect, b, o.pad + AS_KEEP_ROOM); }); }
    function free(id, d) {
        var rect = rectOf(at(id, d));
        return !inBox(rect) && !ids.some(function (k) { return k !== id && rectsMeet(rect, rectOf(pos[k]), 0); });
    }
    ids.forEach(function (id) {
        if (asOf[id] !== undefined || !inBox(rectOf(pos[id]))) { return; }
        for (var d = AS_KEEP_STEP; d <= o.max; d += AS_KEEP_STEP) {
            var way = free(id, d) ? d : free(id, -d) ? -d : 0;   // the nearer side wins; a tie goes right (down)
            if (way) { pos[id] = at(id, way); moved[id] = pos[id]; return; }
        }
    });
    return moved;
}

// After the two calls below and above moved nodes along a row, the rows under it still have their old order, and their links
// cross. Row by row from the top, the nodes with no AS that hang from a row above swap places among themselves so they
// stand in the order of those nodes, where links then cross less. No new places are made; nodes with an AS stay. edges: [{from, to}]; vertical = left to
// right. Returns {id: {x, y}} for the nodes that changed place.
function followAbove(pos, asOf, edges, vertical) {
    var along = vertical ? 'x' : 'y', across = vertical ? 'y' : 'x', near = {}, rows = {}, moved = {};
    edges.forEach(function (e) { (near[e.from] = near[e.from] || []).push(e.to); (near[e.to] = near[e.to] || []).push(e.from); });
    function overs(id) {   // where the linked nodes of the rows above stand
        return (near[id] || []).filter(function (o) { return pos[o] && pos[o][along] < pos[id][along] - 1; }).map(function (o) { return pos[o][across]; });
    }
    function above(id) {
        var at = overs(id);
        return at.length ? at.reduce(function (a, b) { return a + b; }, 0) / at.length : null;
    }
    function crossed(ids) {   // pairs of links into this order of a row that cross
        var n = 0;
        ids.forEach(function (id, i) {
            ids.slice(i + 1).forEach(function (other) {
                overs(id).forEach(function (x) { overs(other).forEach(function (y) { if (x > y) { n++; } }); });
            });
        });
        return n;
    }
    Object.keys(pos).filter(function (id) { return asOf[id] === undefined; }).forEach(function (id) {
        var k = Math.round(pos[id][along]);
        (rows[k] = rows[k] || []).push(id);
    });
    Object.keys(rows).map(Number).sort(function (a, b) { return a - b; }).forEach(function (k) {
        var hung = rows[k].filter(function (id) { return above(id) !== null; }).sort(function (a, b) { return pos[a][across] - pos[b][across]; });
        var slots = hung.map(function (id) { return pos[id]; }), from = {};
        hung.forEach(function (id) { from[id] = above(id); });
        var next = hung.slice().sort(function (a, b) { return from[a] - from[b] || pos[a][across] - pos[b][across]; });
        if (crossed(next) >= crossed(hung)) { return; }   // only when links then cross less
        next.forEach(function (id, i) {
            if (hung[i] !== id) { moved[id] = slots[i]; }
        });
        Object.keys(moved).forEach(function (id) { if (hung.indexOf(id) >= 0) { pos[id] = moved[id]; } });
    });
    return moved;
}

// A tree layout with AS areas on (constraint 63), before keepOutOfAs: two AS boxes of different AS that sit side by side and would
// overlap when drawn (tree rows are closer together than a drawn box is wide) are pushed apart along the row (column, left to
// right). Only a part whose nodes all lie on one line is moved, the right one to the right, else the left one to the left; a box
// that spans rows is never pulled about, and two such boxes are left as they are. The nodes of that line from the box on (to the
// box) all move by the same amount, so the row keeps its order and spacing. Same arguments as keepOutOfAs; returns {id: {x, y}}
// for the nodes moved; stops after 60 rounds. A push that would put a node with an AS inside a box of another AS is not made.
var AS_SEP_ROOM = 36;   // map units left between the drawn boxes: enough to see that they are two
var AS_SEP_WIDE = 180;  // and this much more where the window has room (opt.room)
function separateAsBoxes(pos, asOf, rectOf, opt) {
    var o = Object.assign({ pad: 10, vertical: false }, opt || {});
    var lo = o.vertical ? 'top' : 'left', hi = o.vertical ? 'bottom' : 'right';
    var clo = o.vertical ? 'left' : 'top', chi = o.vertical ? 'right' : 'bottom', axis = o.vertical ? 'y' : 'x';
    var ids = Object.keys(pos).sort(), moved = {}, skip = {};
    function boxesOf() {
        var items = ids.filter(function (id) { return asOf[id] !== undefined; })
            .map(function (id) { return { id: id, asn: asOf[id], rect: rectOf(pos[id]) }; });
        return asAreas(items, 2 * o.pad);
    }
    function oneLine(part) {
        var mid = part.ids.map(function (id) { var r = rectOf(pos[id]); return (r[clo] + r[chi]) / 2; });
        return mid.every(function (m) { return Math.abs(m - mid[0]) < 1; });
    }
    // How many nodes with an AS lie inside a drawn box of another AS: a push that raises it makes the map worse.
    function inOthers(parts) {
        var n = 0;
        parts.forEach(function (p) {
            ids.forEach(function (id) {
                if (asOf[id] !== undefined && String(asOf[id]) !== String(p.asn) && rectsMeet(rectOf(pos[id]), p.box, o.pad)) { n++; }
            });
        });
        return n;
    }
    // opt.room: the map may be this long along the line without being zoomed out. What a line has left is shared between
    // the gaps of its boxes, so AS stand further apart where there is room for it.
    var wide = {};
    function lineOf(part) { var r = rectOf(pos[part.ids[0]]); return Math.round((r[clo] + r[chi]) / 2); }
    if (o.room) {
        var start = Math.min.apply(null, ids.map(function (id) { return pos[id][axis]; })), lines = {};
        boxesOf().filter(oneLine).forEach(function (p) { (lines[lineOf(p)] = lines[lineOf(p)] || []).push(p); });
        Object.keys(lines).forEach(function (k) {
            var row = lines[k].sort(function (a, b) { return a.box[lo] - b.box[lo]; });
            if (row.length < 2) { return; }
            var end = Math.max.apply(null, ids.filter(function (id) {
                var r = rectOf(pos[id]); return Math.abs((r[clo] + r[chi]) / 2 - k) < 1; }).map(function (id) { return pos[id][axis]; }));
            var spare = start + o.room - end;
            row.slice(1).forEach(function (p, i) { spare -= Math.max(0, 2 * o.pad + AS_SEP_ROOM - (p.box[lo] - row[i].box[hi])); });
            wide[k] = Math.max(0, Math.min(AS_SEP_WIDE, spare / (row.length - 1)));
        });
    }
    for (var round = 0; round < 60; round++) {
        var parts = boxesOf(), found = null;
        for (var a = 0; a < parts.length && !found; a++) {
            for (var b = a + 1; b < parts.length && !found; b++) {
                var first = parts[a].box[lo] <= parts[b].box[lo] ? parts[a] : parts[b], second = first === parts[a] ? parts[b] : parts[a];
                var gap = second.box[lo] - first.box[hi], sig = first.ids.join() + '|' + second.ids.join();
                var want = 2 * o.pad + AS_SEP_ROOM + (oneLine(first) && oneLine(second) && lineOf(first) === lineOf(second) ? wide[lineOf(first)] || 0 : 0);
                if (!skip[sig] && String(first.asn) !== String(second.asn) && gap < want - 0.5 && second.box[lo] > first.box[lo] &&
                    first.box[clo] < second.box[chi] && second.box[clo] < first.box[chi] && (oneLine(second) || oneLine(first))) {
                    found = oneLine(second) ? { box: second.box, by: want - gap, right: true, sig: sig }
                                            : { box: first.box, by: -(want - gap), right: false, sig: sig };
                }
            }
        }
        if (!found) { break; }
        var before = inOthers(parts), undo = {};
        ids.forEach(function (id) {
            var r = rectOf(pos[id]);
            var onWay = found.right ? r[lo] >= found.box[lo] : r[hi] <= found.box[hi];
            if (onWay && r[clo] < found.box[chi] && found.box[clo] < r[chi]) {
                undo[id] = pos[id];
                pos[id] = { x: pos[id].x + (axis === 'x' ? found.by : 0), y: pos[id].y + (axis === 'y' ? found.by : 0) };
            }
        });
        if (inOthers(boxesOf()) > before) {   // it would put a node into another AS's box: leave this pair as it is
            Object.keys(undo).forEach(function (id) { pos[id] = undo[id]; });
            skip[found.sig] = true;
        } else {
            Object.keys(undo).forEach(function (id) { moved[id] = pos[id]; });
        }
    }
    return moved;
}

// Free ("Tidy AS areas"): which AS block a node with no AS belongs under. ids: those nodes; asOf: {id: AS}; siteOf(id).
// It is the AS it links to most; a tie goes by the AS with most routers of its own site. A node that links only to other
// such nodes follows them, and one with no link at all goes by its site. Returns {id: AS}; a node with nothing to go by
// is left out.
function homeGroups(ids, edges, asOf, siteOf) {
    var near = {}, home = {}, siteCount = {};
    edges.forEach(function (e) {
        (near[e.from] = near[e.from] || []).push(e.to);
        (near[e.to] = near[e.to] || []).push(e.from);
    });
    Object.keys(asOf).forEach(function (id) {
        var s = siteOf(id);
        if (!s) { return; }
        siteCount[s] = siteCount[s] || {};
        siteCount[s][asOf[id]] = (siteCount[s][asOf[id]] || 0) + 1;
    });
    function pick(links, site) {
        var mine = siteCount[site] || {};
        var all = Object.keys(links).concat(Object.keys(mine)).filter(function (a, i, list) { return list.indexOf(a) === i; });
        all.sort(function (a, b) { return (links[b] || 0) - (links[a] || 0) || (mine[b] || 0) - (mine[a] || 0) || (a < b ? -1 : 1); });
        return all[0];
    }
    // One hop at a time: first the nodes linked to an AS, then those linked to them.
    var from = asOf, found = 1;
    while (found) {
        var next = {};
        ids.forEach(function (id) {
            if (home[id] !== undefined) { return; }
            var links = {};
            (near[id] || []).forEach(function (o) { if (from[o] !== undefined) { links[from[o]] = (links[from[o]] || 0) + 1; } });
            if (Object.keys(links).length) { next[id] = pick(links, siteOf(id)); }
        });
        found = Object.keys(next).length;
        Object.keys(next).forEach(function (id) { home[id] = next[id]; });
        from = home;
    }
    ids.forEach(function (id) {
        if (home[id] === undefined) { var best = pick({}, siteOf(id)); if (best !== undefined) { home[id] = best; } }
    });
    return home;
}

// vis puts the control point of a curvedCW / curvedCCW link at (r + 1) / 2 of its length, turned r * 90 degrees from the
// straight line; the curve's middle is half as far from the line as that point. This solves r for a middle `offset` px
// from the line, whatever the length. A short link cannot bow that far: r stops at LANE_MAX_R, or at maxR when given (the
// links along a row of a tree may leave their node sideways: ROW_MAX_R, so they clear its name).
var LANE_MAX_R = 0.6, ROW_MAX_R = 1;
function laneSmooth(offset, length, maxR) {
    if (!offset) { return false; }
    var want = Math.abs(offset) / Math.max(length, 1), low = 0, high = maxR || LANE_MAX_R;
    for (var i = 0; i < 30; i++) {
        var r = (low + high) / 2;
        if ((r + 1) * Math.sin(r * Math.PI / 2) / 4 < want) { low = r; } else { high = r; }
    }
    return { type: offset > 0 ? 'curvedCW' : 'curvedCCW', roundness: Math.round(low * 1000) / 1000 };
}

// A link that would run through a node that is not one of its ends bends round it; no node moves. All the links of a pair
// bend by the same amount, so their lanes stay side by side. links: [{id, from, to}]; pos: {node id: {x, y}}.
// Returns {id: extra offset}, signed for the link's own direction. The smallest bend that passes clear is taken, else the
// one that runs through the fewest nodes (straight when that is no worse).
// along ('x' or 'y', tree layouts): a pair that shares that coordinate is in one row (or column) of the tree. Its straight line
// would run through the name under the upper node, so it always bends, 70 px or more, off the row.
// names ({node id: half the width of its name, px}; with along): a line also keeps off the names of other nodes (below each
// node: NAME_TOP..NAME_BOTTOM px under its centre), and a row pair off the names of its own two ends too. A row pair may leave its node
// sideways (ROW_MAX_R), which is what takes the line clear of the name under it.
var BOW_STEPS = [0, 40, -40, 70, -70, 100, -100, 140, -140, 180, -180], BOW_ROW_STEPS = [70, -70, 100, -100], BOW_CLEAR = 24;
var NAME_TOP = 22, NAME_BOTTOM = 50, NAME_MARGIN = 4;
function rowPair(a, b, along) { return !!(a && b && along && Math.abs(a[along] - b[along]) < 1); }
function bowOffsets(links, pos, along, names) {
    var done = {}, out = {}, ids = Object.keys(pos);
    links.forEach(function (e) {
        var one = e.from < e.to ? e.from : e.to, other = one === e.from ? e.to : e.from, key = one + '|' + other;
        if (done[key] === undefined) {
            var a = pos[one], b = pos[other], best = 0, fewest = Infinity, steps = BOW_STEPS, byName = false, cap;
            if (rowPair(a, b, along)) {
                byName = !!names;
                steps = BOW_ROW_STEPS;
                cap = ROW_MAX_R;   // drawn with the same cap (the page's laneFit), so what is tested is what is seen
            }
            if (a && b) {
                var length = Math.hypot(b.x - a.x, b.y - a.y), reach = BOW_STEPS[BOW_STEPS.length - 2] + BOW_CLEAR;
                var close = ids.filter(function (id) {
                    var p = pos[id];
                    return id !== one && id !== other && p.x > Math.min(a.x, b.x) - reach && p.x < Math.max(a.x, b.x) + reach &&
                        p.y > Math.min(a.y, b.y) - reach && p.y < Math.max(a.y, b.y) + reach;
                });
                var samples = byName ? 60 : Math.max(12, Math.min(60, Math.round(length / 20)));
                // a few px of margin: the samples are px apart, a corner of the name must not slip between two of them
                var onName = function (q, id) {
                    var c = pos[id], half = (names[id] || 0) + NAME_MARGIN;
                    return q.x > c.x - half && q.x < c.x + half && q.y > c.y + NAME_TOP - NAME_MARGIN && q.y < c.y + NAME_BOTTOM + NAME_MARGIN;
                };
                for (var i = 0; i < steps.length && fewest > 0; i++) {
                    var smooth = laneSmooth(steps[i], length, cap), line = [];
                    for (var k = 1; k < samples; k++) { line.push(curvePoint(a, b, smooth, k / samples)); }
                    var hits = close.filter(function (id) {
                        return line.some(function (q) {
                            return Math.hypot(q.x - pos[id].x, q.y - pos[id].y) < BOW_CLEAR || (names && onName(q, id));
                        });
                    }).length;
                    if (byName) { hits += [one, other].filter(function (id) { return line.some(function (q) { return onName(q, id); }); }).length; }
                    if (hits < fewest) { fewest = hits; best = steps[i]; }
                }
            }
            done[key] = best;
        }
        out[e.id] = done[key] && e.from > e.to ? -done[key] : done[key];
    });
    return out;
}

// Does leaving out that layer cut a known device off? True when the devices fall into more separate parts with only the
// `shown` layers than with `layer` as well. A path through an unknown node or a subnet dot counts: it is on the map.
function cutOffWithout(edges, shown, layer) {
    function parts(layers) {
        var up = {};
        function top(id) { if (up[id] === undefined) { up[id] = id; } while (up[id] !== id) { up[id] = up[up[id]]; id = up[id]; } return id; }
        edges.forEach(function (e) {
            if (shown.indexOf(e.layer) < 0 && e.layer !== layer) { return; }
            var a = top(e.from), b = top(e.to);
            if (layers.indexOf(e.layer) >= 0 && a !== b) { up[a] = b; }
        });
        var found = {};
        Object.keys(up).forEach(function (id) { if (id.indexOf('dev:') === 0) { found[top(id)] = true; } });
        return Object.keys(found).length;
    }
    return parts(shown) > parts(shown.concat(layer));
}

// The point at t (0..1) of the link from a to b drawn with that smooth (false = straight).
function curvePoint(a, b, smooth, t) {
    var r = (smooth && smooth.roundness) || 0;
    if (!r) { return { x: a.x + (b.x - a.x) * t, y: a.y + (b.y - a.y) * t }; }
    var side = smooth.type === 'curvedCCW' ? -1 : 1, turn = r * Math.PI / 2, reach = (r + 1) / 2;
    var dx = b.x - a.x, dy = b.y - a.y;
    var vx = a.x + reach * (Math.cos(turn) * dx + side * Math.sin(turn) * dy);
    var vy = a.y + reach * (Math.cos(turn) * dy - side * Math.sin(turn) * dx);
    return { x: (1 - t) * (1 - t) * a.x + 2 * (1 - t) * t * vx + t * t * b.x,
             y: (1 - t) * (1 - t) * a.y + 2 * (1 - t) * t * vy + t * t * b.y };
}

// Which address a link arrives at, for a device that links reach on two or more: a default route names its next hop, a BGP,
// OSPF or IPsec report names the other end's address. edges: [{id, from, to, layer, details}]; hostnames: {node id: name}.
// Returns [{edge, node, ip, text}]; text drops the leading parts all of that device's addresses share, keeping at least two.
function arrivalTags(edges, hostnames) {
    var at = {}, out = [], seen = {};
    edges.forEach(function (e) {
        (e.details || []).forEach(function (d) {
            var ip = e.layer === 'default' ? d.next_hop : d.peer_ip;
            var node = e.layer === 'default' || hostnames[e.from] === d.reported_by ? e.to : e.from;
            var key = e.id + '|' + node + '|' + ip;
            if (!ip || String(node).indexOf('dev:') !== 0 || seen[key]) { return; }
            seen[key] = true;
            (at[node] = at[node] || []).push({ edge: e.id, node: node, ip: ip });
        });
    });
    Object.keys(at).forEach(function (node) {
        var parts = at[node].map(function (t) { return t.ip.split('.'); });
        if (at[node].every(function (t) { return t.ip === at[node][0].ip; })) { return; }
        var same = 0;
        while (same < 2 && parts.every(function (p) { return p[same] === parts[0][same]; })) { same++; }
        at[node].forEach(function (t, i) { t.text = (same ? '.' : '') + parts[i].slice(same).join('.'); out.push(t); });
    });
    return out;
}

// Link labels that do not cover each other. items: [{id, w, h, spots: [{x, y}]}], most important first, spots best first;
// obstacles: boxes no label should cover (nodes with their names, area titles). Each label takes the first spot that is
// free, else the one covering the least. An item with a gap wants that much clear between itself and the other labels too:
// the first of its spots that has it wins, else the first free one. A gap is not worth a label far from its line: only spots
// within GAP_REACH label heights of the first GAP_ON_LINE ones (the places on the line) count for it. Returns {id: box}.
var GAP_ON_LINE = 7, GAP_REACH = 4;
function placeLabels(items, obstacles) {
    var taken = obstacles.slice(), labels = [], out = {};
    function covered(box, list) {
        return list.reduce(function (sum, o) {
            var w = Math.min(box.right, o.right) - Math.max(box.left, o.left);
            var h = Math.min(box.bottom, o.bottom) - Math.max(box.top, o.top);
            return sum + (w > 0 && h > 0 ? w * h : 0);
        }, 0);
    }
    items.forEach(function (it) {
        var best = null, roomy = null, gap = it.gap || 0;
        function byLine(p) {
            return it.spots.slice(0, GAP_ON_LINE).some(function (q) {
                return Math.abs(p.y - q.y) <= GAP_REACH * it.h && Math.abs(p.x - q.x) <= it.w / 2 + GAP_REACH * it.h;
            });
        }
        for (var i = 0; i < it.spots.length; i++) {
            if (roomy || (best && best.cover === 0 && !gap)) { break; }
            var p = it.spots[i];
            var box = { left: p.x - it.w / 2, right: p.x + it.w / 2, top: p.y - it.h / 2, bottom: p.y + it.h / 2 };
            var cover = covered(box, taken);
            if (!best || cover < best.cover) { best = { box: box, cover: cover }; }
            if (gap && cover === 0 && byLine(p) &&
                !covered({ left: box.left - gap, right: box.right + gap, top: box.top - gap, bottom: box.bottom + gap }, labels)) { roomy = box; }
        }
        var chosen = roomy || (best && best.box);
        if (chosen) { out[it.id] = chosen; taken.push(chosen); labels.push(chosen); }
    });
    return out;
}

// First places for nodes that have none (Free: physics starts from them). Left to vis they start round the middle of the
// map, on top of the nodes that are placed; here they start in rows under the placed map, at its left edge, and physics
// settles them from there. ids: the nodes to seed; placed: [{x, y}] of the nodes that have a place. Returns {id: {x, y}};
// nothing when nothing is placed (a map with no place at all is laid out as before).
var SEED_GAP = 220;
function seedBelow(ids, placed, opt) {
    var o = Object.assign({ per: 8, gapX: 170, gapY: 160 }, opt || {}), out = {};
    if (!placed.length) { return out; }
    var left = Math.min.apply(null, placed.map(function (p) { return p.x; }));
    var top = Math.max.apply(null, placed.map(function (p) { return p.y; })) + SEED_GAP;
    ids.slice().sort().forEach(function (id, k) {
        out[id] = { x: left + (k % o.per) * o.gapX, y: top + Math.floor(k / o.per) * o.gapY };
    });
    return out;
}

// After physics settles, a few new devices can sit on each other (each is pulled to its linked hub). Moves the ones in ids
// that meet another node's icon-and-name box to the nearest free place on rings round where they are, facing away from the
// middle of the map first. Nodes not in ids never move. Returns {id: {x, y}} for the ones moved; one that finds no free place stays.
var SPREAD_W = 80, SPREAD_UP = 30, SPREAD_DOWN = 55, SPREAD_RINGS = [100, 170, 240, 310];
function spreadFree(ids, pos) {
    var all = Object.keys(pos), out = {}, cx = 0, cy = 0;
    all.forEach(function (k) { cx += pos[k].x; cy += pos[k].y; });
    cx /= Math.max(all.length, 1); cy /= Math.max(all.length, 1);
    function clash(id, x, y) {
        return all.some(function (k) {
            return k !== id && Math.abs(pos[k].x - x) < 2 * SPREAD_W && pos[k].y - y < SPREAD_DOWN + SPREAD_UP && y - pos[k].y < SPREAD_DOWN + SPREAD_UP;
        });
    }
    ids.slice().sort().forEach(function (id) {
        var p = pos[id];
        if (!p || !clash(id, p.x, p.y)) { return; }
        var base = Math.atan2(p.y - cy, p.x - cx);
        for (var r = 0; r < SPREAD_RINGS.length; r++) {
            for (var k = 0; k < 16; k++) {
                var a = base + (k % 2 ? 1 : -1) * Math.ceil(k / 2) * Math.PI / 8;   // away from the middle first, then either side
                var x = p.x + SPREAD_RINGS[r] * Math.cos(a), y = p.y + SPREAD_RINGS[r] * Math.sin(a);
                if (!clash(id, x, y)) { pos[id] = { x: x, y: y }; out[id] = pos[id]; return; }
            }
        }
    });
    return out;
}

if (typeof module !== 'undefined') {
    module.exports = { sameWay: sameWay, groupBox: groupBox, boxEdge: boxEdge, followAbove: followAbove, arrivalTags: arrivalTags, spreadFree: spreadFree, seedBelow: seedBelow, rowPair: rowPair, ROW_MAX_R: ROW_MAX_R, unionRect: unionRect, rectsMeet: rectsMeet, asAreas: asAreas, deviceBox: deviceBox, inBox: inBox,
                       sharedOutliers: sharedOutliers, sharedCandidates: sharedCandidates, laneOffsets: laneOffsets, laneSmooth: laneSmooth,
                       curvePoint: curvePoint, placeLabels: placeLabels, combineLinks: combineLinks,
                       treeRows: treeRows, separateAsBoxes: separateAsBoxes, keepOutOfAs: keepOutOfAs, homeGroups: homeGroups,
                       bowOffsets: bowOffsets, cutOffWithout: cutOffWithout };
}
