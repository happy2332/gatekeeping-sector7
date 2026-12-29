// Usage log: report a click to /api/event (admin → Usage). Never blocks the page.
(function () {
  try {   // installed home-screen app or browser tab? (read by the server on each request)
    var sa = matchMedia('(display-mode: standalone)').matches || navigator.standalone;
    document.cookie = 'gk_sa=' + (sa ? '1' : '0') + '; path=/; max-age=31536000; samesite=lax';
  } catch (e) {}
  window.gkTrack = function (name, extra) {
    try {
      var body = JSON.stringify(Object.assign({name: name, page: location.pathname}, extra || {}));
      var blob = new Blob([body], {type: 'application/json'});
      if (!(navigator.sendBeacon && navigator.sendBeacon('/api/event', blob)))
        fetch('/api/event', {method: 'POST', body: body, headers: {'Content-Type': 'application/json'}, keepalive: true});
    } catch (e) {}
  };
  // Any element with data-t="name" reports its click (+ data-plate / data-house / data-q).
  document.addEventListener('click', function (e) {
    var el = e.target.closest && e.target.closest('[data-t]');
    if (!el) return;
    var d = el.dataset, x = {};
    ['plate', 'house', 'q', 'by', 'to'].forEach(function (k) { if (d[k]) x[k] = d[k]; });
    window.gkTrack(d.t, x);
  }, true);
})();
