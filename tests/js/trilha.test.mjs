import assert from "node:assert/strict";
import test from "node:test";

import { htmlTrilha } from "../../web/ui/scripts/trilha.js";

const TRILHA = [
  { agent: "seguranca", to: "recuperacao", kind: "risco", decision: "sem risco imediato", elapsed_ms: 0.4 },
  { agent: "recuperacao", to: "resposta", kind: "evidencia", decision: "3 dispositivo(s)", elapsed_ms: 812.6 },
  { agent: "orquestrador", to: "usuaria", kind: "resposta_final", decision: "resposta entregue", elapsed_ms: 1 },
];

test("a trilha mostra agentes em português, decisões e tempo total", () => {
  const html = htmlTrilha(TRILHA);
  assert.match(html, /3 etapa\(s\), 814 ms/);
  assert.match(html, /Segurança → Recuperação/);
  assert.match(html, /Orquestrador → você/);
  assert.match(html, /813 ms/);
});

test("sem trilha (modo demonstração, histórico antigo) não desenha nada", () => {
  assert.equal(htmlTrilha(undefined), "");
  assert.equal(htmlTrilha([]), "");
});

test("a decisão é escapada antes de ir para a tela", () => {
  const html = htmlTrilha([{ agent: "x", to: "y", decision: "<img src=x onerror=alert(1)>", elapsed_ms: 1 }]);
  assert.ok(!html.includes("<img"));
  assert.match(html, /&lt;img/);
});
