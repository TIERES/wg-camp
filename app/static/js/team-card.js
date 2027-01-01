// A miniatura do card do jogador (foto, nota e cor), nas comparações. card: cards.Deck.card, com a foto em "src".
function teamCard(card) {
  var box = document.createElement('span'), photo = new Image(), note = document.createElement('b');
  box.className = 'te-mini-fut ' + card.css; box.title = card.kind + ', nota ' + card.note;
  photo.src = card.src; photo.alt = ''; note.textContent = card.note;
  box.append(photo, note);
  return box;
}
