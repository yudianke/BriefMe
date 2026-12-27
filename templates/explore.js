// All retrieval runs in this tab. Files are loaded on demand by kind and month.
// A classic <script> works offline on file:// without a service worker or fetch().
(() => {
  'use strict';
  const $ = id => document.getElementById(id);
  const archive = JSON.parse($('ex-manifest').textContent);
  const en = () => window.NA.lang() === 'en';
  const t = (zh, english) => en() ? english : zh;
  const day = 86400000;
  const limit = 25;
  const tabs = [...document.querySelectorAll('#ex-nav button')];
  const query = $('ex-query'), kind = $('ex-kind'), state = $('ex-state');
  const from = $('ex-from'), to = $('ex-to'), following = $('ex-following');
  const count = $('ex-count'), results = $('ex-results'), more = $('ex-more');
  const metadata = {
    search: ['搜索与回看', 'Search the archive',
      '搜索已收录的原题、译题、摘要片段、作者和来源。多个关键词用空格分开，所有关键词都需命中。',
      'Search indexed titles, translations, excerpts, authors and sources. All space-separated terms must match.'],
    radar: ['科研雷达', 'Research radar',
      '按科研方向跨期刊筛选论文。默认查看近 ' + archive.radarDays + ' 天，可修改日期。每篇标出匹配依据。',
      'Find papers across journals by research topic. The default window is ' + archive.radarDays + ' days. Each result explains the match.'],
    updates: ['自上次查看探索以来', 'Since your last visit to Explore',
      '按首次收录时间统计，补录的旧文也会显示。新闻与论文按首次可见时间倒序排列。',
      'Includes backfilled articles and papers, ordered by when they first appeared in the archive.'],
    saved: ['我的收藏', 'Saved items',
      '浏览当前档案里仍然可用的收藏。浏览器可能将不同本地文件的阅读记录分开保存。',
      'Saved items still available in the archive. Browsers may isolate reading history by local file.'],
    ask: ['问问已收录的资料', 'Ask the local archive',
      '用问题查找最相关的原题与摘录，不调用模型。支持“近一个月”“新闻”“论文”等条件，结果范围受采集间隔和摘要缺失影响。',
      'Find matching titles and excerpts without model calls. Try “past month”, “papers” or “news”. Coverage depends on available snapshots and excerpts.']
  };
  const cache = new Map(), inflight = new Map();
  let view, revision = 0, shown = 0, hits = [], includeMuted = false;
  let prefs, since;
  function read(key, fallback) {
    try { return JSON.parse(localStorage.getItem(key)) || fallback; } catch (_) { return fallback; }
  }
  function write(key, value) {
    try { localStorage.setItem(key, JSON.stringify(value)); return true; } catch (_) { return false; }
  }
  const prefKey = 'newsagg.explore.v1', visitKey = 'newsagg.visits.v1';
  const defaults = {follow: '', mute: '', interests: 'VPR, SLAM, Visual Navigation, Teach and Repeat'};
  const existing = read(prefKey, {});
  prefs = {};
  for (const key of Object.keys(defaults)) {
    prefs[key] = typeof existing[key] === 'string' ? existing[key] : defaults[key];
    $('ex-' + key).value = prefs[key];
  }
  function recordVisit() {
    if (since !== undefined) return;
    const visit = read(visitKey, {});
    since = visit.at === archive.now ? visit.since || 0 : visit.at < archive.now ? visit.at : 0;
    if (!(visit.at > archive.now)) write(visitKey, {at: archive.now, since});
  }

  function iso(ms, utc = false) {
    const offset = utc ? 0 : new Date(ms).getTimezoneOffset() * 60000;
    return new Date(ms - offset).toISOString().slice(0, 10);
  }
  function normalize(text) {
    return text.normalize('NFKC').toLowerCase().replace(/[‐‑–—-]+/g, ' ').replace(/\s+/g, ' ').trim();
  }
  function terms(text) {
    return [...new Set(text.split(/[,，;；、\n]/).map(normalize).filter(Boolean))];
  }
  function element(tag, text, cls) {
    const el = document.createElement(tag);
    if (text) el.textContent = text;
    if (cls) el.className = cls;
    return el;
  }
  // Compact tuples emitted by newsagg.explore._rows. Keep untrusted text out of HTML.
  window.BriefArchive = (key, rows) => {
    const chunk = archive.chunks.find(c => c.key === key);
    if (!chunk || rows.length !== chunk.count) return;
    const paper = chunk.kind === 'paper';
    cache.set(key, rows.map(([published, first, source, label, title, zh, english, snippet, url, authors]) => {
      const nameEn = archive.names[chunk.kind][source] || label;
      return {published, first, paper, label, nameEn, title, zh, english, snippet, url, authors,
        collected: source.startsWith('dblp_'),
        date: iso(published, paper),
        headline: normalize([title, zh, english].join(' ')),
        body: normalize(snippet), byline: normalize([label, nameEn, authors, source].join(' '))};
    }));
  };
  function load(chunk) {
    if (cache.has(chunk.key)) return Promise.resolve(true);
    if (inflight.has(chunk.key)) return inflight.get(chunk.key);
    const script = element('script');
    const task = new Promise(resolve => {
      script.onload = script.onerror = () => {
        inflight.delete(chunk.key);
        script.remove();
        resolve(cache.has(chunk.key));
      };
      script.src = 'explore-' + chunk.key + '.js';
      document.head.append(script);
    });
    inflight.set(chunk.key, task);
    return task;
  }

  // Expand only declared equivalents. Radar explanations always refer to actual matches.
  const aliases = [
    ['vpr', 'visual place recognition', '视觉地点识别', '视觉位置识别', '视觉场所识别'],
    ['slam', 'simultaneous localization and mapping', '同步定位与建图', '即时定位与地图构建'],
    ['visual navigation', '视觉导航'], ['robotics', 'robot', 'robots', '机器人'],
    ['ai', '人工智能', 'artificial intelligence'], ['relocalization', '重定位'],
    ['autonomous driving', '自动驾驶'], ['teach and repeat', '示教复现']
  ];
  function expand(word) { return aliases.find(a => a.includes(word)) || [word]; }
  function match(text, term) {
    if (!/^[a-z]{1,3}$/.test(term)) return text.includes(term);
    // Avoid false hits such as AI inside "said".
    let i = text.indexOf(term);
    while (i >= 0) {
      if (!/[a-z0-9]/.test(text.charAt(i-1) + text.charAt(i+term.length))) return true;
      i = text.indexOf(term, i + 1);
    }
    return false;
  }
  function extract(question) {
    const text = normalize(question);
    const paper = /论文|研究文章|期刊|\b(papers?|journals?|publications?)\b/.test(text);
    const news = /报道|媒体|新闻|\b(news|outlets?|reports?)\b/.test(text);
    const month = /(?:过去|最近|近)(?:的)?一?个月|(?:past|last) month/.test(text);
    const week = /(?:过去|最近|近)一?(周|星期)|(?:past|last) week/.test(text);
    const days = text.match(/(?:过去|最近|近|past|last)\s*(\d{1,3})\s*(?:天|days?)/);
    const span = days ? Number(days[1]) : month ? 30 : week ? 7 : 0;
    let cleaned = text.replace(/(?:过去|最近|近|past|last)\s*\d{1,3}\s*(天|days?)/g, ' ')
      .replace(/(?:过去|最近|近)(?:的)?一?(?:个月|周|星期)|最近|近期|最新|相关|关于|哪些|什么|是否|有没有|研究文章|帮我|找出|查找|报道|媒体|新闻|论文|期刊|发表|关注|[和的了在有与吗是]/g, ' ')
      .replace(/\b(?:a|an|the|do|did|does|has|have|how|many|which|who|what|was|were|where|any|show|me|find|list|for|is|are|of|there|and|or|in|on|about|month|week|from|past|last|latest|recent|recently|papers?|published|covered|appeared|journals?|publications?|reports?|outlets?|news)\b/g, ' ');
    const tokens = [];
    for (const group of aliases) {
      for (const phrase of group.filter(p => p.includes(' '))) {
        if (cleaned.includes(phrase)) {
          tokens.push(phrase);
          cleaned = cleaned.replaceAll(phrase, ' ');
        }
      }
    }
    tokens.push(...(cleaned.match(/[a-z0-9.+]+|[\u3400-\u9fff]{2,}/g) || []));
    return {tokens: [...new Set(tokens)].slice(0, 12), span, type: paper === news ? '' : paper ? 'paper' : 'news'};
  }
  function scoreQuestion(item, tokens) {
    let score = 0;
    for (const word of tokens) {
      const synonyms = expand(word);
      if (synonyms.some(k => match(item.headline, k))) score += 5;
      else if (synonyms.some(k => match(item.body, k))) score += 3;
      else if (synonyms.some(k => match(item.byline, k))) score += 2;
      else if (/^[\u3400-\u9fff]{4,}$/.test(word)) {
        // Unsegmented Chinese phrases can contain more than one topic.
        let found = 0;
        for (let i = 0; i < word.length - 1; i++) {
          const pair = word.slice(i, i+2);
          if (item.headline.includes(pair) || item.body.includes(pair)) found++;
        }
        if (found >= (word.length - 1) / 2) score += 1;
      }
    }
    return score;
  }
  function matchInterests(item, topics) {
    const reasons = [];
    for (const term of topics) {
      const title = term.find(k => match(item.headline, k));
      const abstract = !title && term.find(k => match(item.body, k));
      if (title) reasons.push(t('标题', 'Title') + ' · ' + title);
      else if (abstract) reasons.push(t('摘要', 'Excerpt') + ' · ' + abstract);
    }
    return reasons;
  }
  function card({item, reasons, watched}) {
    const row = element('article', '', 'ex-item');
    row.dataset.readerUrl = item.url;
    const meta = element('div', '', 'ex-meta');
    meta.append(element('b', item.paper ? t('论文', 'Paper') : t('新闻', 'News')),
      element('span', en() ? item.nameEn : item.label),
      element('time', (item.collected ? t('收录于 ', 'Collected ') : '') + item.date));
    if (watched) meta.append(element('span', t('已关注', 'Following'), 'ex-token'));
    if (since && item.first > since) meta.append(element('span', t('新增', 'New'), 'ex-token'));
    const actions = element('span');
    actions.dataset.readerActions = '';
    meta.append(actions);
    const heading = element('h3');
    const link = element('a', item.title);
    link.href = item.url;
    link.target = '_blank';
    link.rel = 'noopener noreferrer';
    heading.append(link);
    row.append(meta, heading);
    const alternate = en() ? item.english : item.zh;
    if (alternate && alternate !== item.title) row.append(element('p', alternate, 'ex-alt'));
    if (item.authors) row.append(element('p', item.authors, 'ex-authors'));
    if (reasons.length) row.append(element('p', reasons.join('   /   '), 'ex-reason'));
    if (item.snippet) row.append(element('p', item.snippet, 'ex-snippet'));
    else row.append(element('small', t('仅有标题', 'Title only')));
    return row;
  }
  function appendPage() {
    const frag = document.createDocumentFragment();
    for (const hit of hits.slice(shown, shown + limit)) frag.append(card(hit));
    results.append(frag);
    shown += limit;
    more.hidden = shown >= hits.length;
    window.BriefReader?.refresh();
  }
  function answerQuestion(answer, question) {
    const outlets = [...new Set(hits.map(({item}) => en() ? item.nameEn : item.label))];
    const sourceList = outlets.slice(0, 5).join(t('、', ', ')) + (outlets.length > 5 ? '…' : '');
    const span = question.span ? t('近 ' + question.span + ' 天', 'Last ' + question.span + ' days') : '';
    const type = kind.value || question.type;
    const scope = type === 'paper' ? t('论文', 'Papers') : type === 'news' ? t('新闻', 'News') : '';
    const tags = [span, scope, question.tokens.join(' · ')].filter(Boolean).join(' · ');
    answer.hidden = false;
    answer.textContent = t('检索依据', 'Search terms') + ' · ' + tags +
      t('。匹配到 ' + outlets.length + ' 家来源，包括 ', '. ' + outlets.length + ' sources matched, including ') +
      sourceList + t('。以下按相关性列出原文和摘录。', '. Results below are ranked by relevance.');
  }
  async function render() {
    const id = ++revision;
    if (!metadata[view]) return;
    if (view === 'radar') {
      $('ex-description').textContent = t(metadata.radar[2], metadata.radar[3]) +
        t(' 当前方向 · ', ' Tracking · ') + prefs.interests;
    }
    $('ex-arrivals').hidden = true;
    $('ex-warning').hidden = $('ex-answer').hidden = $('ex-unmute').hidden = more.hidden = true;
    results.replaceChildren();
    hits = [];
    shown = 0;
    const question = view === 'ask' ? extract(query.value) : null;
    if (from.value && to.value && from.value > to.value) {
      count.textContent = t('起始日期应早于或等于截止日期。', 'Start date must precede or equal end date.');
      return;
    }
    if (question && !question.tokens.length && !question.type && !question.span) {
      count.textContent = t('请在问题中加入具体主题或来源。', 'Include a topic or source in the question.');
      return;
    }
    if (view === 'updates') recordVisit();
    if (view === 'updates' && !since) {
      count.textContent = t('首次查看探索。下次更新后可在这里查看新增资料。', 'First visit. New items will appear here after the next update.');
      return;
    }
    const follow = terms(prefs.follow || ''), muted = terms(prefs.mute || '');
    if (following.checked && !follow.length) {
      $('ex-preferences').open = true;
      count.textContent = t('请先填写并保存关注词。', 'Add and save a topic to follow first.');
      return;
    }
    const topics = terms(prefs.interests ?? defaults.interests).map(expand);
    if (view === 'radar' && !topics.length) {
      $('ex-preferences').open = true;
      count.textContent = t('请先填写并保存科研方向。', 'Add and save a research topic first.');
      return;
    }
    const type = kind.value || question?.type;
    const minTime = question?.span ? archive.now - question.span * day : -Infinity;
    const chunks = archive.chunks.filter(c => {
      const utc = c.kind === 'paper';
      return (!type || c.kind === type) && c.hi >= minTime &&
        (!from.value || iso(c.hi, utc) >= from.value) && (!to.value || iso(c.lo, utc) <= to.value);
    });
    count.textContent = t('正在读取本地资料…', 'Loading local archive…');
    const loaded = await Promise.all(chunks.map(load));
    if (id !== revision) return;
    if (loaded.includes(false)) {
      $('ex-warning').hidden = false;
      $('ex-warning').textContent = t('部分索引未能加载，结果不完整。请刷新页面或重新生成。',
        'Some index files are missing. Results are incomplete. Reload or regenerate the site.');
    } else recordVisit();
    const words = normalize(query.value).split(' ').filter(Boolean);
    const arrivals = [0, 0];
    const has = (mark, url) => !!window.BriefReader?.has(mark, url);
    for (const chunk of chunks) {
      for (const item of cache.get(chunk.key) || []) {
        if ((from.value && item.date < from.value) || (to.value && item.date > to.value) || item.published < minTime) continue;
        if (view === 'updates' && item.first <= since) continue;
        if ((view === 'saved' || state.value === 'saved') && !has('saved', item.url)) continue;
        if (state.value === 'read' && !has('read', item.url)) continue;
        if (state.value === 'unread' && has('read', item.url)) continue;
        const matches = word => match(item.headline, word) || match(item.body, word) || match(item.byline, word);
        if (!includeMuted && muted.some(matches)) continue;
        const watched = follow.some(matches);
        if (following.checked && !watched) continue;
        if (!question && !words.every(matches)) continue;
        const reasons = view === 'radar' ? matchInterests(item, topics) : [];
        if (view === 'radar' && !reasons.length) continue;
        const score = question?.tokens.length ? scoreQuestion(item, question.tokens) : 1;
        if (!score) continue;
        if (since && item.first > since) arrivals[item.paper ? 1 : 0]++;
        hits.push({item, score, reasons, watched});
      }
    }
    const orderKey = view === 'updates' ? 'first' : 'published';
    hits.sort((a, b) => b.score - a.score || b.item[orderKey] - a.item[orderKey]);
    if (since && view === 'updates') {
      $('ex-arrivals').hidden = false;
      $('ex-arrivals').textContent = t('自 ' + iso(since) + ' 的阅读快照以来，当前筛选下新增 ' + arrivals[0] + ' 篇新闻、' + arrivals[1] + ' 篇论文。',
        'Since the ' + iso(since) + ' snapshot, ' + arrivals[0] + ' articles and ' + arrivals[1] + ' papers match these filters.');
    }
    if (muted.length) {
      $('ex-unmute').hidden = false;
      $('ex-unmute').textContent = includeMuted ? t('恢复屏蔽', 'Hide muted items') : t('暂时显示屏蔽结果', 'Include muted results');
    }
    count.textContent = hits.length ? t('找到 ' + hits.length + ' 条记录', hits.length + ' results') :
      t('暂无匹配资料。可以调整关键词或日期。', 'No matches. Try different terms or dates.');
    if (question && hits.length) answerQuestion($('ex-answer'), question);
    appendPage();
  }

  function labels() {
    if (!metadata[view]) return;
    const [zh, english, zHint, eHint] = metadata[view];
    $('ex-heading').textContent = t(zh, english);
    $('ex-description').textContent = t(zHint, eHint);
    $('ex-submit').textContent = view === 'ask' ? t('提问', 'Ask') : t('搜索', 'Search');
    query.placeholder = view === 'ask' ? t('想了解什么？', 'What would you like to know?') :
      t('输入关键词、来源或作者', 'Enter keywords, source or author');
    for (const opt of document.querySelectorAll('#ex-form option')) opt.textContent = opt.dataset[window.NA.lang()];
  }
  function resetFilters() {
    kind.disabled = view === 'radar';
    kind.value = view === 'radar' ? 'paper' : '';
    from.value = view === 'radar' ? iso(archive.now - archive.radarDays * day, true) : '';
    to.value = query.value = state.value = '';
    following.checked = includeMuted = false;
    $('ex-arrivals').hidden = true;
  }
  function activate() {
    const key = location.hash.slice(1);
    view = tabs.some(tab => tab.dataset.view === key) ? key : tabs[0].dataset.view;
    tabs.forEach(tab => tab.setAttribute('aria-pressed', String(tab.dataset.view === view)));
    $('stories').hidden = view !== 'stories';
    $('stats').hidden = view !== 'stats';
    $('ex-archive').hidden = !metadata[view];
    $('ex-examples').hidden = view !== 'ask';
    $('ex-preferences').open = false;
    resetFilters();
    labels();
    render();
    document.dispatchEvent(new CustomEvent('explore:tab', {detail: {tab: view}}));
  }
  let timer;
  tabs.forEach(tab => tab.addEventListener('click', () => {
    const hash = '#' + tab.dataset.view;
    if (location.hash !== hash) {
      try { history.pushState(null, '', hash); } catch (_) { location.hash = hash; return; }
    }
    activate();
  }));
  window.addEventListener('hashchange', activate);
  $('ex-form').addEventListener('submit', e => { e.preventDefault(); clearTimeout(timer); render(); });
  $('ex-form').addEventListener('reset', e => { e.preventDefault(); resetFilters(); render(); });
  query.addEventListener('input', () => {
    clearTimeout(timer);
    if (view !== 'ask' || !query.value) timer = setTimeout(render, 200);
    else {
      revision++;
      results.replaceChildren();
      $('ex-answer').hidden = more.hidden = true;
      count.textContent = t('按回车或点击提问。', 'Press Enter or select Ask.');
    }
  });
  for (const field of [kind, state, from, to, following]) field.addEventListener('change', render);
  $('ex-pref-form').addEventListener('submit', e => {
    e.preventDefault();
    prefs = Object.fromEntries(Object.keys(defaults).map(k => [k, $('ex-' + k).value.trim()]));
    $('ex-pref-status').textContent = write(prefKey, prefs) ? t('已保存', 'Saved') :
      t('存储不可用，偏好仅本页有效。', 'Storage unavailable. Changes apply in this tab only.');
    includeMuted = false;
    render();
  });
  // Only user-selected files. Never upload, navigate to or request the imported URLs.
  const marks = {read: 'newsagg.read.v1', saved: 'newsagg.saved.v1'};
  const transfer = $('ex-transfer-status');
  $('ex-export').addEventListener('click', () => {
    const data = {format: 'briefme-reader-v1', prefs, read: read(marks.read, {}), saved: read(marks.saved, {})};
    const link = element('a');
    link.download = 'BriefMe-reader.json';
    link.href = URL.createObjectURL(new Blob([JSON.stringify(data)], {type: 'application/json'}));
    link.click();
    setTimeout(() => URL.revokeObjectURL(link.href), 10000);
  });
  $('ex-import').addEventListener('click', () => $('ex-file').click());
  $('ex-file').addEventListener('change', async e => {
    const file = e.target.files[0];
    e.target.value = '';
    if (!file) return;
    const updates = {};
    let merged = {};
    try {
      if (file.size > 8 * 1024 * 1024) throw new Error();
      const data = JSON.parse(await file.text());
      if (data.format !== 'briefme-reader-v1') throw new Error();
      for (const key of Object.keys(defaults)) {
        if (typeof data.prefs[key] !== 'string') throw new Error();
        const words = [prefs[key], data.prefs[key]].join(',').split(/[,，;；、\n]/).map(s => s.trim());
        merged[key] = [...new Set(words.filter(Boolean))].join(', ');
        if (merged[key].length > 500) throw new Error();
      }
      updates[prefKey] = merged;
      for (const [kind, storageKey] of Object.entries(marks)) {
        if (!data[kind] || typeof data[kind] !== 'object' || Array.isArray(data[kind])) throw new Error();
        const combined = {...read(storageKey, {})};
        for (const [url, stamp] of Object.entries(data[kind])) {
          if (!/^https?:\/\//i.test(url) || new URL(url).username || !Number.isSafeInteger(stamp) || stamp <= 0) throw new Error();
          combined[url] = Math.max(combined[url] || 0, stamp);
        }
        updates[storageKey] = combined;
      }
    } catch (_) {
      transfer.textContent = t('文件格式无效或合并后超过限制。', 'Invalid export or merge exceeds size limits.');
      return;
    }
    const previous = new Map();
    try {
      for (const [key, value] of Object.entries(updates)) {
        previous.set(key, localStorage.getItem(key));
        localStorage.setItem(key, JSON.stringify(value));
      }
    } catch (_) {
      for (const [key, value] of [...previous].reverse()) {
        try { value === null ? localStorage.removeItem(key) : localStorage.setItem(key, value); } catch (_) {}
      }
      transfer.textContent = t('浏览器存储不可用或空间不足。', 'Storage is unavailable or full.');
      return;
    }
    prefs = merged;
    for (const key of Object.keys(prefs)) $('ex-' + key).value = prefs[key];
    window.BriefReader?.sync();
    transfer.textContent = t('已合并偏好、收藏和已读记录。', 'Preferences, saved items and reading history merged.');
    render();
  });
  $('ex-unmute').addEventListener('click', () => { includeMuted = !includeMuted; render(); });
  more.addEventListener('click', appendPage);
  document.querySelectorAll('#ex-examples button').forEach(button => button.addEventListener('click', () => {
    resetFilters();
    query.value = button.innerText;
    render();
  }));
  document.addEventListener('briefreader:change', () => {
    if (state.value || view === 'saved') setTimeout(render, 0);
  });
  window.addEventListener('pageshow', e => { if (e.persisted) render(); });
  window.NA.onChange(() => { labels(); render(); });
  activate();
})();
