// One box of a size that does not depend on what is in it is never divided between pages. Left to divide it,
// the browser keeps lines, rows and boxes whole by its own rules: what is on the edge of a window would go
// to the page after it, which is not printed.
h => {
  document.body.style.setProperty('height', `${h}px`, 'important');
  document.body.style.setProperty('contain', 'size', 'important');
}
