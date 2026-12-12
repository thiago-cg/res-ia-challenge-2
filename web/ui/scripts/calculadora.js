/**
 * Motor da calculadora da fachada. Sem DOM: recebe teclas e devolve o que o visor mostra.
 *
 * Funciona como a calculadora comum do celular e do computador:
 *  - quatro operações com precedência (× e ÷ antes de + e −);
 *  - vírgula decimal e separador de milhar à brasileira;
 *  - C zera tudo, ⌫ apaga o último dígito, ± troca o sinal, % divide o número atual por 100;
 *  - depois do =, um dígito começa conta nova e um operador continua a partir do resultado.
 *
 * Além do visor, o motor guarda `digitado`: os dígitos tocados desde o último C, operador ou =,
 * do jeito que foram tocados (zeros à esquerda incluídos). A fachada usa isso para conferir o
 * código secreto quando a pessoa toca em = sem ter feito conta nenhuma.
 */

export const OPERADORES = ["+", "−", "×", "÷"];
export const MAX_DIGITOS = 15;
export const ERRO_DIVISAO = "Não é possível dividir por zero";

function arredondar(valor) {
  // 12 algarismos significativos escondem o ruído de ponto flutuante (0,1 + 0,2 = 0,3).
  return Number(valor.toPrecision(12));
}

function agrupar(inteiro) {
  return inteiro.replace(/\B(?=(\d{3})+(?!\d))/g, ".");
}

/** Formata a entrada crua ("-1234.5") como o visor mostra ("-1.234,5"). */
export function formatarEntrada(cru) {
  const negativo = cru.startsWith("-");
  const semSinal = negativo ? cru.slice(1) : cru;
  const [inteiro, decimal] = semSinal.split(".");
  const corpo = agrupar(inteiro) + (decimal !== undefined ? `,${decimal}` : "");
  return (negativo ? "-" : "") + corpo;
}

/** Formata um número calculado para o visor. */
export function formatarNumero(valor) {
  if (!Number.isFinite(valor)) return ERRO_DIVISAO;
  if (Object.is(valor, -0)) valor = 0;
  const absoluto = Math.abs(valor);
  if (absoluto !== 0 && (absoluto >= 1e15 || absoluto < 1e-9)) {
    return valor.toExponential(6).replace(".", ",").replace(/0+e/, "e").replace(",e", "e");
  }
  const texto = String(arredondar(valor));
  if (texto.includes("e")) {
    // toPrecision pode devolver notação científica para números pequenos.
    return formatarEntrada(arredondar(valor).toFixed(12).replace(/0+$/, "").replace(/\.$/, ""));
  }
  return formatarEntrada(texto);
}

/** Avalia [n, op, n, op, n] com × e ÷ antes de + e −. Lança erro na divisão por zero. */
export function avaliar(termos) {
  const parcelas = [termos[0]];
  const sinais = [];
  for (let i = 1; i < termos.length; i += 2) {
    const op = termos[i];
    const n = termos[i + 1];
    if (op === "×") {
      parcelas.push(parcelas.pop() * n);
    } else if (op === "÷") {
      if (n === 0) throw new RangeError(ERRO_DIVISAO);
      parcelas.push(parcelas.pop() / n);
    } else {
      sinais.push(op);
      parcelas.push(n);
    }
  }
  let total = parcelas[0];
  sinais.forEach((sinal, i) => {
    total = sinal === "+" ? total + parcelas[i + 1] : total - parcelas[i + 1];
  });
  return arredondar(total);
}

export function criarCalculadora() {
  let termos = []; // números e operadores já fechados
  let entrada = "0"; // número em edição, com "." como decimal
  let nova = true; // o próximo dígito substitui a entrada
  let contaFeita = ""; // expressão mostrada depois do =
  let erro = false;
  let digitado = ""; // null quando o número em edição deixou de ser só dígitos

  function zerar() {
    termos = [];
    entrada = "0";
    nova = true;
    contaFeita = "";
    erro = false;
    digitado = "";
  }

  function digito(d) {
    if (contaFeita) {
      termos = [];
      contaFeita = "";
    }
    if (nova) {
      entrada = d;
      nova = false;
    } else {
      const quantos = entrada.replace(/[-.]/g, "").length;
      if (quantos >= MAX_DIGITOS) return;
      entrada = entrada === "0" ? d : entrada === "-0" ? `-${d}` : entrada + d;
    }
    if (digitado !== null) digitado += d;
  }

  function virgula() {
    digitado = null; // número com vírgula, sinal ou % não é código
    if (contaFeita) {
      termos = [];
      contaFeita = "";
    }
    if (nova) {
      entrada = "0.";
      nova = false;
    } else if (!entrada.includes(".")) {
      entrada += ".";
    }
  }

  function operador(op) {
    digitado = "";
    if (contaFeita) {
      contaFeita = "";
      termos = [Number(entrada), op];
      nova = true;
      return;
    }
    if (nova && termos.length && OPERADORES.includes(termos[termos.length - 1])) {
      termos[termos.length - 1] = op; // trocou de ideia: substitui o operador
      return;
    }
    termos.push(Number(entrada), op);
    nova = true;
  }

  function apagar() {
    if (contaFeita || nova) {
      // Como no celular: depois do resultado, ⌫ não mexe no número calculado.
      return;
    }
    entrada = entrada.slice(0, -1);
    if (entrada === "" || entrada === "-") {
      entrada = "0";
      nova = true;
    }
    if (digitado !== null) digitado = digitado.slice(0, -1);
  }

  function sinal() {
    digitado = null; // número com vírgula, sinal ou % não é código
    if (contaFeita) {
      termos = [];
      contaFeita = "";
    }
    if (Number(entrada) === 0 && !entrada.includes(".")) return;
    entrada = entrada.startsWith("-") ? entrada.slice(1) : `-${entrada}`;
    nova = false;
  }

  function porcento() {
    digitado = null; // número com vírgula, sinal ou % não é código
    if (contaFeita) {
      termos = [];
      contaFeita = "";
    }
    entrada = String(arredondar(Number(entrada) / 100));
    nova = true;
  }

  function igual() {
    if (contaFeita) return;
    if (!termos.length) {
      contaFeita = `${formatarEntrada(entrada)} =`;
      entrada = String(Number(entrada));
      nova = true;
      return;
    }
    const lista = [...termos, Number(entrada)];
    contaFeita = `${expressaoDe(lista)} =`;
    try {
      entrada = String(avaliar(lista));
    } catch {
      erro = true;
    }
    termos = [];
    nova = true;
  }

  function expressaoDe(lista) {
    return lista
      .map((t) => (typeof t === "number" ? formatarNumero(t) : t))
      .join(" ");
  }

  /**
   * Aplica uma tecla. Devolve o estado do visor e, quando a tecla é "=", o `candidato`:
   * os dígitos tocados se a pessoa não fez conta nenhuma (só números e =), ou "".
   */
  function tecla(t) {
    let candidato = "";
    if (erro && t !== "C") zerar();
    if (/^\d$/.test(t)) digito(t);
    else if (t === ",") virgula();
    else if (OPERADORES.includes(t)) operador(t);
    else if (t === "⌫") apagar();
    else if (t === "±") sinal();
    else if (t === "%") porcento();
    else if (t === "C") zerar();
    else if (t === "=") {
      if (!termos.length && !contaFeita && digitado && /^\d+$/.test(digitado)) {
        candidato = digitado;
      }
      igual();
      digitado = "";
    }
    return { ...visor(), candidato };
  }

  function visor() {
    if (erro) return { expressao: contaFeita, resultado: ERRO_DIVISAO };
    const expressao = contaFeita || termos.map((t) => (typeof t === "number" ? formatarNumero(t) : t)).join(" ");
    const resultado = nova && entrada !== "0." ? formatarNumero(Number(entrada)) : formatarEntrada(entrada);
    return { expressao, resultado };
  }

  return { tecla, visor, zerar };
}
