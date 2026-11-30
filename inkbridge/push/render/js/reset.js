// What must hold of html and body whatever the document's own CSS says: inline, nothing overrides it. With
// anything above the body, it would not fit its page, and would be moved to the next one whole.
() => {
  const set = (el, props) => { for (const [k, v] of Object.entries(props)) el.style.setProperty(k, v, 'important'); };
  set(document.documentElement, {margin: '0', padding: '0', border: '0', position: 'static', transform: 'none', display: 'block'});
  set(document.body, {margin: '0', position: 'relative', inset: 'auto', float: 'none', transform: 'none', zoom: '1',
                      'clip-path': 'none', 'break-before': 'auto', 'break-after': 'auto'});
}
