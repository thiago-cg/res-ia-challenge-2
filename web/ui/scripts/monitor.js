/**
 * Painel de monitoramento (Semana 6). Lê GET /monitoramento a cada 3 s.
 * O endpoint só devolve rótulos, contagens e tempos: nenhum texto de conversa.
 */

import { escapar } from "./markdown.js";

const INTERVALO_MS = 3000;
const CHAVE_TOKEN = "zelia-monitor-token";

const AGENTES = {
  seguranca: "Segurança",
  visao: "Visão",
  recuperacao: "Recuperação",
  resposta: "Resposta",
  verificador: "Verificador",
  orquestrador: "Orquestrador",
};

const $ = (id) => document.getElementById(id);

function base() {
  const parametro = new URLSearchParams(location.search).get("api");
  if (parametro) return parametro.replace(/\/+$/, "");
  return location.pathname.startsWith("/app/") ? "" : "http://localhost:8000";
}

function token() {
  try {
    return sessionStorage.getItem(CHAVE_TOKEN) || "";
  } catch {
    return "";
  }
}

function linhas(cabecalho, corpo) {
  const th = cabecalho.map((c, i) => `<th${i && c.n ? ' class="n"' : ""}>${escapar(c.t ?? c)}</th>`).join("");
  return `<thead><tr>${th}</tr></thead><tbody>${corpo || `<tr><td colspan="${cabecalho.length}" class="rotulo">Nada ainda.</td></tr>`}</tbody>`;
}

function selo(desfecho) {
  const tipo = desfecho.startsWith("abstencao") ? "abstencao" : desfecho;
  return `<span class="selo selo--${escapar(tipo)}">${escapar(desfecho)}</span>`;
}

function kpi(numero, rotulo) {
  return `<div class="cartao"><div class="numero">${escapar(String(numero))}</div><div class="rotulo">${escapar(rotulo)}</div></div>`;
}

function desenhar(d) {
  const chat = d.http.por_rota["POST /chat"] || { p50_ms: 0, p95_ms: 0 };
  const erros = Object.values(d.erros).reduce((a, b) => a + b, 0);
  const emergencias = d.desfechos.emergencia || 0;
  $("kpis").innerHTML = [
    kpi(d.atendimentos, "atendimentos"),
    kpi(emergencias, "emergências (190/180)"),
    kpi(`${Math.round(chat.p50_ms)} ms`, "p50 do /chat"),
    kpi(`${Math.round(chat.p95_ms)} ms`, "p95 do /chat"),
    kpi(erros, "falhas registradas"),
    kpi(`${Math.round(d.uptime_s / 60)} min`, "no ar"),
  ].join("");

  $("desfechos").innerHTML = linhas(
    ["Desfecho", { t: "Total", n: true }],
    Object.entries(d.desfechos).map(([k, v]) => `<tr><td>${selo(k)}</td><td class="n">${v}</td></tr>`).join(""),
  );
  $("agentes").innerHTML = linhas(
    ["Agente", { t: "Etapas", n: true }, { t: "p50", n: true }, { t: "p95", n: true }],
    Object.entries(d.agentes)
      .map(([k, s]) => `<tr><td>${escapar(AGENTES[k] || k)}</td><td class="n">${s.total}</td><td class="n">${s.p50_ms} ms</td><td class="n">${s.p95_ms} ms</td></tr>`)
      .join(""),
  );
  $("rotas").innerHTML = linhas(
    ["Rota", { t: "Chamadas", n: true }, { t: "p50", n: true }, { t: "p95", n: true }],
    Object.entries(d.http.por_rota)
      .map(([k, s]) => `<tr><td><code>${escapar(k)}</code></td><td class="n">${s.total}</td><td class="n">${s.p50_ms} ms</td><td class="n">${s.p95_ms} ms</td></tr>`)
      .join(""),
  );
  $("erros").innerHTML = linhas(
    ["Rota e tipo", { t: "Total", n: true }],
    Object.entries(d.erros).map(([k, v]) => `<tr><td><code>${escapar(k)}</code></td><td class="n">${v}</td></tr>`).join(""),
  );
  $("config").innerHTML = linhas(
    ["Componente", "Valor"],
    Object.entries(d.configuracao || {}).map(([k, v]) => `<tr><td>${escapar(k)}</td><td><code>${escapar(String(v))}</code></td></tr>`).join(""),
  );
  $("recentes").innerHTML = linhas(
    ["Hora (UTC)", "Rota", "Desfecho", "Agentes", { t: "Citações", n: true }, { t: "Duração", n: true }, "request_id"],
    d.recentes
      .map(
        (r) => `<tr>
          <td>${escapar(r.ts.slice(11, 19))}</td>
          <td><code>${escapar(r.rota)}</code></td>
          <td>${selo(r.desfecho)}</td>
          <td>${escapar(r.agentes.map((a) => AGENTES[a] || a).join(" → "))}</td>
          <td class="n">${r.citacoes}</td>
          <td class="n">${Math.round(r.duracao_ms)} ms</td>
          <td><code>${escapar(String(r.request_id || "").slice(0, 12))}</code></td>
        </tr>`,
      )
      .join(""),
  );
}

async function atualizar() {
  try {
    const cabecalhos = { Accept: "application/json" };
    if (token()) cabecalhos["X-Monitor-Token"] = token();
    const resposta = await fetch(`${base()}/monitoramento`, { headers: cabecalhos, cache: "no-store" });
    if (resposta.status === 401) {
      $("form-token").classList.add("visivel");
      $("estado").textContent = "Informe o token de monitoramento.";
      return;
    }
    if (!resposta.ok) throw new Error(`HTTP ${resposta.status}`);
    desenhar(await resposta.json());
    $("form-token").classList.remove("visivel");
    $("estado").textContent = `Atualizado às ${new Date().toLocaleTimeString("pt-BR")}.`;
    $("estado").classList.remove("erro");
  } catch (erro) {
    $("estado").textContent = `Sem conexão com a API (${erro.message}).`;
    $("estado").classList.add("erro");
  }
}

$("form-token").addEventListener("submit", (evento) => {
  evento.preventDefault();
  try {
    sessionStorage.setItem(CHAVE_TOKEN, $("token").value);
  } catch {
    /* sem sessionStorage: o token vale só para esta chamada */
  }
  atualizar();
});

atualizar();
setInterval(atualizar, INTERVALO_MS);
