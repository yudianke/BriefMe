// The historical reader uses only the generated data script. Text from feeds
// is never interpreted as markup and related headlines never become citations.
(function () {
  'use strict';
  const data = window.BriefStories;
  const byId = id => document.getElementById(id);
  const selected = new URLSearchParams(location.search).get('story');
  const manifest = byId('ex-manifest');
  const names = manifest && JSON.parse(manifest.textContent).names;
  const choose = byId('story-choose'), related = byId('story-related');
  if (!choose) return;
  const english = () => window.NA && NA.lang() === 'en';
  const tr = (zh, en) => english() ? en : zh;
  const region = id => id === 'china' ? tr('国内媒体', 'Mainland outlets') : tr('海外媒体', 'Other outlets');
  const title = s => english() && s.en ? s.en : s.title;
  const stamp = (s, dayOnly = false) => {
    const d = new Date(s);
    if (isNaN(d)) return '—';
    return d.toLocaleString(english() ? 'en-US' : 'zh-CN', {
      year: 'numeric', month: 'short', day: 'numeric',
      ...(dayOnly ? {} : {hour: '2-digit', minute: '2-digit'})
    });
  };
  function el(tag, cls, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text != null) node.textContent = text;
    return node;
  }

  // Show figures in their source notation. Never subtract, reconcile or infer
  // agreement between measurements in separate headlines.
  function figures(rows) {
    const found = new Set();
    for (const a of rows) {
      const values = a.title.match(/[0-9]+(?:[.,][0-9]+)*\s*(?:(?:万亿|亿|万|千|million|billion|trillion)\s*)?(?:%|％|亿元|美元|欧元|元|人|架|家|年|名|条|辆|国|次|席|公里|jobs|people|seats|percent|million|billion|trillion)/gi);
      for (const v of values || []) {
        if (!/^20\d\d年$/.test(v)) found.add(v.trim());
      }
    }
    return [...found];
  }

  // Quote only literal headline phrases. Each one links to its own report.
  const cues = [
    /辞职|请辞|获任命|当选|\bresigns?\b|\bsteps? down\b|\bappointed\b|\belected\b/i,
    /援助|救援|救助|赔偿|\brescue\b|\baid\b|\bcompensation\b/i,
    /死亡|受伤|伤亡|遇难|\bkilled\b|\binjured\b|\bdeaths?\b/i,
    /调查|起诉|审判|判处|获刑|\binvestigation\b|\bcharged\b|\bsentenced\b/i,
    /谈判|协商|会谈|停火|\btalks\b|\bnegotiations\b|\bceasefire\b/i,
    /否认|驳斥|澄清|证实|\bdenies\b|\bconfirms?\b|\brejects?\b/i,
    /投票|计票|出口民调|民调|\bvoting\b|\bexit polls?\b|\bballots?\b/i,
    /股市|股指|期货|股价|指数|\bstocks?\b|\bfutures\b|\bmarkets?\b/i,
    /裁员|招聘|就业|\blayoffs?\b|\bhiring\b|\bjobs\b/i
  ];
  function phrases(rows) {
    const box = el('div', 'story-phrases');
    for (const pattern of cues) {
      const row = rows.find(a => pattern.test(a.title));
      if (!row) continue;
      const link = el('a', '', row.title.match(pattern)[0]);
      link.href = row.url;
      link.target = '_blank';
      link.rel = 'noopener noreferrer';
      link.title = row.title;
      box.append(link);
    }
    if (box.childElementCount) box.prepend(el('span', '', tr('原题用词', 'In headlines')));
    return box;
  }

  function article(a, story) {
    const item = el('li', 'story-item');
    const linked = story.linked.includes(a.id);
    const meta = el('div', 'story-byline');
    const time = el('time', '', stamp(a.published_at));
    time.dateTime = a.published_at;
    const outlet = english() && names && names.news && names.news[a.source] || a.source_name;
    meta.append(el('b', '', outlet), time, el('span', linked ? 'story-link' : 'story-match',
      linked ? tr('榜单引用', 'On the list') : tr('相似标题', 'Title match')));
    if (a.fetched_at > story.at) {
      meta.append(el('span', '', tr('出榜后收录', 'Collected later')));
    } else if (story.previous && a.fetched_at > story.previous) {
      meta.append(el('span', 'story-new', tr('新增', 'New')));
    }
    if (linked && a.updated_at > story.at) {
      meta.append(el('span', '', tr('原稿有更新', 'Source updated')));
    }
    const link = el('a', 't-main', a.title);
    link.href = a.url;
    link.rel = 'noopener noreferrer';
    link.target = '_blank';
    item.dataset.readerUrl = a.url;
    const actions = el('span');
    actions.setAttribute('data-reader-actions', '');
    item.append(meta, link);
    const translated = english() ? a.title_en : a.title_zh;
    if (translated && translated !== a.title) item.append(el('div', 't-alt', translated));
    item.append(actions);
    return item;
  }

  function comparison(rows, story) {
    const groups = ['china', 'world'].map(r => rows.filter(a => a.region === r));
    const nums = groups.map(figures);
    const columns = el('div', 'story-columns');
    const pair = story.comparison;
    const showPair = pair && [pair.left, pair.right].every(id => rows.some(a => a.id === id));
    groups.forEach((group, i) => {
      const column = el('section', 'story-column');
      const name = region(i === 0 ? 'china' : 'world');
      column.append(el('h3', '', name + ' · ' + group.length));
      if (!group.length) {
        column.append(el('p', 'meta', tr('当前样本中没有匹配的报道。', 'No matching reports in this sample.')));
      } else {
        if (showPair) {
          const side = i === 0 ? 'left' : 'right';
          const item = data.articles[pair[side]];
          const label = pair.kind === 'shared' ? tr('共同提及', 'Shared detail') : tr('各自侧重', 'Different details');
          const box = el('blockquote', 'story-pair');
          const link = el('a', '', pair[side + '_quote']);
          link.href = item.url;
          link.rel = 'noopener noreferrer';
          link.target = '_blank';
          box.append(el('small', '', tr('Gemini 选摘 · ', 'Gemini selection · ') + label), link,
                     el('cite', '', (english() && names && names.news && names.news[item.source]) || item.source_name));
          column.append(box);
        }
        column.append(phrases(group));
        const unique = nums[i].filter(n => !nums[1-i].includes(n)).slice(0, 6);
        if (unique.length) {
          column.append(el('p', 'story-figures',
            (groups[1-i].length ? tr('仅本栏原题出现的数字 · ', 'Figures only in these headlines · ')
              : tr('原题数字 · ', 'Headline figures · ')) + unique.join(' / ')));
        }
        const list = el('ul');
        for (const a of group) list.append(article(a, story));
        column.append(list);
      }
      columns.append(column);
    });
    return columns;
  }

  function timeline(rows, story) {
    const list = el('ol', 'story-timeline');
    let day = '';
    for (const a of rows.slice().reverse()) {
      const item = article(a, story);
      const current = stamp(a.published_at, true);
      if (current !== day) {
        item.prepend(el('h3', '', current));
        day = current;
      }
      list.append(item);
    }
    return list;
  }

  let view = selected ? 'timeline' : 'compare';
  const views = document.querySelectorAll('[data-story-view]');
  // Use the same sample for each list marker and the two columns. A cached
  // Gemini excerpt is optional and says nothing about the current filter.
  function reports(story) {
    const ids = related.checked ? story.linked.concat(story.related) : story.linked;
    return ids.map(id => data.articles[id]).filter(Boolean);
  }

  function coverage(story) {
    const rows = reports(story);
    if (!rows.length) return 'empty';
    return rows.some(a => a.region === 'china') && rows.some(a => a.region === 'world')
      ? 'both' : 'single';
  }

  function paint() {
    const story = data.stories.find(s => s.id === choose.value);
    if (!story) return;
    const rows = reports(story).sort((a, b) =>
      b.published_at.localeCompare(a.published_at));
    const delta = rows.filter(a => a.fetched_at > story.previous && a.fetched_at <= story.at).length;
    const later = rows.filter(a => a.fetched_at > story.at).length;
    byId('story-kicker').textContent = [
      story.archived ? tr('历史榜单', 'Archive') : tr('最近一期', 'Latest'),
      region(story.region) + ' #' + story.rank, stamp(story.at)
    ].join('  ·  ');
    byId('story-title').textContent = title(story);
    const diff = story.previous
      ? tr('与上期（' + stamp(story.previous) + '）相比，本页新增 ' + delta + ' 篇。',
           delta + ' new in this sample since ' + stamp(story.previous) + '.')
      : tr('没有更早的同组榜单可比较。', 'No earlier edition for this group.');
    byId('story-delta').textContent = diff + (later ? tr(' 出榜后另收录 ' + later + ' 篇。',
      ' Another ' + later + ' collected later.') : '');
    const prior = data.stories.find(s => s.id === story.priorId);
    if (prior) {
      const link = el('button', 'story-prior',
        tr('上期引用同一报道的事件 · ', 'Shared a source article last edition · ') + title(prior));
      link.type = 'button';
      link.addEventListener('click', () => {
        choose.value = prior.id;
        paint();
        choose.focus();
      });
      byId('story-delta').append(link);
    }
    byId('story-status').textContent = tr(
      '各组保留最近 ' + data.limit + ' 期供对读，查找榜单前后 ' + data.days + ' 天内的相关报道。',
      'Browse up to ' + data.limit + ' editions per group. Related coverage spans ±' + data.days + ' days around each edition.');
    const linked = rows.filter(a => story.linked.includes(a.id)).length;
    const notes = [tr(linked + ' 篇榜单引用，' + (rows.length - linked) + ' 篇标题匹配。',
      linked + ' original links, ' + (rows.length - linked) + ' title matches.')];
    if (story.coverage === 'gap') notes.push(tr('采集记录有超过 ' + data.window + ' 小时的间隔，报道可能不全。',
      'A collection gap exceeds ' + data.window + ' hours. Coverage may be incomplete.'));
    if (story.coverage === 'unknown') notes.push(tr('缺少该时段采集记录。', 'No collection log for this period.'));
    if (story.missing) notes.push(tr('部分原始引用不可用。', 'Some original links are unavailable.'));
    if (related.checked && story.truncated) notes.push(tr('仅列最相似的部分标题。', 'Only the closest matches are shown.'));
    byId('story-caution').textContent = notes.join(' ');
    for (const btn of views) btn.setAttribute('aria-pressed', String(view === btn.dataset.storyView));
    byId('story-content').replaceChildren(view === 'timeline' ? timeline(rows, story) : comparison(rows, story));
    byId('story-body').hidden = false;
    if (window.BriefReader) BriefReader.refresh();
  }

  function populate() {
    if (!data || !data.stories.length) {
      byId('story-status').textContent = data
        ? tr('还没有可回看的榜单。生成 Top 5 后可在这里对读。', 'No saved Top 5 stories to compare yet.')
        : tr('本地榜单文件未加载，请重新生成页面。', 'Edition data is unavailable. Rebuild the site.');
      related.disabled = true;
      return;
    }
    const key = choose.value || selected;
    const marks = {
      both: ['↔', tr('双方报道', 'Both sides')],
      single: ['—', tr('单方报道', 'One side')],
      empty: ['∅', tr('暂无报道', 'No reports')]
    };
    const counts = {both: 0, single: 0, empty: 0};
    choose.querySelectorAll('optgroup').forEach(group => group.remove());
    for (const current of [true, false]) {
      const group = el('optgroup');
      group.label = current ? tr('各组最近一期', 'Latest saved editions') : tr('往期回顾', 'Earlier editions');
      for (const s of data.stories.filter(s => s.latest === current)) {
        const pairMark = s.comparison ? tr('〈选摘〉', '[Gemini] ') : '';
        const label = pairMark + stamp(s.at, true) + ' · ' + region(s.region) + ' #' + s.rank + '  ' + title(s);
        const kind = coverage(s);
        counts[kind]++;
        const [symbol, description] = marks[kind];
        const option = el('option');
        option.dataset.coverage = kind;
        option.setAttribute('aria-label', label + ' · ' + description);
        // Text also works in native pickers without customizable select support.
        option.append(el('span', 'story-option-label', label), ' ', el('span', 'story-mark ' + kind, symbol));
        option.value = s.id;
        option.selected = key === s.id || (s.latest && key === s.region + '-' + s.rank);
        group.append(option);
      }
      if (group.childElementCount) choose.append(group);
    }
    const legend = byId('story-key');
    legend.replaceChildren();
    for (const [kind, [symbol, description]] of Object.entries(marks)) {
      if (kind === 'empty' && !counts.empty) continue;
      const item = el('span');
      item.append(el('span', 'story-mark ' + kind, symbol), description + ' ' + counts[kind]);
      legend.append(item);
    }
    legend.hidden = false;
    choose.disabled = false;
    paint();
  }
  choose.addEventListener('change', paint);
  related.addEventListener('change', populate);
  for (const btn of views) btn.addEventListener('click', () => {
    view = btn.dataset.storyView;
    paint();
  });
  if (window.NA) NA.onChange(populate);
  populate();
})();
