// Elenco (/temporada/<id>/elenco): filtro pelo nome (enquanto se digita), pela posição e só quem está à venda. Grupo sem ninguém some.
(function () {
  var input = document.querySelector('[data-find] input'), place = document.querySelector('[data-find] select'), state = document.querySelector('[data-state]'), none = document.querySelector('[data-none]');
  if (!input) return;
  // Como catalog.normal: sem acento, só letras e números.
  function plain(s) { return s.normalize('NFKD').replace(/[^\x00-\x7f]/g, '').toLowerCase().replace(/[^a-z0-9]/g, ''); }
  function filter() {
    var text = plain(input.value), any = false;
    document.querySelectorAll('[data-group]').forEach(function (group) {
      var found = 0;
      group.querySelectorAll('.te-player').forEach(function (card) {
        card.hidden = card.dataset.name.indexOf(text) < 0 || (place.value !== '' && card.dataset.position !== place.value) || (state.value !== '' && !('listed' in card.dataset));
        if (!card.hidden) found++;
      });
      group.hidden = !found;
      group.querySelector('h2 .badge').textContent = found;
      any = any || found > 0;
      if (found) group.querySelector('[data-carousel]').dispatchEvent(new Event('carousel:refresh'));
    });
    none.hidden = any;
  }
  input.addEventListener('input', filter);
  place.addEventListener('change', filter);
  state.addEventListener('change', filter);
  if (input.value || place.value || state.value) filter();     // o navegador pode devolver o texto ao voltar para a página
})();
