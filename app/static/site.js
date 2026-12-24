// Eugene Bus Watch: the things the site does in the browser. In the page itself
// (app/seo_index.py), so it runs from the first moment, and sent by the app as well
// (streamlit_app.py), for a page loaded without that file; the guard below makes the second
// harmless.
(function () {
  if (window.ebwSite) return;
  window.ebwSite = true;
  const root = document.documentElement;

  // ---- 1. Links between the site's pages, without loading the site again ----------------
  // A plain link to another page of the site (a table row, a route or stop card, the links at
  // the foot of a page) made the browser load the whole site afresh, a second or two each
  // time. Streamlit already changes page in place when the browser's Back and Forward buttons
  // are used, so such a link is followed the same way: the address is changed and Streamlit
  // is told, as the Back button tells it.
  function app() { return document.querySelector('.stApp'); }
  function appState() {
    const a = app();
    return a ? a.getAttribute('data-test-script-state') : null;
  }
  // Without a connection to the server (it is restarting, or the visitor's network dropped
  // for a moment) Streamlit drops what it is asked, without a word.
  function connected() {
    const a = app();
    return !!a && a.getAttribute('data-test-connection-state') === 'CONNECTED';
  }

  // Told of a new address this way, Streamlit asks the server for the page with the
  // parameters it holds, if it holds any, and not with the new address's own: those of the
  // address the site was loaded at (a route's or a stop's page, a link with a period), or
  // those the server last wrote into the address (a period or a route chosen on the page).
  // From such a page the link to one route opened another, or the list. Every write goes
  // through history.pushState, as does Streamlit's own change of page (which leaves it
  // holding none), so what it holds can be read there: `held`, '' when it reads the address.
  // (The server writes a parameter only when it changes: common.address_param.)
  let held = location.search.slice(1);
  let ours = false;
  let leaving = null;  // a menu tab for another page was clicked: that page's path, and when
  const pushState = history.pushState;
  history.pushState = function (state, title, url) {
    if (!ours && url != null) {
      let to = null;
      try { to = new URL(url, location.href); } catch (_) { /* not an address: as it was */ }
      if (to) {
        held = to.search.slice(1);
        if (to.origin === location.origin && to.pathname === location.pathname) {
          // The same page with other parameters: the server wrote one. After a menu tab was
          // clicked, the new page's parameters can arrive before Streamlit has changed the
          // address to that page; it then writes them onto the page being left. That write
          // is left out (the change of page that follows carries them): made, it put the
          // new page's parameters into the old page's place in the browser's history.
          if (leaving && leaving.path !== location.pathname && Date.now() - leaving.at < 10000) return;
          // Otherwise it is a choice made on this page, and not a step in the browser's
          // history: each one was, and Back then went through them one press at a time with
          // nothing on the page changing, since Streamlit answers Back on the same page
          // with what it holds, as above.
          return history.replaceState(state, title, url);
        }
        leaving = null;  // the address has changed page
      }
    }
    return pushState.apply(this, arguments);
  };
  // The visitor's choice of period and days (common.page_filters). The server remembers it
  // for the visit, whatever the address says, so only the other parameters (which route,
  // which stop) decide whether Streamlit would ask for the right page.
  const FILTERS = ['period', 'days', 'weekday'];
  function which(query) {
    return Array.from(new URLSearchParams(query)).filter((kv) => FILTERS.indexOf(kv[0]) < 0)
      .map((kv) => kv.join('=')).sort().join('&');
  }

  // A link that was clicked shows that it was (the bar along the top: site.css) from a
  // third of a second after the click until the new page has been drawn. Streamlit's own
  // mark starts the bar only once the server has answered and worked for 0.7 s; on a busy
  // server the answer alone can take a second, with nothing to show for the click.
  let goingTimer = 0;
  function going(on) {
    clearTimeout(goingTimer);
    if (on) {
      root.setAttribute('data-ebw-going', '');
      goingTimer = setTimeout(() => going(false), 30000);
    } else root.removeAttribute('data-ebw-going');
  }

  let telling = false;  // inside go(): the change of address below is ours, not the Back button
  function go(url) {
    // the chosen period and days go along in the address, for a link that doesn't name its
    // own: they are still chosen if the page has to be loaded afresh, or is shared from there
    const now = new URLSearchParams(location.search);
    FILTERS.forEach((k) => {
      if (now.has(k) && !url.searchParams.has(k)) url.searchParams.set(k, now.get(k));
    });
    const here = location.pathname + location.search;
    const there = url.pathname + url.search;
    if (appState() === null || !connected()) { location.assign(url.href); return; }
    if (here !== there && held && which(held) !== which(url.search)) {
      // Streamlit would ask for the page with another route or stop than the link's: the
      // ordinary way, which takes a second longer and opens the right page
      location.assign(url.href);
      return;
    }
    ours = true;
    try { history.pushState({}, '', there + url.hash); } finally { ours = false; }
    if (here === there) {  // the same page: only the place on it changes
      const el = url.hash && document.getElementById(url.hash.slice(1));
      const main = document.querySelector('[data-testid="stMain"]');
      if (el) el.scrollIntoView({ block: 'start' });
      else if (main) main.scrollTo({ top: 0, behavior: 'smooth' });
      return;
    }
    // Any change of Streamlit's run state after the address changed means it took the hint.
    // Connected, it asks the server at once for any page it knows, so the link is followed
    // the ordinary way only if nothing at all has come of it after ten seconds. (It was a
    // second and a half: when the server took longer to answer, on its one busy processor,
    // the whole site was loaded again while the server was already drawing the page.)
    // (The bar stays until Streamlit has stopped working on the page: taken away when it
    // started, it left a gap before Streamlit's own mark brought the bar back.)
    let started = false;
    const seen = new MutationObserver((changes) => {
      started = true;
      if (appState() !== 'running' && changes.some((c) => c.oldValue === 'running')) going(false);
    });
    seen.observe(document.body, {
      attributes: true, attributeOldValue: true, subtree: true,
      attributeFilter: ['data-test-script-state'],
    });
    if (appState() !== 'running') going(true);  // (running, the bar is Streamlit's mark's already)
    telling = true;
    try { window.dispatchEvent(new PopStateEvent('popstate', { state: {} })); } finally { telling = false; }
    if (!url.hash) {
      const main = document.querySelector('[data-testid="stMain"]');
      if (main) main.scrollTo(0, 0);
    }
    setTimeout(() => {
      if (!started && appState() !== 'running' && location.pathname + location.search === there) {
        location.assign(url.href);
      }
    }, 10000);
    setTimeout(() => seen.disconnect(), 30000);
  }

  // The browser's own Back and Forward. Streamlit answers these, too, with the parameters it
  // holds: back from the list of routes to the Overview with a route chosen, it drew the
  // Overview without the route. When what it holds names another route or stop than the
  // address now shown, the page is loaded afresh instead. (This runs before Streamlit's own
  // answer: this script is in the page before Streamlit starts.)
  window.addEventListener('popstate', (e) => {
    if (telling || appState() === null) return;
    if (held && which(held) !== which(location.search)) {
      e.stopImmediatePropagation();
      location.reload();
    }
  }, true);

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
      // Streamlit follows its own menu links. One it gets wrong: the tab of the page one is
      // on, clicked while one stop's or one route's view of that page is open (a stop's
      // report card, the predictions for one route), does nothing, since it is already that
      // page. Go to the page as the tab opens it from anywhere else.
      if (url.pathname === location.pathname && which(location.search)) {
        e.preventDefault();
        e.stopPropagation();
        const plain = new URL(location.href);
        plain.search = '';
        plain.hash = '';
        go(plain);
      } else if (url.pathname !== location.pathname) {
        leaving = { path: url.pathname, at: Date.now() };  // Streamlit changes page itself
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

  // ---- 3. The connection to the server --------------------------------------------------
  // When the server is away (restarting after an update, or the visitor's network dropped),
  // Streamlit covers the page with a box saying "Connection error: Connection failed with
  // status 502", and reconnects by itself when it can. The page is still there to read, so
  // after a few seconds without a connection the site says so in a line at the foot of the
  // window instead (site.css, [data-ebw-offline]), until the connection is back.
  //
  // When the connection is back, the server may not know this visit any more: it restarted,
  // or the visitor was away for over two minutes (a phone in a pocket; Streamlit keeps a
  // visit that long). Streamlit then leaves the page as it was, with its sections dead: a
  // route or a period chosen in one does nothing, and the live parts no longer update, with
  // nothing to show for it. So the page is asked for again, in place, the way a link to it
  // would be followed; if Streamlit doesn't take that up (it doesn't on an address with a
  // place on the page in it), the page is loaded afresh.
  function again() {
    let started = appState() === 'running';
    const seen = new MutationObserver(() => { started = true; });
    seen.observe(document.body, {
      attributes: true, subtree: true, attributeFilter: ['data-test-script-state'],
    });
    telling = true;
    try { window.dispatchEvent(new PopStateEvent('popstate', { state: {} })); } finally { telling = false; }
    setTimeout(() => {
      seen.disconnect();
      if (!started && connected()) location.reload();
    }, 4000);
  }
  let wasConnected = false, lostAt = 0;
  function watch() {
    if (!app()) return;
    if (connected()) {
      const back = wasConnected && lostAt;
      wasConnected = true;
      lostAt = 0;
      root.removeAttribute('data-ebw-offline');
      if (back) again();
    } else if (wasConnected) {
      if (!lostAt) lostAt = Date.now();
      else if (Date.now() - lostAt > 2500) root.setAttribute('data-ebw-offline', '');
    }
  }
  // (at each change of the connection's state as well: in a tab in the background the
  // browser runs timers as seldom as once a minute, and a loss could pass unseen)
  new MutationObserver(watch).observe(root, {
    attributes: true, subtree: true, attributeFilter: ['data-test-connection-state'],
  });
  setInterval(watch, 500);
})();
