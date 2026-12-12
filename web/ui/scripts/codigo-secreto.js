/**
 * Código secreto que abre a Zelia a partir da calculadora.
 *
 * - É criado no primeiro acesso (4 a 8 dígitos) e vale para sempre neste aparelho.
 * - Nunca é guardado em claro: fica só o resumo PBKDF2-SHA-256 com sal aleatório.
 * - Redefinir apaga o código e o histórico de conversa deste aparelho. A Pasta segura não é
 *   apagada e continua trancada pelo PIN dela: quem redefinir o código não lê o que está lá.
 *
 * Sem DOM. O armazenamento é injetado (localStorage no navegador, um Map nos testes).
 */

export const CHAVE_CODIGO = "calc.ajustes.v1";
/** Chaves que a Zelia grava no aparelho e que a redefinição apaga. */
export const CHAVES_DA_CONVERSA = ["zelia.historico.v1", "zelia.preferencias.v1"];
export const MIN_DIGITOS = 4;
export const MAX_DIGITOS = 8;
const VOLTAS = 150_000;

export function codigoValido(codigo) {
  return typeof codigo === "string" && new RegExp(`^\\d{${MIN_DIGITOS},${MAX_DIGITOS}}$`).test(codigo);
}

function paraHex(bytes) {
  return Array.from(new Uint8Array(bytes), (b) => b.toString(16).padStart(2, "0")).join("");
}

function deHex(hex) {
  return new Uint8Array(hex.match(/../g).map((par) => parseInt(par, 16)));
}

async function resumir(codigo, sal, cripto) {
  const chave = await cripto.subtle.importKey(
    "raw",
    new TextEncoder().encode(codigo),
    "PBKDF2",
    false,
    ["deriveBits"],
  );
  const bits = await cripto.subtle.deriveBits(
    { name: "PBKDF2", hash: "SHA-256", salt: sal, iterations: VOLTAS },
    chave,
    256,
  );
  return paraHex(bits);
}

function iguaisEmTempoConstante(a, b) {
  if (a.length !== b.length) return false;
  let diferenca = 0;
  for (let i = 0; i < a.length; i += 1) diferenca |= a.charCodeAt(i) ^ b.charCodeAt(i);
  return diferenca === 0;
}

export function criarCodigoSecreto({ armazem, cripto = globalThis.crypto } = {}) {
  if (!cripto?.subtle) {
    // WebCrypto só existe em HTTPS ou localhost. Abrir por http://IP-da-rede não funciona.
    throw new Error("Este navegador precisa de HTTPS para proteger o código.");
  }

  function lerRegistro() {
    try {
      const bruto = JSON.parse(armazem.getItem(CHAVE_CODIGO) || "null");
      if (bruto && typeof bruto.sal === "string" && typeof bruto.resumo === "string") return bruto;
    } catch {
      /* registro corrompido conta como inexistente */
    }
    return null;
  }

  return {
    existe() {
      return lerRegistro() !== null;
    },

    async definir(codigo) {
      if (!codigoValido(codigo)) {
        throw new RangeError(`O código precisa ter de ${MIN_DIGITOS} a ${MAX_DIGITOS} números.`);
      }
      const sal = cripto.getRandomValues(new Uint8Array(16));
      const resumo = await resumir(codigo, sal, cripto);
      armazem.setItem(
        CHAVE_CODIGO,
        JSON.stringify({ v: 1, sal: paraHex(sal), resumo, voltas: VOLTAS }),
      );
    },

    async conferir(codigo) {
      const registro = lerRegistro();
      if (!registro || !codigoValido(codigo)) return false;
      const resumo = await resumir(codigo, deHex(registro.sal), cripto);
      return iguaisEmTempoConstante(resumo, registro.resumo);
    },

    /** Apaga o código e a conversa guardada neste aparelho. Não toca na Pasta segura. */
    redefinir() {
      armazem.removeItem(CHAVE_CODIGO);
      for (const chave of CHAVES_DA_CONVERSA) armazem.removeItem(chave);
    },
  };
}
