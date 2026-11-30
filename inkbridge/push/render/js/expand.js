// Open <details>, reveal hidden tab panels and similar collapsed content before measuring.
() => {
  document.querySelectorAll('details').forEach(d => d.open = true);
  document.querySelectorAll('[role=tabpanel], .tab-pane, .tab-content > *').forEach(el => {
    el.hidden = false;
    el.removeAttribute('aria-hidden');
    const s = getComputedStyle(el);
    if (s.display === 'none') el.style.setProperty('display', 'block', 'important');
  });
  document.querySelectorAll('[aria-expanded=false]').forEach(el => el.setAttribute('aria-expanded', 'true'));
}
