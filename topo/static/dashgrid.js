// Dashboard widgets you can move and resize. Loaded by the dashboard (and in confetti-topo the device page, with page: 'device').
//
// Move: drag a widget by its title bar; the other widgets shift to make room (the grid order changes, nothing floats).
// Drop it on another widget (that widget gets an outline; on a full-width widget only its middle band counts) and the two, with
// the widgets that were on that row when the drag began, share the row: each gets the columns its content needs and the spare
// ones are split between them. Dropped above or below a full-width widget it only changes the order. The page scrolls while the
// pointer is held near its top or bottom edge. Escape puts everything back.
// Resize: drag the corner. The width snaps to whole grid columns (a width of all the columns is kept as "the full row", at any
// window width); the height is free and the widget scrolls inside when it is smaller than its content. Only what you drag is
// saved: a sideways drag leaves the height automatic and the other way round (SLACK_PX of movement is ignored). The page
// scrolls near its edges here too, the mouse wheel works, and Escape cancels. Double-click the corner to give one widget its
// size back. A widget with a height of its own is not stretched to its row. A widget at the right edge is widened by one
// column by pushing the corner against the edge of the window.
// Auto sort layout (only when the page passes autoSort: true): a best-effort tidy-up. It keeps the widgets' order as far as it
// can: each row starts with the next widget, and later ones that fit the free columns and are of similar height join it (so a
// widget only moves forward to fill a gap). Saved heights and widths are dropped. Each widget is measured for the columns its
// content needs (no sideways scroll) and is never made narrower than that. A row that is not full is widened to fill it, tall
// full-width widgets get a row of their own, up to three short ones share one, and every widget is stretched to its row's
// height (state.fill).
// While the arrangement is Auto sort's own (state.auto) it is sorted again when a widget is folded or opened (the class
// "collapsed") and when the window width changes the number of columns. It always starts from the order before the first sort
// (state.base), so folding and opening again, or a narrow window and back, give the same result. Moving or resizing a widget
// makes the arrangement yours: it is not sorted again until you press the button.
// An arrangement made for another number of columns (state.cols) is shown without its row pins, so it cannot leave holes.
// Remembered in this browser only (localStorage), so a new browser sees the default layout. "Reset layout" clears it.
// "Lock layout" (state.locked) freezes the arrangement: no moving, no resizing, no re-sort when a widget is folded or opened,
// and Reset / Auto sort are disabled until "Unlock layout". Folding still works; the other widgets stay where they are.
//
// A widget is a `.section` with a `data-box="<id>"` and a `.section-header`; the page's own code only touches the
// elements inside the widgets, so its refresh never undoes the arrangement. Pointer events, so touch works too.
// The SAME file is used by confetti-topo and confetti-traffic: keep the two identical.
var DashGrid = (function () {
    var box, cfg, state = blank();
    var FULL = 99;   // a saved span of "all the columns, however many there are"
    var SLACK_PX = 6;   // pointer movement on the resize grip that changes nothing in that direction
    var EDGE_PX = 70;   // the page scrolls while the pointer is this close to its top or bottom
    var busy = false;   // a move or a resize is going on
    var LOAD_MS = 1500;   // how long a page is given to fill its widgets

    function blank() {
        return { order: [], span: {}, height: {}, row: {}, rows: {}, fill: false, locked: false, auto: false, cols: 0, base: [] };
    }

    var CSS =
        '.dg-bar { display: flex; justify-content: flex-end; padding: 8px 24px 0; }' +
        '.dg-bar button { font-size: 11px; }' +
        '.dg-on .section { position: relative; }' +
        '.dg-on .section-header { cursor: grab; touch-action: none; user-select: none; -webkit-user-select: none; }' +
        // The widget being dragged stays in the grid as the drop place: its content is hidden and it shows a grid pattern.
        '.dg-on .section.dg-drag { outline: 2px dashed var(--text-dim); outline-offset: -2px;' +
        '  background-image: repeating-linear-gradient(0deg, transparent 0 19px, rgba(128,128,128,.35) 19px 20px),' +
        '  repeating-linear-gradient(90deg, transparent 0 19px, rgba(128,128,128,.35) 19px 20px); }' +
        '.dg-on .section.dg-drag > * { visibility: hidden; }' +
        // A copy of it follows the pointer.
        '.dg-ghost { position: fixed; z-index: 10000; margin: 0; opacity: .85; pointer-events: none; box-shadow: 0 8px 24px rgba(0,0,0,.4); }' +
        '.dg-on .section.dg-join { outline: 2px solid var(--blue, var(--text-dim)); outline-offset: -2px; }' +
        'body.dg-moving, body.dg-moving * { user-select: none; -webkit-user-select: none; cursor: grabbing !important; }' +
        'body.dg-sizing, body.dg-sizing * { user-select: none; -webkit-user-select: none; cursor: nwse-resize !important; }' +
        '.dg-resize { position: absolute; right: 0; bottom: 0; width: 16px; height: 16px; cursor: nwse-resize; touch-action: none;' +
        '  background: linear-gradient(135deg, transparent 0 45%, var(--text-dim) 45% 55%, transparent 55% 70%, var(--text-dim) 70% 80%, transparent 80%); opacity: .7; }' +
        '.dg-resize:hover { opacity: 1; }' +
        // After Auto sort a widget is stretched to the height of its grid row, so a short one leaves no gap under it.
        '.dg-on.dg-fill > .section[data-box] { align-self: stretch; }' +
        // A widget the page folded (class "collapsed": only its title bar shows) keeps its own small height and has no grip.
        '.dg-on.dg-fill > .section[data-box].collapsed { align-self: start; }' +
        '.dg-on .section.collapsed > .dg-resize { display: none; }' +
        '.dg-on.dg-locked .section-header { cursor: auto; }' +
        '.dg-on.dg-locked .dg-resize { display: none; }';

    // One saved layout per page: cfg.page names it ('dashboard' when not given, the key the dashboard has always used).
    function key() { return cfg.prefix + '-' + (cfg.page || 'dashboard') + '-layout'; }

    function load() {
        try {
            var s = JSON.parse(localStorage.getItem(key()));
            if (s && typeof s === 'object') {
                state = { order: Array.isArray(s.order) ? s.order : [], span: s.span || {}, height: s.height || {}, row: s.row || {}, rows: s.rows || {}, fill: !!s.fill, locked: !!s.locked,
                    // A layout saved before these were kept: a filled one came from Auto sort.
                    auto: s.auto === undefined ? !!s.fill : !!s.auto, cols: s.cols || 0, base: Array.isArray(s.base) ? s.base : [] };
            }
        } catch (e) { /* not remembered */ }
    }

    function save() {
        try { localStorage.setItem(key(), JSON.stringify(state)); } catch (e) { /* not remembered */ }
    }

    function boxes() { return Array.prototype.slice.call(box.querySelectorAll(':scope > .section[data-box]')); }

    // The columns the page's CSS gives the grid. The widgets' own sizes are taken off while counting: one that spans more
    // columns than there are (set for a wider window) makes the grid add columns of its own, and they would be counted.
    function columns() {
        var all = boxes(), saved = all.map(function (el) { return [el.style.gridColumn, el.style.gridRow]; });
        all.forEach(function (el) { el.style.gridColumn = ''; el.style.gridRow = ''; });
        var n = Math.max(1, getComputedStyle(box).gridTemplateColumns.split(' ').filter(Boolean).length);
        all.forEach(function (el, i) { el.style.gridColumn = saved[i][0]; el.style.gridRow = saved[i][1]; });
        return n;
    }

    // The width of one column. Worked out, not read: auto-fit gives an empty column 0 px and makes the others wider.
    function unitWidth() {
        var cs = getComputedStyle(box), cols = columns();
        var width = box.clientWidth - (parseFloat(cs.paddingLeft) || 0) - (parseFloat(cs.paddingRight) || 0);
        return (width - (parseFloat(cs.columnGap) || 0) * (cols - 1)) / cols;
    }

    // Put the saved size on one box. A span wider than the columns now on screen is the full row (a span past the
    // last column would make the grid add columns of its own).
    // A widget that starts a row (state.row: the first of widgets that were joined on one row) is pinned to column 1, so the
    // row it was joined on is not shared with the widget before it. Pins only hold at the column count they were made for.
    function colValue(id, span, cols) {
        if (!span) { return ''; }
        if (span >= cols) { return '1 / -1'; }
        return state.row[id] && (!state.cols || state.cols === cols) ? '1 / span ' + span : 'span ' + span;
    }

    function applySize(el) {
        var id = el.getAttribute('data-box');
        var cols = columns();
        el.style.gridColumn = colValue(id, state.span[id], cols);
        // A tall widget may span the grid rows of widgets stacked beside it (a layout saved by an earlier Auto sort).
        el.style.gridRow = state.rows[id] > 1 && cols > 1 && (!state.cols || state.cols === cols) ? 'span ' + state.rows[id] : '';
        el.style.alignSelf = state.height[id] ? 'start' : '';   // a height of its own: not stretched to the row
        var body = el.querySelector('.section-body');
        if (body) {
            body.style.height = state.height[id] ? state.height[id] + 'px' : '';
        }
    }

    // The viewer moved or resized something: the arrangement is theirs now, made for the columns on screen.
    function takeOver() {
        var cols = columns();
        if (state.cols && state.cols !== cols) { state.row = {}; state.rows = {}; }
        state.cols = cols;
        state.auto = false;
        state.base = [];
    }

    function applyAll() {
        var byId = {};
        boxes().forEach(function (el) { byId[el.getAttribute('data-box')] = el; });
        // Saved order first; widgets it does not know (a new one) stay after, in page order.
        var seen = {};
        state.order.forEach(function (id) {
            if (byId[id] && !seen[id]) { box.appendChild(byId[id]); seen[id] = true; }
        });
        boxes().forEach(function (el) {
            if (!seen[el.getAttribute('data-box')]) { box.appendChild(el); }
        });
        boxes().forEach(applySize);
        box.classList.toggle('dg-fill', !!state.fill);
    }

    function saveOrder() {
        state.order = boxes().map(function (el) { return el.getAttribute('data-box'); });
        save();
    }

    // Scroll the page while the pointer is near its top or bottom edge, also when the pointer is held still.
    function edgeScroll(y) {
        var before = window.scrollY;
        if (y < EDGE_PX) { window.scrollBy(0, -14); }
        else if (y > window.innerHeight - EDGE_PX) { window.scrollBy(0, 14); }
        return window.scrollY !== before;
    }

    // ---- move ----------------------------------------------------------------------------------------------
    // The dragged widget was dropped on the middle of `target`: it, `target` and the widgets that were on target's row when
    // the drag began (`mates`) share that row. Each gets the columns its content needs, the spare ones go to the narrowest.
    // More widgets than columns (or a one-column grid) means nothing is resized.
    function joinRow(el, target, mates) {
        var cols = columns();
        var group = boxes().filter(function (b) { return b === el || b === target || mates.indexOf(b) >= 0; });
        if (cols < 2 || group.length < 2 || group.length > cols) { return; }
        // Keep them next to each other, in the order they are in now.
        var after = group[0];
        group.slice(1).forEach(function (b) { box.insertBefore(b, after.nextSibling); after = b; });
        group.forEach(function (b) {
            var id = b.getAttribute('data-box');
            delete state.row[id];
            delete state.rows[id];
            b.style.gridRow = '';
        });
        var needs = group.map(function (b) {
            if (b.classList.contains('collapsed')) { return 1; }
            var saved = b.style.gridColumn;
            b.style.gridColumn = 'span 1';
            var n = needColumns(b, cols);
            b.style.gridColumn = saved;
            return n;
        });
        var total = needs.reduce(function (a, n) { return a + n; }, 0);
        if (total > cols) { needs = group.map(function () { return 1; }); total = group.length; }
        for (var spare = cols - total; spare > 0; spare--) { needs[needs.indexOf(Math.min.apply(null, needs))]++; }
        group.forEach(function (b, i) {
            var id = b.getAttribute('data-box');
            state.span[id] = needs[i];
            if (i === 0) { state.row[id] = true; }
        });
        group.forEach(applySize);
    }

    function startMove(ev, el) {
        var x0 = ev.clientX, y0 = ev.clientY, moving = false, join = null, ghost = null, gx = 0, gy = 0, timer = null;
        var last = { clientX: x0, clientY: y0 };
        var startOrder = boxes(), tops = new Map();   // where everything was before the widgets start moving around
        startOrder.forEach(function (b) { tops.set(b, b.getBoundingClientRect().top); });

        function setJoin(t) {
            if (join === t) { return; }
            if (join) { join.classList.remove('dg-join'); }
            join = t;
            if (join) { join.classList.add('dg-join'); }
        }

        // The pointer is over no widget: if it is level with a row, it is in that row's empty space (right of the last
        // widget or left of the first). Put the dragged widget next to them there and the grid fills the free columns.
        function emptySpace(e) {
            var row = boxes().filter(function (b) {
                var r = b.getBoundingClientRect();
                return e.clientY >= r.top && e.clientY <= r.bottom;
            });
            if (!row.length) { return; }
            setJoin(null);
            var end_ = row[row.length - 1], first = row[0];
            if (e.clientX > end_.getBoundingClientRect().right) {
                if (end_ !== el) { box.insertBefore(el, end_.nextSibling); }
            } else if (e.clientX < first.getBoundingClientRect().left) {
                if (first !== el) { box.insertBefore(el, first); }
            }
        }

        function over(e) {
            var t = document.elementFromPoint(e.clientX, e.clientY);
            var target = t && t.closest ? t.closest('.section[data-box]') : null;
            if (!target) { emptySpace(e); return; }
            if (target === el || target.parentNode !== box) { return; }
            var r = target.getBoundingClientRect();
            var fy = (e.clientY - r.top) / r.height;
            var full = r.width > box.clientWidth * 0.8;
            // Share this widget's row: most of a widget that is already beside another one, the middle band of a full-width widget
            // (its top and bottom edges there mean "above" and "below").
            setJoin(full ? (fy > 0.3 && fy < 0.7 ? target : null) : (fy > 0.15 && fy < 0.85 ? target : null));
            // A widget that fills the row is passed on the way down; widgets side by side on the way across.
            var after = full ? e.clientY > r.top + r.height / 2 : e.clientX > r.left + r.width / 2;
            box.insertBefore(el, after ? target.nextSibling : target);
        }

        function move(e) {
            last = { clientX: e.clientX, clientY: e.clientY };
            if (!moving) {
                if (Math.abs(e.clientX - x0) + Math.abs(e.clientY - y0) < 5) { return; }
                moving = true;
                busy = true;
                var r = el.getBoundingClientRect();
                gx = x0 - r.left; gy = y0 - r.top;
                ghost = el.cloneNode(true);
                ghost.classList.add('dg-ghost');
                ghost.style.width = r.width + 'px';
                ghost.style.height = r.height + 'px';
                ghost.style.gridColumn = '';
                document.body.appendChild(ghost);
                el.classList.add('dg-drag');
                document.body.classList.add('dg-moving');
                timer = setInterval(function () { if (edgeScroll(last.clientY)) { over(last); } }, 30);
            }
            ghost.style.left = (e.clientX - gx) + 'px';
            ghost.style.top = (e.clientY - gy) + 'px';
            over(e);
        }

        function scrolled() { if (moving) { over(last); } }   // the mouse wheel moves the widgets under the pointer

        function finish() {
            document.removeEventListener('pointermove', move);
            document.removeEventListener('pointerup', end);
            document.removeEventListener('pointercancel', cancel);
            document.removeEventListener('keydown', key_, true);
            window.removeEventListener('scroll', scrolled);
            clearInterval(timer);
            busy = false;
            if (!moving) { return false; }
            moving = false;
            el.classList.remove('dg-drag');
            if (ghost) { ghost.remove(); ghost = null; }
            document.body.classList.remove('dg-moving');
            return true;
        }

        function end() {
            var target = join;
            setJoin(null);
            if (!finish()) { return; }
            // Back where it started and joined to nothing: nothing changed.
            var same = boxes().every(function (b, i) { return b === startOrder[i]; });
            if (same && !target) { return; }
            takeOver();
            var id = el.getAttribute('data-box');
            delete state.row[id];   // it moved: no longer pinned to a row start
            delete state.rows[id];   // nor spanning the rows of widgets it is no longer beside
            if (target) {
                var top = tops.get(target);
                joinRow(el, target, startOrder.filter(function (b) { return b !== el && Math.abs(tops.get(b) - top) < 6; }));
            }
            boxes().forEach(applySize);
            saveOrder();
        }

        function cancel() {
            setJoin(null);
            if (finish()) { startOrder.forEach(function (b) { box.appendChild(b); }); }
        }

        function key_(e) {
            if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); cancel(); }
        }

        // On the document, not the header with pointer capture: moving the widget in the DOM (insertBefore) makes the
        // browser drop the capture, and the drag would never see its pointerup.
        document.addEventListener('pointermove', move);
        document.addEventListener('pointerup', end);
        document.addEventListener('pointercancel', cancel);
        document.addEventListener('keydown', key_, true);
        window.addEventListener('scroll', scrolled);
    }

    // ---- resize --------------------------------------------------------------------------------------------
    function startSize(ev, el, grip) {
        var id = el.getAttribute('data-box');
        var r0 = el.getBoundingClientRect();
        var body = el.querySelector('.section-body');
        var head = el.querySelector('.section-header');
        // Page positions, so that scrolling during the drag counts.
        var x0 = ev.clientX + window.scrollX, y0 = ev.clientY + window.scrollY;
        var last = { clientX: ev.clientX, clientY: ev.clientY };
        var gap = parseFloat(getComputedStyle(box).columnGap) || 0;
        var unit = unitWidth();
        var cols = columns();
        var nowSpan = Math.max(1, Math.min(cols, Math.round((r0.width + gap) / (unit + gap))));
        var before = { span: state.span[id], height: state.height[id] };
        var br = box.getBoundingClientRect();
        var atRight = r0.right > br.right - (parseFloat(getComputedStyle(box).paddingRight) || 0) - 2;
        var wide = false, tall = false;   // which directions have been dragged far enough to count
        document.body.classList.add('dg-sizing');
        busy = true;

        function put(map, value) { if (value) { map[id] = value; } else { delete map[id]; } }

        function update() {
            var dx = last.clientX + window.scrollX - x0, dy = last.clientY + window.scrollY - y0;
            wide = wide || Math.abs(dx) > SLACK_PX;
            tall = tall || Math.abs(dy) > SLACK_PX;
            if (wide) {
                var span = Math.max(1, Math.min(cols, Math.round((r0.width + dx + gap) / (unit + gap))));
                // A widget at the grid's right edge has nowhere to be dragged to: pushing against the window edge adds a column.
                if (atRight && dx > SLACK_PX && last.clientX >= document.documentElement.clientWidth - 8) {
                    span = Math.max(span, Math.min(cols, nowSpan + 1));
                }
                put(state.span, span === nowSpan ? before.span : (span === cols && cols > 1 ? FULL : span));
                el.style.gridColumn = colValue(id, state.span[id], cols);
            }
            if (tall && body) {
                var h = Math.max(60, r0.height + dy - (head ? head.offsetHeight : 0) - 2);
                state.height[id] = Math.round(h);
                body.style.height = state.height[id] + 'px';
                el.style.alignSelf = 'start';
            }
        }

        function move(e) { last = { clientX: e.clientX, clientY: e.clientY }; update(); }

        var timer = setInterval(function () { if ((wide || tall) && edgeScroll(last.clientY)) { update(); } }, 30);

        function finish() {
            grip.removeEventListener('pointermove', move);
            grip.removeEventListener('pointerup', end);
            grip.removeEventListener('pointercancel', cancel);
            document.removeEventListener('keydown', key_, true);
            window.removeEventListener('scroll', update);
            clearInterval(timer);
            document.body.classList.remove('dg-sizing');
            busy = false;
        }

        function end() {
            finish();
            if (state.span[id] === before.span && state.height[id] === before.height) { applySize(el); return; }
            takeOver();
            boxes().forEach(applySize);
            saveOrder();
        }

        function cancel() {
            finish();
            put(state.span, before.span);
            put(state.height, before.height);
            applySize(el);
        }

        function key_(e) {
            if (e.key !== 'Escape') { return; }
            e.preventDefault(); e.stopPropagation();
            if (grip.hasPointerCapture(ev.pointerId)) { grip.releasePointerCapture(ev.pointerId); }
            cancel();
        }

        grip.setPointerCapture(ev.pointerId);
        grip.addEventListener('pointermove', move);
        grip.addEventListener('pointerup', end);
        grip.addEventListener('pointercancel', cancel);
        document.addEventListener('keydown', key_, true);
        window.addEventListener('scroll', update);
    }

    function reset() {
        if (state.locked) { return; }
        state = blank();
        try { localStorage.removeItem(key()); } catch (e) { /* nothing saved anyway */ }
        box.classList.remove('dg-fill');
        // Back to the page's own order: the order the widgets had when the page was built.
        original.forEach(function (el) { box.appendChild(el); });
        boxes().forEach(applySize);
    }

    var SHORT_PX = 180;   // a full-width widget this low (an empty list, a few rows) can share its row
    var SHORT_PER_ROW = 3;   // at most this many short full-width widgets in one row
    var TALL_RATIO = 0.5;   // two widgets share a row only if the lower one is at least this share of the higher one

    // The columns a widget needs to show its content without scrolling sideways: measured at one column, where a table that
    // does not fit overflows its body.
    function needColumns(el, cols) {
        var body = el.querySelector('.section-body');
        if (!body) { return 1; }
        var gap = parseFloat(getComputedStyle(box).columnGap) || 0;
        var unit = unitWidth();
        var px = el.getBoundingClientRect().width + Math.max(0, body.scrollWidth - body.clientWidth);
        return Math.max(1, Math.min(cols, Math.ceil((px + gap) / (unit + gap) - 0.01)));
    }

    // Measure every widget, then lay them out in rows that fill the width.
    function autoSort() {
        if (state.locked || busy) { return; }
        var cols = columns();
        // Start from the order the viewer had before the first sort, so sorting again never drifts.
        var base = state.auto && state.base.length ? state.base.slice() : boxes().map(function (el) { return el.getAttribute('data-box'); });
        state.height = {}; state.span = {}; state.row = {}; state.rows = {}; state.fill = false;
        state.order = base;
        applyAll();   // that order, no saved sizes, not stretched: measure natural heights
        // A widget the page hides for now (display none) cannot be measured: it keeps its own default size and goes after the others.
        var els = boxes().filter(function (el) {
            if (getComputedStyle(el).display !== 'none') { return true; }
            el.style.gridRow = ''; el.style.gridColumn = '';
            return false;
        });
        els.forEach(function (el) { el.style.gridRow = ''; el.style.gridColumn = 'span 1'; });
        var items = els.map(function (el) {
            var folded = el.classList.contains('collapsed');
            return { el: el, id: el.getAttribute('data-box'), need: cols < 2 || folded ? 1 : needColumns(el, cols), wide: el.classList.contains('wide') };
        });

        function sum(row) { return row.reduce(function (a, it) { return a + it.need; }, 0); }
        // One row of widgets sharing all the columns: each gets the columns it needs, the spare ones go round in order.
        function spans(row) {
            var out = row.map(function (it) { return Math.min(it.need, cols); });
            for (var k = 0, spare = cols - sum(row); spare > 0; k = (k + 1) % row.length, spare--) { out[k]++; }
            return out;
        }
        // Rows in the viewer's order: the first widget not placed yet starts a row; later ones join it while they fit.
        function pack() {
            // Heights at the width each widget will roughly get: what it needs, or the full row for a full-width one.
            items.forEach(function (it) { it.el.style.gridColumn = it.wide ? '1 / -1' : 'span ' + it.need; });
            items.forEach(function (it) { it.h = it.el.getBoundingClientRect().height; it.alone = it.wide && it.h > SHORT_PX; });
            var left = items.slice(), rows = [];
            while (left.length) {
                var row = [left.shift()], lo = row[0].h, hi = row[0].h;
                for (var i = 0; cols > 1 && !row[0].alone && i < left.length; i++) {
                    var it = left[i];
                    var shortWide = it.wide || row.some(function (r) { return r.wide; });
                    if (it.alone || sum(row) + it.need > cols || (shortWide && row.length >= SHORT_PER_ROW)) { continue; }
                    if (Math.min(lo, it.h) < Math.max(hi, it.h) * TALL_RATIO) { continue; }
                    row.push(it); lo = Math.min(lo, it.h); hi = Math.max(hi, it.h);
                    left.splice(i--, 1);
                }
                rows.push(row);
            }
            return rows;
        }

        var rows;
        for (var round = 0; ; round++) {
            rows = pack();
            state.order = []; state.span = {}; state.row = {};
            rows.forEach(function (row) {
                var s = spans(row);
                row.forEach(function (it, k) {
                    state.order.push(it.id);
                    if (cols > 1) { state.span[it.id] = s[k] === cols ? FULL : s[k]; }
                    if (cols > 1 && k === 0 && row.length > 1) { state.row[it.id] = true; }
                });
            });
            state.fill = true;
            state.cols = cols;
            applyAll();
            // A table can need a little more than it did when measured: give such a widget one more column and pack again.
            var tight = items.filter(function (it) {
                var body = it.el.querySelector('.section-body');
                return body && body.offsetParent && it.need < cols && body.scrollWidth - body.clientWidth > 1;
            });
            if (!tight.length || round >= 2) { break; }
            tight.forEach(function (it) { it.need++; });
            state.fill = false;
            box.classList.remove('dg-fill');
        }
        state.auto = true;
        state.base = base;
        save();
    }

    // After the window changed size, or when the page opens: sort again if Auto sort's own arrangement was made for another
    // number of columns, else put the saved sizes on again.
    function refit() {
        if (state.auto && !state.locked && state.cols && state.cols !== columns()) { autoSort(); }
        else { boxes().forEach(applySize); }
    }

    var original = [];

    function init(options) {
        cfg = options || {};
        box = document.querySelector(cfg.container || '.container');
        if (!box || box.getAttribute('data-dg')) { return; }
        box.setAttribute('data-dg', '1');
        box.classList.add('dg-on');
        var style = document.createElement('style');
        style.textContent = CSS;
        document.head.appendChild(style);
        original = boxes();

        boxes().forEach(function (el) {
            var header = el.querySelector('.section-header');
            if (!header) { return; }
            header.title = 'Drag to move this widget';
            header.addEventListener('pointerdown', function (ev) {
                if (state.locked || ev.button !== 0 || (ev.target.closest && ev.target.closest('a, button, input, select, textarea'))) { return; }
                startMove(ev, el);
            });
            var grip = document.createElement('div');
            grip.className = 'dg-resize';
            grip.title = 'Drag to resize (width in columns, height free). Escape cancels. Double-click: original size';
            grip.addEventListener('pointerdown', function (ev) {
                if (state.locked || ev.button !== 0) { return; }
                ev.preventDefault();
                startSize(ev, el, grip);
            });
            grip.addEventListener('dblclick', function () {
                if (state.locked) { return; }
                var id = el.getAttribute('data-box');
                takeOver();
                delete state.span[id];
                delete state.height[id];
                delete state.row[id];
                delete state.rows[id];
                boxes().forEach(applySize);
                saveOrder();
            });
            el.appendChild(grip);
        });

        var bar = document.createElement('div');
        bar.className = 'dg-bar';
        var btn = document.createElement('button');
        btn.type = 'button';
        btn.textContent = 'Reset layout';
        btn.title = 'Put the widgets back in their original order and size';
        btn.addEventListener('click', reset);
        bar.appendChild(btn);
        var auto = null;
        if (cfg.autoSort) {
            auto = document.createElement('button');
            auto.type = 'button';
            auto.textContent = 'Auto sort layout';
            auto.title = 'Rearrange the widgets to leave as little empty space as possible (sizes you set are dropped)';
            auto.style.marginLeft = '6px';
            auto.addEventListener('click', autoSort);
            bar.appendChild(auto);
        }
        var lock = document.createElement('button');
        lock.type = 'button';
        lock.style.marginLeft = '6px';
        lock.addEventListener('click', function () {
            state.locked = !state.locked;
            save();
            showLock();
        });
        bar.appendChild(lock);
        box.parentNode.insertBefore(bar, box);

        function showLock() {
            box.classList.toggle('dg-locked', state.locked);
            lock.textContent = state.locked ? 'Unlock layout' : 'Lock layout';
            lock.title = state.locked ? 'Allow moving, resizing and sorting the widgets again'
                : 'Keep the widgets where they are: no moving, resizing or automatic sorting';
            lock.setAttribute('aria-pressed', state.locked ? 'true' : 'false');
            btn.disabled = state.locked;
            if (auto) { auto.disabled = state.locked; }
            boxes().forEach(function (el) {
                var h = el.querySelector('.section-header');
                if (h) { h.title = state.locked ? '' : 'Drag to move this widget'; }
            });
        }

        load();
        applyAll();
        showLock();
        // A page still fetching its content cannot be measured, and may fold empty widgets as the answers come in: sorting that
        // would happen by itself waits until LOAD_MS after the page opened.
        var readyAt = Date.now() + LOAD_MS, pending = null;
        function sortWhenReady() {
            clearTimeout(pending);
            var wait = readyAt - Date.now();
            if (wait <= 0) { autoSort(); } else { pending = setTimeout(autoSort, wait); }
        }

        // Folding or opening a widget (the page toggles "collapsed") re-runs Auto sort while its layout is in use.
        if (window.MutationObserver) {
            var folded = {};
            boxes().forEach(function (el) { folded[el.getAttribute('data-box')] = el.classList.contains('collapsed'); });
            new MutationObserver(function (list) {
                var changed = false;
                list.forEach(function (m) {
                    if (m.target.parentNode !== box || !m.target.hasAttribute('data-box')) { return; }   // a widget, not something inside one
                    var id = m.target.getAttribute('data-box'), now = m.target.classList.contains('collapsed');
                    if (folded[id] !== now) { folded[id] = now; changed = true; }
                });
                if (changed && state.auto && !state.locked) { sortWhenReady(); }
            }).observe(box, { attributes: true, attributeFilter: ['class'], subtree: true });
        }
        var timer = null;
        window.addEventListener('resize', function () {
            clearTimeout(timer);
            timer = setTimeout(refit, 150);
        });
        // A sorted layout opened in a window of another width is sorted again once the page has had time to fill its widgets.
        if (state.fill && !state.cols) { state.cols = columns(); }   // saved before this was kept: assume it fits
        if (state.auto && !state.locked && state.cols !== columns()) { sortWhenReady(); }
    }

    return { init: init };
})();
