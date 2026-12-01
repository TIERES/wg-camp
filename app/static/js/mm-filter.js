// Meus jogos, Esperando você: filtro por adversário (entry_picker com o nick ou o time -
// tournaments._waiting_people) e por status (a cor do card), sem recarregar. Cada card
// diz quem está nele (data-people: nicks em minúsculas, separados por |) e o status (data-kind).
(function () {
  var box = document.querySelector('[data-mm-filter]');
  if (!box) return;
  var input = box.querySelector('[role=combobox]'), hidden = box.querySelector('[data-user-id]');
  var status = box.querySelector('[data-mm-status]'), clear = box.querySelector('[data-mm-filter-clear]');
  var empty = document.querySelector('[data-mm-filter-empty]');
  var cards = document.querySelectorAll('#esperando .my-match[data-kind]');
  function apply() {
    var who = hidden.value, kind = status.value, shown = 0;
    cards.forEach(function (card) {
      var ok = (!who || (card.dataset.people || '').split('|').indexOf(who) >= 0) && (!kind || card.dataset.kind === kind);
      card.hidden = !ok;
      if (ok) shown++;
    });
    clear.hidden = !who && !kind;
    if (empty) empty.hidden = shown > 0;
  }
  input.addEventListener('change', apply);
  input.addEventListener('input', function () { if (!input.value.trim()) { hidden.value = ''; apply(); } });
  status.addEventListener('change', apply);
  clear.addEventListener('click', function () { input.value = ''; hidden.value = ''; status.value = ''; apply(); input.focus(); });
})();
