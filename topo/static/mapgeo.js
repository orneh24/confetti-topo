// Geometry of the topology map: the boxes of the AS areas, where a far-off shared unknown node may go, the lanes of
// parallel links and the places of link labels. No page or network access, so dev/regress.py runs it with node (R62,
// R63, R69). Only the topology page loads it.

function unionRect(a, b) {
    return { left: Math.min(a.left, b.left), top: Math.min(a.top, b.top), right: Math.max(a.right, b.right), bottom: Math.max(a.bottom, b.bottom) };
}

function rectsMeet(a, b, gap) {
    return a.left < b.right + gap && a.right > b.left - gap && a.top < b.bottom + gap && a.bottom > b.top - gap;
}

// The AS areas. items: [{id, asn, rect}], one per node that has an AS. Returns [{asn, box, ids}].
// One box per AS, unless boxes of two different AS would meet: then the box with the widest empty gap between its nodes
// is split there, until nothing meets or what still meets is single nodes. Parts of one AS that did not need to be
// apart are then joined again. No node moves.
var JOIN_SLACK = 2000;   // px² of extra cover a join may add: a sliver along an edge that already touches
function asAreas(items, gap) {
    function make(members) {
        return { asn: members[0].asn, members: members, box: members.map(function (m) { return m.rect; }).reduce(unionRect) };
    }
    var byAs = {};
    items.slice().sort(function (a, b) { return a.id < b.id ? -1 : 1; }).forEach(function (it) {
        (byAs[it.asn] = byAs[it.asn] || []).push(it);
    });
    var parts = Object.keys(byAs).map(function (asn) { return make(byAs[asn]); });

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
    return parts.map(function (p) {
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

// Unknown nodes that may be moved: seen by two or more nodes, all of them known devices, and lying outside box.
// Returns [{id, owners}].
function sharedOutliers(edges, pos, box) {
    var links = {};
    edges.forEach(function (e) {
        [[e.from, e.to], [e.to, e.from]].forEach(function (p) {
            if (p[0].indexOf('ghost:') === 0) { (links[p[0]] = links[p[0]] || {})[p[1]] = true; }
        });
    });
    return Object.keys(links).sort().map(function (id) { return { id: id, owners: Object.keys(links[id]) }; }).filter(function (g) {
        return box && pos[g.id] && !inBox(box, pos[g.id]) && g.owners.length > 1 &&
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

// vis puts the control point of a curvedCW / curvedCCW link at (r + 1) / 2 of its length, turned r * 90 degrees from the
// straight line; the curve's middle is half as far from the line as that point. This solves r for a middle `offset` px
// from the line, whatever the length. A short link cannot bow that far: r stops at LANE_MAX_R.
var LANE_MAX_R = 0.6;
function laneSmooth(offset, length) {
    if (!offset) { return false; }
    var want = Math.abs(offset) / Math.max(length, 1), low = 0, high = LANE_MAX_R;
    for (var i = 0; i < 30; i++) {
        var r = (low + high) / 2;
        if ((r + 1) * Math.sin(r * Math.PI / 2) / 4 < want) { low = r; } else { high = r; }
    }
    return { type: offset > 0 ? 'curvedCW' : 'curvedCCW', roundness: Math.round(low * 1000) / 1000 };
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

// Link labels that do not cover each other. items: [{id, w, h, spots: [{x, y}]}], most important first, spots best first;
// obstacles: boxes no label should cover (nodes with their names, area titles). Each label takes the first spot that is
// free, else the one covering the least. Returns {id: box}.
function placeLabels(items, obstacles) {
    var taken = obstacles.slice(), out = {};
    function covered(box) {
        return taken.reduce(function (sum, o) {
            var w = Math.min(box.right, o.right) - Math.max(box.left, o.left);
            var h = Math.min(box.bottom, o.bottom) - Math.max(box.top, o.top);
            return sum + (w > 0 && h > 0 ? w * h : 0);
        }, 0);
    }
    items.forEach(function (it) {
        var best = null;
        for (var i = 0; i < it.spots.length && !(best && best.cover === 0); i++) {
            var p = it.spots[i];
            var box = { left: p.x - it.w / 2, right: p.x + it.w / 2, top: p.y - it.h / 2, bottom: p.y + it.h / 2 };
            var cover = covered(box);
            if (!best || cover < best.cover) { best = { box: box, cover: cover }; }
        }
        if (best) { out[it.id] = best.box; taken.push(best.box); }
    });
    return out;
}

if (typeof module !== 'undefined') {
    module.exports = { unionRect: unionRect, rectsMeet: rectsMeet, asAreas: asAreas, deviceBox: deviceBox, inBox: inBox,
                       sharedOutliers: sharedOutliers, sharedCandidates: sharedCandidates, laneOffsets: laneOffsets, laneSmooth: laneSmooth,
                       curvePoint: curvePoint, placeLabels: placeLabels, combineLinks: combineLinks };
}
