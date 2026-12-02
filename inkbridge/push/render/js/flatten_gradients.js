// CSS gradients that print cheap to draw, and drawn right. Chromium prints a gradient with transparency in it
// as a shading under a soft mask, and a repeating one as a shading computed per pixel by a PostScript
// function, each as large as the whole page: a viewer takes seconds per page over them. And viewers sample a
// shading's colours, so the thin lines of hard stops (ruled lines, stripes) come out patchy or not at all.
//  1. A linear gradient of hard stops only becomes an SVG of rectangles over the box: exact, and its
//     transparency is a fill's opacity, which costs nothing.
//  2. A repeating linear gradient otherwise becomes a plain one, its stops repeated across the box.
//  3. The stops of a box's bottom gradient are made opaque, laid over the colour behind it, where that is
//     known: not for a box placed over other content (absolute, fixed), nor under a background image,
//     opacity, filter or blend.
//  4. A conic gradient is dropped: PDF has no such shading, so it is always computed per pixel, and on paper it
//     is decoration (pie charts, colour wheels, spinners).
// Repeating radial gradients stay as they are. Returns how many backgrounds were changed, and how many
// gradients are still costly.
() => {
  const MAX_STOPS = 1000;  // in a gradient, once its stops are repeated
  const MAX_RECTS = 4000;  // in an SVG
  const COLOR = /(?:rgba?|hsla?|hwb|lab|lch|oklab|oklch|color)\([^()]*\)|\b(?:transparent|currentcolor)\b/gi;
  const GRADIENT = /^(repeating-)?(linear|radial|conic)-gradient\((.*)\)$/s;
  const MARK = 'data-inkbridge-bg';

  // --- values ---

  const ctx = Object.assign(document.createElement('canvas'), {width: 1, height: 1})
    .getContext('2d', {willReadFrequently: true});
  const rgba = color => {  // any CSS colour -> [r, g, b (0-255), a (0-1)]
    ctx.clearRect(0, 0, 1, 1);
    ctx.fillStyle = '#0000';
    ctx.fillStyle = color;
    ctx.fillRect(0, 0, 1, 1);
    const [r, g, b, a] = ctx.getImageData(0, 0, 1, 1).data;
    return [r, g, b, a / 255];
  };
  const over = (c, under) => [0, 1, 2].map(i => c[i] * c[3] + under[i] * (1 - c[3]));
  const hasColor = s => { COLOR.lastIndex = 0; return COLOR.test(s); };
  const translucent = layer => (layer.match(COLOR) || []).some(c => rgba(c)[3] < 1);
  const costly = layer => /^repeating-/.test(layer) || translucent(layer);

  // Split at commas (or whitespace) not inside parentheses.
  const split = (s, sep = ',') => {
    const out = [];
    let depth = 0, start = 0;
    for (let i = 0; i < s.length; i++) {
      if (s[i] === '(') depth++;
      else if (s[i] === ')') depth--;
      else if (!depth && (sep === ' ' ? /\s/.test(s[i]) : s[i] === sep)) { out.push(s.slice(start, i)); start = i + 1; }
    }
    out.push(s.slice(start));
    return out.map(x => x.trim()).filter(Boolean);
  };
  const NUMBER = '(-?[\\d.]+(?:e[-+]?\\d+)?)';
  const px = v => { const m = new RegExp(`^${NUMBER}px$`, 'i').exec(v); return m ? Number(m[1]) : null; };
  const percent = v => { const m = new RegExp(`^${NUMBER}%$`).exec(v); return m ? Number(m[1]) : null; };
  const ANGLE = {deg: 1, grad: 0.9, rad: 180 / Math.PI, turn: 360};
  const angle = v => { const m = new RegExp(`^${NUMBER}(deg|grad|rad|turn)$`, 'i').exec(v); return m ? Number(m[1]) * ANGLE[m[2].toLowerCase()] : null; };
  const fixed = n => +n.toFixed(3);

  // --- the box ---

  // Where layer `i` of the background of a box with style `s` is painted (`clip`, w x h), where in that its
  // positioning area starts (`origin`) and how big that is (`area`), how big a tile is (`tile`) and where the
  // tiles are (`at`), in px. null where that cannot be told.
  const geometry = (s, i) => {
    const pick = prop => { const l = split(s[prop]); return l[i % l.length]; };
    const n = v => px(v) ?? NaN;
    const pad = [n(s.paddingLeft), n(s.paddingTop), n(s.paddingRight), n(s.paddingBottom)];
    const border = [n(s.borderLeftWidth), n(s.borderTopWidth), n(s.borderRightWidth), n(s.borderBottomWidth)];
    let [w, h] = [n(s.width), n(s.height)];  // the content box
    if (s.boxSizing === 'border-box') { w -= pad[0] + pad[2] + border[0] + border[2]; h -= pad[1] + pad[3] + border[1] + border[3]; }
    // The content, padding and border box: [left, top, width, height] from the border box's corner.
    const box = {
      'content-box': [border[0] + pad[0], border[1] + pad[1], w, h],
      'padding-box': [border[0], border[1], w + pad[0] + pad[2], h + pad[1] + pad[3]],
      'border-box': [0, 0, w + pad[0] + pad[2] + border[0] + border[2], h + pad[1] + pad[3] + border[1] + border[3]],
    };
    const [clip, origin] = [box[pick('backgroundClip')], box[pick('backgroundOrigin')]];
    if (!clip || !origin || pick('backgroundAttachment') === 'fixed' || ![...clip, ...origin].every(Number.isFinite)) return null;
    const area = origin.slice(2);
    const size = split(pick('backgroundSize'), ' ');
    const tile = size.length === 1 && ['auto', 'cover', 'contain'].includes(size[0]) ? area : [0, 1].map(k => {
      const v = size[k] ?? 'auto';
      return v === 'auto' ? area[k] : percent(v) !== null ? area[k] * percent(v) / 100 : n(v);
    });
    const position = split(pick('backgroundPosition'), ' ');
    const repeat = split(pick('backgroundRepeat'), ' ');
    const repeats = repeat.length === 2 ? repeat
      : {'repeat-x': ['repeat', 'no-repeat'], 'repeat-y': ['no-repeat', 'repeat']}[repeat[0]] ?? [repeat[0], repeat[0]];
    if (position.length !== 2 || !tile.every(v => v > 0) || !repeats.every(r => r === 'repeat' || r === 'no-repeat')) return null;
    // Tile corners along each axis, from the clip box's corner, so that the tiles cover it.
    const along = k => {
      const start = origin[k] - clip[k] + (percent(position[k]) !== null ? (area[k] - tile[k]) * percent(position[k]) / 100 : n(position[k]));
      if (!Number.isFinite(start)) return null;
      if (repeats[k] === 'no-repeat') return [start];
      const out = [];
      for (let x = start - Math.ceil(start / tile[k]) * tile[k]; x < clip[k + 2]; x += tile[k]) out.push(x);
      return out;
    };
    const [xs, ys] = [along(0), along(1)];
    if (!xs || !ys || xs.length * ys.length > MAX_RECTS) return null;
    return {clip: clip.slice(2), origin: [origin[0] - clip[0], origin[1] - clip[1]], tile, at: xs.flatMap(x => ys.map(y => [x, y]))};
  };

  // --- linear gradients ---

  // The direction (deg, CSS: 0 up, clockwise) and length of a linear gradient's line in a w x h tile.
  const line = (prelude, [w, h]) => {
    let deg = 180;
    const p = (prelude || '').replace(/\bin\s+[\w-]+(\s+\w+\s+hue)?/, '').trim();
    if (p) {
      const to = /^to\s+(.+)$/.exec(p);
      if (to) {
        const sides = to[1].split(/\s+/), sx = sides.includes('right') ? 1 : sides.includes('left') ? -1 : 0;
        const sy = sides.includes('bottom') ? 1 : sides.includes('top') ? -1 : 0;
        deg = sx && sy ? Math.atan2(sx * h, -sy * w) * 180 / Math.PI : {top: 0, right: 90, bottom: 180, left: 270}[sides[0]];
      } else deg = angle(p);
      if (deg === null || deg === undefined) return null;
    }
    const t = deg * Math.PI / 180;
    return {deg, length: Math.abs(w * Math.sin(t)) + Math.abs(h * Math.cos(t))};
  };

  // Stops [{color, at (px along the line)}] and hints [{at}] in order, positions as CSS fills them in; null
  // where they cannot be read.
  const stopsOf = (args, length) => {
    const stops = [];
    for (const arg of args) {
      const parts = split(arg, ' ');
      const color = parts.find(hasColor);
      const at = parts.filter(p => p !== color);
      const value = at.length ? (percent(at[0]) !== null ? percent(at[0]) * length / 100 : px(at[0])) : null;
      if (at.length > 1 || (at.length && value === null) || (!color && value === null)) return null;
      stops.push({color, at: value});
    }
    if (!stops.length || !stops[0].color || !stops.at(-1).color) return null;
    stops[0].at ??= 0;
    stops.at(-1).at ??= length;
    for (let i = 1; i < stops.length; i++) {
      if (stops[i].at !== null) { stops[i].at = Math.max(stops[i].at, stops[i - 1].at); continue; }
      let j = i;  // the ones without a position share the room between those around them
      while (stops[j].at === null) j++;
      const end = Math.max(stops[j].at, stops[i - 1].at);
      for (let k = i; k < j; k++) stops[k].at = stops[i - 1].at + (end - stops[i - 1].at) * (k - i + 1) / (j - i + 1);
    }
    return stops;
  };

  // The stops of a repeating gradient repeated over [0, length]; null if too many.
  const repeated = (stops, length) => {
    const first = stops[0].at, period = stops.at(-1).at - first;
    if (!(period > 0)) return null;
    const from = Math.floor(-first / period), to = Math.ceil((length - first) / period);
    if ((to - from + 1) * stops.length > MAX_STOPS) return null;
    const out = [];
    for (let k = from; k <= to; k++) for (const s of stops) out.push({...s, at: s.at + k * period});
    return out;
  };

  // Bands of one colour [{rgba, from, to}] along the line, if the gradient has nothing but hard stops.
  const bands = stops => {
    if (stops.some(s => !s.color)) return null;  // a hint is a transition
    const out = [{rgba: rgba(stops[0].color), from: -Infinity, to: stops[0].at}];
    for (let i = 1; i < stops.length; i++) {
      const c = rgba(stops[i].color), last = out.at(-1);
      if (stops[i].at === stops[i - 1].at) out.push({rgba: c, from: stops[i].at, to: stops[i].at});
      else if (c.every((v, k) => v === last.rgba[k])) last.to = stops[i].at;
      else return null;
    }
    out.at(-1).to = Infinity;
    return out.filter(b => b.to > b.from && b.rgba[3] > 0);
  };

  // An SVG of the bands as rectangles, over the clip box: one copy in each tile.
  const svg = (geo, deg, length, list) => {
    const [tw, th] = geo.tile, reach = Math.hypot(tw, th);
    const rects = list.map(b => {
      const from = Math.max(b.from, -1), to = Math.min(b.to, length + 1);
      if (to <= from) return '';
      const [r, g, bl, a] = b.rgba;
      return `<rect x='${fixed(from - length / 2)}' y='${fixed(-reach / 2)}' width='${fixed(to - from)}' height='${fixed(reach)}' `
             + `fill='rgb(${r},${g},${bl})'${a < 1 ? ` fill-opacity='${fixed(a)}'` : ''}/>`;
    }).join('');
    if (!rects || geo.at.length * list.length > MAX_RECTS) return null;
    // Along the line is +x: rotated from CSS's 0deg (up) by deg - 90, about the tile's centre.
    const [w, h] = geo.clip;
    return `<svg xmlns='http://www.w3.org/2000/svg' width='${fixed(w)}' height='${fixed(h)}' viewBox='0 0 ${fixed(w)} ${fixed(h)}' preserveAspectRatio='none'>`
      + `<symbol id='t' viewBox='0 0 ${fixed(tw)} ${fixed(th)}' preserveAspectRatio='none'>`
      + `<g transform='translate(${fixed(tw / 2)} ${fixed(th / 2)}) rotate(${fixed(deg - 90)})'>${rects}</g></symbol>`
      + geo.at.map(([x, y]) => `<use href='#t' x='${fixed(x)}' y='${fixed(y)}' width='${fixed(tw)}' height='${fixed(th)}'/>`).join('')
      + '</svg>';
  };

  // --- what is behind ---

  // The colour behind the background of `boxes` (the box, then what it is in): null where it is not one colour.
  const backdrop = boxes => {
    const layers = [];
    for (const [i, s] of boxes.entries()) {
      if (i && s.backgroundImage !== 'none') return null;
      if (Number(s.opacity) < 1 || s.filter !== 'none' || s.mixBlendMode !== 'normal') return null;
      const c = rgba(s.backgroundColor);
      if (c[3] > 0) layers.push(c);
      if (c[3] === 1) break;
    }
    return layers.reduceRight((under, c) => over(c, under), [255, 255, 255]);
  };
  const chain = (el, pseudo) => {
    const out = pseudo ? [getComputedStyle(el, pseudo)] : [];
    for (let e = el; e && e !== document.documentElement; e = e.parentElement) out.push(getComputedStyle(e));
    return out;
  };

  // --- a background ---

  // The background properties to give a box with style `s` (null: none), and how many of its gradients are
  // still costly. `boxes`: as for backdrop.
  const flatten = (s, boxes) => {
    const layers = split(s.backgroundImage);
    const list = prop => { const l = split(s[prop]); return layers.map((_, i) => l[i % l.length]); };
    const props = {
      'background-image': layers, 'background-size': list('backgroundSize'),
      'background-position': list('backgroundPosition'), 'background-repeat': list('backgroundRepeat'),
    };
    let changed = false, left = 0;
    layers.forEach((layer, i) => {
      const m = GRADIENT.exec(layer);
      if (!m) return;
      const [, repeating, kind, inner] = m;
      if (kind === 'conic') { props['background-image'][i] = 'none'; changed = true; return; }
      const args = split(inner);
      const prelude = hasColor(args[0]) ? null : args.shift();
      const geo = kind === 'linear' ? geometry(s, i) : null;
      const dir = geo && line(prelude, geo.tile);
      let stops = dir && stopsOf(args, dir.length);
      if (stops && repeating) stops = repeated(stops, dir.length);
      const hard = stops && bands(stops);
      const image = hard && svg(geo, dir.deg, dir.length, hard);
      if (image) {
        props['background-image'][i] = `url("data:image/svg+xml,${encodeURIComponent(image)}")`;
        props['background-size'][i] = `${fixed(geo.clip[0])}px ${fixed(geo.clip[1])}px`;
        props['background-position'][i] = `${fixed(-geo.origin[0])}px ${fixed(-geo.origin[1])}px`;
        props['background-repeat'][i] = 'no-repeat';
        changed = true;
        return;
      }
      if (!costly(layer)) return;
      let out = args, plain = !repeating;
      if (repeating && stops) { out = stops.map(st => `${st.color ?? ''} ${fixed(st.at)}px`.trim()); plain = true; }
      const behind = translucent(layer) && i === layers.length - 1 && !['absolute', 'fixed'].includes(s.position)
        ? backdrop(boxes) : null;
      if (behind) out = out.map(a => a.replace(COLOR, c => `rgb(${over(rgba(c), behind).map(Math.round).join(', ')})`));
      const result = `${plain ? '' : 'repeating-'}${kind}-gradient(${[prelude, ...out].filter(Boolean).join(', ')})`;
      if (costly(result)) left++;
      if (result !== layer) { props['background-image'][i] = result; changed = true; }
    });
    return {props: changed ? props : null, left};
  };

  const rules = [];
  let changed = 0, left = 0, n = 0;
  for (const el of document.body.querySelectorAll('*')) {
    for (const pseudo of [null, '::before', '::after']) {
      const s = getComputedStyle(el, pseudo);
      if (!s.backgroundImage.includes('gradient(') || s.display === 'none'
          || (pseudo && ['none', 'normal'].includes(s.content))) continue;
      const result = flatten(s, chain(el, pseudo));
      left += result.left;
      if (!result.props) continue;
      if (!el.hasAttribute(MARK)) el.setAttribute(MARK, n++);
      const decls = Object.entries(result.props).map(([k, v]) => `${k}: ${v.join(', ')} !important;`).join(' ');
      // Two IDs' worth of specificity, so that the page's own !important rules give way.
      rules.push(`[${MARK}="${el.getAttribute(MARK)}"]:not(#\\0):not(#\\0)${pseudo ?? ''} { ${decls} transition: none !important; }`);
      changed++;
    }
  }
  if (rules.length) {
    const style = document.createElement('style');
    style.textContent = rules.join('\n');
    (document.head || document.documentElement).append(style);
  }
  return {changed, left};
}
