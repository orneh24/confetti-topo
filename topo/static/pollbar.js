// The poll bar under the header (base.html, hidden on the full-height pages): polling mode, Collect now, last poll,
// countdown to the next poller tick, polls running and collector health. All from GET /api/poller/status.
// The mode only decides what the poller claims (CLAUDE.md constraint 59). topo only (not shared).
(function () {
    var bar = document.getElementById('pollbar');
    if (!bar) { return; }
    var $ = function (id) { return document.getElementById(id); };
    var status = null;      // the last answer from /api/poller/status
    var failedAt = 0;       // when a status request last failed (shown as "status unavailable")
    var editingFixed = false;   // "Paused for..." picked, minutes not sent yet

    function ago(iso) {
        if (!iso) { return 'never'; }
        var s = Math.max(0, Math.round((Date.now() - new Date(iso).getTime()) / 1000));
        if (s < 60) { return s + ' s ago'; }
        if (s < 3600) { return Math.round(s / 60) + ' min ago'; }
        if (s < 86400) { return Math.round(s / 3600) + ' h ago'; }
        return Math.round(s / 86400) + ' d ago';
    }
    function inFuture(iso) {
        if (!iso) { return '-'; }
        var s = Math.round((new Date(iso).getTime() - Date.now()) / 1000);
        if (s <= 0) { return 'now'; }
        if (s < 60) { return 'in ' + s + ' s'; }
        return 'in ' + Math.floor(s / 60) + ' min ' + (s % 60) + ' s';
    }
    function say(text, bad) {
        var m = $('pb-msg');
        m.textContent = text;
        m.style.color = bad ? 'var(--red)' : '';
    }

    function draw() {
        if (!status) { return; }
        var s = status;
        var stopped = s.mode !== 'continuous';
        bar.classList.toggle('stopped', stopped);
        $('pb-dot-poller').className = 'pb-dot ' + (s.poller_running ? 'ok' : 'bad');
        // A collector turned off by its setting is "off" (grey ring), not a red fault.
        $('pb-dot-ping').className = 'pb-dot ' + (!s.ping_enabled ? 'off' : s.reach_running ? 'ok' : 'bad');
        $('pb-dot-ping').title = !s.ping_enabled ? 'ping checker is turned off (TOPO_PING_ENABLED=false)' : '';
        $('pb-dot-syslog').className = 'pb-dot ' + (!s.syslog_enabled ? 'off' : s.syslog_listening ? 'ok' : 'bad');
        $('pb-dot-syslog').title = !s.syslog_enabled ? 'syslog listener is turned off (TOPO_SYSLOG_ENABLED=false)' : '';
        // While the viewer is choosing "Paused for..." the dropdown and the minutes box are theirs, not the server's.
        if (!editingFixed) { $('pb-mode').value = s.mode; }
        $('pb-fixed').style.display = editingFixed ? '' : 'none';
        $('pb-last').textContent = ago(s.last_poll_at);
        $('pb-next').textContent = s.mode === 'paused' || s.mode === 'fixed' ? 'stopped'
            : (s.mode === 'manual' ? 'manual only' : inFuture(s.next_tick_at));
        $('pb-run').textContent = s.polling_now + ' of ' + s.devices;
        var f = $('pb-fail');
        f.style.display = s.failing ? '' : 'none';
        f.innerHTML = '<a href="/devices" title="Devices that failed their last poll and are in backoff">' + s.failing + ' failing</a>';
        $('pb-collect').disabled = s.mode === 'paused' || s.mode === 'fixed';
        $('pb-collect').title = $('pb-collect').disabled ? 'Polling is paused: switch the mode first'
            : 'Ask every device for a poll on the next tick (a failing device keeps its backoff)';
        var note = '';
        if (s.mode === 'fixed') { note = 'Polling paused until ' + new Date(s.until).toLocaleTimeString() + ' (back to continuous by itself)'; }
        else if (s.mode === 'paused') { note = 'Polling is paused until you switch it back'; }
        else if (s.mode === 'manual') { note = 'Manual: devices are polled only on Collect now or Poll now'; }
        if (s.requested) { note += (note ? ' - ' : '') + s.requested + ' queued'; }
        if (failedAt && Date.now() - failedAt < 20000) { note = 'status unavailable'; }
        if (note !== $('pb-msg').textContent && !$('pb-msg').getAttribute('data-hold')) { say(note, failedAt && Date.now() - failedAt < 20000); }
    }

    function load() {
        return fetch('/api/poller/status').then(function (r) {
            if (!r.ok) { throw new Error('status ' + r.status); }
            return r.json();
        }).then(function (s) { status = s; failedAt = 0; draw(); })
          .catch(function () { failedAt = Date.now(); draw(); });
    }

    function hold(text, bad) {   // an answer to a click stays for a few seconds, then the normal note returns
        say(text, bad);
        $('pb-msg').setAttribute('data-hold', '1');
        setTimeout(function () { $('pb-msg').removeAttribute('data-hold'); draw(); }, 6000);
    }

    function putMode(mode, minutes) {
        var body = { mode: mode };
        if (mode === 'fixed') { body.minutes = minutes; }
        return fetch('/api/poller/mode', { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) })
            .then(function (r) { return r.json().then(function (j) { return { ok: r.ok, j: j }; }); })
            .then(function (res) {
                if (!res.ok) { hold(res.j.error || 'failed', true); return load(); }
                editingFixed = false;
                hold('Mode: ' + res.j.mode);
                return load();
            }).catch(function () { hold('request failed', true); });
    }

    $('pb-mode').addEventListener('change', function () {
        var mode = this.value;
        editingFixed = mode === 'fixed';
        $('pb-fixed').style.display = editingFixed ? '' : 'none';
        if (!editingFixed) { putMode(mode); }   // fixed waits for its minutes and the Set button
    });
    $('pb-set').addEventListener('click', function () {
        var n = parseInt($('pb-min').value, 10);
        if (!(n >= 1 && n <= 1440)) { hold('minutes must be 1 to 1440', true); return; }
        putMode('fixed', n);
    });

    var collecting = false;
    // Returns a Promise of {text, bad}: the topology page shows it as a toast (this bar is hidden there).
    window.collectNow = function () {
        if (collecting) { return Promise.resolve({ text: 'Collect now is already running', bad: false }); }
        collecting = true;   // a second click while one runs does nothing
        return fetch('/api/poller/collect-now', { method: 'POST' }).then(function (r) {
            return r.json().then(function (j) { return { ok: r.ok, j: j }; });
        }).then(function (res) {
            if (!res.ok) {
                var t = res.j.until ? 'Polling is paused until ' + new Date(res.j.until).toLocaleTimeString() + ' - switch the mode first'
                    : (res.j.error || 'failed');
                return { text: t, bad: true };
            }
            return { text: 'Queued ' + res.j.queued + ' device(s)' + (res.j.in_backoff ? ', ' + res.j.in_backoff + ' in backoff keep their wait' : ''), bad: false };
        }).catch(function () { return { text: 'request failed', bad: true }; })
          .then(function (out) { collecting = false; hold(out.text, out.bad); load(); return out; });
    };
    $('pb-collect').addEventListener('click', window.collectNow);

    load();
    setInterval(load, 15000);
    setInterval(draw, 1000);   // the countdown and "x s ago"
})();
