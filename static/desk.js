// Presentation only. Use the existing dashboard feeds and preserve form ownership.
(() => {
    const byId = id => document.getElementById(id);
    const all = selector => Array.from(document.querySelectorAll(selector));
    const bots = Object.fromEntries(TOURNAMENT_PROFILES.map(([id, name]) => [name.slice(0, 5), id]));
    const groups = {
        'My bot': {overview:'Decision', pending:'Pending', entries:'Entry history', scan:'Scanner', rules:'Rules', market:'Market'},
        ...Object.fromEntries(Object.keys(bots).map(name => [name, {
            sim:'Decision', results:'Results', virtual:'Trades',
            ...(['Bot B','Bot D'].includes(name) ? {events:'Transitions'} : {})
        }])),
        Positions: {positions:'Open positions', exits:'Exit monitor'},
        Account: {account:'Balances', compare:'Human vs bot', totals:'Performance', trades:'Trades', audit:'Audit'},
        Research: {results:'Compare bots', virtual:'All simulations', events:'Transitions', sim:'Pipeline', shadow:'Shadow', health:'Health'},
        Manual: {manual:'Broker tools'},
        Settings: {settings:'Settings'}
    };
    let group = 'My bot', page = 'overview', setting = 'General', editor = 'Bot A';
    const sections = all('[data-setting]');
    const storageKey = 'hawk.dashboard.v1';
    try {
        const saved = JSON.parse(sessionStorage.getItem(storageKey));
        if (saved && Object.hasOwn(groups, saved.group) && Object.hasOwn(groups[saved.group], saved.page)) {
            group = saved.group;
            page = saved.page;
            if (sections.some(s => s.dataset.setting === saved.setting)) setting = saved.setting;
            if (Object.hasOwn(bots, saved.editor)) editor = saved.editor;
        }
    } catch {} // Storage can be disabled.
    function bar(id, options, onSelect) {
        const nav = byId(id);
        nav.replaceChildren();
        for (const [key, label] of Object.entries(options)) {
            const button = document.createElement('button');
            button.type = 'button';
            button.dataset.key = key;
            button.textContent = label;
            button.onclick = () => { onSelect(key); show(); };
            nav.append(button);
        }
        nav.onkeydown = event => {
            if (!['ArrowLeft','ArrowRight','Home','End'].includes(event.key)) return;
            event.preventDefault();
            const list = Array.from(nav.children);
            const offset = event.key === 'ArrowLeft' ? -1 : 1;
            const index = event.key === 'Home' ? 0 : event.key === 'End' ? list.length-1 :
                (list.indexOf(event.target) + offset + list.length) % list.length;
            list[index].focus();
            list[index].click();
        };
    }
    function select(id, key) {
        for (const b of byId(id).children) b.setAttribute('aria-pressed', String(b.dataset.key === key));
    }
    function filterProfiles() {
        const profile = bots[group];
        for (const el of all('[data-view]:not([data-view="settings"]) [data-profile-id]')) {
            el.hidden = Boolean(profile && el.dataset.profileId !== profile);
        }
        for (const el of all('.desk-empty')) {
            const card = el.closest('[data-view]');
            const any = card.querySelector('[data-profile-id]:not([hidden])');
            el.hidden = !profile || Boolean(any);
            if (!el.hidden) el.textContent = card.dataset.view === 'events'
                ? 'No transitions for this bot in the latest 20 across B and D.'
                : 'No trades for this bot in the latest 50 simulations.';
        }
    }
    function show() {
        const profile = bots[group];
        document.body.classList.toggle('one-sim', Boolean(profile));
        if (profile) document.querySelector('[data-view="sim"] > details').open = true;
        for (const el of all('[data-view]')) el.hidden = el.dataset.view !== page;
        for (const el of sections) el.hidden = el.dataset.setting !== setting;
        for (const el of all('.tournament-profile-card')) el.hidden = el.dataset.profileId !== bots[editor];
        select('desk-tabs', group);
        select('desk-pages', page);
        select('setting-tabs', setting);
        select('profile-tabs', editor);
        byId('desk-pages').hidden = Object.keys(groups[group]).length < 2;
        byId('desk-context').textContent = profile ? TOURNAMENT_PROFILES.find(([id]) => id === profile)[1] + ' · SIMULATED' : '';
        filterProfiles();
        try { sessionStorage.setItem(storageKey, JSON.stringify({group,page,setting,editor})); } catch {}
        window.scrollTo(0,0);
    }
    function choose(name) {
        group = name;
        page = Object.keys(groups[group])[0];
        bar('desk-pages', groups[group], key => page = key);
    }
    const labels = keys => Object.fromEntries(keys.map(k => [k,k]));
    bar('desk-tabs', labels(Object.keys(groups)), choose);
    bar('setting-tabs', labels(sections.map(s => s.dataset.setting)), k => setting = k);
    bar('profile-tabs', labels(Object.keys(bots)), k => editor = k);
    bar('desk-pages', groups[group], key => page = key);
    // Native form validation must reveal a field even in a different settings section.
    let revealing = false;
    document.addEventListener('invalid', event => {
        if (revealing || event.target.form !== byId('settings-form')) return;
        revealing = true;
        setTimeout(() => revealing = false, 0);
        const field = event.target;
        const section = field.closest('[data-setting]');
        if (section) {
            choose('Settings');
            setting = section.dataset.setting;
            const id = field.closest('.tournament-profile-card')?.dataset.profileId;
            if (id) editor = Object.keys(bots).find(k => bots[k] === id) || editor;
        } else {
            const view = field.closest('[data-view]')?.dataset.view;
            const owner = Object.keys(groups).find(k => Object.hasOwn(groups[k], view));
            if (!owner) return;
            choose(owner);
            page = view;
        }
        show();
    }, true);

    const context = document.createElement('strong');
    context.id = 'desk-context';
    byId('desk').append(context);
    byId('desk-status').append(byId('bot-status'));
    byId('desk').append(byId('position-monitor-warning'));
    byId('desk').hidden = false;
    document.body.classList.add('tabbed');
    show();
    // AJAX replaces these children. Never clone controls or attach another polling loop.
    const observer = new MutationObserver(filterProfiles);
    for (const id of ['tournament-decision-cards','strategy-research-cards','tournament-trades-body','tournament-candidate-transitions']) {
        observer.observe(byId(id), {childList:true});
    }
    let received = Date.now();
    setInterval(() => {
        if (Date.now() - received > 10000) byId('desk-alert').textContent = 'Scanner feed delayed. Displayed values may be stale.';
    }, 2000);
    function update(data) {
        received = Date.now();
        byId('desk-alert').textContent = data.thread_alive === false ? 'Bot thread stopped. Check Research → Health.' : '';
        const p = data.pending_entry || {};
        const limits = data.signal_limits || {};
        const box = document.createDocumentFragment();
        function put(parent, tag, text, cls = '') {
            const el = document.createElement(tag);
            el.className = cls;
            el.textContent = text;
            parent.append(el);
            return el;
        }
        const pct = n => Number.isFinite(n) ? Number(n.toFixed(2)) + '%' : '—';
        const signal = data.current_signal || 'NONE';
        const headline = p.active ? [p.direction, p.option_symbol, p.time_remaining_seconds + 's left'].join(' · ')
            : signal === 'NONE' ? 'No signal' : signal + ' signal';
        put(box, 'div', headline, 'desk-headline');
        put(box, 'p', [data.market_state, 'Last tick ' + (data.last_tick || '—'), 'Budget left ' + fmtMoney(data.budget_remaining),
            'Trades today ' + (data.trades_today ?? '—')].join('   ·   '), 'desk-meta');
        const preview = data.entry_preview;
        if (preview) {
            const panel = put(box,'section','','desk-preview');
            if (preview.message) {
                put(panel,'div',preview.message,'desk-meta');
            } else {
                const sides = ['CALL','PUT'];
                const caption = preview.symbol + ' · ' + preview.quantity + ' contract' +
                    (preview.quantity === 1 ? '' : 's') + ' · ' + fmtMoney(preview.limit) +
                    ' available under bot limits · scan ' + preview.scan_age + 's ago';
                put(panel,'div',caption,'desk-meta');
                const table = put(panel,'table','');
                table.setAttribute('aria-label','Potential purchases');
                const row = (label, render) => {
                    const tr = put(table,'tr','');
                    put(tr,'th',label).scope = 'row';
                    for (const side of sides) {
                        const cell = put(tr,'td','');
                        render(cell, preview[side], side);
                    }
                };
                row('Contract', (cell, item, side) => {
                    const locked = preview.locked === side;
                    const preferred = preview.preference === side;
                    put(cell,'strong',side + (locked ? ' · Locked' : preferred ? ' · Signal' : ''),
                        preferred ? 'good' : '');
                    put(cell,'small', item?.symbol || (item === null ? 'No match in budget' : 'Chain unavailable'));
                });
                row('Strike / expiry', (cell, item) => {
                    cell.textContent = item ? fmtMoney(item.strike) + ' · ' + (item.expiration || '—') : '—';
                });
                row('Cost at ask', (cell, item) => {
                    cell.textContent = item?.cost == null ? '—' : fmtMoney(item.cost) + (item.fits ? ' · In budget' : ' · Over budget');
                    if (item?.fits === false) cell.className = 'wait';
                });
                row('Quote age', (cell, item) => {
                    cell.textContent = !item ? '—' : item.age == null ? 'Unverified' :
                        item.age.toFixed(2) + 's · ' + (item.fresh ? 'Fresh' : 'Stale');
                    if (item) cell.className = item.fresh ? 'good' : 'wait';
                });
                put(panel,'small','Older bid/ask age · ' + preview.max_age +
                    's limit. Estimates can change. Locked means selected. Purchase still pending.');
            }
        }
        function checks(title, rows) {
            const block = put(box,'section','','desk-checks');
            put(block,'h3',title + '  ·  ' + rows.filter(r => r[2]).length + '/' + rows.length);
            for (const [name, value, pass] of rows) {
                const row = put(block,'div','');
                put(row,'span',name);
                put(row,'strong',value);
                put(row,'b',pass ? 'Pass' : 'Waiting', pass ? 'good' : 'wait');
            }
        }
        const bull = data.bullish_score, bear = data.bearish_score;
        if ([bull,bear,data.confidence,data.dominance_percent,limits.signals,limits.confidence,limits.dominance].every(Number.isFinite)) {
            checks('Latest signal checks', [
                ['Leading side', 'Bull ' + bull + ' / Bear ' + bear, bull !== bear],
                ['Leading score', Math.max(bull,bear) + ' vs min ' + limits.signals, Math.max(bull,bear) >= limits.signals],
                ['Confidence', data.confidence + ' vs min ' + limits.confidence, data.confidence >= limits.confidence],
                ['Dominance', pct(data.dominance_percent) + ' vs min ' + pct(limits.dominance), data.dominance_percent >= limits.dominance]
            ]);
        }
        if (p.active) {
            const rows = [];
            if (limits.momentum) rows.push(['Momentum', pct(p.current_momentum_gain_percent) + ' / ' + pct(p.required_confirmation_percent), p.momentum_status === 'PASS']);
            if (limits.breakout) rows.push(['Breakout candles', (p.current_breakout_candle ?? '—') + ' / ' + (p.required_breakout_candles ?? '—'), p.breakout_status === 'PASS']);
            if (rows.length) checks('Pending confirmations', rows);
            put(box,'p',p.reason || p.status || 'Waiting for confirmation');
            put(box,'small','Final quote, budget and broker checks still apply.');
        }
        put(box,'p',data.last_action || 'Waiting for a decision', 'desk-action');
        const last = p.execution_status ? p : (data.pending_entry_history || []).slice().reverse().find(r => r.execution_status);
        if (last) put(box,'div',['Last execution',last.option_symbol,last.execution_status,last.execution_reason].filter(Boolean).join(' · '));
        byId('desk-summary').replaceChildren(box);
    }
    window.hawkDesk = {update};
})();
