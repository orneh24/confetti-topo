// The one-line status strip: chips above a table, each with a label and a state pill. Used by the device page
// (links to its boxes) and the Devices, Recent changes and Syslog pages (chips that set a filter).
// topo only (not shared). CSS: .status-strip in layout.css.
//
//   statusStrip.chip({label, text, cls, href, title, on})   -> HTML string (an <a> with href, else a <button>)
//   statusStrip.render(el, [chip options + onClick], )      -> fills el and wires onClick of each chip
(function () {
    function esc(s) {
        var d = document.createElement('div');
        d.textContent = s === null || s === undefined ? '' : String(s);
        return d.innerHTML;
    }

    function chip(o, index) {
        var inner = '<span class="k">' + esc(o.label) + '</span>' +
            (o.text === undefined || o.text === '' ? '' : '<span class="pill ' + (o.cls || 'idle') + '">' + esc(o.text) + '</span>');
        var common = ' class="chip' + (o.on ? ' on' : '') + '"' + (o.title ? ' title="' + esc(o.title) + '"' : '') +
            (index === undefined ? '' : ' data-chip="' + index + '"');
        if (o.plain) { return '<span' + common + '>' + inner + '</span>'; }   // a count with nothing to click
        return o.href ? '<a' + common + ' href="' + esc(o.href) + '">' + inner + '</a>'
                      : '<button type="button"' + common + (o.on ? ' aria-pressed="true"' : ' aria-pressed="false"') + '>' + inner + '</button>';
    }

    function render(el, chips) {
        el.innerHTML = chips.map(function (c, i) { return chip(c, i); }).join('');
        Array.prototype.forEach.call(el.querySelectorAll('[data-chip]'), function (node) {
            var c = chips[parseInt(node.getAttribute('data-chip'), 10)];
            if (c && c.onClick) { node.addEventListener('click', function (ev) { ev.preventDefault(); c.onClick(c); }); }
        });
    }

    window.statusStrip = { chip: chip, render: render };
})();
