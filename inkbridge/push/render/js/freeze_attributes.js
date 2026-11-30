// The media queries in attributes, and the viewport units in style attributes (see freeze_css).
([pattern, units]) => {
  for (const el of document.querySelectorAll('style[media], link[media]'))
    if (el.media) el.media = matchMedia(el.media).matches ? 'all' : 'not all';
  const unit = new RegExp(pattern, 'gi');
  for (const el of document.querySelectorAll('[style]')) {
    const style = el.getAttribute('style');
    const fixed = style.replace(unit, (_, n, u) => `${Number(n) * units[u.toLowerCase()]}px`);
    if (fixed !== style) el.setAttribute('style', fixed);
  }
}
