// "From your care team": the card a family sees in their own app.
// Shared so the clinician demo's family preview and (with sharing, phase 4)
// the household app render exactly the same thing. It shows outcomes only:
// the review, what was seen, notes the clinician wrote, and questions to
// answer. No triage tiers, no severity labels, nothing dismissed.
(function () {
  const STYLES = `
  .ctc { border: 1px solid var(--border, #e3e6ea); border-radius: 12px; background: var(--surface, #fff);
    color: var(--text, #1c2430); padding: 1rem 1.1rem; font-size: .9rem; line-height: 1.45; }
  .ctc h2 { margin: 0 0 .15rem; font-size: 1.05rem; }
  .ctc .ctc-sub { color: var(--text-dim, #5b6673); font-size: .82rem; }
  .ctc h3 { margin: 1rem 0 .4rem; font-size: .76rem; text-transform: uppercase; letter-spacing: .05em;
    color: var(--text-dim, #5b6673); }
  .ctc .ctc-msg { background: var(--accent-soft, #eaf0fe); border-radius: 10px; padding: .65rem .8rem; margin-top: .7rem;
    white-space: pre-wrap; }
  .ctc .ctc-msg .ctc-from { font-size: .76rem; font-weight: 700; color: var(--accent, #2563eb); margin-bottom: .15rem; }
  .ctc .ctc-dec { padding: .45rem 0; border-top: 1px dashed var(--border, #e3e6ea); }
  .ctc .ctc-dec:first-of-type { border-top: 0; }
  .ctc .ctc-about { font-weight: 700; }
  .ctc ul.ctc-seen { margin: 0; padding-left: 1.1rem; }
  .ctc ul.ctc-seen li { margin: .1rem 0; }
  .ctc .ctc-q { border: 1px solid var(--border, #e3e6ea); border-radius: 10px; padding: .6rem .7rem; margin-bottom: .5rem; }
  .ctc .ctc-q-text { font-weight: 650; margin-bottom: .35rem; }
  .ctc textarea { width: 100%; min-height: 58px; font: inherit; font-size: .86rem; border-radius: 8px; resize: vertical;
    border: 1px solid var(--border, #e3e6ea); background: var(--surface-2, #f0f2f5); color: inherit; padding: .45rem .55rem; box-sizing: border-box; }
  .ctc .ctc-ans { background: var(--good-soft, #e8f6ee); color: var(--good, #15803d); border-radius: 8px; padding: .4rem .55rem; white-space: pre-wrap; }
  .ctc .ctc-row { display: flex; gap: .4rem; align-items: center; margin-top: .35rem; flex-wrap: wrap; }
  .ctc button { font: inherit; font-size: .8rem; border-radius: 8px; padding: .3rem .75rem; cursor: pointer;
    border: 1px solid var(--border, #e3e6ea); background: var(--surface, #fff); color: var(--accent, #2563eb); }
  .ctc button.ctc-primary { background: var(--accent, #2563eb); color: #fff; border-color: transparent; font-weight: 700; }
  .ctc .ctc-foot { color: var(--text-dim, #5b6673); font-size: .76rem; margin-top: .9rem; }
  .ctc details summary { cursor: pointer; color: var(--accent, #2563eb); font-size: .82rem; }
  .ctc .ctc-empty { color: var(--text-dim, #5b6673); margin-top: .5rem; }
  /* iPhone: under 16px Safari zooms the page when the box is tapped */
  @media (hover: none) and (pointer: coarse) {
    .ctc textarea { font-size: 16px; }
    .ctc button { min-height: 44px; }
  }
  `;
  const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];

  function esc(s) {
    return String(s ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  }
  function day(iso) {
    // A timestamp (server time is UTC) shows in the reader's own date; a bare date as written.
    if (/T\d/.test(iso || '')) {
      const d = new Date(/Z|[+-]\d\d:?\d\d$/.test(iso) ? iso : iso + 'Z');
      if (!isNaN(d)) return MONTHS[d.getMonth()] + ' ' + d.getDate();
    }
    const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(iso || '');
    return m ? MONTHS[+m[2] - 1] + ' ' + (+m[3]) : '';
  }
  function injectCss() {
    if (document.getElementById('ctc-css')) return;
    const st = document.createElement('style');
    st.id = 'ctc-css'; st.textContent = STYLES;
    document.head.appendChild(st);
  }

  // data: { patient, clinician, next_visit, update, questions:[{key,text,answer}] }
  // editing: the key whose answer is being edited (shows the box again).
  function render(data, { editing = null } = {}) {
    injectCss();
    const u = data.update, qs = data.questions || [];
    const out = ['<section class="ctc" aria-label="From your care team"><h2>From your care team</h2>'];
    out.push('<div class="ctc-sub">' + esc(data.patient) +
      (data.next_visit ? ' &middot; next visit around ' + esc(day(data.next_visit)) : '') + '</div>');

    if (qs.length) {
      out.push('<h3>' + esc(data.clinician) + ' would like to know before the visit</h3>');
      for (const q of qs) {
        const answered = q.answer && q.answer.text && editing !== q.key;
        out.push('<div class="ctc-q"><div class="ctc-q-text">' + esc(q.text) + '</div>' +
          (answered
            ? '<div class="ctc-ans">' + esc(q.answer.text) + '</div><div class="ctc-row">' +
              '<span class="ctc-sub">Sent ' + esc(day(q.answer.at)) + '</span>' +
              '<button type="button" data-ctc-edit="' + esc(q.key) + '">Change answer</button></div>'
            : '<textarea data-ctc-input="' + esc(q.key) + '" maxlength="1500" placeholder="Your answer">' +
              esc(q.answer ? q.answer.text : '') + '</textarea><div class="ctc-row">' +
              '<button type="button" class="ctc-primary" data-ctc-send="' + esc(q.key) + '">Send answer</button></div>') +
          '</div>');
      }
    }

    if (u) {
      out.push('<h3>Last review</h3><div>Reviewed by <strong>' + esc(u.clinician) + '</strong> on ' + esc(day(u.reviewed_on)) + '.</div>');
      if (u.message) out.push('<div class="ctc-msg"><div class="ctc-from">' + esc(u.clinician) + '</div>' + esc(u.message) + '</div>');
      if (u.decisions.length) {
        out.push('<h3>Notes from the review</h3>' + u.decisions.map(d =>
          '<div class="ctc-dec"><div class="ctc-about">' + esc(d.about) + '</div><div>' + esc(d.text) + '</div></div>').join(''));
      }
      if (u.seen.length) {
        out.push('<h3>What you reported, now reviewed</h3><ul class="ctc-seen">' +
          u.seen.map(x => '<li>' + esc(x) + '</li>').join('') + '</ul>');
      } else if (!u.message && !u.decisions.length) {
        out.push('<div class="ctc-empty">Nothing new to share from this review.</div>');
      }
      if (u.answered.length) {
        out.push('<details style="margin-top:.7rem"><summary>Your answers that were read (' + u.answered.length + ')</summary>' +
          u.answered.map(a => '<div class="ctc-dec"><div class="ctc-about">' + esc(a.question) + '</div><div>' + esc(a.answer) + '</div></div>').join('') +
          '</details>');
      }
    } else if (!qs.length) {
      out.push('<div class="ctc-empty">Nothing from the care team yet. After the first review, you’ll see it here.</div>');
    }

    out.push('<div class="ctc-foot">This is what your care team chose to share. ' +
      'For anything urgent, call the office or 911; this card isn’t watched around the clock.</div></section>');
    return out.join('');
  }

  // Wires the buttons inside `root`. onSend(key, text) must return a promise
  // resolving to fresh data; the card re-renders itself with it.
  function mount(root, data, onSend) {
    let current = data, editing = null;
    const draw = () => { root.innerHTML = render(current, { editing }); };
    root.onclick = async (e) => {
      const ed = e.target.closest('[data-ctc-edit]');
      if (ed) { editing = ed.dataset.ctcEdit; draw(); const t = root.querySelector('[data-ctc-input="' + CSS.escape(editing) + '"]'); if (t) t.focus(); return; }
      const send = e.target.closest('[data-ctc-send]');
      if (!send) return;
      const key = send.dataset.ctcSend;
      const box = root.querySelector('[data-ctc-input="' + CSS.escape(key) + '"]');
      const text = (box && box.value || '').trim();
      if (!text) { box && box.focus(); return; }
      send.disabled = true; send.textContent = 'Sending…';
      try { current = await onSend(key, text); editing = null; draw(); }
      catch (err) { send.disabled = false; send.textContent = 'Send answer'; alert('Could not send: ' + err.message); }
    };
    draw();
  }

  window.CareTeamCard = { render, mount };
})();
