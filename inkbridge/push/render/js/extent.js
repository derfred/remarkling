// How far the content reaches, in px.
() => {
  // Not scrollHeight, which is never less than the viewport's height.
  const bottom = el => el.getBoundingClientRect().bottom + window.scrollY;
  let reach = bottom(document.body);
  for (const el of document.body.querySelectorAll('*')) if (el.getClientRects().length) reach = Math.max(reach, bottom(el));
  return {height: Math.ceil(reach), width: document.documentElement.scrollWidth};
}
