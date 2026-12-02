// One pill style for every state word on every page (roadmap: "One pill style for states").
// statePill('Established') -> '<span class="pill ok">Established</span>'. The four classes (ok, bad, running = yellow,
// idle = neutral) already exist in layout.css for every layout; this only decides which one a word gets, so a page
// never colours "down" differently from another page. topo only (not shared).
(function () {
    var OK = ['up', 'ok', 'established', 'full', 'answering', 'compliant', 'enabled', 'connected', 'forwarding', 'healthy'];
    var BAD = ['down', 'failed', 'failing', 'not answering', 'idle', 'active', 'connect', 'opensent', 'openconfirm',
        'error', 'critical', 'unreachable', 'err', 'notice-down', 'admin down'];
    var WARN = ['flapping', 'degraded', 'partly', 'partial', 'running', 'polling', 'init', '2way', '2-way', 'exstart',
        'exchange', 'loading', 'warning', 'drift', 'drifted', 'paused', 'blocking', 'attempt', 'idle (admin)', 'down (admin)'];
    var NEUTRAL = ['not supported', 'unsupported', 'not checked', 'unknown', 'not polled', 'n/a', 'disabled', 'none',
        'info', 'unreach', 'unavailable'];

    function esc(s) {
        var d = document.createElement('div');
        d.textContent = s === null || s === undefined ? '' : String(s);
        return d.innerHTML;
    }

    // The class for a state word. A word it does not know is neutral, never green.
    function stateClass(word) {
        var w = String(word === null || word === undefined ? '' : word).trim().toLowerCase();
        if (OK.indexOf(w) >= 0) { return 'ok'; }
        if (BAD.indexOf(w) >= 0) { return 'bad'; }
        if (WARN.indexOf(w) >= 0) { return 'running'; }
        if (NEUTRAL.indexOf(w) >= 0) { return 'idle'; }
        if (/^\d+ of \d+ tasks failed$/.test(w) || /failed$/.test(w)) { return 'bad'; }
        return 'idle';
    }

    // statePill(word, title?, text?): the pill for a state word; text overrides the label, title is the tooltip.
    window.statePill = function (word, title, text) {
        if (word === null || word === undefined || word === '') { return ''; }
        return '<span class="pill ' + stateClass(word) + '"' + (title ? ' title="' + esc(title) + '"' : '') + '>' +
            esc(text === undefined ? word : text) + '</span>';
    };
    // ---- Column groups for the Rainbow theme's header colours (theme.css, th[data-grp]). The group comes from the header's
    // own words, so every table gets one without being marked by hand; a header that matches nothing is "detail".
    var GRP_TIME = /\b(time|seen|since|ago|when|date|occurred|captured|updated|uptime|age|last|first)\b/i;
    var GRP_STATE = /\b(state|status|ping|poll|change|severity|sev|before|after|result|drift|template|flapping|up|down|health|errors?)\b/i;
    var GRP_ID = /\b(device|hostname|host|name|site|role|subject|item|interface|port|peer|neighbor|vrf|prefix|address|ip|mac|tunnel|from|to|type|mnemonic|vlan)\b/i;
    function headerGroup(text) {
        if (GRP_TIME.test(text)) { return 'time'; }
        if (GRP_STATE.test(text)) { return 'state'; }
        if (GRP_ID.test(text)) { return 'id'; }
        return 'detail';
    }
    function markHeaders(root) {
        // Called by DOMContentLoaded with the event as its argument: only an element is a root.
        var scope = root && root.querySelectorAll ? root : document;
        Array.prototype.forEach.call(scope.querySelectorAll('th:not([data-grp])'), function (th) {
            var text = th.textContent.trim();
            if (text) { th.setAttribute('data-grp', headerGroup(text)); }
        });
    }
    var markTimer = null;
    function markLater() { clearTimeout(markTimer); markTimer = setTimeout(markHeaders, 50); }
    if (document.readyState === 'loading') { document.addEventListener('DOMContentLoaded', markHeaders); } else { markHeaders(); }
    // A table drawn later (the Find page builds its tables from an API answer) gets its headers marked too.
    new MutationObserver(markLater).observe(document.documentElement, { childList: true, subtree: true });
    window.markHeaders = markHeaders;
    window.stateClass = stateClass;
    // True for a word the lists above know. A cell that holds free text (a version, a peer name) must not become a pill.
    window.isStateWord = function (word) {
        var w = String(word === null || word === undefined ? '' : word).trim().toLowerCase();
        return [OK, BAD, WARN, NEUTRAL].some(function (l) { return l.indexOf(w) >= 0; });
    };
})();
