// Where the content may or must be cut, in CSS px from the top of the document (see plan_pages).
() => {
  const y = el => el.getBoundingClientRect().top + window.scrollY;
  const bottom = el => el.getBoundingClientRect().bottom + window.scrollY;
  const PAGE = new Set(['page', 'always', 'left', 'right', 'recto', 'verso']);
  const hard = [], prefer = [], avoid = [], gap = [];
  for (const el of document.body.querySelectorAll('*')) {
    const s = getComputedStyle(el);
    if (s.display === 'none' || el.getClientRects().length === 0) continue;
    if (PAGE.has(s.breakBefore) || el.dataset.break === 'page') hard.push(y(el));
    if (PAGE.has(s.breakAfter)) hard.push(bottom(el));
    if (el.dataset.break === 'prefer') prefer.push(y(el));
    if (s.breakInside === 'avoid' || s.breakInside === 'avoid-page'
        || ['IMG', 'SVG', 'CANVAS', 'VIDEO', 'FIGURE', 'TR', 'PRE'].includes(el.tagName.toUpperCase()))
      avoid.push([y(el), bottom(el)]);
  }
  // Lines of text (and form fields), less what a font leaves free above and below its letters.
  const lines = [], range = document.createRange();
  const texts = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  while (texts.nextNode()) {
    if (!texts.currentNode.data.trim()) continue;
    range.selectNodeContents(texts.currentNode);
    for (const r of range.getClientRects())
      if (r.width && r.height) lines.push([r.top + window.scrollY + r.height * 0.14, r.bottom + window.scrollY - r.height * 0.02]);
  }
  for (const el of document.body.querySelectorAll('input, button, select'))
    if (el.getClientRects().length) lines.push([y(el), bottom(el)]);
  // Gaps between blocks: the children of the body, or of the wrapper the content sits in.
  let box = document.body;
  while (box.children.length === 1 && box.firstElementChild.children.length) box = box.firstElementChild;
  const kids = Array.from(box.children).filter(el => el.getClientRects().length);
  kids.slice(1).forEach(el => gap.push(y(el)));
  const tops = sel => Array.from(document.querySelectorAll(sel)).map(y);
  // Answer areas: boxes the content names, so ink in them can be told by name (see place_areas).
  const areas = Array.from(document.querySelectorAll('[data-answer]'))
    .filter(el => el.getClientRects().length)
    .map(el => { const r = el.getBoundingClientRect();
                 return {name: el.dataset.answer, rect: [r.left + window.scrollX, y(el), r.right + window.scrollX, bottom(el)]}; });
  // How far the content reaches: not scrollHeight, which is never less than the viewport's height.
  let reach = bottom(document.body);
  for (const el of document.body.querySelectorAll('*')) if (el.getClientRects().length) reach = Math.max(reach, bottom(el));
  const height = Math.ceil(reach);
  return {height, width: document.documentElement.scrollWidth, hard, prefer, avoid, gap, lines,
          h2: tops('h2'), h3: tops('h3'), areas};
}
