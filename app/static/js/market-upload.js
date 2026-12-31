// Envio da ISO de mercado (Minhas temporadas) em partes: cada uma é uma requisição curta, e uma queda
// da conexão continua de onde parou - o site responde quantos bytes já tem (team_editor/market.py).
(function () {
  var form = document.getElementById('enviar-iso');
  if (!form) return;
  var box = form.querySelector('.upload-progress'), bar = box.querySelector('progress'), text = box.querySelector('span');
  var button = form.querySelector('button'), RETRIES = 6;

  function send(url, fields) {
    var data = new FormData();
    data.append('csrf_token', form.elements.csrf_token.value);
    Object.keys(fields).forEach(function (key) { data.append(key, fields[key]); });
    return fetch(url, { method: 'POST', body: data }).then(function (response) {
      if (!response.ok || response.redirected) throw new Error('HTTP ' + response.status);
      return response.json();
    }).then(function (answer) {
      if (answer.error) throw Object.assign(new Error(answer.error), { final: true });
      return answer;
    });
  }

  function upload(key, file, position, failures) {
    bar.value = position * 100 / file.size;
    text.textContent = 'Enviando a ISO... ' + Math.floor(position * 100 / file.size) + '%. Deixe esta página aberta.';
    if (position >= file.size) { delete document.body.dataset.uploading; location.reload(); return null; }
    return send(form.dataset.part.replace('KEY', key), { pos: position, parte: file.slice(position, position + Number(form.dataset.size)) })
      .then(function (answer) { return upload(key, file, answer.received, 0); }, function (error) {
        if (error.final || failures >= RETRIES) throw error;
        text.textContent = 'A conexão falhou. Tentando de novo...';
        return new Promise(function (done) { setTimeout(done, 3000 * (failures + 1)); })
          .then(function () { return upload(key, file, position, failures + 1); });
      });
  }

  form.addEventListener('submit', function (event) {
    event.preventDefault();
    var file = form.elements.iso.files[0];
    button.disabled = true; box.hidden = false; document.body.dataset.uploading = '1';
    send(form.dataset.start, { nome: form.elements.nome.value, lendas: form.elements.lendas.checked ? 1 : 0, arquivo: file.name, tamanho: file.size })
      .then(function (answer) { return upload(answer.key, file, answer.received, 0); })
      .catch(function (error) {
        button.disabled = false; box.hidden = true; delete document.body.dataset.uploading;
        window.toast(error.final ? error.message : 'O envio parou. Escolha o mesmo arquivo e envie de novo: ele continua de onde parou.', 'error');
      });
  });
  window.addEventListener('beforeunload', function (event) { if (document.body.dataset.uploading) event.preventDefault(); });
})();
