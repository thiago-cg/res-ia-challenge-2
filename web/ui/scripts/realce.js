/**
 * Realce que acompanha o mouse nas sugestões da abertura.
 *
 * Um único bloco amarelo fica atrás dos botões e desliza até o item sob o mouse
 * (ou com foco do teclado). Ao sair da lista, volta para a primeira sugestão.
 */

export function ligarRealce(lista) {
  if (!lista || lista.dataset.realce === "ligado") return;
  const itens = [...lista.querySelectorAll(".exemplo")];
  if (!itens.length) return;
  lista.dataset.realce = "ligado";

  const realce = document.createElement("span");
  realce.className = "exemplos__realce";
  realce.setAttribute("aria-hidden", "true");
  lista.prepend(realce);

  let atual = itens[0];

  const mover = (item) => {
    atual = item;
    realce.style.transform = `translateY(${item.offsetTop}px)`;
    realce.style.height = `${item.offsetHeight}px`;
    for (const outro of itens) outro.classList.toggle("exemplo--ativo", outro === item);
  };

  for (const item of itens) {
    item.addEventListener("pointerenter", () => mover(item));
    item.addEventListener("focus", () => mover(item));
  }
  lista.addEventListener("pointerleave", () => {
    if (!lista.contains(document.activeElement)) mover(itens[0]);
  });
  lista.addEventListener("focusout", (evento) => {
    if (!lista.contains(evento.relatedTarget)) mover(itens[0]);
  });
  // A altura das linhas muda quando a tela muda de largura.
  window.addEventListener("resize", () => mover(atual));

  // Primeira posição sem animação; depois o deslize fica ligado.
  mover(itens[0]);
  requestAnimationFrame(() => realce.classList.add("exemplos__realce--pronto"));
}
