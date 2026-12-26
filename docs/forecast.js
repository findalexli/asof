// The forecasting test: a game with its questions, then the scores. The numbers come from forecast/site_data.py.
const $ = id => document.getElementById(id);
const make = (tag, props = {}, ...inside) => {
  const e = Object.assign(document.createElement(tag), props);
  e.append(...inside);
  return e;
};
const draw = (tag, props, text) => {
  const e = document.createElementNS('http://www.w3.org/2000/svg', tag);
  for (const k in props) e.setAttribute(k, props[k]);
  if (text != null) e.textContent = text;
  return e;
};
const written = (d, month, rest) => new Date(d.slice(0, 10) + 'T00:00Z').toLocaleDateString('en-US', {timeZone: 'UTC', month, day: 'numeric', ...rest});
const long = d => written(d, 'long', {year: 'numeric'}), short = d => written(d, 'short');
const percent = p => Math.round(100 * p) + '%';
const host = url => new URL(url).hostname.replace(/^www\./, '');
const WHO = [['you', 'You', '#ffb800'], ['news', 'Opus 5.6, reading the news', '#1434cb'], ['memory', 'Opus 5.6, from memory', '#9a9a96'], ['market', 'The market that day', '#111']];

export function forecast({questions, scores, sealed}) {
  game(questions.filter(q => q.asked[0].pages.length >= 4 || '#q-' + q.id === location.hash));
  results(scores);
  openQuestions(sealed);
}

function game(questions) {
  const seed = Math.floor(Math.random() * 1e9), mix = q => (Number(q.id) * 2654435761 + seed) % 4294967296;
  const order = questions.sort((a, b) => mix(a) - mix(b));
  const wanted = order.findIndex(q => '#q-' + q.id === location.hash); // a link to one question
  if (wanted > 0) order.unshift(...order.splice(wanted, 1));
  const lost = {you: 0, news: 0, memory: 0, market: 0};
  let at = 0, played = 0;

  function show() {
    const q = order[at % order.length], first = q.asked[0];
    $('game').classList.remove('open');
    $('game-question').textContent = q.question;
    $('about').replaceChildren(`Scheduled to be settled by ${long(q.ends)}. `, make('a', {href: q.url, textContent: 'Rules on Polymarket'}), ' (the page shows the answer).');
    const row = ([title, url, saved], later) => make('li', {className: later ? 'later' : ''},
      make('time', {textContent: short(saved)}),
      make('span', {}, make('a', {href: url, tabIndex: later ? -1 : 0}, make('span', {textContent: title}))),
      make('span', {className: 'host', textContent: host(url)}));
    $('news').replaceChildren(...first.pages.map(p => row(p, false)),
      make('li', {className: 'cut'}, `As of ${long(first.at)}`, make('span', {textContent: `Opus was shown ${first.shown} pages; these are a few of them`})),
      ...q.later.map(p => row(p, true)));
    $('odds').value = 50;
    $('said').textContent = '50%';
    $('ask').hidden = $('skip').hidden = false;
    $('answer').hidden = true;
  }

  function reveal(you) {
    const q = order[at % order.length], first = q.asked[0], odds = {you, news: first.news, memory: first.memory, market: first.market};
    const points = p => 100 * (p - q.outcome) ** 2;
    $('game').classList.add('open');
    $('news').querySelectorAll('.later a').forEach(a => a.tabIndex = 0);
    $('ask').hidden = $('skip').hidden = true;
    $('answer').hidden = false;
    $('verdict').textContent = `${q.outcome ? 'Yes, it happened.' : 'No, it did not happen.'} Settled on ${long(q.settled)}.`;
    $('bars').replaceChildren(make('span'), make('small'), make('small', {textContent: 'Odds'}), make('small', {textContent: 'Points lost'}), ...WHO.flatMap(([k, name, color]) => {
      const fill = make('i');
      fill.style.cssText = `width:${100 * odds[k]}%;background:${color}`;
      return [make('span', {textContent: name}), make('div', {className: 'bar'}, fill), make('b', {textContent: percent(odds[k])}), make('b', {textContent: Math.round(points(odds[k]))})];
    }));
    $('why').textContent = first.why ? `Opus’s reason: ${first.why}` : '';
    played++;
    for (const [k] of WHO) lost[k] += points(odds[k]);
    const average = k => Math.round(lost[k] / played);
    $('score').textContent = `After ${played} question${played > 1 ? 's' : ''}, points lost on average: you ${average('you')}, Opus with the news ${average('news')}, Opus from memory ${average('memory')}, the market ${average('market')}. Always saying 50% loses 25.`;
    curve(q, you);
  }

  $('odds').oninput = () => $('said').textContent = $('odds').value + '%';
  $('ask').onsubmit = e => { e.preventDefault(); reveal($('odds').value / 100) };
  $('next').onclick = $('skip').onclick = () => { at++; show(); $('game').scrollIntoView({block: 'start'}) };
  show();
}

function curve(q, you) {
  const svg = $('curve'), W = svg.clientWidth, H = 220, L = 8, R = 52, T = 14, B = 28;
  const time = d => Date.parse(d + 'T00:00Z') / 1000, start = q.curve[0][0], end = Math.max(q.curve.at(-1)[0], time(q.settled));
  const x = t => L + (t - start) / (end - start) * (W - L - R), y = p => T + (1 - p) * (H - T - B);
  const asked = q.asked[0].at, cut = x(time(asked));
  const dot = (t, p, fill, name) => {
    const c = draw('circle', {cx: x(t), cy: y(p), r: 6.5, fill, stroke: '#fff', 'stroke-width': 2});
    c.append(draw('title', {}, `${name} ${percent(p)}`));
    return c;
  };
  svg.setAttribute('viewBox', `0 0 ${W} ${H}`);
  svg.replaceChildren(
    ...[0, .5, 1].flatMap(p => [draw('line', {x1: L, x2: W - R, y1: y(p), y2: y(p), stroke: '#ddd'}), draw('text', {x: W - R + 6, y: y(p) + 5}, percent(p))]),
    draw('polyline', {points: q.curve.map(([t, p]) => `${x(t)},${y(p)}`).join(' '), fill: 'none', stroke: '#111', 'stroke-width': 2, 'stroke-linejoin': 'round'}),
    draw('line', {x1: cut, x2: cut, y1: T - 8, y2: H - B, stroke: '#d9230f', 'stroke-width': 3}),
    ...q.asked.map(a => dot(time(a.at), a.news, '#1434cb', `Opus 5.6, ${short(a.at)}:`)),
    dot(time(asked), you, '#ffb800', 'You:'),
    draw('text', {x: cut, y: H - 8, 'text-anchor': 'middle'}, short(asked)));
  if (W - R - cut > 110) svg.append(draw('text', {x: W - R, y: H - 8, 'text-anchor': 'end'}, short(q.settled)));
}

function results({test, dates}) {
  const find = (summary, start) => summary[Object.keys(summary).find(k => k.startsWith(start))];
  const rows = t => [['Opus 5.6, from memory', t.memory, '#9a9a96'], ['Opus 5.6, reading the news', t.search, '#1434cb'], ['The market that day', t.market, '#111']];
  const main = find(test, 'main');
  $('scores').append(plot([{title: `All ${main.questions} questions, their dates averaged`, rows: rows(main)}], 'Brier scores of Opus 5.6 and the market'));
  $('dates').append(plot(['Two weeks before', 'One week before', 'Three days before'].map((title, i) => ({title, rows: rows(find(dates, `date ${i + 1},`))})), 'Brier scores by the time that was left'));
}

/* Scores and their 95% intervals; lower is better. */
function plot(groups, label) {
  const svg = draw('svg', {class: 'plot', role: 'img', 'aria-label': label});
  new ResizeObserver(() => {
    const W = svg.clientWidth, small = W < 620, L = small ? 0 : 250, R = 56, max = .3, x = v => L + v / max * (W - L - R);
    const step = small ? 46 : 32, H = 34 + groups.reduce((h, g) => h + g.rows.length * step + 48, 0);
    let y = 34;
    svg.setAttribute('viewBox', `0 0 ${W} ${H}`);
    svg.style.height = H + 'px';
    svg.replaceChildren(draw('line', {x1: x(.25), x2: x(.25), y1: 22, y2: H - 14, stroke: '#9a9a96', 'stroke-dasharray': '4 4'}), draw('text', {x: x(.25), y: 14, 'text-anchor': 'middle'}, 'Always saying 50%'));
    for (const g of groups) {
      svg.append(draw('text', {x: 0, y: y + 18, class: 'group'}, g.title));
      y += 34;
      for (const [name, {brier, interval: [low, high]}, color] of g.rows) {
        const middle = y + (small ? 32 : 14);
        svg.append(draw('text', {x: 0, y: y + (small ? 16 : 19), class: 'name'}, name),
          draw('line', {x1: x(low), x2: x(high), y1: middle, y2: middle, stroke: color, 'stroke-width': 3, 'stroke-linecap': 'round', opacity: .45}),
          draw('circle', {cx: x(brier), cy: middle, r: 7, fill: color}),
          draw('text', {x: x(high) + 10, y: middle + 5, class: 'value'}, brier.toFixed(3)));
        y += step;
      }
      y += 14;
    }
  }).observe(svg);
  return svg;
}

function openQuestions(sealed) {
  const settled = q => q.outcome == null ? short(q.ends) : q.outcome ? 'Yes' : 'No';
  $('open').tBodies[0].append(...sealed.map(q => make('tr', {},
    make('td', {}, make('a', {href: q.url, textContent: q.question}), make('details', {}, make('summary', {textContent: 'Why'}), q.why)),
    make('td', {textContent: percent(q.news)}), make('td', {textContent: percent(q.market)}), make('td', {textContent: settled(q)}))));
}
