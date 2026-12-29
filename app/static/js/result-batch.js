// Gerenciar > Resultados: os placares de todos os jogos da fase num formulário só (form[data-batch] -
// tournaments.results_batch). Marca os jogos alterados (o campo diferente do que veio da página),
// conta quantos são na barra do "Salvar placares", desfaz as alterações e avisa antes de sair da
// página com placar não salvo. Antes de enviar, o jogo com só um lado do placar preenchido é apontado
// (o servidor também recusa, mas assim nada se perde).
(function () {
  var form = document.querySelector('form[data-batch]');
  if (!form) return;
  var status = form.querySelector('[data-batch-status]');
  var undo = form.querySelector('[data-batch-undo]');
  var idle = status ? status.textContent : '';
  var sending = false;

  function rows() { return Array.prototype.slice.call(form.querySelectorAll('.result-form')); }
  // Os campos digitáveis do jogo (os pênaltis escondidos, sem empate, ficam de fora: pens.js os desliga).
  function fields(row) {
    return Array.prototype.filter.call(row.querySelectorAll('input[type=number]'), function (el) { return !el.disabled; });
  }
  function changed(row) { return fields(row).some(function (el) { return el.value !== el.defaultValue; }); }
  // Só um lado preenchido (gols, ou os pênaltis do desempate só de pênaltis).
  function incomplete(row) {
    var pair = Array.prototype.slice.call(row.querySelectorAll('.goals input[type=number]'));
    if (pair.length !== 2) return false;
    return (pair[0].value === '') !== (pair[1].value === '');
  }

  function refresh() {
    var dirty = 0;
    rows().forEach(function (row) {
      var on = changed(row);
      row.classList.toggle('dirty', on);
      if (!incomplete(row)) row.classList.remove('incomplete');
      if (on) dirty++;
    });
    if (status) status.textContent = dirty ? dirty + (dirty === 1 ? ' jogo alterado, ainda não salvo.' : ' jogos alterados, ainda não salvos.') : idle;
    if (undo) undo.hidden = !dirty;
    return dirty;
  }

  form.addEventListener('input', function (e) {
    if (e.target.matches('input[type=number]')) refresh();
  });
  if (undo) undo.addEventListener('click', function () {
    form.querySelectorAll('input[type=number]').forEach(function (el) {
      if (el.value === el.defaultValue) return;
      el.value = el.defaultValue;
      el.dispatchEvent(new Event('input', { bubbles: true }));  // pens.js mostra ou esconde os pênaltis de novo
    });
    rows().forEach(function (row) { row.classList.remove('incomplete'); });
    refresh();
  });

  form.addEventListener('submit', function (e) {
    var bad = rows().filter(function (row) { return changed(row) && incomplete(row); });
    rows().forEach(function (row) { row.classList.toggle('incomplete', bad.indexOf(row) >= 0); });
    if (bad.length) {
      e.preventDefault();
      if (status) status.textContent = bad.length === 1 ? 'Um jogo está só com um lado do placar: complete ou apague o número.'
        : bad.length + ' jogos estão só com um lado do placar: complete ou apague o número.';
      var first = bad.find(function (row) { return !row.closest('[hidden]'); });
      if (first) {
        // No lado do Ida/Volta que não está à mostra: gira o card para ele.
        var face = first.closest('.leg-face[inert]'), box = face && face.closest('.leg-box');
        var turn = box && box.querySelector('.leg-toggle button[data-leg="' + (face.classList.contains('back') ? '1' : '0') + '"]');
        if (turn) turn.click();
        first.scrollIntoView({ block: 'center' });
        var blank = Array.prototype.find.call(first.querySelectorAll('.goals input[type=number]'),
                                              function (el) { return el.value === ''; });
        if (blank) blank.focus({ preventScroll: true });
      }
      return;
    }
    sending = true;
  });

  // Placar digitado e não salvo: o navegador pergunta antes de sair (Apagar, Usar este placar, outro link...).
  window.addEventListener('beforeunload', function (e) {
    if (sending || !rows().some(changed)) return;
    e.preventDefault();
    e.returnValue = '';
  });

  // O navegador pode devolver os números digitados ao voltar para a página (cache de histórico).
  window.addEventListener('pageshow', function () { sending = false; refresh(); });
  refresh();
})();
