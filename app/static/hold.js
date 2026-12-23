// Eugene Bus Watch: which of a section's placeholder and content is on show.
//
// A section that is loading (common.loading: st-key-hold_NAME) has its placeholder (wait_
// while the block runs, rest_ after) and its content (body_) in one place. This marks each
// section with which of them shows (data-ebw), and static/site.css hides the other:
//   wait  the block is still running: the placeholder
//   rest  the block has ended, but Streamlit is still fetching the code that draws something
//         in the content and shows a thin bar of its own for it: the placeholder again
//   show  the content (also what a section with no mark shows: if this script never runs,
//         nothing is hidden)
// It was done in the style sheet alone, with :has(). Firefox doesn't always apply such a rule
// again when the placeholder is taken out of the page, and a table whose content had arrived
// a moment before stayed hidden for good, on a page that was complete.
//
// In the page itself (app/seo_index.py), so it is there before the first section is, and sent
// by the app as well (streamlit_app.py), for a page loaded without that file.
(function () {
  if (window.ebwHold) return;
  window.ebwHold = true;
  var BAR = '[data-testid="stElementContainer"][height="auto"] > [data-testid="stSkeleton"]';
  var SVG = 'http://www.w3.org/2000/svg';

  function mark() {
    var holds = document.querySelectorAll('[class*="st-key-hold_"]');
    for (var i = 0; i < holds.length; i++) {
      var h = holds[i], state = 'show';
      if (h.querySelector(':scope > * > [class*="st-key-wait_"]')) state = 'wait';
      else if (h.querySelector(':scope > * > [class*="st-key-rest_"]') &&
               h.querySelector(':scope > * > [class*="st-key-body_"] ' + BAR)) state = 'rest';
      if (h.getAttribute('data-ebw') !== state) h.setAttribute('data-ebw', state);
    }
  }

  // Right after each change to the page and before the browser draws it, so the placeholder
  // and the content are never on screen together. (A chart redrawing itself, on every move
  // of the pointer over it, changes nothing a section's state depends on.)
  new MutationObserver(function (changes) {
    for (var i = 0; i < changes.length; i++) {
      if (changes[i].target.namespaceURI !== SVG) {
        try { mark(); } catch (_) { /* content stays visible */ }
        return;
      }
    }
  }).observe(document.documentElement, {
    childList: true, subtree: true, attributes: true, attributeFilter: ['class', 'height'],
  });
  try { mark(); } catch (_) { /* as above */ }
})();
