// The dots: one pool for the whole chart, taken from Living graphs. Every figure and every stream borrows dots from it, so when a tab changes
// the same dots leave the old figures and gather into the new ones, on springs.
import { dotsOf } from './icons.js';

/** Tuned for light dots on the dark ground. */
export const INKS = { white: '#f3efe8', coral: '#ea6a68', blue: '#4f9fd6', grey: '#8f887d' };
const NAMES = Object.keys(INKS);
const VERT = `attribute vec4 d; uniform vec4 cam; uniform vec2 size; uniform mediump float px; uniform vec3 ink[${NAMES.length}]; varying float a; varying vec3 c;
void main(){ vec2 s = d.xy * cam.z + cam.xy; gl_Position = vec4(s.x / size.x * 2. - 1., 1. - s.y / size.y * 2., 0., 1.); gl_PointSize = px; a = d.z; c = ink[int(d.w + .5)]; }`;
const FRAG = `precision mediump float; varying float a; varying vec3 c; uniform float px;
void main(){ float r = length(gl_PointCoord - .5) * px; float e = 1. - smoothstep(px * .5 - .8, px * .5 + .1, r); if (e * a < .004) discard; gl_FragColor = vec4(c * e * a, e * a); }`;

const rgb = h => [1, 3, 5].map(i => parseInt(h.slice(i, i + 2), 16) / 255);
const STEP = 1000 / 60, MAX = 60000, GAP = 2.9;
// Light dots on a dark ground look bigger and brighter than dark dots on a light one, and faint ones are lost sooner. So
// the dots are a little smaller; a figure's strength falls a little faster at first and then slower, so that ideas, parked
// and closed items are each quieter but still there; streams give way to figures; what is dimmed keeps a little more.
const SIZE = 1.62, LEAST = .12, WEIGHT = { light: .95, dense: .72, beads: 1 };
const strength = o => o.kind === 'figure' ? .13 + .36 * o.alpha + .51 * o.alpha * o.alpha : o.alpha * WEIGHT[o.look];
const lit = dim => LEAST + (1 - LEAST) * dim;
const seedOf = key => { let h = 7; for (const c of key) h = (h * 31 + c.charCodeAt(0)) % 9973; return h; };

export class Dots {
  constructor(canvas) {
    this.canvas = canvas; this.n = 0; this.cap = 0; this.owners = []; this.byKey = new Map(); this.dead = [];
    this.still = false; this.clock = 0; this.last = 0; this.mx = this.my = -1e6;
    this.grow(4096); this.setup();
    canvas.addEventListener('webglcontextlost', e => { e.preventDefault(); this.gl = null; this.lost = true; });
    canvas.addEventListener('webglcontextrestored', () => { this.lost = false; this.setup(); this.dirty = true; });
  }

  setup() {
    const gl = this.canvas.getContext('webgl', { alpha: true, premultipliedAlpha: true, antialias: false });
    if (gl) {
      const info = gl.getExtension('WEBGL_debug_renderer_info');
      const name = String(info ? gl.getParameter(info.UNMASKED_RENDERER_WEBGL) : gl.getParameter(gl.RENDERER));
      this.renderer = name;
      const make = (type, src) => { const s = gl.createShader(type); gl.shaderSource(s, src); gl.compileShader(s); return s; };
      const p = gl.createProgram();
      gl.attachShader(p, make(gl.VERTEX_SHADER, VERT)); gl.attachShader(p, make(gl.FRAGMENT_SHADER, FRAG)); gl.linkProgram(p);
      if (gl.getProgramParameter(p, gl.LINK_STATUS)) {
        gl.useProgram(p); this.gl = gl; this.prog = p;
        this.loc = Object.fromEntries(['cam', 'size', 'px', 'ink'].map(k => [k, gl.getUniformLocation(p, k)]));      // not `u`: that is a per-dot array
        gl.bindBuffer(gl.ARRAY_BUFFER, gl.createBuffer());
        gl.enableVertexAttribArray(0); gl.bindAttribLocation(p, 0, 'd');
        const at = gl.getAttribLocation(p, 'd'); gl.enableVertexAttribArray(at); gl.vertexAttribPointer(at, 4, gl.FLOAT, false, 0, 0);
        gl.uniform3fv(this.loc.ink, NAMES.flatMap(n => rgb(INKS[n]))); gl.enable(gl.BLEND); gl.blendFunc(gl.ONE, gl.ONE_MINUS_SRC_ALPHA);
        return;
      }
    }
    this.gl = null;
    if (gl) { const fresh = this.canvas.cloneNode(); this.canvas.replaceWith(fresh); this.canvas = fresh; }      // a canvas keeps its first kind of context
    this.c2 = this.canvas.getContext('2d');
  }

  grow(cap) {
    const f = (old, T = Float32Array) => { const a = new T(cap); if (old) a.set(old); return a; };
    for (const k of ['x', 'y', 'vx', 'vy', 'a', 'p', 'q', 'ph', 'k', 'u']) this[k] = f(this[k]);
    this.own = f(this.own, Int32Array); this.out = new Float32Array(cap * 4); this.cap = cap;
  }

  /** Let go of the old scene and form the new one. items: [{key, kind:'figure'|'stream', ...}]. Matching keys keep their dots. */
  form(items, { recam } = {}) {
    if (recam) {      // the camera jumps with a tab change: keep each dot where it was on the screen
      const [a, b] = recam;
      for (let i = 0; i < this.n; i++) { this.x[i] = (this.x[i] * a.z + a.x - b.x) / b.z; this.y[i] = (this.y[i] * a.z + a.y - b.y) / b.z; const r = a.z / b.z; this.vx[i] *= r; this.vy[i] *= r; }
    }
    const before = this.byKey, owners = [], pool = [], wants = [];
    this.byKey = new Map();
    for (const it of items) {
      const old = before.get(it.key), o = { ...it, tone: Math.max(0, NAMES.indexOf(it.color)), alpha: strength(it), dim: old ? old.dim : 1, flow: old?.flow || 0, seed: seedOf(it.key), mine: old ? old.mine : [] };
      o.shape = it.kind === 'figure' ? dotsOf(it.icon, it.width, it.gap || GAP) : null;
      o.want = it.kind === 'figure' ? o.shape.length / 2 : it.count;
      owners.push(o); this.byKey.set(it.key, o); before.delete(it.key);
    }
    for (const o of before.values()) pool.push(...o.mine);
    for (const o of owners) { while (o.mine.length > o.want) pool.push(o.mine.pop()); if (o.mine.length < o.want) wants.push(o); }
    pool.reverse();
    let total = 0;
    for (const o of owners) total += o.want;
    const thin = total > MAX ? MAX / total : 1;
    for (const o of wants) {
      const goal = Math.floor(o.want * thin), cx = o.kind === 'figure' ? o.x : o.c[0], cy = o.kind === 'figure' ? o.y : o.c[1];
      while (o.mine.length < goal) {
        let i = pool.pop();
        if (i === undefined) {
          i = this.dead.pop();
          if (i === undefined) { if (this.n === this.cap) this.grow(this.cap * 2); i = this.n++; }
          const r = 60 + Math.random() * 120, t = Math.random() * 6.283;
          this.x[i] = cx + Math.cos(t) * r; this.y[i] = cy + Math.sin(t) * r; this.vx[i] = this.vy[i] = 0; this.a[i] = 0;
          this.ph[i] = Math.random() * 6.283; this.k[i] = .05 + Math.random() * .05;
        }
        o.mine.push(i);
      }
    }
    for (const i of pool) this.own[i] = -1;
    owners.forEach((o, idx) => {
      o.mine.forEach((i, j) => {
        this.own[i] = idx;
        if (o.kind === 'figure') {
          const n = o.shape.length / 2, s = Math.floor(j * n / o.mine.length);
          this.p[i] = o.shape[s * 2]; this.q[i] = o.shape[s * 2 + 1];
          if (o.loose) { const h = Math.sin(j * 127.1) * 43758.5453, g = Math.sin(j * 311.7) * 24634.634, r = (h - Math.floor(h)) ** 2.2 * o.loose, t = (g - Math.floor(g)) * 6.283; this.p[i] += Math.cos(t) * r; this.q[i] += Math.sin(t) * r; }
        } else {
          const h = Math.sin(j * 91.7 + o.seed) * 15731.743, g = h - Math.floor(h);
          this.p[i] = (j + (o.even ? 0 : .5 * g)) / o.mine.length; this.q[i] = (g - .5) * 2 * o.wide; this.u[i] = -1;      // even: a single file with equal gaps
        }
      });
    });
    this.owners = owners; this.dirty = true;
  }

  get(key) { return this.byKey.get(key); }

  /** Move everything on by one step of the springs; `n` sixtieths of a second have passed for the clock and the streams. */
  step(t, zoom, n = 1) {
    const { x, y, vx, vy, a, p, q, ph, k, u, own, owners } = this;
    const R = 60 / zoom, R2 = R * R, F = .9 / zoom, mx = this.mx, my = this.my;
    for (const o of owners) { o.dim += ((o.dimTo ?? 1) - o.dim) * .14; if (o.speed) o.flow = (o.flow + o.speed * n * STEP / 1000) % 1; }
    for (let i = 0; i < this.n; i++) {
      const w = own[i];
      if (w === -2) continue;
      if (w === -1) {      // nobody needs this dot any more: it drifts off and fades
        a[i] *= .9; vx[i] = (vx[i] + Math.cos(ph[i]) * .12) * .95; vy[i] = (vy[i] + Math.sin(ph[i]) * .12) * .95; x[i] += vx[i]; y[i] += vy[i];
        if (a[i] < .01) { a[i] = 0; own[i] = -2; this.dead.push(i); }
        continue;
      }
      const o = owners[w];
      let tx, ty, goal, kk = k[i];
      if (o.kind === 'figure') {
        tx = o.x + p[i] + Math.sin(t * .9 + ph[i]) * .4; ty = o.y + q[i] + Math.cos(t * .7 + ph[i]) * .4;
        goal = o.alpha * (.52 + .48 * ((i * 7919) % 97) / 97);
      } else {
        let f = p[i] + o.flow; f -= Math.floor(f);
        const c = o.c, g = 1 - f, b0 = g * g * g, b1 = 3 * g * g * f, b2 = 3 * g * f * f, b3 = f * f * f;
        const nx = -(c[7] - c[1]), ny = c[6] - c[0], nl = Math.hypot(nx, ny) || 1, off = q[i] + Math.sin(t * 1.1 + ph[i]) * o.wide * .35;
        tx = b0 * c[0] + b1 * c[2] + b2 * c[4] + b3 * c[6] + nx / nl * off; ty = b0 * c[1] + b1 * c[3] + b2 * c[5] + b3 * c[7] + ny / nl * off;
        goal = o.alpha * Math.min(1, f * 9, g * 9) * (.6 + .4 * ((i * 7919) % 97) / 97);
        if (u[i] >= 0 && f < u[i] - .5) { x[i] = tx; y[i] = ty; vx[i] = vy[i] = 0; a[i] = 0; }      // back to the start of the stream
        u[i] = f; kk = .13;
      }
      a[i] += (goal * lit(o.dim) - a[i]) * .12;
      let ax = (tx - x[i]) * kk, ay = (ty - y[i]) * kk;
      const dx = x[i] - mx, dy = y[i] - my, d2 = dx * dx + dy * dy;
      if (d2 < R2 && d2 > .01) { const d = Math.sqrt(d2), f = (1 - d / R) * F; ax += dx / d * f; ay += dy / d * f; }
      vx[i] = (vx[i] + ax) * .8; vy[i] = (vy[i] + ay) * .8; x[i] += vx[i]; y[i] += vy[i];
    }
  }

  /** Every dot exactly where it belongs, with no motion. For people who asked their system for less of it. */
  settle() {
    for (const o of this.owners) o.dim = o.dimTo ?? 1;
    for (let i = 0; i < this.n; i++) {
      const w = this.own[i];
      if (w < 0) { if (w === -1) { this.a[i] = 0; this.own[i] = -2; this.dead.push(i); } continue; }
      const o = this.owners[w];
      if (o.kind === 'figure') { this.x[i] = o.x + this.p[i]; this.y[i] = o.y + this.q[i]; this.a[i] = o.alpha * lit(o.dim) * (.52 + .48 * ((i * 7919) % 97) / 97); }
      else {
        const f = this.p[i], g = 1 - f, c = o.c, b0 = g * g * g, b1 = 3 * g * g * f, b2 = 3 * g * f * f, b3 = f * f * f;
        const nx = -(c[7] - c[1]), ny = c[6] - c[0], nl = Math.hypot(nx, ny) || 1;
        this.x[i] = b0 * c[0] + b1 * c[2] + b2 * c[4] + b3 * c[6] + nx / nl * this.q[i]; this.y[i] = b0 * c[1] + b1 * c[3] + b2 * c[5] + b3 * c[7] + ny / nl * this.q[i];
        this.a[i] = o.alpha * lit(o.dim) * Math.min(1, f * 9, g * 9) * .85;
      }
      this.vx[i] = this.vy[i] = 0;
    }
  }

  /** `easy`: nobody is touching it, so the springs take one step a frame however long the frame was. */
  frame(now, cam, w, h, dpr, easy = false) {
    if (this.lost) return;
    if (this.still) this.settle();
    else {
      let gone = Math.min(100, now - (this.last || now)); this.last = now;
      this.debt = Math.min(4, (this.debt || 0) + gone / STEP);
      const due = Math.floor(this.debt), n = easy ? due : 1;
      this.debt -= due;
      for (let done = 0; done < due; done += n) { this.clock += n * STEP / 1000; this.step(this.clock, cam.z, n); }
    }
    const { x, y, a, own, owners, out } = this, m = 6 / cam.z, L = -cam.x / cam.z - m, T = -cam.y / cam.z - m, Rr = (w - cam.x) / cam.z + m, B = (h - cam.y) / cam.z + m;
    const size = Math.max(1, SIZE * Math.pow(cam.z, .8));
    let c = 0, f = out.length;      // streams fill it from the front and figures from the back: figures are drawn over streams
    for (let i = 0; i < this.n; i++) {
      if (a[i] < .012 || x[i] < L || x[i] > Rr || y[i] < T || y[i] > B) continue;
      const o = owners[own[i]], figure = o?.kind === 'figure', at = figure ? f -= 4 : c;
      out[at] = x[i]; out[at + 1] = y[i]; out[at + 2] = a[i]; out[at + 3] = o?.tone || 0;
      if (!figure) c += 4;
    }
    const streams = c;
    out.copyWithin(c, f); c += out.length - f;
    this.drawn = c / 4;
    const gl = this.gl;
    if (gl) {
      gl.viewport(0, 0, this.canvas.width, this.canvas.height); gl.clearColor(0, 0, 0, 0); gl.clear(gl.COLOR_BUFFER_BIT);
      gl.uniform4f(this.loc.cam, cam.x, cam.y, cam.z, 0); gl.uniform2f(this.loc.size, w, h); gl.uniform1f(this.loc.px, size * dpr + .6);
      gl.bufferData(gl.ARRAY_BUFFER, out.subarray(0, c), gl.DYNAMIC_DRAW); gl.drawArrays(gl.POINTS, 0, c / 4);
    } else {
      const g = this.c2, s = Math.sqrt(Math.PI * ((size * dpr / 2 - .05) ** 2 + .04)) / dpr, r = s / 2;      // squares that cover as much as the round dots above
      g.setTransform(dpr, 0, 0, dpr, 0, 0); g.clearRect(0, 0, w, h);
      for (const [from, to] of [[0, streams], [streams, c]]) for (let tone = 0; tone < NAMES.length; tone++) {
        g.fillStyle = INKS[NAMES[tone]];
        for (let i = from; i < to; i += 4) if (out[i + 3] === tone) { g.globalAlpha = out[i + 2]; g.fillRect(out[i] * cam.z + cam.x - r, out[i + 1] * cam.z + cam.y - r, s, s); }
      }
      g.globalAlpha = 1;
    }
  }
}
