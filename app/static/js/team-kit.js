// Uniformes do time (/temporada/<id>/uniformes) e as camisas dos cards (/temporada).
// Os três modos terminam no mesmo lugar: a camisa aberta, um PNG de 128 x 256 com os pontos
// na posição em que o jogo os lê. O mapa (app/team_editor/kit.py: browser_map) diz, para cada
// ponto, a parte, quanto ele escurece o tecido, a coluna da estampa e a cor original.
(function () {
  var W = 128, H = 256, ZOOM = 4;
  var KEPT = 0, SHIRT = 1, COLLAR = 2, SHORTS = 3, SLEEVE = 4, SOCKS = 5, KEEPER = 6, KEEPER_COLLAR = 7, NUMBER = 8, EMPTY = 9,
    KEEPER_SHORTS = 10, KEEPER_SLEEVE = 11, KEEPER_SOCKS = 12, GLOVES = 13, BAND = 14, KEEPER_BAND = 15;
  var GUIDE = [[SHIRT, 'Camisa', '#ef4444'], [COLLAR, 'Gola', '#f59e0b'], [SLEEVE, 'Mangas', '#3b82f6'], [SHORTS, 'Calção', '#22c55e'],
    [SOCKS, 'Meião', '#a855f7'], [KEEPER, 'Camisa do goleiro', '#14b8a6'], [KEEPER_COLLAR, 'Gola do goleiro', '#0f766e'], [KEEPER_SLEEVE, 'Mangas do goleiro', '#67e8f9'],
    [KEEPER_SHORTS, 'Calção do goleiro', '#bef264'], [KEEPER_SOCKS, 'Meião do goleiro', '#f9a8d4'], [GLOVES, 'Luvas', '#fdba74'], [KEPT, 'Não muda', '#4b5563']];
  // A peça do goleiro e a peça dos jogadores que é feita do mesmo jeito.
  var KEEPER_AS = {};
  [[KEEPER, SHIRT], [KEEPER_COLLAR, COLLAR], [KEEPER_SHORTS, SHORTS], [KEEPER_SLEEVE, SLEEVE], [KEEPER_SOCKS, SOCKS], [GLOVES, GLOVES]].forEach(function (row) { KEEPER_AS[row[0]] = row[1]; });
  // u: -16 a 15 (0 = meio da camisa); y: 0 a 29. Verdadeiro = segunda cor.
  var PATTERNS = {
    lisa: ['Lisa', function () { return false; }],
    listras: ['Listras em pé', function (u) { return Math.floor((u + 18) / 4) % 2 === 0; }],
    horizontal: ['Listras deitadas', function (u, y) { return Math.floor(y / 5) % 2 === 1; }],
    metade: ['Metade e metade', function (u) { return u < 0; }],
    faixa: ['Faixa no meio', function (u) { return u >= -4 && u < 4; }],
    peito: ['Faixa no peito', function (u, y) { return y >= 11 && y < 18; }],
    diagonal: ['Faixa diagonal', function (u, y) { return Math.abs(u - (14 - y)) < 4; }],
    xadrez: ['Xadrez', function (u, y) { return (Math.floor((u + 16) / 6) + Math.floor(y / 6)) % 2 === 0; }],
    laterais: ['Laterais', function (u) { return Math.abs(u) > 10; }]
  };
  // Os algarismos da textura: dez de 6 x 12 pontos, em x 64, y 68. Cada um são 72 bits, linha por linha.
  // As fontes Padrão, Redonda, Recortada e Moderna são as do jogo. As chaves são as de kit_ai.py (FONTS).
  var DIGITS = { x: 64, y: 68, w: 6, h: 12 }, FONTS = {
    padrao: ['Padrão', '7bfcf3cf3cf3cf3fde 71c30c30c30c30c30c 7bfcf30c739ce30fff fffcc31ce3830f3fde 30c618db6db6fff186 fffc30fbfcc30f3fde 7bfcf3c3eff3cf3fde fff0c30c738c618618 7bfcf3cde7b3cf3fde 7bfcf3cff7c30f3fde'],
    quadrada: ['Quadrada', 'fffcf3cf3cf3cf3fff f3c30c30c30c30cfff fff0c30ffff0c30fff fff0c30df7c30c3fff cf3cf3cfffc30c30c3 fffc30c3ffc30c3fff fffc30c3fff3cf3fff fff0c30c30c30c30c3 fffcf3cffff3cf3fff fffcf3cfffc30c3fff'],
    redonda: ['Redonda', '7b3cf3cf3cf3cf3cde 31c30c30c30c30c31e 7b7dc71c718c619fef 7b3edb0c60c36fbcde 08218639e5a6fc6186 75f79040e0c36fbcde 3996fbe3eefbedb6ce f7ffe108638e79c708 7b3cf3cdecf3cf3cde 7b3cf3cf37c36fbc9e'],
    recortada: ['Recortada', '7df6db4d3cf6db6fbe 08638e18618c30c30c 7df0c30cf7b8c30fbe 7df0c30df7c6186fbe 0c738e69acfff8c30c 7dfc30c3ffc30c3ffe 7df618e3fff3cf3ffe 7df0c30c618c30c618 7df6db4dfff2db6fbe 7ffcf3cfffc7186fbe'],
    moderna: ['Moderna', '7bfcf3cf3cf3cf3fde 61c30c30c30c30c30c 7bfcc318630c618fff 79f0c30de7c30c37de 18630c61b6dbfff0c3 fffc30fbf0c3cf3fde 7bfcf3c3eff3cf3fde fffcc30c618c30c618 7bfcf3cffff3cf3fde 7bfcf3cff7c3cf3fde'],
    universitaria: ['Universitária', '7bfcf3cf3cf3cf3fde 31cf0c30c30c30cfff 7bfcc318c630c33fff fffcc638f0c3cf3fde 18e796db6dbffc63cf fffc30fbf0c3cf3fde 7bfcf3c3eff3cf3fde fffcc318630c618618 7bfcf3cde7b3cf3fde 7bfcf3cff7c30f3fde'],
    fina: ['Fina', '7a186186186186185e 10c50410410410411f 7a184104210842083f 7a104104e04104185e 08618a2924a2fc2082 fe0820fa104104185e 7a182083e86186185e fc1042084104208208 7a186185e86186185e 7a18618617c104185e']
  };
  // Faixa de capitão: 5 linhas (v) em volta do braço, nas três mangas de capitão da folha. u: 0 = começo da letra C. Verdadeiro = cor do detalhe.
  var BAND_ROWS = { 148: 50, 191: 42, 205: 50 };      // a primeira linha: a coluna em que a letra começa
  function letter(u, v) { return v === 2 ? u === 0 : (v === 1 || v === 3) && u >= 0 && u < 4; }
  function hem(u, v) { return v === 0 || v === 4; }
  var BANDS = {
    letra: ['Com a letra C', letter],
    lisa: ['Lisa', function () { return false; }],
    bordas: ['Com bordas', hem],
    bordas_letra: ['Com bordas e a letra C', function (u, v) { return hem(u, v) || letter(u, v); }],
    listra: ['Listra no meio', function (u, v) { return v === 2; }],
    listras: ['Listras em pé', function (u) { return Math.floor((u + 32) / 4) % 2 === 0; }]
  };
  // As linhas do punho: manga curta, antebraço e capitão. As outras faixas são o braço da manga comprida, sem punho (como nos times do jogo).
  var CUFFS = [78, 79, 140, 141, 154, 155, 233, 234], KEEPER_CUFFS = [55, 56];
  function inked(font, x, y) {
    var digit = Math.floor((x - DIGITS.x) / DIGITS.w), bit = (y - DIGITS.y) * DIGITS.w + (x - DIGITS.x) % DIGITS.w;
    return parseInt((FONTS[font] || FONTS.padrao)[1].split(' ')[digit].charAt(bit >> 2), 16) >> (3 - bit % 4) & 1;
  }
  function rgb(hex) { return [1, 3, 5].map(function (i) { return parseInt(hex.substr(i, 2), 16); }); }
  function canvasOf(w, h) { var c = document.createElement('canvas'); c.width = w; c.height = h; return c; }
  function image(url) {
    return new Promise(function (done) {
      if (!url) { done(null); return; }
      var img = new Image();
      img.onload = function () { done(img); };
      img.onerror = function () { done(null); };
      img.src = url;
    });
  }
  function pixels(source, w, h) {
    var c = canvasOf(w, h), g = c.getContext('2d', { willReadFrequently: true });
    g.drawImage(source, 0, 0);
    return g.getImageData(0, 0, w, h);
  }

  // Boneco: cada peça é um pedaço da camisa aberta, ampliado sem borrar. captain: com a faixa no braço esquerdo dele.
  function mannequin(g, sheet, x, y, k, back, keeper, captain) {
    function piece(sx, sy, w, h, dx, dy, dw, dh) { g.drawImage(sheet, sx, sy, w, h, x + dx * k, y + dy * k, (dw || w) * k, (dh || h) * k); }
    function mirror(sx, sy, w, h, dx, dy, dw, dh) {
      g.save(); g.translate(x + (dx + dw) * k, y + dy * k); g.scale(-1, 1); g.drawImage(sheet, sx, sy, w, h, 0, 0, dw * k, dh * k); g.restore();
    }
    g.imageSmoothingEnabled = false;
    var left = keeper ? 64 : 0, sock = keeper ? [100, 30] : [4, 48];
    // Mangas: a fatia de tecido inclinada para fora. A do goleiro vai até a luva.
    [-1, 1].forEach(function (side) {
      var band = captain && side === (back ? -1 : 1);
      g.save();
      g.translate(x + (side < 0 ? 9 : 35) * k, y + 1 * k);
      g.rotate(side * (keeper ? -.3 : -.5));
      if (keeper) [band ? [38, 184, 15, 0, 11] : [70, 48, 15, 0, 11], [100, 48, 9, 11, 7], [100, 57, 11, 18, 6]].forEach(function (p) { g.drawImage(sheet, p[0], p[1], 12, p[2], (side < 0 ? -8 : 0) * k, p[3] * k, 8 * k, p[4] * k); });
      else g.drawImage(sheet, band ? 46 : side < 0 ? 8 : 40, band ? 142 : 66, 12, 14, (side < 0 ? -8 : 0) * k, 0, 8 * k, 13 * k);
      g.restore();
    });
    if (keeper && back) { piece(80, 30, 16, 18, 8, 29, 14, 15); mirror(80, 30, 16, 18, 22, 29, 14, 15); }          // calção: o do goleiro é uma perna, espelhada
    else if (keeper) { mirror(64, 30, 16, 18, 8, 29, 14, 15); piece(64, 30, 16, 18, 22, 29, 14, 15); }
    else if (back) { piece(38, 30, 26, 18, 8, 29, 22.75, 15); piece(0, 30, 6, 18, 30.75, 29, 5.25, 15); }
    else piece(6, 30, 32, 18, 8, 29, 28, 15);
    if (back) { piece(left + 38, 5, 26, 25, 8, 0, 22.75, 30); piece(left, 5, 6, 25, 30.75, 0, 5.25, 30); }      // o alto das costas é calção
    else piece(left + 6, 0, 32, 30, 8, 0, 28, 30);
    g.fillStyle = '#c68863'; g.fillRect(x + 12 * k, y + 44 * k, 6 * k, 3 * k); g.fillRect(x + 26 * k, y + 44 * k, 6 * k, 3 * k);
    piece(sock[0], sock[1], 12, 18, 11.5, 47, 7, 14); piece(sock[0], sock[1], 12, 18, 25.5, 47, 7, 14);      // meião
  }

  // Os dez algarismos da folha, pintados de outra cor (o número do goleiro é dele; a fonte é a mesma).
  function digits(sheet, color) {
    var c = canvasOf(10 * DIGITS.w, DIGITS.h), g = c.getContext('2d');
    g.drawImage(sheet, DIGITS.x, DIGITS.y, c.width, c.height, 0, 0, c.width, c.height);
    if (color) { g.globalCompositeOperation = 'source-in'; g.fillStyle = color; g.fillRect(0, 0, c.width, c.height); }
    return c;
  }
  // Três bonecos lado a lado, com o número na fonte e na cor da folha. keeper: a cor do número do goleiro, para vê-lo de frente e de costas.
  function paint(canvas, sheet, keeper) {
    var g = canvas.getContext('2d'), k = 4, step = canvas.width / 3;
    g.clearRect(0, 0, canvas.width, canvas.height);
    (keeper ? [['Goleiro de frente', false, true], ['Goleiro de costas', true, true], ['Jogador', false, false]]
      : [['Frente', false, false], ['Costas', true, false], ['Goleiro', false, true]]).forEach(function (view, n) {
      var x = Math.round(step * n + step / 2 - 22 * k), back = view[1], goalie = view[2], from = digits(sheet, goalie && keeper);
      mannequin(g, sheet, x, 40, k, back, goalie, true);
      (goalie ? [1] : [1, 0]).forEach(function (digit, i) {
        if (back) g.drawImage(from, digit * DIGITS.w, 0, DIGITS.w, DIGITS.h, x + 15 * k + (goalie ? 15 : i * 30), 40 + 8 * k, 26, 52);
        else if (!goalie) g.drawImage(from, digit * DIGITS.w, 0, DIGITS.w, DIGITS.h, x + 26 * k + i * 11, 40 + 35 * k, 9, 18);
      });
      g.textAlign = 'center'; g.fillStyle = '#9ca3af'; g.font = '14px system-ui,sans-serif'; g.fillText(view[0], x + 22 * k, 20);
    });
  }

  // O time de outra pessoa: os uniformes como foram salvos.
  document.querySelectorAll('canvas[data-kit-view]').forEach(function (canvas) {
    image(canvas.dataset.kitView).then(function (img) { if (img) paint(canvas, img); });
  });
  // Cards da temporada: só a camisa titular de frente.
  document.querySelectorAll('canvas[data-kit]').forEach(function (canvas) {
    image(canvas.dataset.kit).then(function (img) { if (img) mannequin(canvas.getContext('2d'), img, 10, 0, 1, false, false, false); });
  });

  var form = document.querySelector('[data-kit-editor]');
  if (!form) return;
  var script = document.querySelector('script[data-map]'), map = null, side = 'home', who = '', drawing = 0;      // who: '' = jogadores, '_gk' = goleiro
  function read(name) { return JSON.parse(form.querySelector('[data-' + name + ']').textContent); }
  var saved = read('design') || {}, flag = read('flag') || {};
  var first = flag.a || '#1d4ed8', second = flag.b || '#ffffff';
  if (first === second) second = first === '#ffffff' ? '#111827' : '#ffffff';
  function start(a, b) {
    return { mode: 'simple', pattern: 'lisa', shirt: a, shirt2: b, sleeve: a, collar: b, shorts: b, socks: a,
      number: b, font: 'padrao', band: 'letra', band1: '#fff700', band2: '#393939', place: 'chest', image: '', painted: '', ai: null };
  }
  // O uniforme e, dentro dele, o do goleiro (gk), com as mesmas escolhas. A fonte do número e o molde pintado são um só para os dois.
  // kit.keeper: a única cor que o goleiro tinha nos uniformes salvos antes.
  function whole(base, old) {
    var kit = Object.assign(base, old), color = kit.keeper || '#f59e0b', dark = '#202020';
    kit.gk = Object.assign({ mode: kit.mode === 'advanced' && kit.painted ? 'advanced' : 'simple', pattern: 'lisa', shirt: color, shirt2: '#111827', sleeve: color, collar: dark, shorts: dark, socks: dark,
      gloves: '#e5e7eb', number: '#ffffff', band: 'letra', band1: '#fff700', band2: '#393939', place: 'chest', image: '', ai: null }, kit.gk);
    delete kit.keeper;
    return kit;
  }
  var design = { home: whole(start(first, second), saved.home), away: whole(start(second, first), saved.away) };
  // key: 'home' e 'away' são os jogadores; 'home_gk' e 'away_gk', os goleiros (como em kit_ai.py).
  function kitOf(key) { var kit = design[key.slice(0, 4)]; return key.length > 4 ? kit.gk : kit; }
  function current() { return kitOf(side + who); }
  var sheets = { home: null, away: null };

  function part(i) { return map[i * 6]; }

  // As fotos do Modo IA, pelo número da tentativa. null: não está mais guardada.
  var photos = {};
  function photoUrl(id) { return form.dataset.photo.replace('/0.jpg', '/' + id + '.jpg'); }
  function photoOf(id) {
    photos[id] = photos[id] || image(photoUrl(id)).then(function (img) { return img && pixels(img, img.width, img.height); });
    return photos[id];
  }

  // As escolhas dos jogadores ou as do goleiro, prontas para pintar. over: a folha que vale no lugar delas - o molde
  // pintado ou, se a foto do Modo IA não está mais guardada, o uniforme que já estava salvo.
  function layer(kit, painted, old) {
    var ai = kit.mode === 'ai' ? kit.ai : null, from = ai ? ai.colors : kit, print = kit.place === 'print';
    return Promise.all([ai ? null : image(kit.image), ai && photoOf(ai.id)]).then(function (loaded) {
      return image(kit.mode === 'advanced' ? painted : ai && !loaded[1] ? old : '').then(function (over) {
        var art = loaded[0] && pixels(loaded[0], loaded[0].width, loaded[0].height), cut = loaded[1] && KitPhoto.cut(loaded[1], ai);
        var shirt = rgb(from.shirt), shirt2 = rgb(kit.shirt2), pattern = (PATTERNS[kit.pattern] || PATTERNS.lisa)[1], colors = {};
        colors[COLLAR] = rgb(from.collar); colors[SHORTS] = rgb(from.shorts); colors[SLEEVE] = rgb(from.sleeve); colors[SOCKS] = rgb(from.socks);
        colors[GLOVES] = rgb(kit.gloves || '#ffffff');
        return {
          over: over && pixels(over, W, H).data,
          // A cor de um ponto. p: a peça; x: a coluna na folha dos jogadores; short: a coluna do calção na foto, ou -1.
          color: function (p, x, y, shade, column, short, cuff) {
            var dot = cut && (p === SHIRT ? (x >= 6 && x < 38 ? cut.front : cut.back)[y * 32 + column] : cut.shorts && short >= 0 && cut.shorts[(y - 30) * 32 + short]);
            if (dot) return dot.map(function (c) { return c * (.55 + .45 * shade); });      // a foto já tem as sombras dela
            var color = (ai && cuff ? rgb(ai.colors.cuff) : p === SHIRT ? (pattern(column - 16, y) ? shirt2 : shirt) : colors[p]).map(function (c) { return c * shade; });
            var u = -1, v = -1, soft = .35 + .65 * shade;                      // a imagem escurece menos que o tecido
            if (art && print && (p === SHIRT || p === COLLAR)) { u = column; v = y; }
            if (art && !print && p === SHIRT) { u = x - (22 - (art.width >> 1)); v = y - 11; }
            if (u < 0 || v < 0 || u >= art.width || v >= art.height) return color;
            var q = (v * art.width + u) * 4, a = art.data[q + 3] / 255;
            return color.map(function (c, n) { return art.data[q + n] * soft * a + c * (1 - a); });
          }
        };
      });
    });
  }

  // A cor de um ponto da faixa de capitão.
  function strap(kit, x, y) {
    var top = Object.keys(BAND_ROWS).filter(function (row) { return y >= row && y < +row + 5; })[0];
    return rgb((BANDS[kit.band] || BANDS.letra)[1](x - BAND_ROWS[top], y - top) ? kit.band2 : kit.band1);
  }

  // Camisa aberta a partir das escolhas.
  function compose(kit) {
    var old = form.dataset[kit === design.home ? 'savedHome' : 'savedAway'];
    return Promise.all([layer(kit, kit.painted, old), layer(kit.gk, kit.painted, old)]).then(function (layers) {
      var out = new ImageData(W, H), d = out.data, number = rgb(kit.number);
      for (var i = 0; i < W * H; i++) {
        var p = part(i), x = i % W, y = (i - x) / W, o = i * 4, color;
        if (x >= DIGITS.x && x < DIGITS.x + 10 * DIGITS.w && y >= DIGITS.y && y < DIGITS.y + DIGITS.h) p = inked(kit.font, x, y) ? NUMBER : EMPTY;
        if (p === EMPTY) continue;
        if (p === KEPT) color = [map[i * 6 + 3], map[i * 6 + 4], map[i * 6 + 5]];
        else if (p === NUMBER) color = number;
        else if (p === BAND || p === KEEPER_BAND) color = strap(p === BAND ? kit : kit.gk, x, y).map(function (c) { return c * map[i * 6 + 1] / 255; });
        else {
          var keeper = KEEPER_AS[p], from = layers[keeper ? 1 : 0], over = from.over, shorts = y >= 30 && y < 48, short = -1, cuff;
          if (shorts && p === SHORTS && x >= 6 && x < 38) short = x - 6;
          if (shorts && p === KEEPER_SHORTS && x >= 64 && x < 80) short = 79 - x;      // do meio para o lado
          cuff = keeper ? p === KEEPER_SLEEVE && x >= 96 && KEEPER_CUFFS.indexOf(y) >= 0 : p === SLEEVE && CUFFS.indexOf(y) >= 0;
          color = over && over[o + 3] > 127 ? [over[o], over[o + 1], over[o + 2]] : from.color(keeper || p, keeper ? x - 64 : x, y, map[i * 6 + 1] / 255, map[i * 6 + 2], short, cuff);
        }
        d[o] = color[0]; d[o + 1] = color[1]; d[o + 2] = color[2]; d[o + 3] = 255;
      }
      var canvas = canvasOf(W, H);
      canvas.getContext('2d').putImageData(out, 0, 0);
      return canvas;
    });
  }

  function preview(sheet) {
    var kit = current(), strip = form.querySelector('[data-digits]').getContext('2d'), from = digits(sheet, who && kit.number), note = form.querySelector('[data-number-note]');
    var behind = rgb((kit.mode === 'ai' && kit.ai ? kit.ai.colors : kit)[who ? 'shirt' : 'shorts']);      // onde o número pode sumir
    paint(form.querySelector('[data-preview]'), sheet, who && kit.number);
    strip.clearRect(0, 0, 69, 12);
    for (var d = 0; d < 10; d++) strip.drawImage(from, d * DIGITS.w, 0, DIGITS.w, DIGITS.h, d * 7, 0, DIGITS.w, DIGITS.h);
    note.hidden = rgb(kit.number).reduce(function (sum, c, i) { return sum + Math.abs(c - behind[i]); }, 0) > 90;
    note.textContent = who ? 'Esta cor quase some na camisa do goleiro.' : 'Esta cor quase some no calção, que usa o mesmo número.';
    var close = form.querySelector('[data-strap]').getContext('2d');      // a faixa de perto, com a letra no meio
    close.drawImage(sheet, who ? 32 : 40, who ? 191 : 148, 24, 5, 0, 0, 24, 5);
    form.querySelector('[data-strap-detail]').hidden = kit.band === 'lisa';
    var open = form.querySelector('[data-sheet]').getContext('2d');
    open.clearRect(0, 0, W, H); open.drawImage(sheet, 0, 0);
  }
  function refresh() {
    var turn = ++drawing;
    return compose(design[side]).then(function (sheet) {
      if (turn !== drawing) return;
      sheets[side] = sheet; preview(sheet);
    });
  }
  function show() {
    var kit = current(), painted = design[side].painted;
    form.querySelectorAll('[data-who]').forEach(function (b) { b.setAttribute('aria-pressed', b.dataset.who === who); });
    form.querySelectorAll('[data-only]').forEach(function (e) { e.hidden = e.dataset.only !== (who || 'players'); });
    form.querySelectorAll('[data-side]').forEach(function (b) { b.setAttribute('aria-pressed', b.dataset.side === side); });
    form.querySelectorAll('[data-mode]').forEach(function (b) { b.setAttribute('aria-pressed', b.dataset.mode === kit.mode); });
    form.querySelectorAll('[data-panel]').forEach(function (p) { p.hidden = p.dataset.panel !== kit.mode; });
    form.querySelectorAll('[data-field]').forEach(function (f) { f.value = (f.dataset.field === 'font' ? design[side] : kit)[f.dataset.field] || '#ffffff'; });
    form.querySelector('[data-image-clear]').hidden = !kit.image;
    form.querySelector('[data-painted-clear]').hidden = !painted;
    form.querySelector('[data-painted-note]').textContent = painted ? 'Vale o molde enviado.' : 'Nenhum molde enviado: vale o que está no modo Simples.';
    form.querySelector('[data-title]').textContent = (side === 'home' ? 'Uniforme 1' : 'Uniforme 2') + (who ? ' · Goleiro' : '') + (kit.mode === 'advanced' && painted ? ' (molde pintado)' : '');
    if (showAi) showAi();
    return refresh();
  }

  function shrinkTo(bitmap, maxW, maxH, cover) {
    // Reduz pela metade várias vezes: de uma vez só, os traços finos somem.
    var w = bitmap.width, h = bitmap.height, sx = 0, sy = 0, sw = w, sh = h;
    if (cover) { var r = Math.max(maxW / w, maxH / h); sw = maxW / r; sh = maxH / r; sx = (w - sw) / 2; sy = 0; }
    var k = cover ? 1 : Math.min(maxW / w, maxH / h), tw = cover ? maxW : Math.max(1, Math.round(w * k)), th = cover ? maxH : Math.max(1, Math.round(h * k));
    var now = canvasOf(Math.max(tw, Math.min(1024, Math.round(sw))), 1);
    now.height = Math.max(th, Math.round(now.width * sh / sw));
    now.getContext('2d').drawImage(bitmap, sx, sy, sw, sh, 0, 0, now.width, now.height);
    while (now.width > tw || now.height > th) {
      var next = canvasOf(Math.max(tw, now.width >> 1), Math.max(th, now.height >> 1)), g = next.getContext('2d');
      g.imageSmoothingQuality = 'high'; g.drawImage(now, 0, 0, next.width, next.height);
      now = next;
    }
    return now;
  }
  // Tira a borda transparente, para o escudo ocupar o espaço todo.
  function trim(bitmap) {
    var c = shrinkTo(bitmap, Math.min(512, bitmap.width), Math.min(512, bitmap.height)), d = c.getContext('2d').getImageData(0, 0, c.width, c.height).data;
    var x0 = c.width, y0 = c.height, x1 = -1, y1 = -1;
    for (var i = 3; i < d.length; i += 4) if (d[i] > 12) {
      var x = (i >> 2) % c.width, y = Math.floor((i >> 2) / c.width);
      x0 = Math.min(x0, x); x1 = Math.max(x1, x); y0 = Math.min(y0, y); y1 = Math.max(y1, y);
    }
    if (x1 < 0) return c;
    var out = canvasOf(x1 - x0 + 1, y1 - y0 + 1);
    out.getContext('2d').drawImage(c, -x0, -y0);
    return out;
  }
  var originals = {}, showAi = null;      // a imagem como foi escolhida, por kitOf
  function setImage(kit, source) {
    kit.image = (kit.place === 'print' ? shrinkTo(source, 32, 30, true) : shrinkTo(trim(source), 18, 14)).toDataURL('image/png');
  }
  function complain(input, text) { input.value = ''; input.setCustomValidity(text); input.reportValidity(); setTimeout(function () { input.setCustomValidity(''); }, 4000); }
  function save(canvas, name) {
    canvas.toBlob(function (blob) {
      var a = document.createElement('a');
      a.href = URL.createObjectURL(blob); a.download = name;
      document.body.appendChild(a); a.click(); a.remove();
      setTimeout(function () { URL.revokeObjectURL(a.href); }, 5000);
    }, 'image/png');
  }
  function enlarge(sheet) {
    var big = canvasOf(W * ZOOM, H * ZOOM), g = big.getContext('2d');
    g.imageSmoothingEnabled = false; g.drawImage(sheet, 0, 0, big.width, big.height);
    return big;
  }
  function guide() {
    var out = new ImageData(W, H), color = {};
    GUIDE.forEach(function (row) { color[row[0]] = rgb(row[2]); });
    for (var i = 0; i < W * H; i++) {
      var p = part(i); if (p === EMPTY) continue;
      var c = color[p === NUMBER || p === BAND || p === KEEPER_BAND ? KEPT : p]; out.data.set([c[0], c[1], c[2], 255], i * 4);
    }
    var canvas = canvasOf(W, H); canvas.getContext('2d').putImageData(out, 0, 0);
    return canvas;
  }

  Object.keys(FONTS).forEach(function (key) { form.querySelector('[data-field=font]').add(new Option(FONTS[key][0], key)); });
  Object.keys(BANDS).forEach(function (key) { form.querySelector('[data-field=band]').add(new Option(BANDS[key][0], key)); });
  Object.keys(PATTERNS).forEach(function (key) { form.querySelector('[data-field=pattern]').add(new Option(PATTERNS[key][0], key)); });
  form.querySelector('[data-legend]').innerHTML = GUIDE.map(function (row) { return '<span><i style="background:' + row[2] + '"></i>' + row[1] + '</span>'; }).join('');
  form.querySelectorAll('[data-side]').forEach(function (b) { b.addEventListener('click', function () { side = b.dataset.side; show(); }); });
  form.querySelectorAll('[data-who]').forEach(function (b) { b.addEventListener('click', function () { who = b.dataset.who; show(); }); });
  form.querySelectorAll('[data-mode]').forEach(function (b) { b.addEventListener('click', function () { current().mode = b.dataset.mode; show(); }); });
  form.querySelectorAll('[data-field]').forEach(function (f) {
    f.addEventListener('input', function () {
      var kit = current(), original = originals[side + who];
      (f.dataset.field === 'font' ? design[side] : kit)[f.dataset.field] = f.value;
      if (f.dataset.field === 'place' && kit.image) {
        if (original) setImage(kit, original);
        else image(kit.image).then(function (img) { if (img) { setImage(kit, img); refresh(); } });
      }
      refresh();
    });
  });
  form.querySelector('[data-image]').addEventListener('change', function () {
    var input = this, kit = current(), at = side + who;
    input.setCustomValidity('');
    if (!input.files[0]) return;
    createImageBitmap(input.files[0]).then(function (bitmap) { originals[at] = bitmap; setImage(kit, bitmap); input.value = ''; show(); })
      .catch(function () { complain(input, 'Não foi possível abrir essa imagem.'); });
  });
  form.querySelector('[data-image-clear]').addEventListener('click', function () { current().image = ''; originals[side + who] = null; show(); });
  form.querySelector('[data-template]').addEventListener('click', function () { save(enlarge(sheets[side]), 'molde-' + form.dataset.name + '-' + (side === 'home' ? 1 : 2) + '.png'); });
  form.querySelector('[data-guide]').addEventListener('click', function () { save(enlarge(guide()), 'guia-das-partes.png'); });
  form.querySelector('[data-painted]').addEventListener('change', function () {
    var input = this, kit = design[side];
    input.setCustomValidity('');       // o aviso do arquivo anterior não pode segurar o Salvar
    if (!input.files[0]) return;
    createImageBitmap(input.files[0]).then(function (bitmap) {
      if (bitmap.width * 2 !== bitmap.height || bitmap.width < W || bitmap.width % W) {
        complain(input, 'O molde precisa manter o tamanho: ' + W * ZOOM + ' x ' + H * ZOOM + ' pontos (veio com ' + bitmap.width + ' x ' + bitmap.height + ').');
        return;
      }
      // Média de cada quadrado do molde: volta exatamente ao ponto do jogo.
      var n = bitmap.width / W, from = pixels(bitmap, bitmap.width, bitmap.height).data, out = new ImageData(W, H);
      for (var y = 0; y < H; y++) for (var x = 0; x < W; x++) {
        var sum = [0, 0, 0], weight = 0, o = (y * W + x) * 4;
        for (var v = 0; v < n; v++) for (var u = 0; u < n; u++) {
          var i = ((y * n + v) * bitmap.width + x * n + u) * 4, a = from[i + 3];
          weight += a; for (var c = 0; c < 3; c++) sum[c] += from[i + c] * a;
        }
        if (weight) for (c = 0; c < 3; c++) out.data[o + c] = Math.round(sum[c] / weight);
        out.data[o + 3] = weight / (n * n) > 127 ? 255 : 0;
      }
      var canvas = canvasOf(W, H); canvas.getContext('2d').putImageData(out, 0, 0);
      kit.painted = canvas.toDataURL('image/png'); input.value = ''; show();
    }).catch(function () { complain(input, 'Não foi possível abrir essa imagem.'); });
  });
  form.querySelector('[data-painted-clear]').addEventListener('click', function () { design[side].painted = ''; show(); });
  if (form.querySelector('[data-panel=ai]')) showAi = aiPanel(form.querySelector('[data-panel=ai]'));

  // Modo IA: envia a foto, acompanha a leitura e deixa acertar os pontos e as cores. Devolve a função que atualiza o painel.
  function aiPanel(panel) {
    var NAMES = { home: 'Uniforme 1', away: 'Uniforme 2', home_gk: 'goleiro do Uniforme 1', away_gk: 'goleiro do Uniforme 2' }, tries = JSON.parse(panel.querySelector('[data-tries]').textContent);
    var chosen = {}, notes = {}, edited = {}, piece = 'front', timer = 0;      // por kitOf; edited, pelo número da tentativa
    // A chave do Google da pessoa fica só neste navegador (uma por conta do portal) e vai junto com cada foto.
    var place = 'chave-google-' + form.dataset.player, secret = '';
    try { secret = localStorage.getItem(place) || ''; } catch (e) { /* navegador sem armazenamento: vale até fechar a página */ }
    function keep(value) {
      secret = value;
      try { if (value) localStorage.setItem(place, value); else localStorage.removeItem(place); } catch (e) { /* idem */ }
      update();
    }
    function saveKey() {
      var input = q('key'), value = input.value.trim();
      if (/^[\w.-]{20,200}$/.test(value)) { input.value = ''; notes = {}; keep(value); }
      else complain(input, 'Esta não parece ser a chave. Copie o código inteiro, sem espaços.');
    }
    function q(name) { return panel.querySelector('[data-ai-' + name + ']'); }
    var draw = KitPhoto.editor(q('photo'), function () { clearTimeout(timer); timer = setTimeout(refresh, 60); });

    // Uma tentativa na tela: as peças, as cores e a fonte que a IA achou (ou como a pessoa deixou).
    function use(key, id, result) {
      var kit = kitOf(key), keeper = key.length > 4;      // a fonte é a da camisa dos jogadores
      if (kit.ai) edited[kit.ai.id] = Object.assign({ ai: kit.ai, number: kit.number }, keeper ? {} : { font: kit.font });
      if (edited[id]) Object.assign(kit, edited[id]);
      else {
        kit.ai = KitPhoto.spec(id, result);
        kit.number = (result.colors || {}).number || kit.number;
        if (!keeper) kit.font = result.font || kit.font;
      }
      kit.mode = 'ai';
    }
    function follow(key, id) {
      fetch(photoUrl(id).replace('.jpg', '')).then(function (r) { if (!r.ok) throw r; return r.json(); }).then(function (answer) {
        if (answer.status === 'running') { setTimeout(function () { follow(key, id); }, 2000); return; }
        delete tries.running[key];
        if (answer.status === 'done') {
          tries.done.push({ id: id, side: key, result: answer.result }); chosen[key] = null;      // se falhar, a foto fica para tentar de novo
          notes[key] = answer.result.found ? 'Pronto. Confira e salve. Se algum ponto ficou fora do lugar, arraste.'
            : 'A IA não encontrou uma camisa inteira nesta foto. Arraste os pontos para marcar à mão, ou tente com outra foto.';
        } else {
          notes[key] = {
            full: 'O limite grátis da sua chave acabou por hoje. Tente de novo amanhã.',
            key: 'O Google não aceitou a sua chave. Se ela é nova, espere 1 minuto e tente de novo. Se continuar, clique em Trocar chave e confira se copiou inteira.'
          }[(answer.result || {}).why] || 'A IA não respondeu. Tente de novo mais tarde.';
          if (!kitOf(key).ai) notes[key] += ' Você também pode arrastar os pontos para marcar a camisa à mão.';
        }
        if (answer.status === 'done' || !kitOf(key).ai) use(key, id, answer.status === 'done' ? answer.result : {});
        show();
      }).catch(function () { setTimeout(function () { follow(key, id); }, 5000); });      // a internet caiu: a leitura continua no servidor
    }
    function update() {
      var key = side + who, kit = kitOf(key), busy = tries.running[key], other = Object.keys(tries.running).length && !busy, mine = tries.done.filter(function (t) { return t.side === key; });
      if (kit.mode === 'ai' && !kit.ai && mine.length) { use(key, mine[mine.length - 1].id, mine[mine.length - 1].result); form.querySelector('[data-field=font]').value = design[side].font; form.querySelector('[data-field=number]').value = kit.number; }
      var ai = kit.ai;
      q('key-ask').hidden = !!secret; q('send').hidden = !secret;
      q('go').textContent = 'Gerar ' + NAMES[key] + ' com IA'; q('go').disabled = !chosen[key] || !!busy || !!other;
      q('name').textContent = chosen[key] ? 'Foto escolhida: ' + chosen[key].name : '';
      q('busy').hidden = !busy;
      q('note').textContent = busy ? '' : other ? 'A IA está lendo outra foto. Espere terminar.' : notes[key] || (ai ? '' : 'Nenhuma foto ainda: vale o que está no modo Simples.');
      q('result').hidden = !ai;
      q('tries').hidden = mine.length < 2; q('tries').innerHTML = '';
      mine.forEach(function (t, i) {
        var b = document.createElement('button'); b.type = 'button'; b.textContent = 'Tentativa ' + (i + 1); b.setAttribute('aria-pressed', !!ai && ai.id === t.id);
        b.addEventListener('click', function () { use(key, t.id, t.result); show(); }); q('tries').appendChild(b);
      });
      if (!ai) { draw(null); return; }
      var img = q('photo').querySelector('img'), url = photoUrl(ai.id);
      if (img.getAttribute('src') !== url) img.src = url;
      photoOf(ai.id).then(function (found) { q('adjust').hidden = !found; q('gone').hidden = !!found; });
      panel.querySelectorAll('[data-ai-piece]').forEach(function (b) { b.setAttribute('aria-pressed', b.dataset.aiPiece === piece); });
      q('use-row').hidden = piece === 'front';
      if (piece !== 'front') { q('use').checked = ai.use[piece]; q('use-text').textContent = { back: 'Usar as costas da foto', shorts: 'Usar o calção da foto', crest: 'Usar o escudo da foto', erase: 'Apagar o que está neste quadro' }[piece]; }
      q('cover-row').hidden = !ai.cover.length; q('cover').checked = ai.use.cover;
      panel.querySelectorAll('[data-ai-color]').forEach(function (f) { f.value = ai.colors[f.dataset.aiColor]; });
      draw(ai, piece, piece !== 'front' && !ai.use[piece]);
    }

    q('key-save').addEventListener('click', saveKey);
    q('key').addEventListener('keydown', function (e) { if (e.key === 'Enter') { e.preventDefault(); saveKey(); } });      // Enter não salva os uniformes
    q('key-clear').addEventListener('click', function () { keep(''); q('key').focus(); });
    q('file').addEventListener('change', function () {
      var input = this, at = side + who, file = input.files[0];
      input.setCustomValidity('');
      if (!file) return;
      createImageBitmap(file).then(function (bitmap) {
        var k = Math.min(1, 900 / Math.max(bitmap.width, bitmap.height)), c = canvasOf(Math.round(bitmap.width * k), Math.round(bitmap.height * k)), g = c.getContext('2d');
        g.fillStyle = '#fff'; g.fillRect(0, 0, c.width, c.height); g.imageSmoothingQuality = 'high'; g.drawImage(bitmap, 0, 0, c.width, c.height);
        c.toBlob(function (blob) { chosen[at] = { name: file.name, blob: blob }; notes[at] = ''; input.value = ''; update(); }, 'image/jpeg', .88);
      }).catch(function () { complain(input, 'Não foi possível abrir essa imagem.'); });
    });
    q('go').addEventListener('click', function () {
      var at = side + who, data = new FormData();
      data.append('csrf_token', form.elements.csrf_token.value); data.append('lado', at); data.append('foto', chosen[at].blob, 'foto.jpg'); data.append('chave', secret);
      this.disabled = true;
      fetch(form.dataset.ai, { method: 'POST', body: data }).then(function (r) { return r.json(); }).then(function (answer) {
        if (answer.error) { notes[at] = answer.error; update(); return; }
        tries.running[at] = answer.id; notes[at] = ''; update(); follow(at, answer.id);
      }).catch(function () { notes[at] = 'Não foi possível enviar a foto. Confira a internet e tente de novo.'; update(); });
    });
    panel.querySelectorAll('[data-ai-piece]').forEach(function (b) { b.addEventListener('click', function () { piece = b.dataset.aiPiece; update(); }); });
    q('use').addEventListener('change', function () { current().ai.use[piece] = this.checked; update(); refresh(); });
    q('cover').addEventListener('change', function () { current().ai.use.cover = this.checked; refresh(); });
    panel.querySelectorAll('[data-ai-color]').forEach(function (f) { f.addEventListener('input', function () { current().ai.colors[f.dataset.aiColor] = f.value; refresh(); }); });
    Object.keys(tries.running).forEach(function (key) { follow(key, tries.running[key]); });
    return update;
  }
  form.addEventListener('submit', function (e) {
    if (form.dataset.sent) return;
    e.preventDefault();
    Promise.all(['home', 'away'].map(function (key, n) {
      return compose(design[key]).then(function (sheet) {
        return new Promise(function (done) {
          sheet.toBlob(function (blob) {
            var files = new DataTransfer();
            files.items.add(new File([blob], key + '.png', { type: 'image/png' }));
            form.elements['uniforme' + (n + 1)].files = files.files; done();
          }, 'image/png');
        });
      });
    })).then(function () {
      form.elements.desenho.value = JSON.stringify(design);
      form.dataset.sent = '1'; form.submit();
    });
  });
  fetch(script.dataset.map).then(function (r) { if (!r.ok) throw r; return r.arrayBuffer(); }).then(function (buffer) {
    map = new Uint8Array(buffer);
    var button = form.querySelector('[data-save]'); if (button) button.disabled = false;
    return show();
  }).catch(function () { form.querySelector('[data-title]').textContent = 'O molde do uniforme não carregou. Recarregue a página.'; });
})();
