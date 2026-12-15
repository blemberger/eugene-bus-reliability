// Eugene Bus Watch: the two things the site does in the browser, loaded once by
// streamlit_app.py (the guard below makes loading it again harmless).
(function () {
  if (window.ebwSite) return;
  window.ebwSite = true;

  // ---- 1. Links between the site's pages, without loading the site again ----------------
  // A plain link to another page of the site (a table row, a route or stop card, the links at
  // the foot of a page) made the browser load the whole site afresh, a second or two each
  // time. Streamlit already changes page in place when the browser's Back and Forward buttons
  // are used, so such a link is followed the same way: the address is changed and Streamlit
  // is told, as the Back button tells it. If Streamlit doesn't start drawing the new page,
  // the link is followed the ordinary way.
  function appState() {
    const app = document.querySelector('.stApp');
    return app ? app.getAttribute('data-test-script-state') : null;
  }

  function go(url) {
    const here = location.pathname + location.search;
    const there = url.pathname + url.search;
    if (appState() === null) { location.assign(url.href); return; }
    history.pushState({}, '', there + url.hash);
    if (here === there) {  // the same page: only the place on it changes
      const el = url.hash && document.getElementById(url.hash.slice(1));
      const main = document.querySelector('[data-testid="stMain"]');
      if (el) el.scrollIntoView({ block: 'start' });
      else if (main) main.scrollTo({ top: 0, behavior: 'smooth' });
      return;
    }
    // any change of Streamlit's run state after the address changed means it took the hint
    let started = false;
    const seen = new MutationObserver(() => { started = true; });
    seen.observe(document.body, {
      attributes: true, subtree: true, attributeFilter: ['data-test-script-state'],
    });
    window.dispatchEvent(new PopStateEvent('popstate', { state: {} }));
    if (!url.hash) {
      const main = document.querySelector('[data-testid="stMain"]');
      if (main) main.scrollTo(0, 0);
    }
    setTimeout(() => {
      seen.disconnect();
      if (!started && appState() !== 'running') location.assign(url.href);
    }, 1500);
  }

  document.addEventListener('click', (e) => {
    if (e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
    const a = e.target.closest && e.target.closest('a[href]');
    if (!a) return;
    const url = new URL(a.href, location.href);
    if (url.origin !== location.origin) return;
    // the plain report pages are files of their own, not pages of this app
    if (/^\/(reports|sitemap\.xml|robots\.txt)/.test(url.pathname)) return;
    const logo = a.matches('[data-testid="stLogoLink"]');
    const tab = a.matches('[data-testid="stTopNavLink"], [data-testid="stSidebarNavLink"]');
    if (tab) {
      // Streamlit follows its own menu links. One it gets wrong: the Stops tab, clicked while
      // a stop's report card is open, does nothing (it is already the Stops page); go to the
      // list of every stop, as it does from any other page.
      if (url.pathname === location.pathname && new URLSearchParams(location.search).has('stop')) {
        e.preventDefault();
        e.stopPropagation();
        const list = new URL(location.href);
        list.search = '';
        list.hash = '';
        go(list);
      }
      return;
    }
    // a link meant for a new tab stays one; the exception is the site's name in the header,
    // which Streamlit opens in a new tab on the home page
    if (a.target && a.target !== '_self' && !logo) return;
    if (a.hasAttribute('download')) return;
    e.preventDefault();
    e.stopPropagation();
    go(url);
  }, true);

  // ---- 2. The countdown to LTD's next update --------------------------------------------
  // The server writes the line once per update, with the times in its data- attributes
  // (common.live_status_line); this keeps it counting, so the page doesn't ask the server for
  // a new line every second. The server's clock is the reference: data-now is the server's
  // time when the line was written, which gives how far this browser's clock is off.
  const skew = new WeakMap();
  function tick() {
    document.querySelectorAll('.ebw-live[data-at]').forEach((el) => {
      const at = Number(el.dataset.at), due = Number(el.dataset.due), written = Number(el.dataset.now);
      if (!at || !due || !written) return;
      const key = el.dataset.now;
      let s = skew.get(el);
      if (!s || s.key !== key) { s = { key, off: Date.now() - written }; skew.set(el, s); }
      const now = Date.now() - s.off;
      const left = Math.floor((due - now) / 1000);
      const head = el.querySelector('.ebw-live-h');
      let text, colour = '#1f5f9e';
      if (left > 0) text = 'Next update in ' + left + ' s';
      else if (left > -60) text = 'Updating…';
      else { text = 'No new data from LTD for ' + Math.floor((now - at) / 60000) + ' min'; colour = '#b35c00'; }
      if (head && head.textContent !== text) head.textContent = text;
      el.style.setProperty('--c', colour);
      const done = Math.max(0, Math.min(100, (100 * (now - at)) / (due - at)));
      el.style.setProperty('--done', done.toFixed(1) + '%');
    });
  }
  setInterval(tick, 500);
})();
