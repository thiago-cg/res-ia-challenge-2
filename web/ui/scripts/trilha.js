/**
 * Trilha dos agentes na tela (Semana 6). Módulo próprio para ser testado no Node.
 */

import { escapar } from "./markdown.js";

const ROTULOS_AGENTES = {
  seguranca: "Segurança",
  visao: "Visão",
  recuperacao: "Recuperação",
  resposta: "Resposta",
  verificador: "Verificador",
  orquestrador: "Orquestrador",
  usuaria: "você",
};

/**
 * Trilha dos agentes (Semana 6): quem atuou, o que decidiu e quanto tempo levou.
 * Vem do campo `trace` da API e nunca contém o texto da conversa.
 */
export function htmlTrilha(trilha) {
  if (!Array.isArray(trilha) || !trilha.length) return "";
  const rotulo = (nome) => ROTULOS_AGENTES[nome] || String(nome || "?");
  const total = trilha.reduce((soma, etapa) => soma + (Number(etapa.elapsed_ms) || 0), 0);
  const itens = trilha
    .map(
      (etapa) => `
      <li class="trilha__etapa">
        <span class="trilha__agente">${escapar(rotulo(etapa.agent))} → ${escapar(rotulo(etapa.to))}</span>
        <span class="trilha__decisao">${escapar(etapa.decision || "")}</span>
        <span class="trilha__tempo">${Math.round(Number(etapa.elapsed_ms) || 0)} ms</span>
      </li>`,
    )
    .join("");
  return `
    <details class="premissas trilha">
      <summary>Como cheguei a esta resposta · ${trilha.length} etapa(s), ${Math.round(total)} ms</summary>
      <ol class="trilha__lista">${itens}</ol>
    </details>`;
}
