// Aba Jogos do campeonato com mais de uma fase (Fase de grupos, Mata-mata...):
// um botão por fase (no padrão do Ida/Volta), sem recarregar a página e com o efeito
// de carrossel das abas (tab-slide.js). A página
// abre sempre na fase em andamento; sem JS, os links (?fase=<seq>) recarregam.
// Religa num trecho trocado sem recarregar (as abas do campeonato - tab-nav.js).
(function () {
  function init(root) { (root || document).querySelectorAll('[data-phase-tabs]').forEach(setup); }

  function setup(tabs) {
    if (tabs.dataset.phaseReady) return;
    tabs.dataset.phaseReady = '1';
    var links = tabs.querySelectorAll('[data-phase]');
    var order = Array.prototype.map.call(links, function (link) { return link.dataset.phase; });
    function show(seq) {
      var panels = Array.prototype.slice.call(document.querySelectorAll('[data-phase-panel]'));
      var old = panels.filter(function (panel) { return !panel.hidden && !panel.inert; })[0];  // (não o que ainda está saindo)
      var fresh = panels.filter(function (panel) { return panel.dataset.phasePanel === seq; })[0];
      if (!fresh || old === fresh) return;
      links.forEach(function (link) {
        var on = link.dataset.phase === seq;
        link.setAttribute('aria-selected', on ? 'true' : 'false');
        link.tabIndex = on ? 0 : -1;
      });
      panels.forEach(function (panel) { if (panel !== old) panel.hidden = panel !== fresh; });
      // Efeito de carrossel (tab-slide.js): a fase da direita entra pela direita.
      var side = old ? (order.indexOf(seq) > order.indexOf(old.dataset.phasePanel) ? 1 : -1) : 0;
      if (old && window.slideSwap) window.slideSwap(old, fresh, side, true);
      else if (old) old.hidden = true;
    }
    links.forEach(function (link, index) {
      link.addEventListener('click', function (e) { e.preventDefault(); show(link.dataset.phase); });
      link.addEventListener('keydown', function (e) {
        var step = e.key === 'ArrowRight' ? 1 : e.key === 'ArrowLeft' ? -1 : 0;
        if (!step) return;
        e.preventDefault();
        var next = links[(index + step + links.length) % links.length];
        next.focus();
        show(next.dataset.phase);
      });
    });
  }

  (window.wecampInits = window.wecampInits || []).push(init);
  init(document);
})();
