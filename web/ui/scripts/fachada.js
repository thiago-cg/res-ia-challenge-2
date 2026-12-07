/**
 * Fachada: a página abre como uma calculadora comum. A Zelia só aparece com o código secreto.
 *
 * - Primeiro acesso: um aviso explica o disfarce e a pessoa cria o código na própria calculadora
 *   (digita, toca em =, repete para confirmar).
 * - Depois: digitar o código e tocar em = abre a Zelia. Qualquer outra coisa é só uma conta.
 * - Esqueceu o código: segurar ⌫ por 3 segundos oferece criar outro (apaga o código e o histórico
 *   de conversa deste aparelho; a Pasta segura continua trancada pelo PIN dela).
 * - O código da Zelia (`app.js`) só é carregado depois do desbloqueio.
 * - Com a Zelia aberta, ficar mais de 5 minutos fora da aba volta para a calculadora.
 */

import { criarCalculadora } from "./calculadora.js";
import { MAX_DIGITOS, MIN_DIGITOS, codigoValido, criarCodigoSecreto } from "./codigo-secreto.js";
import { voltarParaCalculadora } from "./saida.js";

export const SEGURAR_PARA_REDEFINIR_MS = 3000;
export const TRANCAR_APOS_MS = 5 * 60 * 1000;
const COR_CALCULADORA = "#000000";
const COR_ZELIA = "#F5F0E7";

const $ = (id) => document.getElementById(id);

const el = {
  fachada: $("fachada"),
  expressao: $("calc-expressao"),
  resultado: $("calc-resultado"),
  dica: $("calc-dica"),
  teclas: $("calc-teclas"),
  apagar: document.querySelector('[data-tecla="⌫"]'),
  aviso: $("calc-aviso"),
  avisoBoasVindas: $("calc-aviso-boas-vindas"),
  avisoRedefinir: $("calc-aviso-redefinir"),
  avisoSemHttps: $("calc-aviso-sem-https"),
  corTema: $("cor-tema"),
  sairRapido: $("sair-rapido"),
};

const calc = criarCalculadora();
let codigo = null;
let modo = "normal"; // "normal" | "criar" | "confirmar"
let primeiro = "";
let ocupado = false;
let aberta = false;

try {
  codigo = criarCodigoSecreto({ armazem: window.localStorage });
} catch {
  codigo = null;
}

function mostrar({ expressao, resultado }) {
  el.expressao.textContent = expressao;
  el.resultado.textContent = resultado;
  // Números longos encolhem, como no celular.
  const tamanho = resultado.length;
  el.resultado.dataset.tamanho = tamanho > 14 ? "p" : tamanho > 9 ? "m" : "g";
}

function limparVisor() {
  calc.zerar();
  mostrar(calc.visor());
}

function dica(texto) {
  el.dica.textContent = texto;
  el.dica.hidden = !texto;
}

function abrirAviso(qual) {
  for (const parte of [el.avisoBoasVindas, el.avisoRedefinir, el.avisoSemHttps]) {
    parte.hidden = parte !== qual;
  }
  if (!el.aviso.open) el.aviso.showModal();
}

function fecharAviso() {
  if (el.aviso.open) el.aviso.close();
}

function comecarCriacao() {
  modo = "criar";
  primeiro = "";
  limparVisor();
  dica(`Novo código: digite de ${MIN_DIGITOS} a ${MAX_DIGITOS} números e toque em =`);
}

async function entrar() {
  aberta = true;
  modo = "normal";
  limparVisor();
  dica("");
  document.body.classList.remove("fachada-ativa");
  el.corTema?.setAttribute("content", COR_ZELIA);
  vigiarAba();
  await import("./app.js");
}

async function tratarIgual(candidato) {
  if (modo === "criar") {
    if (!codigoValido(candidato)) {
      limparVisor();
      dica(`Use só números, de ${MIN_DIGITOS} a ${MAX_DIGITOS}, e toque em =`);
      return;
    }
    primeiro = candidato;
    modo = "confirmar";
    limparVisor();
    dica("Digite o mesmo código de novo e toque em =");
    return;
  }

  if (modo === "confirmar") {
    if (candidato !== primeiro) {
      comecarCriacao();
      dica("Os códigos não são iguais. Digite um novo código e toque em =");
      return;
    }
    await codigo.definir(primeiro);
    primeiro = "";
    await entrar();
    return;
  }

  if (codigo?.existe() && codigoValido(candidato) && (await codigo.conferir(candidato))) {
    await entrar();
  }
}

async function pressionar(tecla) {
  if (aberta || ocupado || el.aviso.open) return;
  const estado = calc.tecla(tecla);
  mostrar(estado);
  if (tecla !== "=") return;
  if (modo === "normal" && !estado.candidato) return;
  ocupado = true;
  try {
    await tratarIgual(estado.candidato);
  } finally {
    ocupado = false;
  }
}

// --- Segurar ⌫ para redefinir --------------------------------------------------------------

let timerSegurar = null;
let segurou = false;

function comecarSegurar() {
  segurou = false;
  clearTimeout(timerSegurar);
  timerSegurar = setTimeout(() => {
    segurou = true;
    if (codigo && codigo.existe() && modo === "normal") abrirAviso(el.avisoRedefinir);
  }, SEGURAR_PARA_REDEFINIR_MS);
}

function pararSegurar() {
  clearTimeout(timerSegurar);
  timerSegurar = null;
}

el.apagar.addEventListener("pointerdown", comecarSegurar);
for (const evento of ["pointerup", "pointerleave", "pointercancel"]) {
  el.apagar.addEventListener(evento, pararSegurar);
}
// Segurar no celular não deve abrir o menu de contexto.
el.apagar.addEventListener("contextmenu", (e) => e.preventDefault());

el.teclas.addEventListener("click", (evento) => {
  const botao = evento.target.closest("[data-tecla]");
  if (!botao) return;
  if (botao === el.apagar && segurou) {
    segurou = false; // o toque longo não apaga dígito
    return;
  }
  pressionar(botao.dataset.tecla);
});

// --- Teclado (computador) --------------------------------------------------------------------

const TECLADO = {
  "+": "+",
  "-": "−",
  "*": "×",
  x: "×",
  X: "×",
  "/": "÷",
  "%": "%",
  ",": ",",
  ".": ",",
  Enter: "=",
  "=": "=",
  Backspace: "⌫",
  Escape: "C",
  Delete: "C",
};

document.addEventListener("keydown", (evento) => {
  if (aberta || el.aviso.open || evento.ctrlKey || evento.metaKey || evento.altKey) return;
  const tecla = /^\d$/.test(evento.key) ? evento.key : TECLADO[evento.key];
  if (!tecla) return;
  evento.preventDefault();
  if (tecla === "⌫") {
    if (evento.repeat) return;
    comecarSegurar();
  }
  pressionar(tecla);
});

document.addEventListener("keyup", (evento) => {
  if (evento.key === "Backspace") pararSegurar();
});

// --- Avisos ---------------------------------------------------------------------------------

el.aviso.addEventListener("click", (evento) => {
  const acao = evento.target.closest("[data-aviso]")?.dataset.aviso;
  if (acao === "criar") {
    fecharAviso();
    comecarCriacao();
  } else if (acao === "redefinir") {
    codigo.redefinir();
    fecharAviso();
    comecarCriacao();
  } else if (acao === "cancelar") {
    fecharAviso();
  }
});

// No primeiro acesso o aviso não fecha com Esc: sem código, não há como entrar depois.
el.aviso.addEventListener("cancel", (evento) => {
  if (!el.avisoRedefinir.hidden) return;
  evento.preventDefault();
});

// --- Trancar depois de muito tempo fora da aba -----------------------------------------------

function vigiarAba() {
  let saiuEm = 0;
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) {
      saiuEm = Date.now();
    } else if (saiuEm && Date.now() - saiuEm > TRANCAR_APOS_MS) {
      voltarParaCalculadora();
    }
  });
}

// Botão "Sair" do topo da Zelia: um toque e volta para a calculadora.
el.sairRapido?.addEventListener("click", () => voltarParaCalculadora());

// --- Início -----------------------------------------------------------------------------------

mostrar(calc.visor());
if (!codigo) {
  abrirAviso(el.avisoSemHttps);
} else if (!codigo.existe()) {
  abrirAviso(el.avisoBoasVindas);
}
