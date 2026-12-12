// jobhunt dashboard: small progressive enhancements, no framework.
(() => {
  const $ = (s, el = document) => el.querySelector(s);
  const $$ = (s, el = document) => [...el.querySelectorAll(s)];

  // toast fades out on its own
  const toast = $('.toast');
  if (toast) setTimeout(() => { toast.classList.add('hide'); setTimeout(() => toast.remove(), 400); }, 5000);

  // run status in the sidebar
  async function poll() {
    try {
      const s = await (await fetch('/status')).json();
      const dot = $('#run-dot'), title = $('#run-title'), text = $('#run-text');
      if (!dot) return;
      dot.classList.toggle('busy', s.running);
      title.textContent = s.running ? 'Scouting…' : (s.last_run ? 'Up to date' : 'First sweep soon');
      text.textContent = s.running ? 'Reading new postings and scoring them.' :
        (s.last_message + (s.next_run ? ` Next run ${s.next_run.slice(11)}.` : ''));
      text.title = text.textContent;
      if (s.restart_needed && !window.__restartShown) {
        window.__restartShown = true;
        const b = document.createElement('div');
        b.className = 'toast sticky'; b.setAttribute('role', 'status');
        b.textContent = 'Scout was updated. To finish, stop it (Ctrl+C in its window) and run ./start.sh again.';
        document.body.appendChild(b);
      }
      if (window.__wasRunning && !s.running && location.pathname === '/') location.reload();
      window.__wasRunning = s.running;
    } catch (e) { /* server restarting */ }
  }
  poll(); setInterval(poll, 6000);

  // filters apply as you change them; the list updates in place, so typing isn't interrupted
  const filters = $('#filters');
  if (filters) {
    let t, ctrl;
    const url = () => {
      const p = new URLSearchParams(new FormData(filters));
      for (const [k, v] of [...p]) if (!v || (k === 'min_score' && v === '0') || (k === 'sort' && v === 'score')) p.delete(k);
      const s = p.toString();
      return '/' + (s ? '?' + s : '');
    };
    const update = async () => {
      const results = $('#results');
      if (!results) return filters.submit();
      if (ctrl) ctrl.abort();
      ctrl = new AbortController();
      results.classList.add('loading');
      try {
        const u = url();
        const html = await (await fetch(u, { signal: ctrl.signal })).text();
        const doc = new DOMParser().parseFromString(html, 'text/html');
        const fresh = $('#results', doc);
        if (!fresh) return (location.href = u);
        results.innerHTML = fresh.innerHTML;
        $$('[data-status]', filters).forEach(b => b.classList.toggle('on', b.dataset.status === $('input[name=status]', filters).value));
        const h = $('.page-head h1'), nh = $('.page-head h1', doc); if (h && nh) h.innerHTML = nh.innerHTML;
        history.replaceState(null, '', u);
        results.classList.remove('loading');
      } catch (e) { if (e.name !== 'AbortError') location.href = url(); }
    };
    filters.addEventListener('submit', e => { e.preventDefault(); clearTimeout(t); update(); });
    $$('select, input[type=checkbox]', filters).forEach(el => el.addEventListener('change', update));
    $$('input[type=range]', filters).forEach(el => {
      const out = $(`output[for="${el.id}"]`);
      el.addEventListener('input', () => { if (out) out.textContent = el.value; });
      el.addEventListener('change', update);
    });
    $$('[data-status]', filters).forEach(b => b.addEventListener('click', () => {
      $('input[name=status]', filters).value = b.dataset.status; update();
    }));
    const q = $('input[name=q]', filters);
    if (q) q.addEventListener('input', () => { clearTimeout(t); t = setTimeout(update, 250); });
  }

  // add a resume: the + in the sidebar, the card on the Resume page, or drop a file on it
  const up = $('#resume-upload');
  if (up) {
    const file = $('input[type=file]', up);
    const send = () => {
      $('input[name=back]', up).value = location.pathname + location.search;
      const b = document.createElement('div');
      b.className = 'toast'; b.setAttribute('role', 'status'); b.textContent = 'Adding your resume…';
      document.body.appendChild(b);
      up.submit();
    };
    file.addEventListener('change', () => { if (file.files.length) send(); });
    $$('[data-upload-resume]').forEach(el => el.addEventListener('click', () => file.click()));
    $$('[data-drop-resume]').forEach(el => {
      el.addEventListener('dragover', e => { e.preventDefault(); el.classList.add('over'); });
      el.addEventListener('dragleave', () => el.classList.remove('over'));
      el.addEventListener('drop', e => {
        e.preventDefault(); el.classList.remove('over');
        if (e.dataTransfer.files.length) { file.files = e.dataTransfer.files; send(); }
      });
    });
  }

  // textareas grow with their text
  const grow = el => { el.style.height = 'auto'; el.style.height = (el.scrollHeight + 2) + 'px'; };
  $$('textarea.grow').forEach(el => { grow(el); el.addEventListener('input', () => grow(el)); });

  // tag inputs: a hidden textarea holds one value per line
  $$('.tags-input').forEach(box => {
    const store = $('textarea', box), input = $('input', box);
    const values = () => store.value.split('\n').map(v => v.trim()).filter(Boolean);
    const render = () => {
      $$('.chip', box).forEach(c => c.remove());
      values().forEach((v, i) => {
        const c = document.createElement('span');
        c.className = 'chip';
        c.textContent = v;
        const x = document.createElement('button');
        x.type = 'button'; x.setAttribute('aria-label', 'Remove ' + v); x.textContent = '×';
        x.onclick = () => { const vs = values(); vs.splice(i, 1); store.value = vs.join('\n'); render(); };
        c.appendChild(x);
        box.insertBefore(c, input);
      });
    };
    const add = () => {
      const parts = input.value.split(',').map(v => v.trim()).filter(Boolean);
      if (!parts.length) return;
      const vs = values();
      parts.forEach(p => { if (!vs.some(v => v.toLowerCase() === p.toLowerCase())) vs.push(p); });
      store.value = vs.join('\n'); input.value = ''; render();
    };
    input.addEventListener('keydown', e => {
      if (e.key === 'Enter' || e.key === ',') { e.preventDefault(); add(); }
      else if (e.key === 'Backspace' && !input.value) { const vs = values(); vs.pop(); store.value = vs.join('\n'); render(); }
    });
    input.addEventListener('blur', add);
    box.addEventListener('click', () => input.focus());
    render();
  });

  // resume drop zone
  $$('.drop').forEach(zone => {
    const file = $('input[type=file]', zone), name = $('.fname', zone);
    const show = () => { if (file.files[0] && name) name.textContent = file.files[0].name; };
    file.addEventListener('change', show);
    ['dragenter', 'dragover'].forEach(ev => zone.addEventListener(ev, e => { e.preventDefault(); zone.classList.add('over'); }));
    ['dragleave', 'drop'].forEach(ev => zone.addEventListener(ev, e => { e.preventDefault(); zone.classList.remove('over'); }));
    zone.addEventListener('drop', e => { if (e.dataTransfer.files.length) { file.files = e.dataTransfer.files; show(); } });
  });

  // long postings: show more
  $$('[data-expand]').forEach(btn => btn.addEventListener('click', () => {
    const el = $(btn.dataset.expand); el.classList.toggle('open');
    btn.textContent = el.classList.contains('open') ? 'Show less' : 'Show full posting';
  }));

  // copy an email address, or a whole draft (subject + message)
  const copied = (btn, text) => {
    const done = () => { const t = btn.textContent; btn.textContent = 'Copied'; setTimeout(() => { btn.textContent = t; }, 1400); };
    if (navigator.clipboard) navigator.clipboard.writeText(text).then(done, () => {});
  };
  $$('[data-copy]').forEach(btn => btn.addEventListener('click', () => copied(btn, btn.dataset.copy)));
  $$('[data-copy-from]').forEach(btn => btn.addEventListener('click', () => {
    const f = btn.closest('form');
    copied(btn, 'Subject: ' + $('[name=subject]', f).value + '\n\n' + $('[name=body]', f).value);
  }));

  // buttons that do slow work show it
  $$('form[data-busy]').forEach(f => f.addEventListener('submit', () => {
    const b = $('button[type=submit], button:not([type])', f);
    if (b) { b.disabled = true; b.textContent = f.dataset.busy; }
  }));

  // keyboard: "/" focuses search
  document.addEventListener('keydown', e => {
    const q = $('#filters input[name=q]');
    if (e.key === '/' && q && document.activeElement.tagName !== 'INPUT' && document.activeElement.tagName !== 'TEXTAREA') {
      e.preventDefault(); q.focus();
    }
  });

  // ---------- Ask Scout: chat with the local model ----------
  const ask = $('#ask');
  if (ask) {
    const log = $('#ask-log'), form = $('#ask-form'), input = $('#ask-input'), fab = $('[data-ask-open]');
    const KEY = 'scout-ask';
    const jobId = document.body.dataset.job || '';
    let history = [];
    try { history = JSON.parse(sessionStorage.getItem(KEY) || '[]'); } catch (e) { history = []; }
    const save = () => sessionStorage.setItem(KEY, JSON.stringify(history.slice(-20)));

    const run = (a) => {
      if (a.method === 'get') { location.href = a.url; return; }
      const f = document.createElement('form');
      f.method = 'post'; f.action = a.url; f.hidden = true;
      Object.entries(a.fields || {}).forEach(([k, v]) => {
        const i = document.createElement('input'); i.type = 'hidden'; i.name = k; i.value = v; f.appendChild(i);
      });
      document.body.appendChild(f); f.submit();
    };
    const bubble = (m) => {
      const d = document.createElement('div');
      d.className = 'msg ' + (m.role === 'user' ? 'user' : 'bot') + (m.offline ? ' offline' : '') + (m.thinking ? ' thinking' : '');
      const p = document.createElement('p'); p.textContent = m.content; d.appendChild(p);
      if (m.sources && m.sources.length) {  // where the answer came from
        const src = document.createElement('div'); src.className = 'srcs';
        src.appendChild(document.createTextNode('From: '));
        m.sources.forEach((s, i) => {
          if (i) src.appendChild(document.createTextNode(' · '));
          const el = document.createElement(s.url ? 'a' : 'span');
          if (s.url) el.href = s.url;
          el.textContent = s.label; src.appendChild(el);
        });
        d.appendChild(src);
      }
      if (m.actions && m.actions.length) {
        const box = document.createElement('div'); box.className = 'acts';
        m.actions.forEach(a => {
          const b = document.createElement('button');
          b.type = 'button'; b.className = 'btn sm'; b.textContent = a.label;
          b.addEventListener('click', () => {
            if (a.confirm && !b.classList.contains('confirming')) {
              $$('.confirming', log).forEach(x => { x.classList.remove('confirming'); x.textContent = x.dataset.label; });
              b.dataset.label = a.label; b.classList.add('confirming'); b.textContent = 'Confirm: ' + a.label;
              return;
            }
            b.disabled = true; run(a);
          });
          box.appendChild(b);
        });
        if (m.actions.some(a => a.confirm)) {
          const n = document.createElement('span'); n.className = 'note'; n.textContent = 'Buttons that change something ask you to confirm first.';
          box.appendChild(n);
        }
        d.appendChild(box);
      }
      if (m.turn_id && !m.thinking) d.appendChild(rateBox(m));
      log.appendChild(d); log.scrollTop = log.scrollHeight;
      return d;
    };
    // Good answer / Wrong: rated answers become Scout's own test questions (python -m jobhunt eval --mine)
    const rate = async (m, vote, correction) => {
      const r = await fetch('/assistant/feedback', { method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ turn_id: m.turn_id, vote, correction: correction || '' }) });
      if (!r.ok) throw new Error(r.status);
      m.vote = vote; save();
    };
    const rateBox = (m) => {
      const box = document.createElement('div'); box.className = 'rate';
      const done = (text) => { box.textContent = ''; const n = document.createElement('span'); n.className = 'note'; n.textContent = text; box.appendChild(n); };
      if (m.vote) { done(m.vote > 0 ? 'You marked this answer good.' : 'You marked this answer wrong. Thanks, Scout will test itself on it.'); return box; }
      const good = document.createElement('button'); good.type = 'button'; good.className = 'btn sm'; good.textContent = 'Good answer';
      const bad = document.createElement('button'); bad.type = 'button'; bad.className = 'btn sm'; bad.textContent = 'Wrong';
      const fail = () => done("Couldn't save that. Is Scout still running?");
      good.addEventListener('click', () => rate(m, 1).then(() => done('Thanks. Scout will check this answer stays right.')).catch(fail));
      bad.addEventListener('click', () => {
        box.textContent = '';
        const f = document.createElement('form'); f.className = 'fix';
        const i = document.createElement('input'); i.type = 'text'; i.maxLength = 500;
        i.placeholder = 'What is the right answer? (optional)'; i.setAttribute('aria-label', 'The right answer');
        const b = document.createElement('button'); b.className = 'btn sm'; b.textContent = 'Save';
        f.append(i, b); box.appendChild(f); i.focus();
        f.addEventListener('submit', e => { e.preventDefault(); b.disabled = true;
          rate(m, -1, i.value).then(() => done('Thanks. Scout will test itself on this question from now on.')).catch(fail); });
      });
      box.append(good, bad);
      return box;
    };
    history.forEach(bubble);

    let checked = false;
    const checkReady = async () => {
      if (checked) return;
      checked = true;
      try {
        const r = await fetch('/assistant/ready');
        if (r.status === 404) { bubble({ role: 'assistant', content: RESTART, offline: true }); return; }
        const s = await r.json();
        if (!s.ready) bubble({ role: 'assistant', content: s.why, offline: true });
      } catch (e) { bubble({ role: 'assistant', content: "Couldn't reach Scout. Is it still running? Start it with ./start.sh.", offline: true }); }
    };
    const RESTART = 'Scout was updated but is still running the old version, so Ask Scout isn\'t switched on yet. ' +
      'Stop Scout (press Ctrl+C in the window where it runs) and run ./start.sh again.';
    const open = () => { ask.hidden = false; fab.setAttribute('aria-expanded', 'true'); input.focus(); log.scrollTop = log.scrollHeight; checkReady(); };
    const close = () => { ask.hidden = true; fab.setAttribute('aria-expanded', 'false'); fab.focus(); };
    fab.addEventListener('click', open);
    $('[data-ask-close]', ask).addEventListener('click', close);
    $('[data-ask-clear]', ask).addEventListener('click', () => {
      history = []; save(); $$('.msg', log).slice(1).forEach(x => x.remove()); input.focus();
    });
    ask.addEventListener('keydown', e => { if (e.key === 'Escape') close(); });
    if (sessionStorage.getItem(KEY + '-open') === '1') open();
    window.addEventListener('beforeunload', () => sessionStorage.setItem(KEY + '-open', ask.hidden ? '0' : '1'));

    const send = async (text) => {
      text = (text || '').trim();
      if (!text) return;
      const past = history.map(m => ({ role: m.role, content: m.content }));  // ratings stay out of the prompt
      const mine = { role: 'user', content: text };
      history.push(mine); save(); bubble(mine);
      input.value = '';
      const wait = bubble({ role: 'assistant', content: 'Thinking', thinking: true });
      const slow = setTimeout(() => { $('p', wait).textContent = 'Still thinking. The first answer after starting can take up to a minute while the model loads'; }, 12000);
      const ctrl = new AbortController();
      const limit = setTimeout(() => ctrl.abort(), 170000);
      let m;
      try {
        // the answer arrives as lines of JSON: drafts while the model writes, then the checked answer
        const r = await fetch('/assistant/stream', { method: 'POST', headers: { 'Content-Type': 'application/json' }, signal: ctrl.signal,
          body: JSON.stringify({ message: text, history: past, job_id: jobId }) });
        if (r.status === 404) m = { role: 'assistant', content: RESTART, offline: true };
        else if (!r.ok) m = { role: 'assistant', content: `Scout hit an error (${r.status}). Check the window where Scout runs for details, then try again.`, offline: true };
        else {
          let out = null, buf = '';
          const reader = r.body.getReader(), dec = new TextDecoder();
          const take = (line) => {
            if (!line.trim()) return;
            let ev;
            try { ev = JSON.parse(line); } catch (e) { return; }
            if (ev.type === 'partial' && ev.text) {
              clearTimeout(slow);
              wait.classList.remove('thinking');
              $('p', wait).textContent = ev.text;
              log.scrollTop = log.scrollHeight;
            } else if (ev.type === 'done') out = ev;
          };
          for (;;) {
            const { value, done } = await reader.read();
            if (value) {
              buf += dec.decode(value, { stream: true });
              const lines = buf.split('\n'); buf = lines.pop();
              lines.forEach(take);
            }
            if (done) { take(buf + dec.decode()); break; }
          }
          m = out && out.reply
            ? { role: 'assistant', content: out.reply, actions: (out.actions || []).filter(Boolean), sources: out.sources || [], offline: out.offline, turn_id: out.turn_id || null }
            : { role: 'assistant', content: 'The local model sent back an empty answer. Try asking again.', offline: true };
        }
      } catch (e) {
        m = { role: 'assistant', offline: true, content: e.name === 'AbortError'
          ? 'No answer after almost 3 minutes, so I stopped waiting. The model may be too big for this computer; qwen2.5:3b is faster (set it under deep: model in config.yaml).'
          : "Couldn't reach Scout. Is it still running? Start it with ./start.sh." };
      }
      clearTimeout(slow); clearTimeout(limit); wait.remove();
      if (!m.offline) { history.push(m); save(); } else { history.pop(); save(); }
      bubble(m);
    };
    form.addEventListener('submit', e => { e.preventDefault(); send(input.value); });
    input.addEventListener('keydown', e => { if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); send(input.value); } });
    $$('[data-ask]', ask).forEach(b => b.addEventListener('click', () => send(b.dataset.ask)));
  }
})();
