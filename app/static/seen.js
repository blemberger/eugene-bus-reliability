// Eugene Bus Watch: what this browser showed, reported once per page view.
//
// Put into the page itself by app/seo_index.py, so it runs from the first moment, whether or
// not the app ever starts. For each page view (the site loaded, or a page changed inside it)
// it notes when the title was on screen, when the first section had its content and when
// all had, and sends one line to /seen (Caddyfile: answered with nothing, kept in the access
// log) when the page is complete, when it still isn't after 30 s, or when the visitor leaves
// first. It also says which sections ended up empty, which have their content in the page
// but out of sight, how many error boxes are showing and how many of the site's files failed
// to load. `make fetch-dump` lists the lines (eugene_bus_reliability/loads.py), each with the
// browser it came from. The page's address and times only: nothing about the visitor, no
// cookie.
(function () {
  if (window.ebwSeen || !window.performance || !document.querySelectorAll) return;
  window.ebwSeen = true;
  var SLOW_MS = 30000, GIVE_UP_MS = 180000, SETTLE_MS = 1500;
  var view = null, failedFiles = 0, scriptErrors = 0;

  // a page, and a route's or a stop's own page, each count as a view; a choice on a page
  // (period, direction) does not
  function address() {
    var q = new URLSearchParams(location.search);
    var p = location.pathname.replace(/\/+$/, '') || '/';
    if (q.get('route')) p += '?route=' + q.get('route');
    else if (q.get('stop')) p += '?stop=' + q.get('stop');
    return p.slice(0, 80);
  }

  function titleText() {
    var h = document.querySelector('.stApp h1');
    return h ? h.textContent : '';
  }

  function start(kind) {
    view = {
      kind: kind, page: address(), at: address(), t0: kind === 'load' ? 0 : performance.now(),
      was: kind === 'load' ? null : titleText(),  // the page being left is still on screen
      title: 0, first: 0, all: 0, steady: 0, ran: false, slow: false, sent: false,
      hidden: document.hidden ? 1 : 0,
    };
  }

  function inLayout(e) {
    return e.checkVisibility ? e.checkVisibility() : e.offsetParent !== null;
  }

  // The page's sections (common.loading: st-key-hold_<name>): how many there are, how many
  // still show their placeholder or one of Streamlit's own, the names of those that show
  // nothing at all, and of those whose content is there, taking up its room, and can't be
  // seen (what Firefox made of a section until the styles stopped relying on :has(); the
  // height alone said such a section was fine).
  function sections() {
    var out = { n: 0, waiting: 0, empty: [], hidden: [] };
    var holds = document.querySelectorAll('[class*="st-key-hold_"]');
    for (var i = 0; i < holds.length; i++) {
      var h = holds[i];
      if (!inLayout(h)) continue;
      out.n++;
      var grey = h.querySelectorAll('[data-testid="stSkeleton"],[data-testid="stSkeletonElement"]');
      var pending = false;
      for (var j = 0; j < grey.length && !pending; j++) {
        pending = inLayout(grey[j]) && grey[j].getBoundingClientRect().height > 0;
      }
      if (pending) { out.waiting++; continue; }
      var body = h.querySelector('[class*="st-key-body_"]');
      var name = (h.className.match(/st-key-hold_([\w-]+)/) || [])[1] || '?';
      if (!body || body.getBoundingClientRect().height < 4) {
        if (out.empty.length < 6) out.empty.push(name);
      } else if (window.getComputedStyle) {
        var shown = getComputedStyle(body);
        if ((shown.visibility !== 'visible' || parseFloat(shown.opacity) < 0.05) &&
            out.hidden.length < 6) out.hidden.push(name);
      }
    }
    return out;
  }

  function send(why) {
    var s = sections();
    var now = performance.now() - view.t0;
    // Streamlit's error boxes, and the line a visitor gets for a section that failed
    // (common.section_failed)
    var boxes = document.querySelectorAll('[data-testid="stException"], [class*="st-key-failed_"]').length;
    var url = '/seen?p=' + encodeURIComponent(view.page) + '&k=' + view.kind + '&r=' + why +
      '&t=' + Math.round(view.title) + '&f=' + Math.round(view.first) +
      '&a=' + Math.round(view.all || now) + '&n=' + s.n + '&w=' + s.waiting +
      '&e=' + encodeURIComponent(s.empty.join(',')) +
      '&h=' + encodeURIComponent(s.hidden.join(',')) + '&x=' + boxes +
      '&s=' + failedFiles + '&j=' + scriptErrors + '&b=' + view.hidden +
      (document.getElementById('ebw-shell') ? '&c=1' : '');
    try {
      if (navigator.sendBeacon) navigator.sendBeacon(url);
      else fetch(url, { method: 'POST', keepalive: true });
    } catch (_) { /* a report that can't be sent is dropped */ }
  }

  function look() {
    var now = performance.now() - view.t0;
    var here = address();
    if (view.at !== here) {  // another page, inside the site
      var path = here.split('?')[0];
      if (!view.sent && !view.title && path === view.at.split('?')[0] &&
          (here === path || view.at === path)) {
        // the page tidying its own address before it has drawn anything (Predictions takes
        // ?stop= out once it has read it): the same view, under the fuller of the two
        view.at = here;
        if (here !== path) view.page = here;
      } else {
        // (gone within a moment: nothing can be said about a page nobody waited for)
        if (!view.sent && now >= SETTLE_MS) { view.sent = true; send('left'); }
        start('link');
        now = 0;
      }
    }
    if (view.sent) return;
    if (document.hidden) view.hidden = 1;  // a tab in the background is drawn late: times don't count
    var cover = document.getElementById('ebw-shell');
    var app = document.querySelector('.stApp');
    var running = !app || app.getAttribute('data-test-script-state') !== 'notRunning';
    if (running) view.ran = true;
    var title = titleText();
    // The new page's title: another text than the page being left had. Two pages can have
    // the same one (Predictions, and Predictions for a stop): then, once the app has run.
    if (!view.title && !cover && title &&
        (title !== view.was || (!running && (view.ran || now > 2000)))) view.title = now;
    var s = view.title ? sections() : null;
    // (after a link, the sections of the page being left are still there at first, so the
    // first of the new page's can't be told apart: only the title and the whole page are timed)
    if (s && !view.first && view.kind === 'load' && s.n > s.waiting) view.first = now;
    if (s && !running && s.waiting === 0) {
      // complete on two looks in a row: between two parts of a page the app is idle for a moment
      if (view.steady) { view.all = view.steady; view.sent = true; send(view.slow ? 'late' : 'done'); return; }
      view.steady = now;
    } else {
      view.steady = 0;
    }
    if (!view.slow && now > SLOW_MS) { view.slow = true; send('slow'); }
    if (now > GIVE_UP_MS) view.sent = true;
  }

  window.addEventListener('error', function (ev) {
    var t = ev.target;
    if (t && t !== window && (t.src || t.href)) {
      // the site's own files only (a map tile from elsewhere that fails is not the site's)
      if (String(t.src || t.href).indexOf(location.origin + '/static/') === 0) failedFiles++;
    } else if (!/ResizeObserver/.test(String(ev.message || ''))) {  // (a harmless browser notice)
      scriptErrors++;
    }
  }, true);
  window.addEventListener('unhandledrejection', function () { scriptErrors++; });
  window.addEventListener('pagehide', function () {
    if (view && !view.sent && performance.now() - view.t0 >= SETTLE_MS) { view.sent = true; send('left'); }
  });
  start('load');
  // a link inside the site changes the address without loading anything: look at that
  // moment, while the page being left is still on screen
  ['pushState', 'replaceState'].forEach(function (m) {
    var original = history[m];
    if (typeof original !== 'function') return;
    history[m] = function () {
      var result = original.apply(this, arguments);
      try { look(); } catch (_) { /* never in the way of the link */ }
      return result;
    };
  });
  window.addEventListener('popstate', function () { try { look(); } catch (_) { /* as above */ } });
  setInterval(look, 250);
})();
