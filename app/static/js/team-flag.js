// Bandeira do time (/temporada/<id>/bandeira): desenha num quadro grande e reduz para os
// três tamanhos do jogo, numa folha PNG de 64 x 44 (app/team_editor/flags.py: SHEET).
(function () {
  var form = document.querySelector('[data-flag-editor]');
  if (!form) return;
  var W = 240, H = 160;
  var SIZES = { big: [0, 0, 64, 28], menu: [0, 28, 20, 16], small: [20, 28, 22, 8] };
  var PATTERNS = {
    lisa: ['Lisa', function () {}],
    horizontal: ['Três faixas deitadas', function (g, d) { g.fillStyle = d.b; g.fillRect(0, H / 3, W, H / 3); g.fillStyle = d.c; g.fillRect(0, H * 2 / 3, W, H / 3 + 1); }],
    vertical: ['Três faixas em pé', function (g, d) { g.fillStyle = d.b; g.fillRect(W / 3, 0, W / 3, H); g.fillStyle = d.c; g.fillRect(W * 2 / 3, 0, W / 3 + 1, H); }],
    metade: ['Metade e metade', function (g, d) { g.fillStyle = d.b; g.fillRect(W / 2, 0, W / 2, H); }],
    diagonal: ['Faixa diagonal', function (g, d) { shape(g, d.b, [[0, H], [W * .35, H], [W, 0], [W * .65, 0]]); }],
    cruz: ['Cruz', function (g, d) { g.fillStyle = d.b; g.fillRect(W * .4, 0, W * .2, H); g.fillRect(0, H * .36, W, H * .28); }],
    circulo: ['Círculo', function (g, d) { g.fillStyle = d.b; g.beginPath(); g.arc(W / 2, H / 2, H * .34, 0, 7); g.fill(); }],
    losango: ['Losango e círculo', function (g, d) {
      shape(g, d.b, [[W / 2, H * .06], [W * .95, H / 2], [W / 2, H * .94], [W * .05, H / 2]]);
      g.fillStyle = d.c; g.beginPath(); g.arc(W / 2, H / 2, H * .24, 0, 7); g.fill(); }],
    triangulo: ['Triângulo', function (g, d) { g.fillStyle = d.c; g.fillRect(0, H / 2, W, H / 2); shape(g, d.b, [[0, 0], [W * .5, H / 2], [0, H]]); }],
    quadros: ['Quatro quadros', function (g, d) { g.fillStyle = d.b; g.fillRect(W / 2, 0, W / 2, H / 2); g.fillRect(0, H / 2, W / 2, H / 2); }]
  };
  function shape(g, color, points) {
    g.fillStyle = color; g.beginPath();
    points.forEach(function (p) { g.lineTo(p[0], p[1]); });
    g.closePath(); g.fill();
  }
  var design = Object.assign({ pattern: 'horizontal', a: '#1d4ed8', b: '#ffffff', c: '#1d4ed8', fit: 'contain', image: '' },
    JSON.parse(form.querySelector('[data-design]').textContent) || {});
  var picture = null, sheet = document.createElement('canvas');
  sheet.width = 64; sheet.height = 44;

  function master() {
    var canvas = document.createElement('canvas'), g = canvas.getContext('2d', { willReadFrequently: true });
    canvas.width = W; canvas.height = H;
    g.fillStyle = design.a; g.fillRect(0, 0, W, H);
    (PATTERNS[design.pattern] || PATTERNS.lisa)[1](g, design);
    if (picture) {
      var cover = design.fit === 'cover', pad = cover ? 1 : .94;
      var k = Math[cover ? 'max' : 'min'](W / picture.width, H / picture.height) * pad;
      g.imageSmoothingQuality = 'high';
      g.drawImage(picture, (W - picture.width * k) / 2, (H - picture.height * k) / 2, picture.width * k, picture.height * k);
    }
    return canvas;
  }
  // Média de cada quadrinho: a redução do navegador perde os traços finos.
  function shrink(source, w, h) {
    var from = source.getContext('2d').getImageData(0, 0, W, H).data, out = new ImageData(w, h);
    for (var y = 0; y < h; y++) for (var x = 0; x < w; x++) {
      var sum = [0, 0, 0], n = 0, x1 = Math.ceil((x + 1) * W / w), y1 = Math.ceil((y + 1) * H / h);
      for (var v = Math.floor(y * H / h); v < y1; v++) for (var u = Math.floor(x * W / w); u < x1; u++) {
        var i = (v * W + u) * 4; n++;
        for (var c = 0; c < 3; c++) sum[c] += from[i + c];
      }
      var o = (y * w + x) * 4;
      for (c = 0; c < 3; c++) out.data[o + c] = Math.round(sum[c] / n);
      out.data[o + 3] = 255;
    }
    return out;
  }
  function draw() {
    var full = master(), g = sheet.getContext('2d');
    g.fillRect(0, 0, 64, 44);
    Object.keys(SIZES).forEach(function (key) {
      var box = SIZES[key], small = shrink(full, box[2], box[3]);
      g.putImageData(small, box[0], box[1]);
      form.querySelector('[data-size=' + key + ']').getContext('2d').putImageData(small, 0, 0);
    });
    form.querySelector('[data-image-clear]').hidden = !design.image;
  }
  function load(url) {
    design.image = url; picture = null;
    if (!url) { draw(); return; }
    var img = new Image();
    img.onload = function () { picture = img; draw(); };
    img.src = url;
  }
  var select = form.querySelector('[data-field=pattern]');
  Object.keys(PATTERNS).forEach(function (key) { select.add(new Option(PATTERNS[key][0], key)); });
  form.querySelectorAll('[data-field]').forEach(function (field) {
    field.value = design[field.dataset.field];
    field.addEventListener('input', function () { design[field.dataset.field] = field.value; draw(); });
  });
  form.querySelector('[data-image]').addEventListener('change', function () {
    var input = this, file = input.files[0];
    if (!file) return;
    createImageBitmap(file).then(function (bitmap) {
      var k = Math.min(1, 240 / Math.max(bitmap.width, bitmap.height)), canvas = document.createElement('canvas');
      canvas.width = Math.max(1, Math.round(bitmap.width * k)); canvas.height = Math.max(1, Math.round(bitmap.height * k));
      var g = canvas.getContext('2d'); g.imageSmoothingQuality = 'high';
      g.drawImage(bitmap, 0, 0, canvas.width, canvas.height);
      load(canvas.toDataURL('image/png'));
    }).catch(function () { input.setCustomValidity('Não foi possível abrir essa imagem.'); input.reportValidity(); input.setCustomValidity(''); });
    input.value = '';
  });
  form.querySelector('[data-image-clear]').addEventListener('click', function () { load(''); });
  form.addEventListener('submit', function (e) {
    if (form.dataset.sent) return;
    e.preventDefault();
    sheet.toBlob(function (blob) {
      var files = new DataTransfer();
      files.items.add(new File([blob], 'bandeira.png', { type: 'image/png' }));
      form.elements.bandeira.files = files.files;
      form.elements.desenho.value = JSON.stringify(design);
      form.dataset.sent = '1'; form.submit();
    }, 'image/png');
  });
  load(design.image);
})();
