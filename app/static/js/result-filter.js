// Gerenciar > Resultados: filtro por Time/Jogador 1 e 2 (dois entry_picker em [data-result-filter]).
// Com um, só os jogos dele; com os dois, só os jogos entre eles. Esconde as linhas de resultado
// (.result-form[data-entries]) e o card da rodada (ou o título do mata-mata) sem nenhum jogo à
// mostra; no card com Ida/Volta, se só a outra volta tem jogo do filtro, gira para ela.
// A escolha fica na aba (sessionStorage, por campeonato): o Salvar recarrega a página e o
// filtro continua.
(function () {
  var box = document.querySelector('[data-result-filter]');
  if (!box) return;
  var scope = box.closest('section') || document;
  var area = scope.querySelector('[data-result-filter-list]');
  if (!area) return;
  var key = 'result-filter:' + box.dataset.resultFilter;
  var pickers = Array.prototype.map.call(box.querySelectorAll('[data-user-picker]'), function (p) {
    return { input: p.querySelector('[role=combobox]'), hidden: p.querySelector('[data-user-id]'), box: p };
  });
  var clear = box.querySelector('[data-result-filter-clear]');
  var empty = scope.querySelector('[data-result-filter-empty]');

  function chosen() {
    return pickers.map(function (p) { return p.hidden.value; }).filter(Boolean);
  }
  function visible(el) { return !el.hidden; }
  function forms(root) { return Array.prototype.slice.call(root.querySelectorAll('.result-form[data-entries]')); }

  function apply() {
    var ids = chosen(), shown = 0;
    forms(area).forEach(function (form) {
      var sides = form.dataset.entries.split(' ');
      form.hidden = !ids.every(function (id) { return sides.indexOf(id) >= 0; });
      if (!form.hidden) shown++;
    });
    // A primeira linha à mostra de cada card fica sem a borda de cima.
    area.querySelectorAll('.round-card').forEach(function (card) {
      var first = true;
      Array.prototype.forEach.call(card.children, function (row) {
        row.classList.toggle('first-shown', first && !row.hidden);
        if (!row.hidden) first = false;
      });
    });
    // Ida/Volta: o lado à mostra sem jogo do filtro gira para o outro, se ele tiver.
    if (ids.length) {
      area.querySelectorAll('.leg-box').forEach(function (legBox) {
        var flip = legBox.querySelector(':scope > .tie-flip');
        if (!flip) return;
        var back = flip.classList.contains('flipped');
        var front = flip.querySelector(':scope > .front'), rear = flip.querySelector(':scope > .back');
        var here = forms(back ? rear : front).some(visible), there = forms(back ? front : rear).some(visible);
        if (!here && there) {
          var button = legBox.querySelector('.leg-toggle button[data-leg="' + (back ? '0' : '1') + '"]');
          if (button) button.click();
        }
      });
    }
    // O card da rodada (ou do confronto) e o desempate sem nenhum jogo à mostra somem.
    area.querySelectorAll('.round-box, .manage-decider, details.round').forEach(function (el) {
      el.hidden = !!ids.length && !forms(el).some(visible);
      if (ids.length && !el.hidden && el.tagName === 'DETAILS') el.open = true;
    });
    // Mata-mata: o título da rodada some com a grade dela.
    area.querySelectorAll('.manage-ko-title').forEach(function (title) {
      var grid = title.nextElementSibling;
      title.hidden = !!ids.length && !!grid && !forms(grid).some(visible);
      if (grid) grid.hidden = title.hidden;
    });
    clear.hidden = !ids.length;
    if (empty) empty.hidden = !ids.length || shown > 0;
    try {
      var saved = pickers.map(function (p) { return { id: p.hidden.value, text: p.input.value }; });
      if (ids.length) sessionStorage.setItem(key, JSON.stringify(saved)); else sessionStorage.removeItem(key);
    } catch (e) { /* sem sessionStorage: o filtro só não volta depois do Salvar */ }
  }

  pickers.forEach(function (p) {
    p.input.addEventListener('change', apply);
    p.input.addEventListener('input', function () { if (!p.input.value.trim()) { p.hidden.value = ''; apply(); } });
  });
  clear.addEventListener('click', function () {
    pickers.forEach(function (p) { p.input.value = ''; p.hidden.value = ''; });
    apply();
    pickers[0].input.focus();
  });

  // De volta do Salvar (ou de um recarregar): o filtro de antes, se os jogadores ainda estão na lista.
  try {
    var saved = JSON.parse(sessionStorage.getItem(key) || 'null');
    if (saved) {
      saved.forEach(function (s, i) {
        var p = pickers[i];
        if (!p || !s.id || !p.box.querySelector('[role=option][data-id="' + s.id + '"]')) return;
        p.hidden.value = s.id;
        p.input.value = s.text;
      });
      if (chosen().length) {
        apply();
        // O jogo salvo (#jogo-N) pode ter ficado embaixo de um card que sumiu ou girou: volta a ele.
        var target = window.location.hash && document.getElementById(window.location.hash.slice(1));
        if (target && !target.hidden) target.scrollIntoView({ block: 'center' });
      }
    }
  } catch (e) { /* JSON velho ou sem sessionStorage */ }
})();
