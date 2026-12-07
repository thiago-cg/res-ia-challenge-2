/**
 * Saída rápida: volta para a calculadora.
 *
 * Recarrega a página no mesmo endereço com `location.replace`, então:
 *  - a conversa em memória some (a página começa de novo, trancada na calculadora);
 *  - o botão "voltar" do navegador não traz a Zelia de volta (não cria entrada no histórico);
 *  - parâmetros como `?demo=1` e `?api=` continuam valendo; `?exemplo=` e o `#` são descartados.
 */

export function enderecoDaCalculadora(href) {
  const url = new URL(href);
  url.hash = "";
  url.searchParams.delete("exemplo");
  return url.toString();
}

export function voltarParaCalculadora(local = window.location) {
  local.replace(enderecoDaCalculadora(local.href));
}
