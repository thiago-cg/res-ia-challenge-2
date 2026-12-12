import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import test from "node:test";

import { ErroAnexo, TAMANHO_MAX_IMAGEM, lerImagem, normalizarImagem, tipoPelosBytes } from "../../web/ui/scripts/anexo.js";
import { criarArmazemMemoria, criarCofre } from "../../web/ui/scripts/cofre.js";
import { montarRelatorio } from "../../web/ui/scripts/relatorio.js";

const PNG = new Uint8Array([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a, 1, 2, 3, 4]);
const ITER_TESTE = 1000;

test("o tipo vem dos bytes, não do nome nem do type do arquivo", () => {
  assert.equal(tipoPelosBytes(PNG), "image/png");
  assert.equal(tipoPelosBytes(new Uint8Array([0xff, 0xd8, 0xff, 0xe0])), "image/jpeg");
  assert.equal(tipoPelosBytes(new TextEncoder().encode("RIFF\0\0\0\0WEBPVP8 ")), "image/webp");
  assert.equal(tipoPelosBytes(new TextEncoder().encode("<svg onload=alert(1)>")), null);
});

test("lerImagem devolve data URL e o SHA-256 dos bytes originais", async () => {
  const foto = await lerImagem(new File([PNG], "decisao.png", { type: "image/png" }));
  assert.equal(foto.mime, "image/png");
  assert.equal(foto.nome, "decisao.png");
  assert.equal(foto.tamanho, PNG.length);
  assert.equal(foto.sha256, createHash("sha256").update(PNG).digest("hex"));
  assert.equal(foto.dataUrl, `data:image/png;base64,${Buffer.from(PNG).toString("base64")}`);
});

test("lerImagem recusa formato errado e foto grande demais", async () => {
  const svg = new File(["<svg/>"], "x.png", { type: "image/png" });
  await assert.rejects(() => lerImagem(svg), ErroAnexo);
  const enorme = { size: TAMANHO_MAX_IMAGEM + 1, arrayBuffer: async () => new ArrayBuffer(0) };
  await assert.rejects(() => lerImagem(enorme), /5 MB/);
});

test("normalizarImagem só aceita data URL de imagem coerente com o tipo", () => {
  const boa = { mime: "image/png", dataUrl: "data:image/png;base64,iVBORw0KGgo=", nome: "a.png" };
  assert.ok(normalizarImagem(boa));
  assert.equal(normalizarImagem({ ...boa, dataUrl: 'data:image/png;base64,AA" onerror="x' }), null);
  assert.equal(normalizarImagem({ ...boa, dataUrl: "javascript:alert(1)" }), null);
  assert.equal(normalizarImagem({ ...boa, mime: "image/svg+xml" }), null);
  assert.equal(normalizarImagem({ ...boa, mime: "image/jpeg" }), null);
  assert.equal(normalizarImagem({ ...boa, sha256: "nao-e-hash" }).sha256, null);
});

async function conversaComFoto() {
  const foto = await lerImagem(new File([PNG], "decisao.png"));
  return {
    foto,
    conversa: {
      fuso: "America/Sao_Paulo",
      mensagens: [
        { papel: "usuario", texto: "O que diz este documento?", em: "2026-11-30T20:00:00.000Z", imagem: foto },
        {
          papel: "assistente",
          em: "2026-11-30T20:00:05.000Z",
          resposta: {
            resposta: "O documento concede medidas protetivas.",
            entrada_entendida: { resumo: "Decisão de medida protetiva.", texto: "[NOME]" },
            citacoes: [],
          },
        },
      ],
    },
  };
}

test("a Pasta segura guarda a foto trancada e dentro do código de integridade", async () => {
  const { foto, conversa } = await conversaComFoto();
  const armazem = criarArmazemMemoria();
  const cofre = criarCofre({ armazem, iteracoes: ITER_TESTE });
  await cofre.criar("483920");
  const id = await cofre.arquivar(conversa);

  const bruto = JSON.stringify(await armazem.listar());
  assert.ok(!bruto.includes(foto.dataUrl.split(",")[1]), "a foto não pode ficar em claro");

  const sessao = await cofre.desbloquear("483920");
  const { registro, integro } = await sessao.obter(id);
  assert.equal(integro, true);
  assert.equal(registro.mensagens[0].imagem.dataUrl, foto.dataUrl);
  assert.equal(registro.mensagens[0].imagem.sha256, foto.sha256);
});

test("o relatório mostra a foto com o SHA-256 dela e o que a Zelia entendeu", async () => {
  const { foto, conversa } = await conversaComFoto();
  const registro = { ...conversa, arquivadoEm: "2026-11-30T20:01:00.000Z", hash: "abc" };
  const { html, texto } = montarRelatorio(registro);
  assert.ok(html.includes(`<img src="${foto.dataUrl}"`));
  assert.ok(html.includes(foto.sha256));
  assert.ok(texto.includes(`SHA-256 da foto: ${foto.sha256}`));
  assert.ok(texto.includes("O que a Zelia entendeu da foto: Decisão de medida protetiva."));
});

test("o relatório não coloca no HTML uma imagem adulterada", () => {
  const registro = {
    arquivadoEm: "2026-11-30T20:01:00.000Z",
    hash: "abc",
    mensagens: [{ papel: "usuario", texto: "", imagem: { mime: "image/png", dataUrl: 'x" onerror="alert(1)' } }],
  };
  const { html } = montarRelatorio(registro);
  assert.ok(!html.includes("onerror"));
  assert.ok(!html.includes("<img"));
});
