// A dark document's text, now on white (or, inheriting black, still in a dark box), in black or white:
// whichever can be read there. Text over a background image is left alone.
() => {
  const rgba = c => { const [r, g, b, a = 1] = (c.match(/[\d.]+/g) || [0, 0, 0, 0]).map(Number); return [r, g, b, a]; };
  const lum = c => c.slice(0, 3).map(v => (v /= 255) <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4)
    .reduce((sum, v, i) => sum + v * [0.2126, 0.7152, 0.0722][i], 0);
  const over = (c, under) => [0, 1, 2].map(i => c[i] * c[3] + under[i] * (1 - c[3]));
  const contrast = (a, b) => { const [x, y] = [lum(a), lum(b)].sort((m, n) => n - m); return (x + 0.05) / (y + 0.05); };
  const background = el => {
    const layers = [];
    for (let e = el; e && e !== document.documentElement; e = e.parentElement) {
      const s = getComputedStyle(e);
      if (s.backgroundImage !== 'none') return null;
      const c = rgba(s.backgroundColor);
      if (c[3] > 0) layers.push(c);
      if (c[3] === 1) break;
    }
    return layers.reduceRight((under, c) => over(c, under), [255, 255, 255]);
  };
  const change = [];
  for (const el of [document.body, ...document.body.querySelectorAll('*')]) {
    if (!Array.from(el.childNodes).some(n => n.nodeType === 3 && n.data.trim())) continue;
    const bg = background(el);
    if (bg && contrast(over(rgba(getComputedStyle(el).color), bg), bg) < 4.5)
      change.push([el, lum(bg) > 0.18 ? '#000' : '#fff']);
  }
  for (const [el, color] of change) {
    el.style.setProperty('transition', 'none', 'important');
    el.style.setProperty('color', color, 'important');
  }
}
