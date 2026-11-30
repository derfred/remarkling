// Whether the document is dark, before print.css makes its background white.
() => [document.body, document.documentElement].some(el => {
  const [r, g, b, a = 1] = (getComputedStyle(el).backgroundColor.match(/[\d.]+/g) || []).map(Number);
  return a > 0.5 && 0.2126 * r + 0.7152 * g + 0.0722 * b < 90;
})
