(function () {
    'use strict';

    // The page reads in full without this script. It adds: the viewer's local time,
    // remembered open/closed sections, the current section in the bar, inline
    // citations, and the follow-up actions. Web text is only ever set with textContent.

    function safeHttpUrl(raw) {
        try {
            var u = new URL(String(raw || ''));
            if (u.protocol === 'http:' || u.protocol === 'https:') { return u.href; }
        } catch (e) { /* not a URL */ }
        return null;
    }

    function readJson(id) {
        var el = document.getElementById(id);
        if (!el) { return null; }
        try { return JSON.parse(el.textContent); } catch (e) { return null; }
    }

    // --- Generated time in the viewer's own time zone -------------------------------
    document.querySelectorAll('time.local-time').forEach(function (el) {
        var d = new Date(el.getAttribute('datetime'));
        if (isNaN(d.getTime())) { return; }
        try {
            el.textContent = d.toLocaleString([], {
                hour: 'numeric', minute: '2-digit', timeZoneName: 'short'
            });
        } catch (e) { /* keep the UTC text */ }
    });

    // --- Open/closed state, remembered per section name -----------------------------
    var STORE = 'morning-brief.open.';
    var printing = false;
    document.querySelectorAll('.block > details[data-name]').forEach(function (d) {
        var key = STORE + d.getAttribute('data-name');
        try {
            var saved = window.localStorage.getItem(key);
            if (saved === '1') { d.open = true; }
            if (saved === '0') { d.open = false; }
        } catch (e) { /* storage blocked: keep the page's default */ }
        // Chrome also fires toggle for a section parsed open: store real changes only.
        var known = d.open;
        d.addEventListener('toggle', function () {
            if (printing || d.open === known) { return; }
            known = d.open;
            try { window.localStorage.setItem(key, d.open ? '1' : '0'); } catch (e) { /* ignore */ }
        });
    });

    // Source lists are open without the script (citation links land on them); with it,
    // they start closed and a citation shows its source inline instead.
    document.querySelectorAll('details.sources').forEach(function (d) { d.open = false; });

    function revealTarget() {
        var id = decodeURIComponent(location.hash.slice(1));
        var el = id && document.getElementById(id);
        for (var p = el; p; p = p.parentElement) {
            if (p.tagName === 'DETAILS') { p.open = true; }
        }
    }
    revealTarget();
    window.addEventListener('hashchange', revealTarget);

    // --- Print opens every section --------------------------------------------------
    var closedBeforePrint = [];
    window.addEventListener('beforeprint', function () {
        printing = true;
        closedBeforePrint = [];
        document.querySelectorAll('details:not([open])').forEach(function (d) {
            closedBeforePrint.push(d);
            d.open = true;
        });
    });
    window.addEventListener('afterprint', function () {
        closedBeforePrint.forEach(function (d) { d.open = false; });
        closedBeforePrint = [];
        setTimeout(function () { printing = false; }, 0);
    });

    // --- Current section in the bar ------------------------------------------------
    var bar = document.querySelector('.bar ul');
    var barLinks = {};
    if (bar) {
        bar.querySelectorAll('a[href^="#"]').forEach(function (a) {
            barLinks[a.getAttribute('href').slice(1)] = a;
        });
    }
    function markCurrent(id) {
        Object.keys(barLinks).forEach(function (k) {
            if (k === id) { barLinks[k].setAttribute('aria-current', 'true'); }
            else { barLinks[k].removeAttribute('aria-current'); }
        });
        var link = barLinks[id];
        if (!link || !bar) { return; }
        var left = link.offsetLeft - bar.offsetLeft;
        if (left < bar.scrollLeft || left + link.offsetWidth > bar.scrollLeft + bar.clientWidth) {
            bar.scrollLeft = Math.max(0, left - 16);
        }
    }
    // The current section is the last one whose top has passed a line a third of the
    // way down the screen, below the bar.
    var sections = Array.prototype.filter.call(
        document.querySelectorAll('main > .block'),
        function (s) { return barLinks[s.id]; }
    );
    var pending = false;
    function updateCurrent() {
        pending = false;
        var line = (bar ? bar.getBoundingClientRect().bottom : 0) + window.innerHeight / 3;
        var current = sections.length ? sections[0].id : null;
        sections.forEach(function (s) {
            if (s.getBoundingClientRect().top <= line) { current = s.id; }
        });
        if (current) { markCurrent(current); }
    }
    if (bar && sections.length) {
        window.addEventListener('scroll', function () {
            if (!pending) { pending = true; window.requestAnimationFrame(updateCurrent); }
        }, { passive: true });
        updateCurrent();
    }

    // --- Inline citations ------------------------------------------------------------
    // A tap on a superscript shows the source's title, outlet and domain under the
    // paragraph; a second tap, or Escape, closes it. The link keeps its href, so the
    // source list still works when this is not run.
    var openCite = null;
    var noteCount = 0;

    function closeNote(returnFocus) {
        if (!openCite) { return; }
        var link = openCite;
        var note = document.getElementById(link.getAttribute('aria-controls'));
        if (note) { note.remove(); }
        link.setAttribute('aria-expanded', 'false');
        link.removeAttribute('aria-controls');
        openCite = null;
        if (returnFocus) { link.focus(); }
    }

    function showNote(link) {
        var target = document.getElementById(link.getAttribute('href').slice(1));
        var para = link.closest('p');
        if (!target || !para) { return false; }
        var note = document.createElement('div');
        note.className = 'cite-note';
        note.id = 'cite-note-' + (++noteCount);
        note.setAttribute('role', 'note');
        var num = document.createElement('span');
        num.className = 'cite-num';
        num.textContent = String(target.getAttribute('value') || '');
        note.appendChild(num);
        var title = target.getAttribute('data-title') || 'Untitled';
        var url = safeHttpUrl(target.getAttribute('data-url'));
        if (url) {
            var a = document.createElement('a');
            a.href = url;
            a.rel = 'noopener noreferrer';
            a.textContent = title;
            note.appendChild(a);
        } else {
            note.appendChild(document.createTextNode(title));
        }
        var meta = [target.getAttribute('data-outlet'), target.getAttribute('data-domain')]
            .filter(function (s) { return s; });
        if (meta.length) {
            var m = document.createElement('span');
            m.className = 'cite-meta';
            m.textContent = meta.join(' · ');
            note.appendChild(m);
        }
        para.insertAdjacentElement('afterend', note);
        link.setAttribute('aria-expanded', 'true');
        link.setAttribute('aria-controls', note.id);
        openCite = link;
        return true;
    }

    document.querySelectorAll('a.cite').forEach(function (link) {
        link.setAttribute('aria-expanded', 'false');
    });
    document.addEventListener('click', function (e) {
        var link = e.target.closest ? e.target.closest('a.cite') : null;
        if (!link || e.ctrlKey || e.metaKey || e.shiftKey || e.button > 0) { return; }
        var same = link === openCite;
        closeNote(false);
        if (same) { e.preventDefault(); return; }
        if (showNote(link)) { e.preventDefault(); }
    });
    document.addEventListener('keydown', function (e) {
        if (e.key === 'Escape' && openCite) { closeNote(true); }
    });

    // --- Follow-up actions -----------------------------------------------------------
    // Same requests as before: POST {action, article_ids, articles_by_id, question?}
    // with the page's token, to /api/research unless the page names another URL.
    function getMeta(name) {
        var meta = document.querySelector('meta[name="' + name + '"]');
        return meta ? (meta.getAttribute('content') || '') : '';
    }
    var WORKER_URL = getMeta('research-url') || '/api/research';

    function getDashboardToken() {
        return getMeta('dashboard-token');
    }

    // researchRequest: the URL and fetch options of one follow-up request.
    function researchRequest(action, articleIds, articlesById, question, workerUrl, token) {
        // Articles carry their own pipeline-generated signatures inline;
        // the Worker verifies each sig before proxying to Claude.
        // Trim the full articles table down to only the articles referenced by
        // this segment.
        var minimalArticlesById = {};
        articleIds.forEach(function (id) {
            var key = String(id);
            if (articlesById[key]) {
                minimalArticlesById[key] = articlesById[key];
            }
        });

        var body = { action: action, article_ids: articleIds, articles_by_id: minimalArticlesById };
        if (question) { body.question = question; }

        return {
            url: workerUrl,
            init: {
                method: 'POST',
                headers: {
                    'Content-Type': 'application/json',
                    'X-Dashboard-Token': token,
                },
                body: JSON.stringify(body),
            },
        };
    }
    // end researchRequest

    function setButtonsDisabled(container, disabled) {
        container.querySelectorAll('.action-btn').forEach(function (b) { b.disabled = disabled; });
    }

    function showResearchPanel(container, label, isError) {
        var existing = container.querySelector('.research-panel');
        if (existing) { existing.remove(); }
        var panel = document.createElement('div');
        panel.className = 'research-panel' + (isError ? ' error' : '');
        panel.setAttribute('aria-live', 'polite');
        var labelEl = document.createElement('div');
        labelEl.className = 'research-label';
        labelEl.textContent = label;
        var content = document.createElement('div');
        content.className = 'research-content';
        panel.appendChild(labelEl);
        panel.appendChild(content);
        container.appendChild(panel);
        return content;
    }

    function callWorker(action, articleIds, articlesById, question, container) {
        setButtonsDisabled(container, true);
        var labelMap = { elaborate: 'Elaboration', research: 'Research', sources: 'Sources & Further Reading' };
        var contentEl = showResearchPanel(container, labelMap[action] || action, false);
        contentEl.textContent = 'Loading…';

        var req = researchRequest(action, articleIds, articlesById, question, WORKER_URL, getDashboardToken());
        fetch(req.url, req.init).then(function (res) {
            if (!res.ok || !res.body) {
                return res.json().then(function (data) {
                    throw new Error(data.error || ('HTTP ' + res.status));
                });
            }
            contentEl.textContent = '';
            var reader = res.body.getReader();
            var decoder = new TextDecoder();
            var sseBuffer = '';

            function pump() {
                return reader.read().then(function (result) {
                    if (result.done) {
                        setButtonsDisabled(container, false);
                        return;
                    }
                    sseBuffer += decoder.decode(result.value, { stream: true });
                    var lines = sseBuffer.split('\n');
                    sseBuffer = lines.pop();
                    lines.forEach(function (line) {
                        if (!line.startsWith('data: ')) { return; }
                        var data;
                        try { data = JSON.parse(line.slice(6)); } catch (e) { return; }
                        if (data.type === 'text') {
                            contentEl.textContent += data.text;
                        } else if (data.type === 'error') {
                            contentEl.textContent = data.error;
                            contentEl.closest('.research-panel').classList.add('error');
                            setButtonsDisabled(container, false);
                        } else if (data.type === 'done') {
                            setButtonsDisabled(container, false);
                        }
                    });
                    return pump();
                });
            }
            return pump();
        }).catch(function (err) {
            contentEl.textContent = err.message || 'Request failed';
            contentEl.closest('.research-panel').classList.add('error');
            setButtonsDisabled(container, false);
        });
    }

    function showResearchInput(articleIds, articlesById, container) {
        var existing = container.querySelector('.research-question-row');
        if (existing) { existing.remove(); }
        var existingPanel = container.querySelector('.research-panel');
        if (existingPanel) { existingPanel.remove(); }

        var row = document.createElement('div');
        row.className = 'research-question-row';
        var input = document.createElement('input');
        input.type = 'text';
        input.className = 'research-question-input';
        input.placeholder = 'Ask a question about this topic…';
        input.setAttribute('aria-label', 'Question about this section');
        var goBtn = document.createElement('button');
        goBtn.type = 'button';
        goBtn.className = 'action-btn';
        goBtn.textContent = 'Ask';

        function submit() {
            var q = input.value.trim();
            if (!q) { return; }
            row.remove();
            callWorker('research', articleIds, articlesById, q, container);
        }
        goBtn.addEventListener('click', submit);
        input.addEventListener('keydown', function (e) {
            if (e.key === 'Enter') { submit(); }
            if (e.key === 'Escape') { row.remove(); }
        });
        row.appendChild(input);
        row.appendChild(goBtn);
        container.appendChild(row);
        input.focus();
    }

    function buildActionButtons(container, articleIds, articlesById) {
        var div = document.createElement('div');
        div.className = 'action-buttons';
        var actions = [
            { label: 'Elaborate', action: 'elaborate' },
            { label: 'Research…', action: 'research' },
            { label: 'Further reading', action: 'sources' },
        ];
        actions.forEach(function (item) {
            var btn = document.createElement('button');
            btn.type = 'button';
            btn.className = 'action-btn';
            btn.textContent = item.label;
            btn.addEventListener('click', function () {
                if (item.action === 'research') {
                    showResearchInput(articleIds, articlesById, container);
                } else {
                    callWorker(item.action, articleIds, articlesById, null, container);
                }
            });
            div.appendChild(btn);
        });
        container.appendChild(div);
    }

    var segments = readJson('segment-data');
    var articlesById = readJson('articles-data') || {};
    if (Array.isArray(segments)) {
        document.querySelectorAll('.actions[data-seg]').forEach(function (container) {
            var seg = segments[Number(container.getAttribute('data-seg'))];
            if (!seg) { return; }
            buildActionButtons(container, seg.source_article_ids || [], articlesById);
            container.hidden = false;
        });
    }
}());
