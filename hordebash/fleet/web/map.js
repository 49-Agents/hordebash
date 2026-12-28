// The map: the fleet as a chart of dots, drawn anew from every published snapshot. Nobody edits it. Runs and sessions
// appear, change and leave by themselves; what the viewer moved stays where it was put, in this browser.
import { Dots, INKS } from './dots.js';
import { markOf } from './icons.js';

const $ = id => document.getElementById(id);
const make = (tag, cls, text) => { const e = document.createElement(tag); if (cls) e.className = cls; if (text !== undefined) e.textContent = text; return e; };
const button = (cls, text, act) => { const b = make('button', cls, text); b.type = 'button'; b.addEventListener('click', act); return b; };
const write = (e, text) => { if (e.textContent !== text) e.textContent = text; };
/** Words whose first part steps back when the chart is small: the name of the row says it already. */
const writeShort = (e, first, rest) => { if (e.textContent !== first + rest) e.replaceChildren(...(first ? [make('span', 'long', first)] : []), rest); };
const clamp = (v, lo, hi) => Math.min(hi, Math.max(lo, v));
const cap = s => s ? s[0].toUpperCase() + s.slice(1) : '';

const COL = 156, ROW = 186, BAND = 212, RUN_GAP = 70, PER_ROW = 6, MIN_Z = .2, MAX_Z = 2.4, SAMPLES = 24, LEVEL = 70, KEEP = 'hordebash-fleet-map';
const CROWD = 300;               // from this many items on, streams take the short way and leave the dots to the figures
const RECENT = 24 * 3600e3;      // a run that ended this long ago leaves the map
const WIDTH = { you: 104, manager: 116, planner: 88, worker: 88 };
const ICON = { you: 'person', manager: 'robot', planner: 'pen', worker: 'wrench' };
const HEADS = { you: '', manager: 'Runs', planner: 'Planners', worker: 'Workers' };
const LINK = { started: ['coral', 'dense', 'Started'], reviews: ['blue', 'beads', 'Reviews'] };
const CLIENT = { 'claude-code': 'Claude', codex: 'Codex', gemini: 'Gemini', deepseek: 'DeepSeek' };
const PRESSING = { question_pending: 'Has a question', waiting_for_usage: 'Out of usage', rotating: 'Changing account' };
const DOING = { planning: 'Planning', working: 'Working', reviewing: 'Reviewing', continued: 'Working', in_review: 'In review', approved: 'Approved', waiting_for_release: 'Waiting' };

const stage = $('map-stage'), world = $('map-world'), panesBox = $('map-panes'), inkCanvas = $('map-ink'), ink = inkCanvas.getContext('2d');
const dots = new Dots($('map-dots')), calm = matchMedia('(prefers-reduced-motion: reduce)'), narrow = matchMedia('(max-width: 719px)');
dots.still = calm.matches;
calm.addEventListener('change', () => { dots.still = calm.matches; dirty = true; });

let snap = null, eventText = () => '', shown = false, dirty = true, sign = '', links = [], turns = new Map(), nodes = new Map(), logins = new Map(), heads = [];
let picked = null, lit = null, litTimer = 0, drag = null, dpr = 1, raf = 0, frame = 0, lastInput = 0;
const cam = { x: 0, y: 0, z: 1 }, size = { w: 0, h: 0 }, views = new Map(), panes = new Map(), touches = new Map();

// ---------- what this browser remembers ----------

const kept = (() => { try { const k = JSON.parse(localStorage.getItem(KEEP)); return { at: k.at || {}, cam: k.cam || {}, panes: k.panes || {}, ended: !!k.ended, logins: k.logins }; } catch { return { at: {}, cam: {}, panes: {}, ended: false }; } })();
let keepTimer = 0;
function keep() { clearTimeout(keepTimer); keepTimer = setTimeout(() => { try { localStorage.setItem(KEEP, JSON.stringify(kept)); } catch { /* a private window */ } }, 200); }
const form = () => narrow.matches ? 'narrow' : 'wide';

// ---------- from a snapshot to items and links ----------

const ago = v => { const ms = Date.parse(v || ''); if (Number.isNaN(ms)) return ''; const m = Math.max(0, Math.round((Date.now() - ms) / 60000)); return m < 1 ? 'just now' : m < 60 ? `${m} min ago` : m < 1440 ? `${Math.round(m / 60)} h ago` : `${Math.round(m / 1440)} d ago`; };
/** The same without "ago", short enough to stand under an item. */
const since = v => { const t = ago(v); return t === 'just now' ? '1 min' : t.replace(' ago', ''); };
const isGone = s => s.runtime === 'stopped';
const isBusy = s => s.runtime === 'active';

function stateOf(s) {
  if (PRESSING[s.workflow] && !isGone(s)) return { text: PRESSING[s.workflow], press: true };
  if (isBusy(s)) return { text: DOING[s.workflow] || 'Working', busy: true };
  if (s.workflow === 'approved') return { text: 'Approved' };
  if (isGone(s)) return { text: 'Ended' };
  if (DOING[s.workflow]) return { text: DOING[s.workflow] };
  return { text: s.active_at ? `Quiet ${since(s.active_at)}` : 'Quiet' };
}

/** The whole chart: {nodes, links, heads, over}. Same snapshot, same chart. */
function chart(data) {
  const by = alias => data.accounts.find(a => a.alias === alias)?.provider;
  const out = new Map(), wires = [], bySession = new Map(data.sessions.map(s => [s.id, s]));
  const team = new Map(data.runs.map(r => [r.id, []]));
  for (const s of data.sessions) team.get(s.run)?.push(s);
  const over = r => ['complete', 'cancelled'].includes(r.phase) || (team.get(r.id).some(s => s.role !== 'manager') && team.get(r.id).every(s => s.role === 'manager' || isGone(s)));
  const old = data.runs.filter(r => over(r) && Date.now() - (Date.parse(r.last_event_at || '') || 0) > RECENT);
  const seen = data.runs.filter(r => kept.ended || !old.includes(r)), runs = [...seen.filter(r => !over(r)), ...seen.filter(over)];      // what is over stands last

  // every run is a block of columns; the rows of one kind lie at the same height in all of them
  const blocks = runs.map(r => {
    const all = team.get(r.id), rows = {}, order = new Map();
    const visit = (s, depth) => { if (order.has(s.id)) return; order.set(s.id, [depth, order.size]); for (const k of all) if (k.parent === s.id) visit(k, depth + 1); };
    for (const s of all) if (!s.parent) visit(s, 0);
    for (const s of all) visit(s, 0);
    for (const role of ['planner', 'worker']) {
      const list = all.filter(s => s.role === role).sort((a, b) => order.get(a.id)[0] - order.get(b.id)[0] || order.get(a.id)[1] - order.get(b.id)[1]);
      const count = Math.ceil(list.length / PER_ROW), per = Math.ceil(list.length / (count || 1));
      rows[role] = Array.from({ length: count }, (_, i) => list.slice(i * per, i * per + per));
    }
    const heads = all.filter(s => s.role === 'manager');
    const cols = Math.max(1, heads.length, ...rows.planner.map((x, i) => x.length + (i % 2 && x.length === rows.planner[0].length ? .5 : 0)), ...rows.worker.map((x, i) => x.length + (i % 2 && x.length === rows.worker[0].length ? .5 : 0)));
    return { r, heads, rows, width: cols * COL, over: over(r) };
  });
  const most = role => Math.max(0, ...blocks.map(b => b.rows[role].length));
  const yManager = BAND, yPlanner = yManager + BAND, yWorker = yPlanner + (most('planner') ? (most('planner') - 1) * ROW + BAND : 0);
  const add = (id, kind, x, y, more) => out.set(id, { id, kind, x, y, w: WIDTH[kind], icon: ICON[kind], ...more });

  let left = 0, current = 0;
  for (const b of blocks) {
    const mid = left + b.width / 2;
    const row = (list, y, i, lead) => list.forEach((s, j) => {
      const nudge = i % 2 && list.length === lead ? COL / 2 : 0, state = stateOf(s), manager = s.role === 'manager';
      add(s.id, s.role, mid + (j - (list.length - 1) / 2) * COL + nudge, y, manager
        ? { title: `Run ${s.run}`, lead: 'Run ', sub: `Manager, ${s.model}`, sublead: 'Manager, ', state: { text: b.over ? 'Ended' : '' }, look: b.over ? 'ended' : 'solid', login: [s.client, ''], s, r: b.r }
        : { title: `${cap(s.role)} ${s.id}`, lead: `${cap(s.role)} `, sub: s.model, state, look: isGone(s) ? 'ended' : state.busy || state.press ? 'solid' : 'quiet', works: isBusy(s), login: s.account && [by(s.account), numberOf(s.account)], s, r: b.r });
      wires.push({ kind: 'started', from: manager ? 'you' : bySession.has(s.parent) ? s.parent : b.heads[0]?.id, to: s.id, busy: isBusy(s), ended: manager ? b.over : isGone(s) });
      if (s.reviewer && s.reviewer !== s.id) wires.push({ kind: 'reviews', from: s.reviewer, to: s.id, busy: s.workflow === 'in_review', ended: isGone(s) });
    });
    row(b.heads, yManager, 0, 0);
    b.rows.planner.forEach((list, i, all) => row(list, yPlanner + i * ROW, i, all[0].length));
    b.rows.worker.forEach((list, i, all) => row(list, yWorker + i * ROW, i, all[0].length));
    left += b.width + RUN_GAP;
    if (!b.over) current = left;
  }
  const middle = blocks.length ? ((current || left) - RUN_GAP) / 2 : 0;      // above the runs that are going on
  add('you', 'you', middle, 0, { title: 'You', sub: '', state: { text: '' }, look: 'solid' });
  for (const [id, p] of Object.entries(kept.at)) { const n = out.get(id); if (n) [n.x, n.y, n.moved] = [p[0], p[1], true]; }
  // a reviewer that also started the worker needs no second line beside the first, unless a review is going on
  const started = new Set(wires.filter(w => w.kind === 'started').map(w => `${w.from}>${w.to}`));
  const lines = wires.filter(w => out.has(w.from) && out.has(w.to) && w.from !== w.to && !(w.kind === 'reviews' && !w.busy && started.has(`${w.from}>${w.to}`)));
  const bands = [['manager', yManager, runs.length], ['planner', yPlanner, most('planner')], ['worker', yWorker, most('worker')]].filter(b => b[2]).map(([k, y]) => ({ text: HEADS[k], y }));
  return { nodes: out, wires: lines, bands, old: old.length, left: Math.min(0, middle - COL / 2), current: current - RUN_GAP };
}

// ---------- the logins ----------

const numberOf = alias => String(+alias.slice(1) || alias);
const when = iso => new Date(iso).toLocaleString([], { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' });
const leftIn = (a, scope) => { const w = a.windows.find(x => x.scope === scope); return w && w.used != null ? Math.floor((1 - w.used) * 100 + 1e-6) : null; };
/** Its own numbers say there is usage left, although the fleet holds it back. */
const hasSome = a => { const all = a.windows.map(w => leftIn(a, w.scope)).filter(v => v != null); return all.length > 0 && Math.min(...all) > 10; };
function loginsOf(data) {
  return new Map(data.accounts.map(a => {
    const using = data.sessions.filter(s => s.account === a.alias && isBusy(s)).length, benched = a.availability === 'benched';
    return [a.alias, { id: a.alias, kind: 'login', title: `${CLIENT[a.provider] || 'Account'} ${a.alias}`, a,
      state: benched ? { text: a.bench_reason === 'auth_required' ? 'Needs sign-in' : hasSome(a) ? 'On hold' : 'Out of usage', press: true } : { text: using ? `${using} working` : 'Free', busy: using > 0 } }];
  }));
}
/** A provider's mark and the number of the login, the way they stand at every agent. */
function badge(provider, number) { const b = make('span', 'login'); b.append(markOf(provider), number); return b; }

const loginBox = $('map-logins'), listOpen = () => kept.logins ?? !narrow.matches;
function drawLogins() {
  loginBox.hidden = !logins.size;
  const now = JSON.stringify([listOpen(), [...logins.values()].map(n => [n.id, n.a.email, n.a.provider, n.state, n.a.windows, Math.floor((n.a.sample_age_s ?? 0) / 600)])]);
  if (loginBox.dataset.sign === now) return;
  loginBox.dataset.sign = now;
  const focused = loginBox.contains(document.activeElement) && (document.activeElement.dataset.id || 'top');
  const top = button('top', '', () => { kept.logins = !listOpen(); keep(); drawLogins(); });
  top.setAttribute('aria-expanded', String(listOpen()));
  top.append(make('span', '', 'Accounts'), ...(listOpen() ? [make('small', '', '5 h left'), make('small', '', 'Week left')] : [...logins.values()].filter(n => n.state.busy || n.state.press).map(n => badge(n.a.provider, numberOf(n.id)))));
  loginBox.replaceChildren(top);
  if (listOpen()) for (const n of logins.values()) {
    const row = button('', '', () => open(n.id)), old = n.a.sample_age_s > 1800;
    row.dataset.id = n.id; row.title = `${n.title}${n.a.sample_age_s == null ? ', no usage reading' : old ? `, read ${ago(new Date(Date.now() - n.a.sample_age_s * 1000).toISOString())}` : ''}`;
    row.append(badge(n.a.provider, numberOf(n.id)), make('em', n.state.press ? 'press' : n.state.busy ? 'busy' : '', n.state.text));
    for (const scope of ['5h', 'weekly']) { const left = leftIn(n.a, scope); row.append(make('span', `left${left == null ? ' none' : left <= 10 ? ' low' : ''}${old ? ' old' : ''}`, left == null ? '–' : `${left}%`)); }
    if (n.a.email) row.append(make('span', 'mail', n.a.email));
    row.addEventListener('pointerenter', e => { if (e.pointerType !== 'touch') hover(n.id); });
    row.addEventListener('pointerleave', () => hover(null));
    loginBox.append(row);
  }
  if (focused) (loginBox.querySelector(`[data-id="${focused}"]`) || top).focus({ preventScroll: true });
}

// ---------- where the streams run ----------

const bez = (c, t) => { const u = 1 - t, a = u * u * u, b = 3 * u * u * t, d = 3 * u * t * t, e = t * t * t; return [a * c[0] + b * c[2] + d * c[4] + e * c[6], a * c[1] + b * c[3] + d * c[5] + e * c[7]]; };
const SWINGS = [-110, 110, -200, 200, -320, 320];

function curve(l, turn) {
  const y0 = l.a[l.sa], y3 = l.b[l.sb];
  if (l.level) { const y = Math.min(y0, y3) - 22 - Math.min(130, Math.abs(l.xb - l.xa) * .09); return [l.xa, y0, l.xa, y, l.xb, y, l.xb, y3]; }
  const reach = clamp((y3 - y0) * l.sa * .5, 30, 240), k = Math.max(reach, 60);
  // between the figures of a row: across before it, then straight down; or straight down, and across after it
  const dx = l.xb - l.xa;
  if (turn === 'early') return [l.xa, y0, l.xa + dx * .7, y0 + l.sa * 14, l.xb, y0 + l.sa * 14, l.xb, y3];
  if (turn === 'late') return [l.xa, y0, l.xa, y3 + l.sb * 14, l.xb - dx * .7, y3 + l.sb * 14, l.xb, y3];
  if (turn) return [l.xa, y0, l.xa + turn, y0 + l.sa * k, l.xb + turn, y3 + l.sb * k, l.xb, y3];
  return [l.xa, y0, l.xa, y0 + l.sa * reach, l.xb, y3 + l.sb * reach, l.xb, y3];
}

/** How far a stream swings out so that it runs over the fewest figures and words. */
function turnOf(l, at) {
  const low = Math.min(l.c[1], l.c[7]), high = Math.max(l.c[1], l.c[7]), inWay = [...at.values()].filter(p => p !== l.a && p !== l.b && p[1] > low && p[-1] < high);
  let best = 0, least = Infinity;
  for (const turn of inWay.length ? [0, 'early', 'late', ...SWINGS] : [0]) {
    const c = curve(l, turn);
    let hits = !turn ? 0 : typeof turn === 'string' ? .5 : 1 + Math.abs(turn) / 200;
    for (let i = 1; i < SAMPLES; i++) { const [x, y] = bez(c, i / SAMPLES); for (const p of inWay) if (Math.abs(x - p.x) < 62 && y > p[-1] && y < p[1]) hits++; }
    if (hits < least) { least = hits; best = turn; }
    if (!least) break;
  }
  return best;
}

function geometry(wires, anew) {
  const at = new Map(), ends = new Map();
  for (const n of nodes.values()) at.set(n.id, { x: n.x, w: n.w, y: n.y, [-1]: n.y - n.w * .375 - 6, 1: n.y + (views.get(n.id)?.under || n.w * .4) + 6 });
  const list = wires.map(e => {
    const a = at.get(e.from), b = at.get(e.to), level = Math.abs(b.y - a.y) < LEVEL;
    const l = { key: `${e.kind}:${e.from}>${e.to}`, e, a, b, level, sa: !level && a.y < b.y ? 1 : -1, sb: !level && b.y < a.y ? 1 : -1, xa: a.x, xb: b.x };
    for (const [id, side, end, me, other] of [[e.from, l.sa, 'xa', a, b], [e.to, l.sb, 'xb', b, a]]) {
      const k = `${id} ${side}`, dx = other.x - me.x;
      if (!ends.has(k)) ends.set(k, []);
      ends.get(k).push({ l, end, me, order: level ? (dx < 0 ? -10 : 10) - dx * 1e-5 : Math.atan2(dx, Math.abs(other.y - me.y) + 60) });
    }
    return l;
  });
  for (const group of ends.values()) {
    group.sort((p, q) => p.order - q.order);
    const step = group.length > 1 ? Math.min(13, group[0].me.w * .8 / (group.length - 1)) : 0;
    group.forEach((p, i) => { p.l[p.end] = p.me.x + (i - (group.length - 1) / 2) * step; });
  }
  if (anew) turns = new Map();
  for (const l of list) {
    l.c = curve(l, turns.get(l.key));
    if (anew && !l.level && at.size < CROWD) { turns.set(l.key, turnOf(l, at)); l.c = curve(l, turns.get(l.key)); }
    l.length = 0;
    for (let i = 1, p = bez(l.c, 0); i <= SAMPLES; i++) { const q = bez(l.c, i / SAMPLES); l.length += Math.hypot(q[0] - p[0], q[1] - p[1]); p = q; }
  }
  return list;
}

// ---------- drawing ----------

const figureOf = n => ({ key: `n:${n.id}`, kind: 'figure', icon: n.icon, color: 'white', width: n.w, x: n.x, y: n.y, alpha: { solid: 1, quiet: .68, ended: .2 }[n.look], loose: 0 });
function streamOf(l) {
  const [color, look] = LINK[l.e.kind], length = Math.max(1, l.length);
  const [wide, gap, alpha] = look === 'dense' ? [3.2, 1.7, .85] : look === 'beads' ? [.25, 10, 1] : [1.1, 4.4, .6];
  const [flow, amount, pale] = l.e.busy ? [34, 1.15, 1] : l.e.ended ? [0, .7, .2] : [4, .8, .5];
  return { key: l.key, kind: 'stream', color, look, c: l.c, count: Math.max(3, Math.round(length / gap * amount)), wide, speed: flow / length, alpha: alpha * pale, even: look === 'beads' };
}

function paint(n) {
  let v = views.get(n.id);
  if (!v) {
    const el = make('button', 'mapitem'), hit = make('i', 'hit'), name = make('b'), work = make('i', 'work'), sub = make('small'), state = make('em');
    work.append(make('i'), make('i'), make('i')); el.type = 'button'; el.dataset.id = n.id; el.dataset.kind = n.kind; hit.style.width = `${n.w}px`; hit.style.height = `${n.w * .75}px`;
    el.append(hit, name, work, sub, state); world.append(el);
    el.addEventListener('pointerenter', e => { if (e.pointerType !== 'touch') hover(n.id); });
    el.addEventListener('pointerleave', () => hover(null));
    views.set(n.id, v = { el, name, work, sub, state, under: 0 });
  }
  writeShort(v.name, n.lead || '', n.title.slice((n.lead || '').length)); writeShort(v.sub, n.sublead || '', n.sub.slice((n.sublead || '').length)); v.sub.hidden = !n.sub;
  write(v.state, n.state.text); v.state.hidden = !n.state.text;
  v.state.className = n.state.press ? 'press' : n.state.busy ? 'busy' : '';
  v.work.hidden = !n.works;
  const login = n.login ? n.login.join(' ') : '';
  if (v.login !== login) {
    v.login = login; v.el.querySelector('.login')?.remove();
    if (login) { const b = badge(...n.login); b.title = `${CLIENT[n.login[0]] || ''} ${n.s.account || ''}`.trim(); b.style.left = `calc(50% + ${n.w * .27}px)`; b.style.top = `${n.w * .44}px`; v.el.append(b); }
  }
  v.el.dataset.look = n.look;
  v.el.style.transform = `translate(${n.x}px, ${n.y - n.w * .375}px)`;
  return v;
}

const measureWords = () => { for (const n of nodes.values()) { const v = views.get(n.id); v.under = v.el.offsetHeight - n.w * .375; } };
let wires = [], old = 0, minLeft = 0, current = 0;
/** Take over a snapshot. The dots are dealt out again only when something other than words changed. */
function update() {
  if (!snap || !shown) return;
  const c = chart(snap);
  nodes = c.nodes; wires = c.wires; old = c.old; minLeft = c.left; current = c.current; logins = loginsOf(snap);
  drawLogins();
  for (const [id, v] of views) if (!nodes.has(id)) { v.el.remove(); views.delete(id); }
  for (const n of nodes.values()) paint(n);
  stage.classList.toggle('crowd', nodes.size >= CROWD);
  measureWords();
  while (heads.length > c.bands.length) heads.pop().remove();
  c.bands.forEach((b, i) => { if (!heads[i]) world.append(heads[i] = make('span', 'maphead')); write(heads[i], b.text); heads[i].style.transform = `translate(${minLeft - 40}px, ${b.y - 20}px) translate(-100%, 0)`; });
  const now = JSON.stringify([[...nodes.values()].map(n => [n.id, n.x, n.y, n.look, views.get(n.id).under]), wires]);
  if (now !== sign) {
    const first = !sign, where = JSON.stringify([...nodes.values()].map(n => [n.id, n.x, n.y])), moved = where !== update.where;
    sign = now; update.where = where;
    links = geometry(wires, true);
    dots.form([...[...nodes.values()].map(figureOf), ...links.filter(l => nodes.size < CROWD || l.e.kind === 'started' && l.e.busy).map(streamOf)]);
    if (first ? !restoreCam() : moved && !kept.cam[form()]) fit(false);
    light();
  }
  const empty = $('map-empty');
  empty.hidden = snap.runs.length > 0;
  if (!empty.hidden) write(empty, 'No runs yet. A run appears here by itself once a Manager opens one.');
  const ended = $('map-ended');
  ended.hidden = !old; ended.setAttribute('aria-pressed', String(kept.ended));
  write(ended, kept.ended ? 'Hide older runs' : `${old} older ${old === 1 ? 'run' : 'runs'}`);
  $('map-tidy').hidden = !Object.keys(kept.at).length;
  drawPanes();
  dirty = true;
}

/** The same items in new places: the targets of the dots move, nothing is dealt out again. */
function follow() {
  links = geometry(wires, false);
  for (const n of nodes.values()) { const o = dots.get(`n:${n.id}`); if (o) [o.x, o.y] = [n.x, n.y]; }
  for (const l of links) { const o = dots.get(l.key); if (o) o.c = l.c; }
  dirty = true;
}

function drawInk() {
  ink.setTransform(1, 0, 0, 1, 0, 0); ink.clearRect(0, 0, inkCanvas.width, inkCanvas.height);
  ink.setTransform(dpr * cam.z, 0, 0, dpr * cam.z, dpr * cam.x, dpr * cam.y);
  const focus = focusId(), head = 7 / Math.max(cam.z, .7);
  ink.lineWidth = 1 / cam.z;
  for (const l of links) {
    const c = l.c, faded = isFar(l, focus);
    ink.strokeStyle = ink.fillStyle = INKS[LINK[l.e.kind][0]];
    ink.globalAlpha = faded ? .06 : l.e.ended ? .12 : .22;
    ink.beginPath(); ink.moveTo(c[0], c[1]); ink.bezierCurveTo(c[2], c[3], c[4], c[5], c[6], c[7]); ink.stroke();
    ink.globalAlpha = faded ? .12 : l.e.ended ? .3 : .7;
    const dx = c[4] - c[6], dy = c[5] - c[7], far = Math.hypot(dx, dy) || 1, ux = dx / far * head, uy = dy / far * head;
    ink.beginPath(); ink.moveTo(c[6], c[7]); ink.lineTo(c[6] + ux - uy * .45, c[7] + uy + ux * .45); ink.lineTo(c[6] + ux + uy * .45, c[7] + uy - ux * .45); ink.fill();
  }
  ink.globalAlpha = 1;
}

function applyCam() {
  world.style.transform = `translate(${cam.x}px, ${cam.y}px) scale(${cam.z})`;
  world.style.setProperty('--title', `${clamp(12.5 / cam.z, 15, 27)}px`);
  const small = cam.z < .56, was = stage.classList.contains('compact');
  stage.classList.toggle('compact', small); stage.classList.toggle('far', cam.z < .4);
  if (small !== was && links.length) { measureWords(); follow(); }
  write($('map-fit'), `${Math.round(cam.z * 100)}%`);
  dirty = true;
}
function setCam(x, y, z, remember = true) {
  cam.x = x; cam.y = y; cam.z = z; applyCam();
  if (remember) { kept.cam[form()] = [(size.w / 2 - x) / z, -y / z, z]; keep(); }
}
function restoreCam() { const c = kept.cam[form()]; if (!c || !size.w) return false; setCam(size.w / 2 - c[0] * c[2], -c[1] * c[2], c[2], false); return true; }
function zoomAt(px, py, factor) { const z = clamp(cam.z * factor, MIN_Z, MAX_Z), k = z / cam.z; setCam(px - (px - cam.x) * k, py - (py - cam.y) * k, z); }
/** Everything in sight when it can be read at that size; otherwise as wide as fits, from the top. */
function fit(remember = true) {
  if (!size.w || !nodes.size) return;
  let l = minLeft - 150, r = -Infinity, t = Infinity, b = -Infinity;
  for (const n of nodes.values()) { l = Math.min(l, n.x - 74); r = Math.max(r, n.x + 74); t = Math.min(t, n.y - n.w * .375); b = Math.max(b, n.y + views.get(n.id).under); }
  const pad = narrow.matches ? 14 : 34, room = size.w - (narrow.matches || !listOpen() ? 0 : loginBox.offsetWidth), wide = (room - 2 * pad) / (r - l), all = Math.min(wide, (size.h - 2 * pad) / (b - t));
  const z = clamp(all >= .5 ? all : Math.max(all, Math.min(wide, .66), narrow.matches ? .5 : .42), MIN_Z, 1.1), over = (b - t) * z > size.h - 2 * pad;
  // too wide to show at once: begin with the runs going on, or with one that is working when they are too many as well
  const busy = snap.sessions.find(isBusy), begin = (current * z > room - 2 * pad && nodes.get(busy && snap.sessions.find(m => m.run === busy.run && m.role === 'manager')?.id) || nodes.get('you')).x;
  const x = (r - l) * z > room - 2 * pad ? room / 2 - begin * z : room / 2 - (l + r) / 2 * z;
  setCam(x, over ? pad - t * z : size.h / 2 - (t + b) / 2 * z, z, remember);
  if (!remember) { delete kept.cam[form()]; keep(); }
}

// ---------- what is lit ----------

const thing = id => nodes.get(id) || logins.get(id);
const focusId = () => [lit, picked].find(id => id && thing(id)) || null;
const isFar = (l, focus) => !!focus && l.e.from !== focus && l.e.to !== focus && !(logins.has(focus) && nodes.get(l.e.to)?.s?.account === focus);
function light() {
  const focus = focusId(), near = focus && new Set(logins.has(focus) ? snap.sessions.filter(s => s.account === focus).map(s => s.id) : [focus, ...links.flatMap(l => l.e.from === focus ? [l.e.to] : l.e.to === focus ? [l.e.from] : [])]);
  for (const [id, v] of views) { const faded = !!near && !near.has(id), o = dots.get(`n:${id}`); v.el.classList.toggle('faded', faded); if (o) o.dimTo = faded ? .16 : 1; }
  for (const l of links) { const o = dots.get(l.key); if (o) o.dimTo = isFar(l, focus) ? .16 : 1; }
  dirty = true;
}
function hover(id) {
  clearTimeout(litTimer);
  if (id === null) { if (lit) { lit = null; light(); } } else if (!drag) litTimer = setTimeout(() => { lit = id; light(); }, 90);
}

// ---------- the windows ----------

const SHEET = 344;
function open(id) {
  if (narrow.matches) for (const other of [...panes.keys()]) if (other !== id) close(other, false);
  if (!panes.has(id)) {
    const n = thing(id), sx = n.x * cam.z + cam.x + n.w * cam.z / 2 + 16;
    kept.panes[id] ??= n.kind === 'login' ? [Math.max(12, size.w - loginBox.offsetWidth - SHEET - 28), 14] : [clamp(sx + SHEET > size.w - 12 ? n.x * cam.z + cam.x - n.w * cam.z / 2 - 16 - SHEET : sx, 12, Math.max(12, size.w - SHEET - 12)), clamp(n.y * cam.z + cam.y - 40, 12, Math.max(12, size.h - 340))];
    keep();
  }
  picked = id; light(); drawPanes();
  const el = panes.get(id).el, low = size.h - el.offsetHeight - 12;
  if (!narrow.matches && kept.panes[id][1] > low) { kept.panes[id][1] = Math.max(12, low); keep(); drawPanes(); }
  el.focus({ preventScroll: true });
}
function close(id, forget = true) {
  panes.get(id)?.el.remove(); panes.delete(id);
  if (forget) { delete kept.panes[id]; keep(); }
  if (picked === id) { picked = null; light(); }
  if (forget) (views.get(id)?.el || loginBox.querySelector(`[data-id="${id}"]`))?.focus({ preventScroll: true });
}

function fields(n) {
  const s = n.s, a = n.a, list = [], go = id => ({ go: id, text: thing(id)?.title || id });
  if (n.kind === 'you') { const busy = snap.sessions.filter(isBusy).length; return [['Runs', String(snap.runs.length)], ['Working now', String(busy)]]; }
  if (n.kind === 'login') {
    const users = snap.sessions.filter(x => x.account === n.id && !isGone(x) && nodes.has(x.id));
    if (a.email) list.push(['Email', a.email]);
    for (const w of a.windows) list.push([{ '5h': '5 h left', weekly: 'Week left', daily: 'Day left', monthly: 'Month left' }[w.scope] || w.scope, w.used == null ? 'Unknown' : `${leftIn(a, w.scope)}%${w.resets_at ? `, new on ${when(w.resets_at)}` : ''}`]);
    if (!a.windows.length) list.push(['Usage left', a.provider === 'deepseek' ? 'DeepSeek does not say' : 'No reading yet']);
    else if (a.sample_age_s != null) list.push(['Read', ago(new Date(Date.now() - a.sample_age_s * 1000).toISOString())]);
    if (a.bench_until) list.push([a.estimate ? 'Back, estimated' : 'Back', when(a.bench_until)]);
    list.push(['Used by', users.length ? users.map(x => go(x.id)) : 'No open session']);
    return list;
  }
  const kids = snap.sessions.filter(x => x.parent === s.id && nodes.has(x.id));
  if (n.kind === 'manager') {
    list.push(['Kind', n.r.mode === 'plan' ? 'Plan only' : 'Build'], ['Sessions', `${n.r.counts.sessions}, ${n.r.counts.active} working`]);
    if (n.r.version != null) list.push(['Plan', `v${n.r.version}, ${n.r.release}`]);
  }
  list.push(['Model', s.effort && s.effort !== 'unknown' ? `${s.model}, ${s.effort}` : s.model]);
  if (s.account) list.push(['Account', logins.has(s.account) ? [go(s.account)] : s.account]);
  if (nodes.has(s.parent)) list.push(['Started by', [go(s.parent)]]);
  if (nodes.has(s.reviewer)) list.push(['Reviewed by', [go(s.reviewer)]]);
  if (kids.length) list.push(['Started', kids.map(x => go(x.id))]);
  if (s.active_at) list.push(['Last active', isBusy(s) ? 'now' : ago(s.active_at)]);
  if (s.attempt > 1) list.push(['Accounts used', String(s.attempt)]);
  return list;
}

function drawPanes() {
  for (const id of Object.keys(kept.panes)) {
    const n = thing(id);
    let p = panes.get(id);
    if (!n) { if (p) { p.el.remove(); panes.delete(id); } continue; }
    if (!p) {
      const el = make('section', 'mappane'), head = make('header'), kind = make('small'), title = make('h2'), state = make('em'), body = make('div', 'body');
      const shut = button('shut', '×', () => close(id)); shut.setAttribute('aria-label', 'Close');
      el.tabIndex = -1; el.dataset.id = id; head.append(kind, title, state, shut); el.append(head, body); panesBox.append(el);
      el.addEventListener('pointerdown', () => { if (panesBox.lastChild !== el) panesBox.append(el); if (picked !== id) { picked = id; light(); } });
      panes.set(id, p = { el, kind, title, state, body, sign: '' });
    }
    const { kind, title, state, body, el } = p, [x, y] = kept.panes[id];
    el.style.transform = narrow.matches ? '' : `translate(${clamp(x, 12 - SHEET / 2, Math.max(12, size.w - 90))}px, ${clamp(y, 0, Math.max(0, size.h - 60))}px)`;
    write(kind, n.kind === 'login' ? 'Account' : n.kind === 'you' ? 'Owner' : n.kind === 'manager' ? `Manager ${n.id}` : `${cap(n.kind)} in run ${n.s.run}`);
    write(title, n.title); el.setAttribute('aria-label', n.title);
    write(state, n.state.text); state.hidden = !n.state.text; state.className = n.state.press ? 'press' : n.state.busy ? 'busy' : '';
    const events = n.s ? snap.events.filter(e => n.kind === 'manager' ? e.run === n.s.run : e.run === n.s.run && (e.subjects || []).includes(n.id)).sort((p, q) => q.seq - p.seq).slice(0, 5) : [];
    const list = fields(n), now = JSON.stringify([list, events.map(e => [e.seq, ago(e.at)])]);
    if (now === p.sign) continue;
    p.sign = now;
    const facts = make('dl');
    for (const [k, v] of list) {
      const dd = make('dd', '', typeof v === 'string' ? v : undefined);
      if (Array.isArray(v)) for (const g of v) dd.append(button('', g.text, () => { open(g.go); bring(g.go); }));
      facts.append(make('dt', '', k), dd);
    }
    body.replaceChildren(facts);
    if (events.length) {
      const ul = make('ul');
      for (const e of events) { const li = make('li'); li.append(make('span', '', cap(eventText(e))), make('small', '', ago(e.at))); ul.append(li); }
      body.append(make('h3', '', 'Lately'), ul);
    }
    const more = make('a', '', n.kind === 'login' ? 'All accounts' : n.s ? `Everything in run ${n.s.run}` : 'The whole list');
    more.href = n.kind === 'login' ? '#accounts' : n.s ? `#run/${n.s.run}` : '#fleet';
    body.append(more);
  }
}
/** Pan just enough to have an item in sight. */
function bring(id) {
  const n = nodes.get(id);
  if (!n) return;
  const m = 80, sx = n.x * cam.z + cam.x, sy = n.y * cam.z + cam.y;
  const dx = clamp(sx, m, size.w - m) - sx, dy = clamp(sy, m, (narrow.matches ? size.h * .4 : size.h) - m) - sy;
  if (dx || dy) setCam(cam.x + dx, cam.y + dy, cam.z);
}

// ---------- hands ----------

const point = e => { const r = stage.getBoundingClientRect(); return [e.clientX - r.left, e.clientY - r.top]; };
stage.addEventListener('pointerdown', e => {
  if (e.button > 0 || e.target.closest('#map-logins')) return;
  const pane = e.target.closest('.mappane');
  if (pane && (narrow.matches || !e.target.closest('header') || e.target.closest('button'))) return;
  const [x, y] = point(e), item = e.target.closest('.mapitem');
  if (!pane) touches.set(e.pointerId, [x, y]);
  if (touches.size === 2) {
    if (drag?.item) { const n = nodes.get(drag.item); [n.x, n.y] = drag.from; paint(n); follow(); }
    const [a, b] = [...touches.values()]; drag = { pinch: Math.hypot(a[0] - b[0], a[1] - b[1]), z: cam.z, moved: true }; return;
  }
  if (touches.size > 2) return;
  if (pane) { const id = pane.dataset.id; drag = { pane: id, from: [...kept.panes[id]], x, y, by: e.pointerId }; }
  else if (item) { const n = nodes.get(item.dataset.id); drag = { item: n.id, from: [n.x, n.y], x, y, by: e.pointerId }; }
  else drag = { from: [cam.x, cam.y], x, y, by: e.pointerId };
  try { stage.setPointerCapture(e.pointerId); } catch { /* it is gone already */ }
});
stage.addEventListener('pointermove', e => {
  const [x, y] = point(e);
  dots.mx = e.pointerType === 'touch' ? -1e6 : (x - cam.x) / cam.z; dots.my = (y - cam.y) / cam.z;
  if (touches.has(e.pointerId)) touches.set(e.pointerId, [x, y]);
  if (!drag) return;
  if (drag.pinch) {
    if (touches.size < 2) return;
    const [a, b] = [...touches.values()], z = clamp(drag.z * Math.hypot(a[0] - b[0], a[1] - b[1]) / drag.pinch, MIN_Z, MAX_Z);
    return zoomAt((a[0] + b[0]) / 2, (a[1] + b[1]) / 2, z / cam.z);
  }
  if (drag.by !== e.pointerId) return;
  const dx = x - drag.x, dy = y - drag.y;
  if (!drag.moved && Math.hypot(dx, dy) < (e.pointerType === 'touch' ? 8 : 4)) return;
  drag.moved = true; stage.classList.add('dragging');
  if (drag.pane) { kept.panes[drag.pane] = [drag.from[0] + dx, drag.from[1] + dy]; drawPanes(); }
  else if (drag.item) { const n = nodes.get(drag.item); if (!n) { drag = null; return; } n.x = drag.from[0] + dx / cam.z; n.y = drag.from[1] + dy / cam.z; paint(n); follow(); }
  else setCam(drag.from[0] + dx, drag.from[1] + dy, cam.z);
});
let skipClick = false;
function release(e) {
  touches.delete(e.pointerId);
  if (!drag || (drag.by !== undefined && drag.by !== e.pointerId)) return;
  const d = drag; drag = null; stage.classList.remove('dragging');
  if (e.type === 'pointercancel') { if (d.item) update(); return; }
  if (d.moved && d.item) { const n = nodes.get(d.item); kept.at[d.item] = [Math.round(n.x), Math.round(n.y)]; keep(); update(); }
  else if (d.moved && d.pane) keep();
  else if (!d.moved && d.item) { skipClick = true; setTimeout(() => { skipClick = false; }); open(d.item); }
  else if (!d.moved && !d.pane && picked) { picked = null; light(); }
}
stage.addEventListener('pointerup', release);
stage.addEventListener('pointercancel', release);
stage.addEventListener('pointerleave', () => { dots.mx = dots.my = -1e6; });
world.addEventListener('click', e => { const item = e.target.closest('.mapitem'); if (item && !skipClick && !e.detail) open(item.dataset.id); });      // by keyboard
world.addEventListener('focusin', e => { const item = e.target.closest('.mapitem'); if (item?.matches(':focus-visible')) bring(item.dataset.id); });
stage.addEventListener('scroll', () => { stage.scrollTop = stage.scrollLeft = 0; });
stage.addEventListener('wheel', e => {
  if (e.target.closest('.mappane .body')) return;
  e.preventDefault();
  const unit = e.deltaMode === 1 ? 32 : e.deltaMode === 2 ? size.h : 1;
  if (e.ctrlKey || e.metaKey) zoomAt(...point(e), Math.exp(-clamp(e.deltaY * unit, -60, 60) * .009));
  else setCam(cam.x - (e.shiftKey && !e.deltaX ? e.deltaY : e.deltaX) * unit, cam.y - (e.shiftKey && !e.deltaX ? 0 : e.deltaY) * unit, cam.z);
}, { passive: false });
addEventListener('keydown', e => { if (shown && e.key === 'Escape') { const last = panesBox.lastElementChild; if (last) close(last.dataset.id); } });
$('map-in').addEventListener('click', () => zoomAt(size.w / 2, size.h / 2, 1.25));
$('map-out').addEventListener('click', () => zoomAt(size.w / 2, size.h / 2, .8));
$('map-fit').addEventListener('click', () => fit(false));
$('map-tidy').addEventListener('click', () => { kept.at = {}; keep(); update(); fit(false); });
$('map-ended').addEventListener('click', () => { kept.ended = !kept.ended; keep(); update(); fit(false); });

for (const [, look, text] of Object.values(LINK)) { const s = make('span'); const i = make('i'); i.dataset.look = look; s.append(i, text); $('map-legend').append(s); }

// ---------- the clock ----------

for (const type of ['pointerdown', 'pointermove', 'wheel', 'keydown']) addEventListener(type, () => { lastInput = performance.now(); }, { capture: true, passive: true });
function tick(now) {
  raf = shown ? requestAnimationFrame(tick) : 0;
  const easy = now - lastInput > 20000;
  if (easy && ++frame % 2) return;      // half the work once nobody is touching it
  if (dirty) { drawInk(); }
  if (!dots.still || dirty) { dirty = false; dots.frame(now, cam, size.w, size.h, dpr, easy); }
}
function measure() {
  const { width: w, height: h } = stage.getBoundingClientRect();
  if (!w || !h) return;
  const was = size.w, ratio = devicePixelRatio || 1;
  if (w === size.w && h === size.h && ratio === dpr) return;
  size.w = w; size.h = h; dpr = ratio;
  for (const c of [inkCanvas, dots.canvas]) { c.width = Math.round(w * dpr); c.height = Math.round(h * dpr); }
  if (sign) { if (was && kept.cam[form()]) setCam(cam.x + (w - was) / 2, cam.y, cam.z, false); else if (!restoreCam()) fit(false); drawPanes(); }
  dirty = true;
}
new ResizeObserver(measure).observe(stage);
document.fonts.addEventListener('loadingdone', () => update());

document.addEventListener('fleet-render', e => {
  snap = e.detail.snapshot; eventText = e.detail.eventText; shown = e.detail.shown;
  stage.classList.toggle('stale', e.detail.stale);
  if (!shown) return;
  measure(); update();
  if (!raf) raf = requestAnimationFrame(tick);
});
