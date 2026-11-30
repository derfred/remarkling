// Scrolling boxes show all they hold: there is no scrolling on paper. One that scrolls sideways has its
// content shrunk to fit, rather than the whole page (see fit_scale).
() => {
  const set = (el, k, v) => el.style.setProperty(k, v, 'important');
  const open = el => {
    set(el, 'overflow', 'visible'); set(el, 'height', 'auto'); set(el, 'max-height', 'none');
  };
  for (const el of document.body.querySelectorAll('*')) {
    if (el.tagName === 'TEXTAREA' || el.tagName === 'SELECT') continue;
    const s = getComputedStyle(el), scrolls = v => v === 'auto' || v === 'scroll';
    const down = scrolls(s.overflowY) && el.scrollHeight > el.clientHeight + 1;
    const across = scrolls(s.overflowX) && el.scrollWidth > el.clientWidth + 1;
    if (!down && !across) continue;
    if (across) {
      let zoom = 1;
      for (let i = 0; i < 4 && el.scrollWidth > el.clientWidth + 1; i++) {
        zoom *= el.clientWidth / el.scrollWidth;
        set(el, 'zoom', zoom);
      }
    }
    open(el);
    // What is around it must not clip it either, nor stay as short as it was.
    for (let up = el.parentElement; down && up && up !== document.body; up = up.parentElement)
      if (getComputedStyle(up).overflowY !== 'visible') open(up);
  }
}
