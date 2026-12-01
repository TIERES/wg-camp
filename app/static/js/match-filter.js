// Aba Jogos do campeonato: um filtro por jogador ou time em cada fase (entry_picker,
// [data-match-filter] dentro de [data-match-filter-scope], embaixo do título da fase).
// Mostra só as linhas de jogo (.match-line[data-entries]) da inscrição escolhida e some
// o card da rodada sem nenhum jogo dela. O parâmetro do endereço é o nome do campo
// (?jogador= com uma fase só, ?jogador-<seq>= em cada fase) e guarda a escolha.
// Religa num trecho trocado sem recarregar (as abas do campeonato - tab-nav.js).
(function () {
  function init(root) { (root || document).querySelectorAll('[data-match-filter]').forEach(setup); }
  function setup(box) {
    if (box.dataset.filterReady) return;
    box.dataset.filterReady = '1';
    var scope = box.closest('[data-match-filter-scope]') || document;
    var area = scope.querySelector('[data-match-filter-list]');
    if (!area) return;
    var input = box.querySelector('[role=combobox]'), hidden = box.querySelector('[data-user-id]');
    var clear = box.querySelector('[data-match-filter-clear]');
    var empty = scope.querySelector('[data-match-filter-empty]');

    function apply() {
      var id = hidden.value, shown = 0;
      area.querySelectorAll('.match-line[data-entries]').forEach(function (line) {
        var row = line.closest('.match-line-live') || line;
        row.hidden = !!id && line.dataset.entries.split(' ').indexOf(id) < 0;
        if (!row.hidden) shown++;
      });
      // A primeira linha à mostra de cada card fica sem a borda de cima.
      area.querySelectorAll('.round-card').forEach(function (card) {
        var first = true;
        Array.prototype.forEach.call(card.children, function (row) {
          row.classList.toggle('first-shown', first && !row.hidden);
          if (!row.hidden) first = false;
        });
      });
      area.querySelectorAll('.round-legs').forEach(function (rnd) {
        var any = Array.prototype.some.call(rnd.querySelectorAll('.match-line[data-entries]'), function (line) {
          return !(line.closest('.match-line-live') || line).hidden;
        });
        rnd.hidden = !!id && !any;
      });
      clear.hidden = !id;
      if (empty) empty.hidden = !id || shown > 0;
      var url = new URL(window.location.href);
      if (id) url.searchParams.set(hidden.name, id); else url.searchParams.delete(hidden.name);
      url.searchParams.delete(hidden.name === 'jogador' ? '' : 'jogador');  // o ?jogador= geral já foi aplicado
      window.history.replaceState(null, '', url);
    }

    input.addEventListener('change', apply);
    input.addEventListener('input', function () { if (!input.value.trim()) { hidden.value = ''; apply(); } });
    clear.addEventListener('click', function () { input.value = ''; hidden.value = ''; apply(); input.focus(); });
    if (hidden.value) apply();
  }
  (window.wecampInits = window.wecampInits || []).push(init);
  init(document);
})();
