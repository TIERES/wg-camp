// Gerenciar > Resultados: os filtros de [data-result-filter]. Time/Jogador 1 e 2 (dois entry_picker,
// só com mais de 2 na fase): com um, só os jogos dele; com os dois, só os jogos entre eles. "Partidas
// sem placar" (o botão [data-result-filter-open]): só os jogos sem resultado confirmado
// (.result-form[data-open="1"]), junto com os jogadores escolhidos. Esconde as linhas de resultado
// (.result-form[data-entries]) e o card da rodada (ou o título do mata-mata) sem nenhum jogo à
// mostra; no card com Ida/Volta, se só o outro lado tem jogo do filtro, gira para ele.
// A escolha fica na aba (sessionStorage, por campeonato): o Salvar placares recarrega a página e o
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
  var openButton = box.querySelector('[data-result-filter-open]');
  var clear = box.querySelector('[data-result-filter-clear]');
  var empty = scope.querySelector('[data-result-filter-empty]');

  function chosen() {
    return pickers.map(function (p) { return p.hidden.value; }).filter(Boolean);
  }
  function onlyOpen() { return !!openButton && openButton.getAttribute('aria-pressed') === 'true'; }
  function visible(el) { return !el.hidden; }
  function forms(root) { return Array.prototype.slice.call(root.querySelectorAll('.result-form[data-entries]')); }

  // Quantos jogos da fase estão sem placar, no próprio botão.
  if (openButton) {
    var count = openButton.querySelector('[data-count]');
    if (count) count.textContent = '(' + forms(area).filter(function (f) { return f.dataset.open === '1'; }).length + ')';
  }

  function apply() {
    var ids = chosen(), open = onlyOpen(), active = !!ids.length || open, shown = 0;
    forms(area).forEach(function (form) {
      var sides = form.dataset.entries.split(' ');
      form.hidden = !ids.every(function (id) { return sides.indexOf(id) >= 0; }) || (open && form.dataset.open !== '1');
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
    if (active) {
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
      el.hidden = active && !forms(el).some(visible);
      if (active && !el.hidden && el.tagName === 'DETAILS') el.open = true;
    });
    // Mata-mata: o título da rodada some com a grade dela.
    area.querySelectorAll('.manage-ko-title').forEach(function (title) {
      var grid = title.nextElementSibling;
      title.hidden = active && !!grid && !forms(grid).some(visible);
      if (grid) grid.hidden = title.hidden;
    });
    if (clear) clear.hidden = !active;
    if (empty) empty.hidden = !active || shown > 0;
    try {
      var saved = { players: pickers.map(function (p) { return { id: p.hidden.value, text: p.input.value }; }), open: open };
      if (active) sessionStorage.setItem(key, JSON.stringify(saved)); else sessionStorage.removeItem(key);
    } catch (e) { /* sem sessionStorage: o filtro só não volta depois do Salvar */ }
  }

  pickers.forEach(function (p) {
    p.input.addEventListener('change', apply);
    p.input.addEventListener('input', function () { if (!p.input.value.trim()) { p.hidden.value = ''; apply(); } });
  });
  if (openButton) openButton.addEventListener('click', function () {
    openButton.setAttribute('aria-pressed', String(!onlyOpen()));
    apply();
  });
  if (clear) clear.addEventListener('click', function () {
    pickers.forEach(function (p) { p.input.value = ''; p.hidden.value = ''; });
    if (openButton) openButton.setAttribute('aria-pressed', 'false');
    apply();
    (pickers.length ? pickers[0].input : openButton).focus();
  });

  // De volta do Salvar (ou de um recarregar): o filtro de antes, se os jogadores ainda estão na lista.
  try {
    var saved = JSON.parse(sessionStorage.getItem(key) || 'null');
    if (Array.isArray(saved)) saved = { players: saved, open: false };  // o formato de antes do "Partidas sem placar"
    if (saved) {
      (saved.players || []).forEach(function (s, i) {
        var p = pickers[i];
        if (!p || !s.id || !p.box.querySelector('[role=option][data-id="' + s.id + '"]')) return;
        p.hidden.value = s.id;
        p.input.value = s.text;
      });
      if (openButton && saved.open) openButton.setAttribute('aria-pressed', 'true');
      if (chosen().length || onlyOpen()) {
        apply();
        // O jogo do endereço (#jogo-N) pode ter ficado embaixo de um card que sumiu ou girou: volta a ele.
        var target = window.location.hash && document.getElementById(window.location.hash.slice(1));
        if (target && !target.hidden) target.scrollIntoView({ block: 'center' });
      }
    }
  } catch (e) { /* JSON velho ou sem sessionStorage */ }
})();
