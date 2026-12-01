// Convite para a partida (templates/tournaments/_messages.html): o contador da
// mensagem, o botão só libera com o mínimo de caracteres (sem contar os espaços
// das pontas) e o "Até" não fica antes do "De". E o filtro por jogador da
// Central de mensagens ([data-talk-filter], só para o organizador).
(function () {
  document.querySelectorAll('.talk-form').forEach(function (form) {
    var text = form.querySelector('[data-talk-text]'), count = form.querySelector('[data-talk-count]');
    var submit = form.querySelector('[data-talk-submit]');
    var from = form.querySelector('[data-date-from]'), to = form.querySelector('[data-date-to]');
    if (text) {
      var min = +(text.getAttribute('minlength') || 0), max = +text.getAttribute('maxlength');
      var update = function () {
        var size = text.value.trim().length;
        if (count) { count.textContent = text.value.length + '/' + max; count.classList.toggle('short', size < min); }
        if (submit) submit.disabled = size < min;
      };
      text.addEventListener('input', update);
      update();
    }
    if (from && to) {
      var first = to.getAttribute('min');
      from.addEventListener('change', function () {
        to.min = from.value || first;
        if (to.value && from.value && to.value < from.value) to.value = from.value;
      });
    }
  });

  var box = document.querySelector('[data-talk-filter]');
  if (!box) return;
  var input = box.querySelector('[role=combobox]'), hidden = box.querySelector('[data-user-id]');
  var clear = box.querySelector('[data-talk-filter-clear]'), empty = document.querySelector('[data-talk-filter-empty]');
  function apply() {
    var id = hidden.value, shown = 0;
    document.querySelectorAll('.talk-thread[data-entries]').forEach(function (th) {
      th.hidden = !!id && th.dataset.entries.split(' ').indexOf(id) < 0;
      if (!th.hidden) shown++;
    });
    clear.hidden = !id;
    if (empty) empty.hidden = !id || shown > 0;
  }
  input.addEventListener('change', apply);
  input.addEventListener('input', function () { if (!input.value.trim()) { hidden.value = ''; apply(); } });
  clear.addEventListener('click', function () { input.value = ''; hidden.value = ''; apply(); input.focus(); });
})();
