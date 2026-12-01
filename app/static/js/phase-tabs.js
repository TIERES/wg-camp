// Aba Jogos do campeonato com mais de uma fase (Fase de grupos, Mata-mata...):
// uma aba por fase, sem recarregar a página. ?fase=<seq> no endereço guarda a
// escolha (o servidor abre nela - tournaments.show); sem JS, os links recarregam.
(function () {
  var tabs = document.querySelector('[data-phase-tabs]');
  if (!tabs) return;
  var links = tabs.querySelectorAll('[data-phase]');
  function show(seq) {
    links.forEach(function (link) {
      var on = link.dataset.phase === seq;
      link.setAttribute('aria-selected', on ? 'true' : 'false');
      link.tabIndex = on ? 0 : -1;
    });
    document.querySelectorAll('[data-phase-panel]').forEach(function (panel) {
      panel.hidden = panel.dataset.phasePanel !== seq;
    });
    var url = new URL(window.location.href);
    url.searchParams.set('fase', seq);
    window.history.replaceState(null, '', url);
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
})();
