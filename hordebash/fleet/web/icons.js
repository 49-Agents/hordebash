// The figures of the chart: each is drawn flat on a 400 x 300 board and then filled with a honeycomb of dots.
// 'f' fills a path, 'c' cuts it out, 'l' draws a round line of the given width, 'x' cuts a round line.
const rr = (x, y, w, h, r) => `M${x + r} ${y}H${x + w - r}A${r} ${r} 0 0 1 ${x + w} ${y + r}V${y + h - r}A${r} ${r} 0 0 1 ${x + w - r} ${y + h}H${x + r}A${r} ${r} 0 0 1 ${x} ${y + h - r}V${y + r}A${r} ${r} 0 0 1 ${x + r} ${y}Z`;
const ci = (x, y, r) => `M${x - r} ${y}A${r} ${r} 0 1 0 ${x + r} ${y}A${r} ${r} 0 1 0 ${x - r} ${y}Z`;

const ICONS = {
  person: [['f', ci(200, 88, 58)], ['f', 'M84 284V256A116 96 0 0 1 316 256V284Z']],
  robot: [['f', rr(82, 78, 236, 176, 38)], ['c', ci(152, 154, 24)], ['c', ci(248, 154, 24)], ['c', rr(152, 206, 96, 16, 8)], ['l', 'M200 76V38', 12], ['f', ci(200, 30, 18)], ['f', rr(46, 132, 26, 66, 10)], ['f', rr(328, 132, 26, 66, 10)]],
  pen: [['f', 'M286 22L354 90L156 256L64 284L98 196Z'], ['x', 'M250 60L316 126', 12], ['l', 'M206 282H350', 12]],
  wrench: [['l', 'M112 244L232 124', 48], ['f', ci(268, 88, 70)], ['c', 'M254 70L306 -6L388 60L300 114Z'], ['c', ci(108, 248, 10)]],
};

const cache = new Map();
/** Dots of a figure, centred on 0,0, for one `width` wide with `gap` between dots. Always the same. */
export function dotsOf(name, width, gap) {
  const key = `${name}/${width}/${gap}`;
  if (cache.has(key)) return cache.get(key);
  const w = 400, h = 300, canvas = document.createElement('canvas');
  canvas.width = w; canvas.height = h;
  const x = canvas.getContext('2d', { willReadFrequently: true });
  x.lineCap = x.lineJoin = 'round';
  for (const [op, d, lw] of ICONS[name]) {
    const p = new Path2D(d);
    x.globalCompositeOperation = op === 'c' || op === 'x' ? 'destination-out' : 'source-over';
    if (op === 'l' || op === 'x') { x.lineWidth = lw; x.stroke(p); } else x.fill(p);
  }
  const a = x.getImageData(0, 0, w, h).data, out = [], g = gap * 400 / width, row = g * .866;
  let r = 0;
  for (let y = row / 2; y < h; y += row, r++) for (let q = (r % 2 ? g / 2 : 0) + g / 4; q < w; q += g)
    if (a[(Math.round(y) * w + Math.round(q)) * 4 + 3] > 128) out.push((q - 200) * width / 400, (y - 150) * width / 400);
  const dots = Float32Array.from(out);
  cache.set(key, dots);
  return dots;
}

// The marks of the providers, 24 x 24, in the color of the words beside them: 'f' filled, 'l' a line of the given width.
const turn = (n, f) => Array.from({ length: n }, (_, i) => f(i * 2 * Math.PI / n)).join('');
const MARKS = {
  'claude-code': [['l', turn(11, a => `M${12 + 3.2 * Math.sin(a)} ${12 - 3.2 * Math.cos(a)}L${12 + 10.6 * Math.sin(a)} ${12 - 10.6 * Math.cos(a)}`), 2.3], ['f', ci(12, 12, 4)]],
  codex: [['l', turn(6, a => { const p = (r, b) => `${12 + r * Math.sin(a + b)} ${12 - r * Math.cos(a + b)}`; return `M${p(4.4, -.52)}L${p(8.6, -.36)}A4.1 4.1 0 0 1 ${p(9.6, .5)}L${p(4.4, 1.57)}`; }), 1.9]],
  gemini: [['f', 'M12 .8C12.9 7.6 16.4 11.1 23.2 12C16.4 12.9 12.9 16.4 12 23.2C11.1 16.4 7.6 12.9 .8 12C7.6 11.1 11.1 7.6 12 .8Z']],
  deepseek: [['f', 'M1 9.4C1 15.8 5.6 20.4 11.6 20.4C14 20.4 15.9 19.7 17.4 18.6L20.6 19.6L19.4 16.6C20.6 14.9 21 13.2 21 11.4C22.4 10.7 23.2 9.4 23.4 7.4C21.7 8 20.4 7.8 19.4 6.8C18.6 6 18.2 5 18.3 3.6C16.5 4.9 16 6.6 16.6 8.4C14.6 7.2 12 7.2 9.6 8.6C7.4 9.9 4 10.2 1 9.4ZM13.4 12.9A1.3 1.3 0 1 0 16 12.9A1.3 1.3 0 1 0 13.4 12.9Z']],
};
export function markOf(provider) {
  const svg = document.getElementById('map-mark').content.firstChild.cloneNode(true), blank = svg.firstChild;
  blank.remove();
  for (const [op, d, wide] of MARKS[provider] || [['l', ci(12, 12, 8), 2.4]]) {
    const path = blank.cloneNode();
    path.setAttribute('d', d); path.setAttribute('fill', op === 'f' ? 'currentColor' : 'none'); path.setAttribute('fill-rule', 'evenodd');
    if (op === 'l') { path.setAttribute('stroke', 'currentColor'); path.setAttribute('stroke-width', wide); path.setAttribute('stroke-linecap', 'round'); path.setAttribute('stroke-linejoin', 'round'); }
    svg.append(path);
  }
  return svg;
}
