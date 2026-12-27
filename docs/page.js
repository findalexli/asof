// Everything that moves on the page. data.json comes from eval/site_data.py, forecast.json from forecast/site_data.py.
const $ = id => document.getElementById(id);
const DAY = 864e5;
const el = (tag, props = {}, ...inside) => {
  const e = Object.assign(document.createElement(tag), props);
  e.append(...inside);
  return e;
};
const draw = (tag, attributes, text) => {
  const e = document.createElementNS('http://www.w3.org/2000/svg', tag);
  for (const [k, v] of Object.entries(attributes)) e.setAttribute(k, v);
  if (text != null) e.textContent = text;
  return e;
};
const write = options => { const f = new Intl.DateTimeFormat('en-US', {timeZone: 'UTC', ...options}); return t => f.format(new Date(t)) };
const short = write({month: 'short', day: 'numeric'}), day = write({month: 'short', day: 'numeric', year: 'numeric'});
const long = write({month: 'long', day: 'numeric', year: 'numeric'});
const iso = t => new Date(t).toISOString().slice(0, 10);
const host = url => new URL(url).hostname.replace(/^www\./, '');
const percent = p => Math.round(100 * p) + '%';
const load = file => fetch(file).then(r => r.json());

const COLOR = {you: '#fff', news: '#17776c', memory: '#a3afab', market: '#5c6966'};
const NAME = {you: 'You', news: 'Opus reading the news', memory: 'Opus from memory', market: 'The market that day'};

const later = load('forecast.json');
const data = await load('data.json');
archive(data.months);
searchList(data.topics);
exampleQuestion(data.example);
wikipedia();
tabs();
copyButtons();
size(data);
try {
  const {questions, scores} = await later;
  game(questions.filter(q => q.asked[0].pages.length >= 4 || '#q-' + q.id === location.hash));
  results(scores.test);
} catch (e) {
  $('game-question').textContent = 'The questions did not load. Please reload the page.';
  throw e;
}
// The lists have grown since the browser jumped to the place in the address.
if (location.hash) (document.querySelector(location.hash) ?? $('game')).scrollIntoView();

/* One page in a list: when it was saved, its headline, its site. */
function pageRow(title, url, saved, when) {
  const link = el('a', {href: url, title}, el('span', {textContent: headline(title, url)}));
  return el('li', {className: 'page'}, el('time', {dateTime: iso(saved), textContent: when(saved)}), link, el('small', {textContent: host(url)}));
}
// Many pages add their site's name to the headline, or give the headline twice.
function headline(title, url) {
  const plain = s => s.toLowerCase().replace(/\W/g, ''), site = plain(host(url).split('.')[0]);
  const [first, ...rest] = title.split(/ [-|](?: |$)/);
  return first.length > 20 && rest.some(s => plain(s).includes(site) || plain(s) === plain(first)) ? first : title;
}
function orNone(rows) {
  return rows.length ? rows : [el('li', {className: 'note', textContent: 'No later pages were recorded.'})];
}
function cover(row, covered) {
  row.classList.toggle('later', covered);
  row.querySelector('a').tabIndex = covered ? -1 : 0;
  row.querySelector('a').ariaHidden = covered;
}

/* The whole archive, a bar for each month. What was saved after the date turns grey. */
function archive({from, pages}) {
  const [year, month] = from.split('-').map(Number), first = i => Date.UTC(year, month - 1 + i, 1);
  const millions = n => Math.round(n / 1e6), all = millions(pages.reduce((a, b) => a + b)), most = Math.max(...pages);
  const figure = $('archive'), slider = $('month');
  const bars = pages.map((n, i) => {
    const bar = el('i');
    bar.style.height = 100 * n / most + '%';
    if (new Date(first(i)).getUTCMonth() === 0) bar.dataset.year = new Date(first(i)).getUTCFullYear();
    return bar;
  });
  $('months').append(...bars);
  slider.max = pages.length;

  function show(at) {
    const i = Math.round(at), wide = figure.clientWidth, x = wide * at / pages.length, seen = millions(pages.slice(0, i).reduce((a, b) => a + b, 0));
    figure.style.setProperty('--at', at / pages.length);
    bars.forEach((bar, n) => {
      bar.classList.toggle('later', n >= at);
      bar.classList.toggle('cut', n < at && x - wide * n / pages.length < 40); // the line runs through its year
    });
    $('seen').replaceChildren(el('b', {textContent: `${seen} million`}), ' pages saved by then');
    $('hidden').replaceChildren(el('b', {textContent: `${all - seen} million`}), ' saved later');
    $('seen').style.opacity = +(x > $('seen').offsetWidth + 10);
    $('hidden').style.opacity = +($('hidden').scrollWidth <= $('hidden').clientWidth);
    const name = write => i < pages.length ? write(first(i)) : 'today';
    $('flag').textContent = slider.ariaValueText = `As of ${name(long)}`;
    $('flag').style.right = x < $('flag').offsetWidth + 12 ? `${wide - x - 12 - $('flag').offsetWidth}px` : '';
  }

  // It opens on today and travels back to the summer of the example below.
  const start = pages.length, end = 95, began = performance.now();
  let moving = !matchMedia('(prefers-reduced-motion:reduce)').matches;
  slider.value = end;
  const go = i => { moving = false; slider.value = i; show(slider.valueAsNumber) };
  const point = e => go(Math.round((e.clientX - figure.getBoundingClientRect().left) / figure.clientWidth * pages.length));
  slider.oninput = () => go(slider.value);
  figure.onclick = point;
  let down; // where a drag began: a swipe up or down scrolls the page and leaves the date alone
  figure.onpointerdown = e => { down = e; figure.setPointerCapture(e.pointerId) };
  figure.onpointermove = e => { if (e.buttons && Math.abs(e.clientX - down.clientX) > Math.abs(e.clientY - down.clientY)) point(e) };
  new ResizeObserver(() => { if (!moving) show(slider.valueAsNumber) }).observe(figure);
  show(moving ? start : end);
  if (moving) requestAnimationFrame(function travel(now) {
    if (!moving) return;
    const t = Math.min(1, Math.max(0, now - began - 300) / 1400);
    show(end + (start - end) * (1 - t) ** 4);
    if (t < 1) requestAnimationFrame(travel);
    else moving = false;
  });
}

/* One recorded query. Left of the date: what the search returned then. Right of it: pages saved later. */
function searchList(topics) {
  const date = $('date'), slider = $('move'), strip = $('strip');
  const SHOWN = 4;
  let topic, rows, times, cuts, now;

  function open(t) {
    topic = t;
    for (const b of $('topics').children) b.setAttribute('aria-pressed', b.textContent === t.label);
    $('query').textContent = `“${t.query}”`;
    times = t.pages.map(p => p.saved * 1000);
    cuts = t.runs.map(([cutoff]) => cutoff * 1000);
    rows = t.pages.map((p, n) => pageRow(p.title.replaceAll('*', ''), p.url, times[n], short));
    const from = cuts[0], to = cuts.at(-1);
    $('from').textContent = day(from);
    $('to').textContent = day(to);
    date.min = iso(from);
    date.max = iso(to);
    slider.max = cuts.length - 1;
    show(cuts.indexOf(Date.parse(t.start)));
    $('hint').textContent = t.hint;
    $('hint').style.visibility = '';
  }

  function show(i, typed) {
    now = i;
    const at = times.filter(t => t <= cuts[i]).length, found = topic.runs[i][1];
    $('list').replaceChildren(...found.slice(0, SHOWN).map(n => rows[n]));
    $('after').replaceChildren(...orNone(rows.slice(at, at + SHOWN)));
    $('hint').style.visibility = 'hidden'; // it keeps its place, so the results do not jump
    strip.style.setProperty('--at', (cuts[i] - cuts[0]) / (cuts.at(-1) - cuts[0]));
    slider.value = i;
    if (!typed) date.value = iso(cuts[i]);
    $('when').textContent = slider.ariaValueText = long(cuts[i]);
    $('count').textContent = `top ${Math.min(SHOWN, found.length)} of ${found.length}`;
    $('earlier').disabled = i === 0;
    $('later').disabled = i === cuts.length - 1;
  }

  // Step to the next date that changes the results.
  function step(by) {
    const same = i => topic.runs[i][1].join() === topic.runs[now][1].join();
    let i = now + by;
    while (cuts[i + by] && same(i)) i += by;
    if (cuts[i]) show(i);
  }
  $('earlier').onclick = () => step(-1);
  $('later').onclick = () => step(1);
  slider.oninput = () => show(slider.valueAsNumber);
  date.oninput = () => { if (date.value) show(Math.max(0, cuts.findLastIndex(c => c <= date.valueAsNumber)), true) };
  date.onblur = () => { date.value = iso(cuts[now]) };
  const point = e => {
    const box = strip.getBoundingClientRect(), at = cuts[0] + (e.clientX - box.left) / box.width * (cuts.at(-1) - cuts[0]);
    show(cuts.reduce((best, c, i) => Math.abs(c - at) < Math.abs(cuts[best] - at) ? i : best, 0));
  };
  let down; // a swipe up or down scrolls the page and leaves the date alone
  strip.onclick = point;
  strip.onpointerdown = e => { down = e; strip.setPointerCapture(e.pointerId) };
  strip.onpointermove = e => { if (e.buttons && Math.abs(e.clientX - down.clientX) > Math.abs(e.clientY - down.clientY)) point(e) };

  for (const t of topics) $('topics').append(el('button', {textContent: t.label, onclick: () => open(t)}));
  open(topics[0]);
}

/* A button on each block of commands */
function copyButtons() {
  for (const code of document.querySelectorAll('.code')) {
    const button = el('button', {textContent: 'Copy', onclick: async () => {
      await navigator.clipboard.writeText(code.querySelector('pre').textContent);
      button.textContent = 'Copied';
      setTimeout(() => { button.textContent = 'Copy' }, 1500);
    }});
    code.append(button);
  }
}

function tabs() {
  const all = [...document.querySelectorAll('[role=tab]')];
  const pick = tab => all.forEach(t => {
    t.ariaSelected = t === tab;
    t.tabIndex = t === tab ? 0 : -1;
    $(t.getAttribute('aria-controls')).hidden = t !== tab;
  });
  all.forEach((t, i) => {
    t.onclick = () => pick(t);
    t.onkeydown = e => {
      const next = all[i + {ArrowRight: 1, ArrowLeft: -1}[e.key]];
      if (next) { pick(next); next.focus() }
    };
  });
  pick(all[0]);
}

function game(questions) {
  const seed = Math.floor(Math.random() * 1e9), mix = q => (Number(q.id) * 2654435761 + seed) % 4294967296;
  const order = [questions[0], ...questions.slice(1).sort((a, b) => mix(a) - mix(b))];
  const wanted = order.findIndex(q => '#q-' + q.id === location.hash); // a link to one question
  if (wanted > 0) order.unshift(...order.splice(wanted, 1));
  const who = ['you', 'news', 'memory', 'market'], lost = {you: 0, news: 0, memory: 0, market: 0};
  let at = 0, played = 0;

  function show() {
    const q = order[at % order.length], first = q.asked[0];
    const row = ([title, url, saved]) => pageRow(title, url, saved, short);
    const known = first.pages.map(row), unknown = q.later.map(row);
    known.forEach(li => li.classList.add('found'));
    unknown.forEach(li => { li.classList.add('found'); cover(li, true) });
    $('game-question').textContent = q.question;
    $('about').replaceChildren(`To be settled by ${long(q.ends)}. `, el('a', {href: q.url, textContent: 'Rules on Polymarket'}), ' (that page shows the answer)');
    $('news').replaceChildren(...known);
    $('news-later').replaceChildren(...orNone(unknown));
    $('game-date').textContent = `As of ${long(first.at)}`;
    $('game-count').textContent = `${known.length} of the ${first.shown} pages Opus was shown`;
    $('odds').value = 50;
    $('said').textContent = '50%';
    $('ask').hidden = $('skip').hidden = false;
    $('answer').hidden = true;
  }

  // A row for each forecaster: its odds, the points it lost, and its average once there are two questions.
  function tally(odds, points) {
    const titles = ['', 'Odds', 'Points lost', ...(played > 1 ? [`Average of ${played}`] : [])];
    $('odds-said').replaceChildren(el('tr', {}, ...titles.map(t => el('th', {textContent: t, scope: 'col'}))), ...who.map(k => {
      const name = el('th', {textContent: NAME[k], className: k, scope: 'row'});
      name.style.setProperty('--who', COLOR[k]);
      const numbers = [percent(odds[k]), Math.round(points(odds[k])), Math.round(lost[k] / played)];
      return el('tr', {}, name, ...numbers.slice(0, titles.length - 1).map(n => el('td', {textContent: n})));
    }));
  }

  function reveal(you) {
    const q = order[at % order.length], first = q.asked[0], odds = {you, news: first.news, memory: first.memory, market: first.market};
    const points = p => 100 * (p - q.outcome) ** 2;
    for (const li of $('news-later').querySelectorAll('.later')) cover(li, false);
    $('ask').hidden = $('skip').hidden = true;
    $('answer').hidden = false;
    $('verdict').textContent = `${q.outcome ? 'Yes, it happened.' : 'No, it did not happen.'}`;
    $('why').textContent = first.why ? `Opus’s reason: ${first.why}` : '';
    played++;
    for (const k of who) lost[k] += points(odds[k]);
    tally(odds, points);
    $('how').open = false;
    $('how').ontoggle = () => $('how').open && curve(q, you);
  }

  $('odds').oninput = () => $('said').textContent = $('odds').value + '%';
  $('ask').onsubmit = e => { e.preventDefault(); reveal($('odds').value / 100) };
  $('next').onclick = $('skip').onclick = () => { at++; show(); $('game').scrollIntoView({block: 'start'}) };
  show();
}

function curve(q, you) {
  const svg = $('curve'), W = svg.clientWidth, H = 240, R = 48, T = 14, B = 28;
  const time = d => Date.parse(d + 'T00:00Z') / 1000, start = q.curve[0][0], end = Math.max(q.curve.at(-1)[0], time(q.settled));
  const x = t => (t - start) / (end - start) * (W - R), y = p => T + (1 - p) * (H - T - B);
  const asked = q.asked[0].at, cut = x(time(asked));
  const dot = (t, p, who) => {
    const c = draw('circle', {cx: x(t), cy: y(p), r: 7, fill: COLOR[who], stroke: who === 'you' ? '#111' : '#fff', 'stroke-width': 2});
    c.append(draw('title', {}, `${NAME[who]}: ${percent(p)}`));
    return c;
  };
  svg.setAttribute('viewBox', `0 0 ${W} ${H}`);
  svg.replaceChildren(
    ...[0, .5, 1].flatMap(p => [draw('line', {x1: 0, x2: W - R, y1: y(p), y2: y(p), stroke: '#dcdcd8'}), draw('text', {x: W - R + 8, y: y(p) + 5}, percent(p))]),
    draw('polyline', {points: q.curve.map(([t, p]) => `${x(t)},${y(p)}`).join(' '), fill: 'none', stroke: COLOR.market, 'stroke-width': 2.5, 'stroke-linejoin': 'round'}),
    draw('line', {x1: cut, x2: cut, y1: T - 8, y2: H - B, stroke: '#ffcc4d', 'stroke-width': 4}),
    ...q.asked.map(a => dot(time(a.at), a.news, 'news')), dot(time(asked), you, 'you'),
    draw('text', {x: cut, y: H - 6, 'text-anchor': 'middle'}, short(asked)));
  if (W - R - cut > 110) svg.append(draw('text', {x: W - R, y: H - 6, 'text-anchor': 'end'}, short(q.settled)));
}

/* Bars with their number in front: [number, name, colour, length, interval], lengths as a share of the width. */
function bars(target, rows, mark) {
  const across = share => 100 * share + '%';
  target.replaceChildren(...rows.map(([number, name, color, length, interval]) => {
    const bar = el('i');
    bar.style.width = across(length);
    const row = el('div', {}, el('b', {textContent: number}), el('div', {}, el('span', {textContent: name}), bar));
    if (interval) {
      const reach = el('i');
      reach.style.marginLeft = across(interval[0]);
      reach.style.width = across(interval[1] - interval[0]);
      bar.after(reach);
    }
    row.style.setProperty('--who', color);
    return row;
  }));
  if (mark) {
    const line = el('em', {}, el('span', {textContent: mark[1]}));
    line.style.left = across(mark[0]);
    target.append(el('div', {className: 'mark'}, line));
  }
}

function results(test) {
  const main = test[Object.keys(test).find(k => k.startsWith('main'))], MOST = .3; // the longest bar
  const row = (k, {brier, interval}) => [(100 * brier).toFixed(1), NAME[k], COLOR[k], brier / MOST, interval.map(v => v / MOST)];
  bars($('scores'), [row('memory', main.memory), row('news', main.search), row('market', main.market)], [.25 / MOST, 'Always saying 50%: 25']);
}

/* One question, searched with and without a date. */
function exampleQuestion({decided, cutoff, ordinary, asof}) {
  const when = r => iso(r.date ?? r.capture_time);
  const tag = r => when(r) > decided ? 'after he quit' : when(r) === decided ? 'the day he quit' : '';
  const column = (title, text, results, className) => el('div', {className}, el('h3', {textContent: title}), el('p', {textContent: text}),
    el('ol', {}, ...results.map(r => el('li', {}, el('span', {textContent: headline(r.title, r.url), title: r.title}), el('small', {}, `${host(r.url)}, ${day(when(r))} `, ...(tag(r) ? [el('b', {textContent: tag(r)})] : []))))));
  $('example').append(
    column('Without a date', 'The first search finds the outcome. You can’t tell whether an agent reasoned well or looked it up.', ordinary, ''),
    column(`As of ${long(cutoff)}`, 'Search returns only what had been saved by then. The agent has to work it out.', asof, 'cut'));
}

function size({speed, disk}) {
  $('gb').textContent = Math.round((disk.index + disk.text) / 1e9);
  $('ms').textContent = Math.round(speed['second run'].median_ms);
  $('first').textContent = Math.round(speed['first run'].median_ms);
}

/* The text of an old revision. Wikipedia's own rendering would fill in templates as they are today. */
function plain(wikitext) {
  let text = wikitext.replace(/<!--[^]*?-->|<ref[^>]*\/>|<ref[^]*?<\/ref>/g, ''), before;
  do {
    before = text; // from the inside out
    text = text.replace(/\{\{[^{}]*\}\}|\{\|[^{}]*\|\}|\[\[(?:File|Image):[^[\]]*\]\]/gi, '')
      .replace(/\[\[(?!File:|Image:)(?:[^[\]|]*\|)?([^[\]|]*)\]\]/gi, '$1');
  } while (text !== before);
  text = text.replace(/\[https?:\S+ ([^\]]*)\]/g, '$1').replace(/'{2,}/g, '').replace(/ ?\([\s,;]*\)/g, '');
  return new DOMParser().parseFromString(text, 'text/html').body.textContent;
}

function wikipedia() {
  const say = (...x) => $('revision').replaceChildren(...x);
  const ask = query => load('https://en.wikipedia.org/w/api.php?' + new URLSearchParams({format: 'json', formatversion: 2, origin: '*', ...query}));
  async function read() {
    const title = $('article').value.trim(), at = $('instant').value;
    say('Looking…');
    try {
      const found = await ask({action: 'query', prop: 'revisions', titles: title, rvlimit: 1, rvstart: at.padEnd(19, ':00') + 'Z', rvprop: 'ids|timestamp|content', rvslots: 'main', rvsection: 0});
      const revision = found.query.pages[0].revisions?.[0];
      if (!revision) return say(`Wikipedia had no article called “${title}” at that moment.`);
      const lead = plain(revision.slots.main.content).split('\n').map(t => t.trim()).filter(t => t.length > 60).slice(0, 2);
      say(...lead.map(t => el('p', {textContent: t})), el('p', {className: 'note'},
        `Saved ${revision.timestamp.replace('T', ' ').replace('Z', ' UTC')}. `, el('a', {href: `https://en.wikipedia.org/w/index.php?oldid=${revision.revid}`, textContent: 'The whole revision'})));
    } catch {
      say('Wikipedia did not answer. Try again.');
    }
  }
  $('fetch').onsubmit = e => { e.preventDefault(); read() };
  const examples = [['a day before launch', '2022-11-29T00:00'], ['a week afterward', '2022-12-08T00:00']];
  examples.forEach(([label, at], i) => $('examples').append(i ? ' or ' : '',
    el('button', {type: 'button', className: 'as-link', textContent: label, onclick: () => { $('article').value = 'ChatGPT'; $('instant').value = at; read() }})));
}
