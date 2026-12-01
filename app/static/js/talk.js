// Convite para a partida (templates/tournaments/_messages.html): o contador da
// mensagem, o botão só libera com o mínimo de caracteres (sem contar os espaços
// das pontas) e o "Até" não fica antes do "De". E os filtros da Central de
// mensagens ([data-talk-filter]: jogador ou time e situação).
// Religa num trecho trocado sem recarregar (a aba Mensagens - tab-nav.js).
(function () {
  function init(root) {
    root = root || document;
    root.querySelectorAll('.talk-form').forEach(setupForm);
    root.querySelectorAll('[data-talk-filter]').forEach(setupFilter);
  }
  function setupForm(form) {
    if (form.dataset.talkReady) return;
    form.dataset.talkReady = '1';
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
  }

  // Central de mensagens: o jogador ou time (entry_picker) e a situação da conversa
  // (data-status: me = aguardando quem vê, other = aguardando o outro, ok = combinado).
  function setupFilter(box) {
    if (box.dataset.talkReady) return;
    box.dataset.talkReady = '1';
    var input = box.querySelector('[role=combobox]'), hidden = box.querySelector('[data-user-id]');
    var status = box.querySelector('[data-talk-status]'), clear = box.querySelector('[data-talk-filter-clear]');
    var empty = document.querySelector('[data-talk-filter-empty]');
    function apply() {
      var id = hidden.value, kind = status ? status.value : '', shown = 0;
      document.querySelectorAll('.talk-thread[data-entries]').forEach(function (th) {
        th.hidden = (!!id && th.dataset.entries.split(' ').indexOf(id) < 0) || (!!kind && th.dataset.status !== kind);
        if (!th.hidden) shown++;
      });
      clear.hidden = !id && !kind;
      if (empty) empty.hidden = (!id && !kind) || shown > 0;
    }
    input.addEventListener('change', apply);
    input.addEventListener('input', function () { if (!input.value.trim()) { hidden.value = ''; apply(); } });
    if (status) status.addEventListener('change', apply);
    clear.addEventListener('click', function () {
      input.value = ''; hidden.value = ''; if (status) status.value = ''; apply(); input.focus();
    });
  }

  (window.wecampInits = window.wecampInits || []).push(init);
  init(document);
})();
