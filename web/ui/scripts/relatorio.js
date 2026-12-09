/**
 * Relatório de uma conversa guardada na Pasta segura.
 *
 * Gera um documento HTML autônomo (abre em qualquer navegador, imprime e salva em PDF) e uma
 * versão em texto. Cada mensagem leva dia e hora; o fim traz o código de integridade (SHA-256) do
 * conteúdo guardado. Tudo que vem da conversa é escapado: o relatório nunca executa o que a
 * pessoa ou a resposta escreveram.
 *
 * Fotos anexadas entram no HTML com a legenda e o SHA-256 calculado no envio; a versão em texto
 * traz só a legenda.
 *
 * Não promete valor jurídico: é o registro da própria pessoa. Quem orienta como usá-lo é a
 * delegacia, a Defensoria ou um advogado.
 */

import { descreverImagem, normalizarImagem } from "./anexo.js";

export const AVISO_RELATORIO =
  "Este é um registro pessoal, feito a partir da conversa guardada neste aparelho. Ele mostra o que foi " +
  "perguntado e respondido, com dia e hora. Não substitui orientação jurídica nem prova, por si só, o que " +
  "aconteceu. Leve-o à delegacia, à Defensoria Pública ou a um advogado, que dirão como usá-lo.";

export function escaparHtml(texto) {
  return String(texto ?? "").replace(/[&<>"']/g, (c) => `&#${c.charCodeAt(0)};`);
}

export function formatarMomento(iso, fuso) {
  if (!iso) return "horário não registrado";
  const data = new Date(iso);
  if (Number.isNaN(data.getTime())) return "horário não registrado";
  const opcoes = { timeZone: fuso || undefined };
  try {
    const dia = data.toLocaleDateString("pt-BR", { ...opcoes, day: "2-digit", month: "2-digit", year: "numeric" });
    const hora = data.toLocaleTimeString("pt-BR", { ...opcoes, hour: "2-digit", minute: "2-digit", second: "2-digit" });
    return `${dia} às ${hora}`;
  } catch {
    return `${data.toLocaleDateString("pt-BR")} às ${data.toLocaleTimeString("pt-BR")}`;
  }
}

function linhasDaResposta(resposta) {
  const r = resposta || {};
  const linhas = [];
  const lido = r.entrada_entendida;
  if (lido && typeof lido === "object" && lido.resumo) {
    linhas.push({ tipo: "nota", valor: `O que a Zelia entendeu da foto: ${String(lido.resumo)}` });
  }
  linhas.push({ tipo: "texto", valor: String(r.resposta ?? "") });
  const citacoes = Array.isArray(r.citacoes) ? r.citacoes : [];
  if (citacoes.length) {
    linhas.push({
      tipo: "lista",
      titulo: "Fontes citadas",
      itens: citacoes.map((c) => [c.citacao, c.fonte_url].filter(Boolean).join(" · ")),
    });
  }
  const passos = Array.isArray(r.proximos_passos) ? r.proximos_passos : [];
  if (passos.length) linhas.push({ tipo: "lista", titulo: "Próximos passos sugeridos", itens: passos.map(String) });
  const ajuda = Array.isArray(r.encaminhamentos) ? r.encaminhamentos : [];
  if (ajuda.length) {
    linhas.push({
      tipo: "lista",
      titulo: "Encaminhamentos",
      itens: ajuda.map((e) => [e.nome || e.titulo, e.telefone, e.descricao].filter(Boolean).join(" · ")),
    });
  }
  if (r.nivel_confianca) linhas.push({ tipo: "nota", valor: `Nível de confiança: ${r.nivel_confianca}` });
  if (r.emergencia) linhas.push({ tipo: "nota", valor: "Resposta de emergência: em perigo, ligue 190." });
  if (r.data_atualizacao_base) linhas.push({ tipo: "nota", valor: `Base atualizada em ${r.data_atualizacao_base}` });
  return linhas;
}

function legendaDaFoto(imagem) {
  const partes = [`Foto anexada: ${descreverImagem(imagem)}`];
  if (imagem.sha256) partes.push(`SHA-256 da foto: ${imagem.sha256}`);
  return partes.join(" · ");
}

function paraTexto(texto) {
  return String(texto ?? "").replace(/\r\n/g, "\n");
}

/** Número legível do registro: dia e hora em que foi guardado, no fuso da conversa (AAAAMMDD-HHMMSS). */
function numeroDoRegistro(registro) {
  const data = new Date(registro.arquivadoEm || "");
  if (Number.isNaN(data.getTime())) return "sem número";
  try {
    const partes = Object.fromEntries(
      new Intl.DateTimeFormat("en-GB", {
        timeZone: registro.fuso || "UTC",
        year: "numeric", month: "2-digit", day: "2-digit",
        hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23",
      })
        .formatToParts(data)
        .map((p) => [p.type, p.value]),
    );
    return `${partes.year}${partes.month}${partes.day}-${partes.hour}${partes.minute}${partes.second}`;
  } catch {
    return data.toISOString().slice(0, 19).replace(/[^0-9]/g, "").replace(/^(\d{8})/, "$1-");
  }
}

function nomeArquivo(registro) {
  const base = String(registro.arquivadoEm || "").slice(0, 16).replace(/[^0-9]/g, "") || "registro";
  return `zelia-registro-${base}`;
}

export function montarRelatorio(registro, { integro = true, geradoEm = new Date() } = {}) {
  const fuso = registro.fuso || "UTC";
  const mensagens = registro.mensagens || [];
  const horarios = mensagens.map((m) => m.em).filter(Boolean).sort();
  const periodo = horarios.length
    ? horarios[0] === horarios[horarios.length - 1]
      ? formatarMomento(horarios[0], fuso)
      : `${formatarMomento(horarios[0], fuso)} a ${formatarMomento(horarios[horarios.length - 1], fuso)}`
    : "horários não registrados";
  const gerado = formatarMomento(geradoEm.toISOString(), fuso);
  const guardado = formatarMomento(registro.arquivadoEm, fuso);
  const dataFato = registro.fatos?.data_fato ? registro.fatos.data_fato.split("-").reverse().join("/") : "";

  // --- texto simples
  const t = [];
  t.push("REGISTRO DE CONVERSA · ZELIA", "");
  t.push(`Período da conversa: ${periodo} (fuso ${fuso})`);
  t.push(`Guardada em: ${guardado}`);
  if (dataFato) t.push(`Data do fato informada: ${dataFato}`);
  t.push(`Mensagens: ${mensagens.length}`, "");
  mensagens.forEach((m, i) => {
    const autor = m.papel === "usuario" ? "Você" : "Zelia";
    t.push(`[${i + 1}] ${autor} · ${formatarMomento(m.em, fuso)}`);
    if (m.papel === "usuario") {
      if (m.texto) t.push(paraTexto(m.texto));
      const foto = normalizarImagem(m.imagem);
      if (foto) t.push(`[${legendaDaFoto(foto)}. A imagem está na versão HTML do relatório.]`);
    } else {
      for (const linha of linhasDaResposta(m.resposta)) {
        if (linha.tipo === "texto") t.push(paraTexto(linha.valor));
        else if (linha.tipo === "lista") t.push(`${linha.titulo}:`, ...linha.itens.map((i2) => `  - ${i2}`));
        else t.push(linha.valor);
      }
    }
    t.push("");
  });
  t.push(`Código de integridade (SHA-256): ${registro.hash}`);
  t.push(integro ? "Integridade: o conteúdo confere com o código." : "ATENÇÃO: o conteúdo NÃO confere com o código.");
  t.push(`Relatório gerado em ${gerado}.`, "", AVISO_RELATORIO);

  // --- HTML: documento formal, para ler na tela, imprimir ou salvar em PDF
  const numero = numeroDoRegistro(registro);
  const origem = registro.origem === "manual" ? "pela própria usuária" : "ao apagar a conversa";
  const perguntas = mensagens.filter((m) => m.papel === "usuario").length;
  const respostas = mensagens.length - perguntas;

  const corpo = mensagens
    .map((m, i) => {
      const autor = m.papel === "usuario" ? "Usuária" : "Zelia";
      let conteudo = "";
      if (m.papel === "usuario") {
        if (m.texto) conteudo = `<p>${escaparHtml(paraTexto(m.texto)).replace(/\n/g, "<br>")}</p>`;
        const foto = normalizarImagem(m.imagem);
        if (foto) {
          conteudo += `<figure><img src="${foto.dataUrl}" alt="Foto anexada à mensagem ${i + 1}"><figcaption>${escaparHtml(
            legendaDaFoto(foto),
          )}</figcaption></figure>`;
        }
      } else {
        for (const linha of linhasDaResposta(m.resposta)) {
          if (linha.tipo === "texto") conteudo += `<p>${escaparHtml(paraTexto(linha.valor)).replace(/\n/g, "<br>")}</p>`;
          else if (linha.tipo === "lista")
            conteudo += `<p class="rotulo">${escaparHtml(linha.titulo)}</p><ol>${linha.itens
              .map((i2) => `<li>${escaparHtml(i2)}</li>`)
              .join("")}</ol>`;
          else conteudo += `<p class="obs">${escaparHtml(linha.valor)}</p>`;
        }
      }
      return `<tr class="${m.papel === "usuario" ? "usuaria" : "zelia"}"><th scope="row"><span class="num">${String(i + 1).padStart(2, "0")}</span><span class="autor">${escaparHtml(
        autor,
      )}</span><time>${escaparHtml(formatarMomento(m.em, fuso))}</time></th><td>${conteudo}</td></tr>`;
    })
    .join("\n");

  const estilo = `
  @page{size:A4;margin:20mm 18mm}
  *{box-sizing:border-box}
  html{background:#fff}
  body{font:400 16px/1.6 "Afacad Flux",system-ui,-apple-system,"Segoe UI",Roboto,Arial,sans-serif;color:#1e2a3a;max-width:780px;margin:0 auto;padding:40px 28px 56px;background:#fff;-webkit-font-smoothing:antialiased}
  .ed{font-family:"Newsreader",Georgia,serif;font-style:italic;font-weight:400}
  header.doc{border-bottom:2px solid #1e2a3a;padding-bottom:16px;margin-bottom:24px}
  .emissor{font-size:12px;font-weight:600;letter-spacing:.16em;text-transform:uppercase;color:#2457d6;margin:0}
  h1{font-size:30px;line-height:1.15;font-weight:600;letter-spacing:-.01em;margin:8px 0 4px}
  h1 .ed{color:#2457d6}
  .numero{font-size:14px;color:#5c6673;margin:0;font-variant-numeric:tabular-nums}
  h2{font-size:12px;font-weight:600;letter-spacing:.14em;text-transform:uppercase;color:#1e2a3a;margin:32px 0 10px;padding-bottom:8px;border-bottom:1px solid #d5d6d0}
  table{width:100%;border-collapse:collapse;table-layout:fixed}
  td{overflow-wrap:anywhere}
  table.dados th{width:38%;text-align:left;font-weight:400;color:#5c6673;padding:8px 12px 8px 0;border-bottom:1px solid #ece7dd;vertical-align:top}
  table.dados td{padding:8px 0;border-bottom:1px solid #ece7dd;font-variant-numeric:tabular-nums}
  table.transcricao th{width:150px;text-align:left;vertical-align:top;padding:14px 16px 14px 0;border-bottom:1px solid #ece7dd;font-size:13px;line-height:1.5;font-weight:400;color:#5c6673}
  table.transcricao td{vertical-align:top;padding:14px 0;border-bottom:1px solid #ece7dd}
  table.transcricao tr{break-inside:avoid}
  .num{display:block;font-weight:600;color:#1e2a3a;font-variant-numeric:tabular-nums}
  .autor{display:block;font-weight:600;color:#1e2a3a;text-transform:uppercase;letter-spacing:.1em;font-size:12px;margin-top:2px}
  tr.zelia .autor{color:#2457d6}
  time{display:block;font-variant-numeric:tabular-nums}
  tr.usuaria td p{font-family:"Newsreader",Georgia,serif;font-style:italic;font-size:17px}
  td p{margin:0 0 8px} td ol{margin:2px 0 8px 20px;padding:0} td li{margin:2px 0}
  .rotulo{font-size:12px;font-weight:600;letter-spacing:.1em;text-transform:uppercase;color:#5c6673;margin:12px 0 4px!important}
  .obs{font-size:14px;color:#5c6673}
  .hash{font:12px/1.5 ui-monospace,Menlo,Consolas,monospace;word-break:break-all}
  .confere{font-weight:600;color:#1f6b57} .alerta{color:#8f1d17;font-weight:600}
  .aviso{font-size:14px;color:#1e2a3a;background:#f5f0e7;border-left:3px solid #f3b83f;padding:12px 16px;margin-top:10px}
  footer.doc{margin-top:28px;padding-top:10px;border-top:1px solid #d5d6d0;font-size:12px;color:#5c6673;display:flex;justify-content:space-between;gap:12px}
  figure{margin:8px 0} figure img{max-width:100%;max-height:480px;border:1px solid #d5d6d0;border-radius:6px}
  figcaption{font-size:12px;color:#5c6673;word-break:break-all}
  @media (max-width:560px){
    body{padding:24px 16px 40px;font-size:15px}
    h1{font-size:26px}
    table.dados th{width:42%}
    table.transcricao th,table.transcricao td{display:block;width:auto}
    table.transcricao th{padding:14px 0 4px;border-bottom:0}
    table.transcricao th .num,table.transcricao th .autor,table.transcricao th time{display:inline;margin-right:8px}
  }
  @media print{body{padding:0;max-width:none}}
`;


  // Documento que sai do aparelho (baixado ou impresso): padrão, sem cores nem enfeites.
  const estiloPadrao = `
  @page{size:A4;margin:25mm 20mm 20mm 25mm}
  *{box-sizing:border-box}
  html{background:#fff}
  body{font:12pt/1.5 "Times New Roman",Times,"Liberation Serif",serif;color:#000;max-width:170mm;margin:0 auto;padding:24px 16px;background:#fff}
  header.doc{text-align:center;border-bottom:1px solid #000;padding-bottom:10px;margin-bottom:18px}
  .emissor{font-size:10pt;margin:0;text-transform:uppercase;letter-spacing:.05em}
  h1{font-size:14pt;font-weight:bold;text-transform:uppercase;margin:6px 0 2px}
  h1 .ed{font:inherit}
  .numero{font-size:11pt;margin:0}
  h2{font-size:12pt;font-weight:bold;text-transform:uppercase;margin:20px 0 8px}
  table{width:100%;border-collapse:collapse;table-layout:fixed}
  th,td{border:1px solid #000;padding:5px 7px;vertical-align:top;text-align:left;overflow-wrap:anywhere}
  table.dados th{width:35%;font-weight:bold}
  table.transcricao th{width:30%;font-weight:normal}
  table.transcricao tr{break-inside:avoid}
  .num{font-weight:bold} .autor{font-weight:bold} .num,.autor,time{display:block}
  td p{margin:0 0 6px} td ol{margin:2px 0 6px 18px;padding:0}
  .rotulo{font-weight:bold;margin:8px 0 2px!important}
  .obs{font-size:11pt}
  .hash{font:10pt/1.4 "Courier New",Courier,monospace;word-break:break-all}
  .confere,.alerta{font-weight:bold}
  .aviso{font-size:11pt;text-align:justify;margin:0}
  footer.doc{margin-top:20px;padding-top:6px;border-top:1px solid #000;font-size:10pt;display:flex;justify-content:space-between;gap:12px}
  figure{margin:6px 0} figure img{max-width:100%;max-height:120mm;border:1px solid #000}
  figcaption{font-size:9pt;word-break:break-all}
  @media print{body{padding:0;max-width:none}}
`;

  const montarHtml = (formal) => `<!doctype html>
<html lang="pt-BR">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex,nofollow">
<title>Registro de conversa nº ${escaparHtml(numero)}</title>
${formal ? "" : '<link rel="stylesheet" href="styles/fonts.css">'}
<style>${formal ? estiloPadrao : estilo}</style>
</head>
<body>
<header class="doc">
${formal ? "" : '<p class="emissor">Registro pessoal · Pasta segura</p>'}
${formal ? "<h1>Registro pessoal de conversa</h1>" : '<h1>Registro de <span class="ed">conversa</span></h1>'}
<p class="numero">Nº ${escaparHtml(numero)}</p>
</header>
<h2>1. Identificação</h2>
<table class="dados">
<tr><th scope="row">Período da conversa</th><td>${escaparHtml(periodo)}</td></tr>
<tr><th scope="row">Fuso horário</th><td>${escaparHtml(fuso)}</td></tr>
<tr><th scope="row">Guardada em</th><td>${escaparHtml(guardado)}, ${escaparHtml(origem)}</td></tr>
${dataFato ? `<tr><th scope="row">Data do fato informada</th><td>${escaparHtml(dataFato)}</td></tr>` : ""}
<tr><th scope="row">Mensagens</th><td>${mensagens.length} (${perguntas} da usuária, ${respostas} da Zelia)</td></tr>
</table>
<h2>2. Transcrição</h2>
<table class="transcricao">
${corpo}
</table>
<h2>3. Autenticidade</h2>
<table class="dados">
<tr><th scope="row">Código de integridade (SHA-256)</th><td class="hash">${escaparHtml(registro.hash)}</td></tr>
<tr><th scope="row">Verificação</th><td class="${integro ? "confere" : "alerta"}">${
    integro ? "O conteúdo confere com o código." : "ATENÇÃO: o conteúdo NÃO confere com o código."
  }</td></tr>
</table>
<h2>4. Observação</h2>
<p class="aviso">${escaparHtml(AVISO_RELATORIO)}</p>
<footer class="doc"><span>Registro nº ${escaparHtml(numero)}</span><span>Relatório gerado em ${escaparHtml(gerado)}</span></footer>
</body>
</html>`;

  // html: o documento padrão, para baixar e imprimir. htmlVisor: a leitura dentro do app.
  const html = montarHtml(true);
  const htmlVisor = montarHtml(false);

  return { html, htmlVisor, texto: t.join("\n"), nome: nomeArquivo(registro), numero };
}
