// "Cadastrar meu time" do seletor do time do amistoso (templates/tournaments/_team_picker.html):
// o botão [data-team-create="<id do campo>"] abre a janela #team-create; o envio vai por fetch
// para tournaments.friendly_team_new e o time devolvido (o novo ou, com o mesmo nome, o que já
// existe) entra na lista do seletor que abriu a janela, já escolhido (box.pickerAdd, user-picker.js).
(function () {
  var dialog = document.getElementById('team-create');
  if (!dialog) return;
  var form = dialog.querySelector('[data-team-create-form]');
  var error = dialog.querySelector('[data-team-create-error]');
  var preview = document.getElementById('team-create-preview');
  var target = null;

  function showError(text) { error.textContent = text; error.hidden = !text; }

  document.addEventListener('click', function (e) {
    var button = e.target.closest('[data-team-create]');
    if (!button) return;
    var field = document.getElementById(button.dataset.teamCreate);
    target = field && field.closest('[data-user-picker]');
    form.reset();
    preview.hidden = true;
    preview.removeAttribute('src');
    showError('');
    // O que foi digitado no campo (e não achado) já vem como nome.
    if (field && field.value.trim()) form.elements.name.value = field.value.trim();
    dialog.showModal();
    form.elements.name.focus();
  });
  dialog.querySelector('[data-team-create-cancel]').addEventListener('click', function () { dialog.close(); });
  dialog.addEventListener('click', function (e) { if (e.target === dialog) dialog.close(); });

  form.addEventListener('submit', function (e) {
    e.preventDefault();
    var submit = form.querySelector('button:not([type=button])');
    submit.disabled = true;
    showError('');
    fetch(form.action, { method: 'POST', body: new FormData(form), credentials: 'same-origin',
                         headers: { 'Accept': 'application/json' } })
      .then(function (response) {
        return response.json().catch(function () { return { error: 'Não deu para cadastrar o time agora. Tente de novo.' }; });
      })
      .then(function (team) {
        submit.disabled = false;
        if (team.error) { showError(team.error); return; }
        if (target && target.pickerAdd) {
          var option = document.createElement('li'), img = document.createElement('img'), name = document.createElement('span');
          var field = target.querySelector('[role=combobox]');
          option.setAttribute('role', 'option');
          option.setAttribute('aria-selected', 'false');
          option.id = field.id + '-op-' + team.id;
          option.dataset.id = team.id;
          option.dataset.nick = team.name;
          img.className = 'crest'; img.src = team.image; img.alt = '';
          name.className = 'user-option-name'; name.textContent = team.name;
          option.append(img, name);
          target.pickerAdd(option);
        }
        dialog.close();
      })
      .catch(function () {
        submit.disabled = false;
        showError('Não deu para cadastrar o time agora. Tente de novo.');
      });
  });
})();
