import assert from "node:assert/strict";
import { webcrypto } from "node:crypto";
import test from "node:test";

import {
  avaliar,
  criarCalculadora,
  ERRO_DIVISAO,
  formatarNumero,
} from "../../web/ui/scripts/calculadora.js";
import {
  CHAVE_CODIGO,
  codigoValido,
  criarCodigoSecreto,
} from "../../web/ui/scripts/codigo-secreto.js";
import { enderecoDaCalculadora, voltarParaCalculadora } from "../../web/ui/scripts/saida.js";

function teclar(calc, sequencia) {
  let estado;
  for (const t of sequencia) estado = calc.tecla(t);
  return estado;
}

function armazemFalso() {
  const dados = new Map();
  return {
    dados,
    getItem: (k) => (dados.has(k) ? dados.get(k) : null),
    setItem: (k, v) => dados.set(k, String(v)),
    removeItem: (k) => dados.delete(k),
  };
}

// --- calculadora ------------------------------------------------------------------------------

test("faz conta com precedência: 2 + 3 × 4 = 14", () => {
  const calc = criarCalculadora();
  const estado = teclar(calc, ["2", "+", "3", "×", "4", "="]);
  assert.equal(estado.resultado, "14");
  assert.equal(estado.expressao, "2 + 3 × 4 =");
});

test("vírgula decimal e sem ruído de ponto flutuante: 0,1 + 0,2 = 0,3", () => {
  const calc = criarCalculadora();
  assert.equal(teclar(calc, ["0", ",", "1", "+", "0", ",", "2", "="]).resultado, "0,3");
});

test("separador de milhar à brasileira", () => {
  const calc = criarCalculadora();
  assert.equal(teclar(calc, ["1", "2", "3", "4", "5", "6", "7"]).resultado, "1.234.567");
  assert.equal(formatarNumero(-9876.5), "-9.876,5");
});

test("divisão por zero mostra a mensagem e a próxima tecla recomeça", () => {
  const calc = criarCalculadora();
  assert.equal(teclar(calc, ["8", "÷", "0", "="]).resultado, ERRO_DIVISAO);
  assert.equal(calc.tecla("5").resultado, "5");
});

test("trocar de operador substitui o anterior", () => {
  const calc = criarCalculadora();
  assert.equal(teclar(calc, ["9", "+", "×", "2", "="]).resultado, "18");
});

test("depois do =, operador continua do resultado e dígito começa conta nova", () => {
  const calc = criarCalculadora();
  teclar(calc, ["5", "+", "5", "="]);
  assert.equal(teclar(calc, ["×", "3", "="]).resultado, "30");
  assert.equal(teclar(calc, ["7"]).resultado, "7");
  assert.equal(calc.visor().expressao, "");
});

test("⌫ apaga o último dígito, ± troca o sinal, % divide por 100, C zera", () => {
  const calc = criarCalculadora();
  assert.equal(teclar(calc, ["1", "2", "3", "⌫"]).resultado, "12");
  assert.equal(calc.tecla("±").resultado, "-12");
  assert.equal(calc.tecla("%").resultado, "-0,12");
  assert.equal(calc.tecla("C").resultado, "0");
});

test("avaliar respeita a ordem e lança na divisão por zero", () => {
  assert.equal(avaliar([10, "−", 4, "÷", 2]), 8);
  assert.throws(() => avaliar([1, "÷", 0]), RangeError);
});

// --- candidato a código ----------------------------------------------------------------------

test("só números e = viram candidato, com zeros à esquerda", () => {
  const calc = criarCalculadora();
  assert.equal(teclar(calc, ["0", "4", "1", "9", "="]).candidato, "0419");
});

test("conta de verdade nunca vira candidato", () => {
  const calc = criarCalculadora();
  assert.equal(teclar(calc, ["1", "9", "+", "0", "7", "="]).candidato, "");
  assert.equal(teclar(calc, ["1", "9", ",", "0", "7", "="]).candidato, "");
  assert.equal(teclar(calc, ["="]).candidato, "");
});

test("⌫ corrige o candidato", () => {
  const calc = criarCalculadora();
  assert.equal(teclar(calc, ["1", "2", "3", "9", "⌫", "4", "="]).candidato, "1234");
});

// --- código secreto --------------------------------------------------------------------------

test("valida tamanho e formato do código", () => {
  assert.ok(codigoValido("1234"));
  assert.ok(codigoValido("01234567"));
  assert.ok(!codigoValido("123"));
  assert.ok(!codigoValido("123456789"));
  assert.ok(!codigoValido("12a4"));
});

test("define, confere e nunca guarda o código em claro", async () => {
  const armazem = armazemFalso();
  const codigo = criarCodigoSecreto({ armazem, cripto: webcrypto });
  assert.equal(codigo.existe(), false);
  await codigo.definir("2580");
  assert.equal(codigo.existe(), true);
  assert.ok(!armazem.getItem(CHAVE_CODIGO).includes("2580"));
  assert.equal(await codigo.conferir("2580"), true);
  assert.equal(await codigo.conferir("2581"), false);
  assert.equal(await codigo.conferir("abc"), false);
});

test("mesmo código gera resumos diferentes (sal aleatório)", async () => {
  const a = armazemFalso();
  const b = armazemFalso();
  await criarCodigoSecreto({ armazem: a, cripto: webcrypto }).definir("1111");
  await criarCodigoSecreto({ armazem: b, cripto: webcrypto }).definir("1111");
  assert.notEqual(a.getItem(CHAVE_CODIGO), b.getItem(CHAVE_CODIGO));
});

test("redefinir apaga código e histórico, mas não a Pasta segura", async () => {
  const armazem = armazemFalso();
  armazem.setItem("zelia.historico.v1", "[]");
  armazem.setItem("zelia.preferencias.v1", "{}");
  armazem.setItem("outra.coisa", "fica");
  const codigo = criarCodigoSecreto({ armazem, cripto: webcrypto });
  await codigo.definir("9999");
  codigo.redefinir();
  assert.equal(codigo.existe(), false);
  assert.equal(armazem.getItem("zelia.historico.v1"), null);
  assert.equal(armazem.getItem("zelia.preferencias.v1"), null);
  assert.equal(armazem.getItem("outra.coisa"), "fica");
});

test("registro corrompido conta como sem código", () => {
  const armazem = armazemFalso();
  armazem.setItem(CHAVE_CODIGO, "{quebrado");
  assert.equal(criarCodigoSecreto({ armazem, cripto: webcrypto }).existe(), false);
});

test("sem WebCrypto (http fora do localhost) recusa em vez de guardar mal", () => {
  assert.throws(() => criarCodigoSecreto({ armazem: armazemFalso(), cripto: {} }));
});

// --- saída rápida ----------------------------------------------------------------------------

test("saída rápida volta ao mesmo endereço, sem #, sem exemplo, mantendo demo/api", () => {
  assert.equal(
    enderecoDaCalculadora("https://x.app/app/?demo=1&exemplo=medida#conversa"),
    "https://x.app/app/?demo=1",
  );
});

test("saída rápida usa replace (não deixa a Zelia no voltar)", () => {
  const chamadas = [];
  voltarParaCalculadora({ href: "https://x.app/", replace: (u) => chamadas.push(u) });
  assert.deepEqual(chamadas, ["https://x.app/"]);
});
