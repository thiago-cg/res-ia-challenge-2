/**
 * Foto anexada a uma pergunta (Semana 5).
 *
 * A foto é lida aqui, no aparelho: vira um data URL para a miniatura, para o envio ao Agente de
 * Visão e para a Pasta segura, e ganha um código SHA-256 calculado sobre os bytes originais. O
 * código aparece no relatório e permite mostrar depois que a imagem guardada é a mesma enviada.
 *
 * Só JPEG, PNG e WebP de até 5 MB, reconhecidos pelos primeiros bytes, como no servidor.
 */

export const TIPOS_IMAGEM = ["image/jpeg", "image/png", "image/webp"];
export const TAMANHO_MAX_IMAGEM = 5 * 1024 * 1024;

const DATA_URL = /^data:image\/(jpeg|png|webp);base64,[A-Za-z0-9+/]+={0,2}$/;
const HEX64 = /^[0-9a-f]{64}$/;

export class ErroAnexo extends Error {
  constructor(mensagem) {
    super(mensagem);
    this.name = "ErroAnexo";
  }
}

export function tipoPelosBytes(bytes) {
  const b = bytes instanceof Uint8Array ? bytes : new Uint8Array(bytes);
  if (b[0] === 0xff && b[1] === 0xd8 && b[2] === 0xff) return "image/jpeg";
  if (b[0] === 0x89 && b[1] === 0x50 && b[2] === 0x4e && b[3] === 0x47) return "image/png";
  const riff = String.fromCharCode(...b.slice(0, 4));
  const webp = String.fromCharCode(...b.slice(8, 12));
  if (riff === "RIFF" && webp === "WEBP") return "image/webp";
  return null;
}

function paraBase64(bytes) {
  let binario = "";
  const passo = 0x8000;
  for (let i = 0; i < bytes.length; i += passo) {
    binario += String.fromCharCode(...bytes.subarray(i, i + passo));
  }
  return btoa(binario);
}

async function sha256(bytes) {
  const resumo = await globalThis.crypto.subtle.digest("SHA-256", bytes);
  return [...new Uint8Array(resumo)].map((x) => x.toString(16).padStart(2, "0")).join("");
}

function nomeSeguro(nome) {
  return String(nome || "foto").replace(/[\u0000-\u001f]/g, "").slice(0, 120) || "foto";
}

/** Lê um File/Blob escolhido pela pessoa. Lança ErroAnexo com a mensagem para a tela. */
export async function lerImagem(arquivo) {
  if (!arquivo || typeof arquivo.arrayBuffer !== "function") throw new ErroAnexo("Nenhuma foto escolhida.");
  if (arquivo.size > TAMANHO_MAX_IMAGEM) throw new ErroAnexo("A foto passa de 5 MB. Escolha uma foto menor.");
  const bytes = new Uint8Array(await arquivo.arrayBuffer());
  if (!bytes.length) throw new ErroAnexo("A foto está vazia.");
  const mime = tipoPelosBytes(bytes);
  if (!mime) throw new ErroAnexo("Envie a foto em JPEG, PNG ou WebP.");
  return {
    mime,
    nome: nomeSeguro(arquivo.name),
    tamanho: bytes.length,
    sha256: await sha256(bytes),
    dataUrl: `data:${mime};base64,${paraBase64(bytes)}`,
  };
}

/**
 * Devolve a imagem só com campos conhecidos e um data URL de imagem válido, ou null.
 * É o que permite colocar o data URL num atributo src sem abrir porta para script.
 */
export function normalizarImagem(imagem) {
  if (!imagem || typeof imagem !== "object") return null;
  const { mime, dataUrl } = imagem;
  if (!TIPOS_IMAGEM.includes(mime) || typeof dataUrl !== "string") return null;
  if (!dataUrl.startsWith(`data:${mime};base64,`) || !DATA_URL.test(dataUrl)) return null;
  return {
    mime,
    nome: nomeSeguro(imagem.nome),
    tamanho: Number.isFinite(imagem.tamanho) ? imagem.tamanho : null,
    sha256: HEX64.test(String(imagem.sha256 ?? "")) ? imagem.sha256 : null,
    dataUrl,
  };
}

/** Rótulo curto: "foto.jpg · 812 KB". */
export function descreverImagem(imagem) {
  const kb = imagem?.tamanho ? ` · ${Math.max(1, Math.round(imagem.tamanho / 1024))} KB` : "";
  return `${imagem?.nome || "foto"}${kb}`;
}
