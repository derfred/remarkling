// Shift the content up and clip it to a window of it.
([start, end, height]) => {
  const html = document.documentElement.style;
  html.setProperty('height', `${end - start}px`, 'important');
  html.setProperty('overflow', 'hidden', 'important');
  // The page is up to a pixel taller than the window: without the clip, the tips of
  // the next line are on it.
  document.body.style.setProperty(
    'clip-path', `inset(${start}px -100000px ${height - end}px -100000px)`, 'important');
  document.body.style.setProperty('margin-top', `${-start}px`, 'important');
}
