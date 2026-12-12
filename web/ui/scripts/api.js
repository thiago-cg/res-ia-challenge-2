/**
 * Cliente HTTP da API do projeto.
 * Mesmo contrato usado pelo Streamlit: POST /chat e GET /health; POST /chat/imagem para fotos.
 */

export class ErroApi extends Error {
  constructor(mensagem, { status = 0, tipo = "rede" } = {}) {
    super(mensagem);
    this.name = "ErroApi";
    this.status = status;
    this.tipo = tipo;
  }
}

async function comTempoLimite(url, opcoes, tempoLimite) {
  const controlador = new AbortController();
  const timer = setTimeout(() => controlador.abort(), tempoLimite);
  try {
    return await fetch(url, { ...opcoes, signal: controlador.signal });
  } catch (erro) {
    if (erro?.name === "AbortError") {
      throw new ErroApi("Tempo esgotado ao falar com o serviço.", { tipo: "tempo" });
    }
    throw new ErroApi("Não foi possível alcançar o serviço.", { tipo: "rede" });
  } finally {
    clearTimeout(timer);
  }
}

export function criarCliente(base) {
  const raiz = String(base || "").replace(/\/+$/, "");

  return {
    base: raiz,

    async saude(tempoLimite = 2500) {
      const resposta = await comTempoLimite(
        `${raiz}/health`,
        { headers: { Accept: "application/json" } },
        tempoLimite,
      );
      if (!resposta.ok) {
        throw new ErroApi("Serviço indisponível.", {
          status: resposta.status,
          tipo: "http",
        });
      }
      return resposta.json();
    },

    // 120 s: no plano gratuito do Render (0,15 CPU) uma resposta leva ~45 s, e o primeiro acesso
    // depois de o serviço dormir soma ~50 s para acordar.
    async conversar({ sessao, mensagem, fatos, tempoLimite = 120000 }) {
      const corpo = { session_id: sessao, message: mensagem };
      if (fatos && Object.keys(fatos).length) corpo.facts = fatos;

      const resposta = await comTempoLimite(
        `${raiz}/chat`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json", Accept: "application/json" },
          body: JSON.stringify(corpo),
        },
        tempoLimite,
      );

      if (!resposta.ok) {
        throw new ErroApi("O serviço respondeu com erro.", {
          status: resposta.status,
          tipo: "http",
        });
      }

      return resposta.json();
    },
    async listarPresetsAudio(conversaId, tempoLimite = 15000) {
      const resposta = await comTempoLimite(
        `${raiz}/api/v1/conversations/${encodeURIComponent(conversaId)}/audio/presets`,
        {
          credentials: "same-origin",
          headers: { Accept: "application/json" },
        },
        tempoLimite,
      );

      if (!resposta.ok) {
        throw new ErroApi("Não foi possível carregar os presets de áudio.", {
          status: resposta.status,
          tipo: "http",
        });
      }

      return resposta.json();
    },

    /**
     * Pergunta sobre a foto de um documento (Agente de Visão).
     */
    async conversarComImagem({ sessao, mensagem, imagem, fatos, tempoLimite = 150000 }) {
      const corpo = { session_id: sessao, imagem_base64: imagem, message: mensagem || "" };
      if (fatos && Object.keys(fatos).length) corpo.facts = fatos;

      const resposta = await comTempoLimite(
        `${raiz}/chat/imagem`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json", Accept: "application/json" },
          body: JSON.stringify(corpo),
        },
        tempoLimite,
      );

      if (!resposta.ok) {
        let detalhe = "Não foi possível analisar a foto.";
        if ([413, 415, 422].includes(resposta.status)) {
          try {
            const dados = await resposta.json();
            if (typeof dados?.detail === "string") detalhe = dados.detail;
          } catch {
            /* corpo sem JSON: fica a mensagem padrão */
          }
        }
        throw new ErroApi(detalhe, { status: resposta.status, tipo: "http" });
      }

      return resposta.json();
    },

    /**
     * Delegacias mais próximas. POST para não expor a localização em query string.
     */
    async servicosProximos(corpo, tempoLimite = 15000) {
      const resposta = await comTempoLimite(
        `${raiz}/services/nearby`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json", Accept: "application/json" },
          body: JSON.stringify(corpo),
        },
        tempoLimite,
      );

      if (!resposta.ok) {
        throw new ErroApi("Não foi possível consultar as delegacias.", {
          status: resposta.status,
          tipo: "http",
        });
      }

      return resposta.json();
    },

    async gerarAudioPreset({
      conversaId,
      presetId,
      variables = {},
      tempoLimite = 120000,
    }) {
      const resposta = await comTempoLimite(
        `${raiz}/api/v1/conversations/${encodeURIComponent(conversaId)}/audio/generate`,
        {
          method: "POST",
          credentials: "same-origin",
          headers: {
            "Content-Type": "application/json",
            Accept: "audio/wav",
          },
          body: JSON.stringify({
            preset_id: presetId,
            variables,
          }),
        },
        tempoLimite,
      );

      if (!resposta.ok) {
        throw new ErroApi("Não foi possível gerar o áudio.", {
          status: resposta.status,
          tipo: "http",
        });
      }

      return resposta.blob();
    },
  };
}
