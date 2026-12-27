// 页面上的同一个原文可能出现在多个位置。用原文 URL 共享状态，显示层不依赖 AI 或网络。
(function () {
  'use strict';
  const keys = { read: 'newsagg.read.v1', saved: 'newsagg.saved.v1' };
  const state = {};
  const toolbar = document.querySelector('[data-reader-filters]');
  const empty = document.querySelector('[data-reader-empty]');
  const count = document.getElementById('artCount');
  const groups = Array.from(document.querySelectorAll('[data-src-section]'));
  let mode = 'all';
  let unavailable = false;

  function load(kind) {
    if (unavailable) return;
    try {
      const obj = JSON.parse(localStorage.getItem(keys[kind]) || '{}');
      state[kind] = obj && typeof obj === 'object' && !Array.isArray(obj) ? obj : {};
    } catch (_) {
      state[kind] = state[kind] || {};
    }
  }
  Object.keys(keys).forEach(load);

  function label(el, zh, en) {
    if (window.NA) NA.setText(el, zh, en);
    else el.textContent = zh;
  }
  function has(kind, url) {
    return (kind === 'read' || kind === 'saved') && !!url &&
      Object.prototype.hasOwnProperty.call(state[kind], url);
  }
  function urlFor(row) {
    if (row.dataset.readerUrl) return row.dataset.readerUrl;
    const title = row.querySelector('a.t-main');
    return title && title.getAttribute('href');
  }

  function paint(row, url) {
    const read = has('read', url);
    const saved = has('saved', url);
    row.classList.toggle('reader-read', read);
    const actions = row.querySelector('[data-reader-actions]');
    if (!actions) return;
    for (const kind of ['read', 'saved']) {
      let button = actions.querySelector('[data-reader-action="' + kind + '"]');
      if (!button) {
        button = document.createElement('button');
        button.type = 'button';
        button.dataset.readerAction = kind;
        actions.appendChild(button);
      }
      const pressed = kind === 'read' ? read : saved;
      if (button.getAttribute('aria-pressed') === String(pressed)) continue;
      button.setAttribute('aria-pressed', String(pressed));
      if (kind === 'read') label(button, read ? '已读' : '标为已读', read ? 'Read' : 'Mark read');
      else label(button, saved ? '已收藏' : '收藏', saved ? 'Saved' : 'Save');
    }
  }

  // 来源过滤独占 hidden，阅读过滤只调整独立的 CSS 类。仅在含完整列表的页面筛选。
  function filter() {
    if (!toolbar) return;
    const totals = new Map();
    let eligible = 0;
    let shown = 0;
    document.querySelectorAll('[data-reader-item]').forEach(row => {
      const group = row.closest('[data-src-section]');
      const visible = !row.hidden && !(group && group.hidden);
      if (visible) eligible++;
      const match = mode === 'all' || (mode === 'unread'
        ? !has('read', urlFor(row)) : has(mode, urlFor(row)));
      row.classList.toggle('reader-off', !match);
      if (!visible || !match) return;
      shown++;
      if (group) totals.set(group, (totals.get(group) || 0) + 1);
    });
    for (const group of groups) {
      const n = totals.get(group) || 0;
      group.classList.toggle('reader-off', mode !== 'all' && !n);
      const badge = group.querySelector('.count');
      if (badge) badge.textContent = n;
    }
    if (count) count.textContent = shown;
    const tip = document.getElementById('srcTip');
    if (tip && groups.length) tip.hidden = mode !== 'all';
    if (empty) empty.hidden = !eligible || !!shown;
    toolbar.querySelector('[data-reader-total]').textContent = shown + ' / ' + eligible;
    toolbar.querySelectorAll('[data-reader-filter]').forEach(b =>
      b.setAttribute('aria-pressed', String(b.dataset.readerFilter === mode)));
    toolbar.hidden = false;
  }
  function refresh(changed) {
    document.querySelectorAll('[data-reader-url]').forEach(row => {
      const url = urlFor(row);
      if (url && (!changed || changed === url)) paint(row, url);
    });
    filter();
  }

  function set(kind, url, toggle) {
    if ((kind !== 'read' && kind !== 'saved') || !url) return false;
    load(kind);
    const active = !toggle || !has(kind, url);
    if (active) state[kind][url] = Date.now();
    else delete state[kind][url];
    try {
      localStorage.setItem(keys[kind], JSON.stringify(state[kind]));
    } catch (_) {
      if (!unavailable) {
        const note = document.createElement('p');
        note.className = 'unc-note';
        note.setAttribute('role', 'status');
        label(note, '浏览器未能保存阅读记录，本次更改仅在当前页有效。',
              'Browser storage is unavailable. Changes only apply on this page.');
        (document.querySelector('header.site') || document.body).appendChild(note);
      }
      unavailable = true;
    }
    refresh(url);
    document.dispatchEvent(new CustomEvent('briefreader:change', { detail: { kind, url, active } }));
    return active;
  }

  window.BriefReader = {
    has, sync, refresh: () => refresh(),
    toggle: (kind, url) => set(kind, url, true),
    mark: (kind, url) => set(kind, url, false)
  };
  function handle(event) {
    const el = event.target.closest('button, a[href]');
    if (!el) return;
    if (el.matches('[data-reader-print]')) return window.print();
    if (el.dataset.readerFilter) {
      mode = el.dataset.readerFilter;
      filter();
      return;
    }
    const row = el.closest('[data-reader-url]');
    const url = row ? urlFor(row) : el.matches('a.chip') && el.getAttribute('href');
    if (!url) return;
    if (el.dataset.readerAction) set(el.dataset.readerAction, url, true);
    else if (el.getAttribute('href') === url && !has('read', url)) set('read', url, false);
  }
  document.addEventListener('click', handle);
  document.addEventListener('auxclick', e => {
    if (e.button === 1 && e.target.closest('a[href]')) handle(e);
  });
  document.querySelectorAll('[data-reader-print]').forEach(b => { b.hidden = false; });
  const listen = document.getElementById('listenBrief');
  if (listen && document.querySelector('.event')) {
    const synth = window.speechSynthesis;
    const status = document.getElementById('listenStatus');
    let utterance = null;
    function parts() {
      if (!synth || !window.SpeechSynthesisUtterance) return [];
      const voices = synth.getVoices().filter(v => v.localService === true);
      const english = voices.find(v => /^en(-|_|$)/i.test(v.lang));
      const chinese = voices.find(v => /^(zh[-_]CN|cmn)/i.test(v.lang)) ||
        voices.find(v => /^zh(-|_|$)/i.test(v.lang));
      const lang = window.NA ? NA.lang() : 'zh';
      return Array.from(document.querySelectorAll('.event .ev-title, .event .ev-sum'), item => {
        const text = item.querySelector('.i18n-' + lang).textContent.trim();
        // 英文版尚未生成时，中文回退内容仍需本地中文声音。
        const fallback = lang === 'en' && /[\u3400-\u9fff]/.test(text) &&
          text === item.querySelector('.i18n-zh').textContent.trim();
        return { text, voice: lang === 'en' && !fallback ? english : chinese };
      }).filter(item => item.text);
    }
    function update() {
      const list = parts();
      listen.disabled = !utterance && (!list.length || list.some(item => !item.voice));
      listen.setAttribute('aria-pressed', String(!!utterance));
      label(listen, utterance ? '停止' : '听简报', utterance ? 'Stop' : 'Listen');
      if (listen.disabled) label(status, '缺少匹配的本地语音', 'Matching local voice unavailable');
      else label(status, utterance ? '本机朗读中' : '仅用本机语音', utterance ? 'Playing locally' : 'Local voices only');
    }
    function stop() {
      if (utterance) {
        utterance = null;
        synth.cancel();
      }
      update();
    }
    listen.addEventListener('click', () => {
      if (utterance) return stop();
      const queue = parts();
      function next() {
        const part = queue.shift();
        if (!part || !part.voice || !part.voice.localService) return stop();
        const current = new SpeechSynthesisUtterance(part.text);
        current.voice = part.voice;
        current.lang = part.voice.lang;
        utterance = current;
        current.onend = () => { if (utterance === current) next(); };
        current.onerror = () => {
          if (utterance !== current) return;
          stop();
          label(status, '本地语音未能播放', 'Local playback failed');
        };
        update();
        try { synth.speak(current); } catch (_) { current.onerror(); }
      }
      next();
    });
    if (synth && synth.addEventListener) synth.addEventListener('voiceschanged', update);
    if (window.NA) NA.onChange(stop);
    window.addEventListener('pagehide', stop);
    listen.parentElement.hidden = false;
    update();
  }
  if (toolbar) {
    // reader.js 在 srcfilter.js 之后加载，此时原始筛选已完成。
    document.querySelectorAll('.srcbox').forEach(b => b.addEventListener('change', filter));
    document.querySelectorAll('#trivialToggle, #srcToggle').forEach(b => b.addEventListener('click', filter));
  }
  function sync() {
    Object.keys(keys).forEach(load);
    refresh();
  }
  window.addEventListener('pageshow', e => { if (e.persisted) sync(); });
  window.addEventListener('storage', e => {
    if (!e.key || Object.values(keys).includes(e.key)) sync();
  });
  refresh();
})();
