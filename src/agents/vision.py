"""Agente de Visão (Semana 5): lê a foto de um documento e devolve texto para o fluxo jurídico.

O agente não responde nada sozinho. Ele transforma a foto em uma ``LeituraImagem`` (tipo do
documento, texto legível e um resumo curto), com dados pessoais trocados por marcadores, e o
orquestrador junta essa leitura à pergunta da usuária antes da Recuperação. Assim as citações
continuam saindo só da base jurídica e passando pelo Verificador.

Três regras ficam no código, não no modelo:

- só JPEG, PNG e WebP de até 5 MB entram, reconhecidos pelos primeiros bytes e não pela extensão;
- os metadados (EXIF, XMP, texto embutido) saem antes de a imagem ir ao provedor, porque podem
  carregar a localização GPS de onde a foto foi tirada;
- foto de pessoa ou de lesão não é analisada, e leitura incerta não segue para a resposta.
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
import re
import struct
import time
from typing import Annotated, Any, Final, Literal, Protocol

import httpx
from pydantic import BaseModel, BeforeValidator, ConfigDict, ValidationError

from src.agents.base import ORCHESTRATOR, AgentMessage
from src.contracts import Answer
from src.generate.fallback import GUIDANCE_REFERRALS, GUIDANCE_STEPS
from src.generate.llm import _wait_for_slot
from src.obs.logging import redact_pii
from src.retrieve.citations import detect_norm_hint
from src.textnorm import normalize_citation_forms

logger = logging.getLogger(__name__)

TAMANHO_MAX_BYTES: Final = 5 * 1024 * 1024
#: Base64 cresce 4/3; a margem cobre o preenchimento.
TAMANHO_MAX_BASE64: Final = (TAMANHO_MAX_BYTES * 4) // 3 + 8
LIMITE_TEXTO_EXTRAIDO: Final = 6000
LIMITE_TRECHO_BUSCA: Final = 3000

PERGUNTA_PADRAO: Final = "O que este documento significa para mim e quais são os meus direitos?"

TipoDocumento = Literal[
    "decisao_judicial",
    "medida_protetiva",
    "intimacao",
    "boletim_ocorrencia",
    "outro_documento",
    "nao_documento",
]

ROTULOS: Final[dict[str, str]] = {
    "decisao_judicial": "decisão judicial",
    "medida_protetiva": "decisão de medida protetiva",
    "intimacao": "intimação",
    "boletim_ocorrencia": "boletim de ocorrência",
    "outro_documento": "documento",
    "nao_documento": "imagem sem documento",
}

MotivoSemLeitura = Literal[
    "imagem_ilegivel", "imagem_fora_do_escopo", "visao_indisponivel", "visao_desligada"
]


# --------------------------------------------------------------------------- validação
class ImagemInvalida(ValueError):
    """Arquivo recusado antes de chegar a qualquer agente. ``status`` é o código HTTP."""

    def __init__(self, mensagem: str, *, status: int) -> None:
        super().__init__(mensagem)
        self.mensagem = mensagem
        self.status = status


def detectar_mime(dados: bytes) -> str | None:
    if dados[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if dados[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if dados[:4] == b"RIFF" and dados[8:12] == b"WEBP":
        return "image/webp"
    return None


def decodificar_base64(texto: str) -> bytes:
    """Aceita base64 puro ou um data URL (``data:image/png;base64,...``)."""

    if texto.startswith("data:"):
        _, _, texto = texto.partition(",")
    try:
        return base64.b64decode(texto, validate=True)
    except (binascii.Error, ValueError):
        raise ImagemInvalida("A imagem não está em base64 válido.", status=422) from None


def validar_imagem(dados: bytes) -> str:
    """Devolve o tipo da imagem ou lança ``ImagemInvalida``."""

    if not dados:
        raise ImagemInvalida("A imagem está vazia.", status=422)
    if len(dados) > TAMANHO_MAX_BYTES:
        raise ImagemInvalida("A imagem passa de 5 MB. Envie uma foto menor.", status=413)
    mime = detectar_mime(dados)
    if mime is None:
        raise ImagemInvalida("Envie a foto em JPEG, PNG ou WebP.", status=415)
    return mime


# --------------------------------------------------------------------------- metadados
# APP2 (perfil de cor ICC) e APP14 (transformação de cor da Adobe) mudam como a imagem é
# decodificada; os demais segmentos de aplicação e os comentários só carregam metadados.
_JPEG_MANTER: Final = {0xE0, 0xE2, 0xEE}
_PNG_REMOVER: Final = {b"eXIf", b"tEXt", b"zTXt", b"iTXt", b"tIME"}
_WEBP_REMOVER: Final = {b"EXIF", b"XMP "}


def remover_metadados(dados: bytes, mime: str) -> bytes:
    try:
        if mime == "image/jpeg":
            return _jpeg_sem_metadados(dados)
        if mime == "image/png":
            return _png_sem_metadados(dados)
        if mime == "image/webp":
            return _webp_sem_metadados(dados)
    except (IndexError, struct.error):
        pass
    raise ImagemInvalida("A imagem parece corrompida.", status=422)


def _jpeg_sem_metadados(dados: bytes) -> bytes:
    saida = bytearray(dados[:2])
    i = 2
    while i < len(dados):
        if dados[i] != 0xFF:
            raise IndexError("marcador JPEG esperado")
        marcador = dados[i + 1]
        if marcador == 0xFF:  # preenchimento entre marcadores
            i += 1
            continue
        if marcador == 0xD9 or 0xD0 <= marcador <= 0xD7 or marcador == 0x01:
            saida += dados[i : i + 2]
            i += 2
            continue
        (tamanho,) = struct.unpack(">H", dados[i + 2 : i + 4])
        fim = i + 2 + tamanho
        if fim > len(dados):
            raise IndexError("segmento JPEG truncado")
        metadado = (0xE1 <= marcador <= 0xEF and marcador not in _JPEG_MANTER) or marcador == 0xFE
        if not metadado:
            saida += dados[i:fim]
        if marcador == 0xDA:  # início dos dados da imagem: o resto é copiado como está
            saida += dados[fim:]
            return bytes(saida)
        i = fim
    return bytes(saida)


def _png_sem_metadados(dados: bytes) -> bytes:
    saida = bytearray(dados[:8])
    i = 8
    while i < len(dados):
        (tamanho,) = struct.unpack(">I", dados[i : i + 4])
        tipo = dados[i + 4 : i + 8]
        fim = i + 12 + tamanho
        if fim > len(dados):
            raise IndexError("bloco PNG truncado")
        if tipo not in _PNG_REMOVER:
            saida += dados[i:fim]
        i = fim
        if tipo == b"IEND":
            break
    return bytes(saida)


def _webp_sem_metadados(dados: bytes) -> bytes:
    blocos = bytearray()
    i = 12
    while i + 8 <= len(dados):
        tipo = dados[i : i + 4]
        (tamanho,) = struct.unpack("<I", dados[i + 4 : i + 8])
        fim = i + 8 + tamanho + (tamanho & 1)
        if i + 8 + tamanho > len(dados):
            raise IndexError("bloco WebP truncado")
        if tipo not in _WEBP_REMOVER:
            bloco = bytearray(dados[i:fim])
            if tipo == b"VP8X":
                bloco[8] &= ~0x0C & 0xFF  # desliga as flags de EXIF (0x08) e XMP (0x04)
            blocos += bloco
        i = fim
    return b"RIFF" + struct.pack("<I", 4 + len(blocos)) + b"WEBP" + bytes(blocos)


# --------------------------------------------------------------------------- leitura
def _cortar(limite: int) -> BeforeValidator:
    return BeforeValidator(lambda v: v[:limite] if isinstance(v, str) else v)


class LeituraImagem(BaseModel):
    """O que o modelo de visão devolve. Campo desconhecido é erro."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    tipo_documento: TipoDocumento
    legivel: bool
    texto_extraido: Annotated[str, _cortar(LIMITE_TEXTO_EXTRAIDO)] = ""
    resumo: Annotated[str, _cortar(600)] = ""
    contem_pessoa_ou_lesao: bool = False
    confianca: Literal["alta", "media", "baixa"]

    def sem_dados_pessoais(self) -> LeituraImagem:
        """Segunda barreira, determinística: o prompt já pede marcadores no lugar dos dados."""

        return self.model_copy(
            update={
                "texto_extraido": redact_pii(self.texto_extraido),
                "resumo": redact_pii(self.resumo),
            }
        )


def compor_mensagem(pergunta: str, leitura: LeituraImagem) -> str:
    """Texto para o Agente de Resposta: a pergunta da usuária e um trecho do documento."""

    trecho = leitura.texto_extraido[:LIMITE_TRECHO_BUSCA].strip()
    rotulo = ROTULOS[leitura.tipo_documento]
    return f"{pergunta.strip()}\n\nTrecho do documento enviado ({rotulo}):\n{trecho}"


_ARTIGO_NO_DOCUMENTO = re.compile(r"\bartigo\s+(\d+)(?:-([a-z]))?\b")
_NORMA_COM_PREPOSICAO: Final[dict[str, str]] = {
    "lmp": "da Lei nº 11.340/2006",
    "cp": "do Código Penal",
    "cpp": "do Código de Processo Penal",
    "cf": "da Constituição Federal",
}


def dispositivo_citado(texto: str) -> str | None:
    """Primeiro artigo do documento que vem acompanhado da lei, no nível do artigo.

    Uma decisão cita "art. 22, incisos II e III, da Lei nº 11.340/2006" e depois outros
    artigos. O leitor de citação explícita da Recuperação foi feito para uma pergunta com
    um dispositivo só: diante do texto inteiro, mistura incisos e letras e monta um
    dispositivo que não existe, e a resposta vira abstenção. Por isso a busca recebe só
    "art. 22 da Lei nº 11.340/2006".
    """

    normalizado = normalize_citation_forms(texto)
    for achado in _ARTIGO_NO_DOCUMENTO.finditer(normalizado):
        norma = detect_norm_hint(normalizado[achado.end() : achado.end() + 160])
        if norma in _NORMA_COM_PREPOSICAO:
            sufixo = f"-{achado.group(2).upper()}" if achado.group(2) else ""
            return f"art. {achado.group(1)}{sufixo} {_NORMA_COM_PREPOSICAO[norma]}"
    return None


def consulta_de_busca(pergunta: str, leitura: LeituraImagem) -> str:
    """Texto para a Recuperação: pergunta, tipo e resumo do documento e o artigo citado."""

    partes = [pergunta.strip()]
    resumo = leitura.resumo.strip()
    partes.append(f"Documento enviado: {ROTULOS[leitura.tipo_documento]}. {resumo}".strip())
    citado = dispositivo_citado(leitura.texto_extraido)
    if citado:
        partes.append(f"Dispositivo citado no documento: {citado}.")
    return "\n".join(partes)


_RESPOSTAS: Final[dict[str, str]] = {
    "imagem_ilegivel": (
        "Não consegui ler o documento da foto com segurança. Tente outra foto, com boa luz, "
        "o papel inteiro aparecendo e o texto em foco. Se preferir, digite o trecho que você "
        "quer entender."
    ),
    "imagem_fora_do_escopo": (
        "Eu não analiso fotos de pessoas ou de lesões. Se você se machucou, procure atendimento "
        "de saúde. Para registrar o que aconteceu, a delegacia (de preferência a DEAM) pode "
        "fazer o boletim de ocorrência, e a foto pode ficar guardada na Pasta segura como prova. "
        "Se você está em perigo agora, ligue 190."
    ),
    "visao_indisponivel": (
        "Não consegui analisar a foto agora. Você pode tentar de novo em instantes ou digitar "
        "o trecho do documento que quer entender."
    ),
    "visao_desligada": (
        "A análise de fotos não está disponível neste serviço. Digite o trecho do documento "
        "que você quer entender."
    ),
}


def resposta_sem_leitura(motivo: str) -> Answer:
    return Answer(
        resposta=_RESPOSTAS.get(motivo, _RESPOSTAS["visao_indisponivel"]),
        citacoes=[],
        proximos_passos=list(GUIDANCE_STEPS),
        encaminhamentos=[dict(item) for item in GUIDANCE_REFERRALS],
        premissas=[],
        nivel_confianca="baixo",
        abstencao=True,
        motivo_abstencao=motivo,
    )


# --------------------------------------------------------------------------- clientes
class VisionUnavailable(Exception):
    """O provedor de visão não respondeu depois das novas tentativas."""


class VisionClient(Protocol):
    model_name: str

    def ler(self, imagem: bytes, mime: str, *, timeout: float = 60) -> str: ...


PROMPT_VISAO: Final = """\
Você é o Agente de Visão da ZELIA, assistente de apoio a mulheres em situação de violência \
doméstica. Você recebe a foto de um documento e só lê e descreve. Não dê orientação jurídica.

Regras:
1. Transcreva o texto legível que importa para entender o documento (até 3000 caracteres), \
mantendo exatamente números de leis, artigos, incisos, prazos e datas.
2. Troque dados pessoais por marcadores: nomes de pessoas por [NOME], CPF por [CPF], RG por \
[RG], endereços por [ENDERECO], telefones por [TELEFONE] e números de processo por [PROCESSO].
3. Se a foto mostrar uma pessoa, uma parte do corpo ou uma lesão, não descreva nada: \
use contem_pessoa_ou_lesao=true, tipo_documento="nao_documento" e texto_extraido vazio.
4. Não invente texto que não está visível. Se não der para ler com segurança, use legivel=false.
5. resumo: uma ou duas frases neutras sobre o que o documento é, sem dados pessoais.

Responda somente com um objeto JSON, sem texto antes ou depois, com estas chaves:
{"tipo_documento": "decisao_judicial" | "medida_protetiva" | "intimacao" | \
"boletim_ocorrencia" | "outro_documento" | "nao_documento",
 "legivel": true | false,
 "texto_extraido": "...",
 "resumo": "...",
 "contem_pessoa_ou_lesao": true | false,
 "confianca": "alta" | "media" | "baixa"}"""


class MockVision:
    """Leitor determinístico para testes e para o modo offline: devolve a leitura que recebeu."""

    model_name = "mock-visao"

    def __init__(self, leitura: LeituraImagem | dict[str, Any] | None = None) -> None:
        if leitura is None:
            leitura = {
                "tipo_documento": "outro_documento",
                "legivel": True,
                "texto_extraido": "Documento de exemplo (leitura simulada).",
                "resumo": "Leitura simulada para testes.",
                "confianca": "media",
            }
        self.leitura = leitura if isinstance(leitura, LeituraImagem) else LeituraImagem(**leitura)
        self.chamadas: list[tuple[int, str]] = []

    def ler(self, imagem: bytes, mime: str, *, timeout: float = 60) -> str:
        self.chamadas.append((len(imagem), mime))
        return self.leitura.model_dump_json()


class OpenRouterVision:
    """Chama um modelo com entrada de imagem pelo endpoint de chat do OpenRouter.

    Cada chamada monta o próprio corpo: os endpoints síncronos do FastAPI rodam em threads,
    e guardar a imagem no objeto misturaria pedidos de pessoas diferentes.
    """

    def __init__(
        self,
        *,
        api_key: str,
        model_name: str,
        base_url: str = "https://openrouter.ai/api/v1",
        max_retries: int = 2,
        backoff_base: float = 0.5,
        min_interval: float = 0.0,
        data_collection: str = "deny",
        zdr: bool = True,
        client: httpx.Client | None = None,
    ) -> None:
        if not api_key:
            raise ValueError("OPENROUTER_API_KEY é obrigatória para VISION_PROVIDER=openrouter.")
        self.model_name = model_name
        self._url = f"{base_url.rstrip('/')}/chat/completions"
        self._api_key = api_key
        self._max_retries = max_retries
        self._backoff_base = backoff_base
        self._min_interval = min_interval
        self._provider = {"data_collection": data_collection, "zdr": zdr}
        self._client = client or httpx.Client()

    def _corpo(self, imagem: bytes, mime: str) -> dict[str, Any]:
        data_url = f"data:{mime};base64,{base64.b64encode(imagem).decode('ascii')}"
        return {
            "model": self.model_name,
            "messages": [
                {"role": "system", "content": PROMPT_VISAO},
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "Leia o documento desta foto."},
                        {"type": "image_url", "image_url": {"url": data_url}},
                    ],
                },
            ],
            "temperature": 0,
            "max_tokens": 1500,
            "provider": self._provider,
        }

    def ler(self, imagem: bytes, mime: str, *, timeout: float = 60) -> str:
        corpo = self._corpo(imagem, mime)
        cabecalhos = {"Authorization": f"Bearer {self._api_key}"}
        ultimo = "desconhecido"
        for tentativa in range(self._max_retries + 1):
            _wait_for_slot(self._min_interval)
            try:
                resposta = self._client.post(
                    self._url, json=corpo, headers=cabecalhos, timeout=timeout
                )
            except httpx.HTTPError as exc:
                ultimo = type(exc).__name__
            else:
                if resposta.status_code == 429 or resposta.status_code >= 500:
                    ultimo = f"status {resposta.status_code}"
                elif resposta.status_code >= 400:
                    raise VisionUnavailable(f"status {resposta.status_code}")
                else:
                    try:
                        conteudo = resposta.json()["choices"][0]["message"]["content"]
                    except (KeyError, IndexError, TypeError, ValueError) as exc:
                        raise VisionUnavailable("resposta inesperada") from exc
                    if not isinstance(conteudo, str) or not conteudo:
                        raise VisionUnavailable("resposta vazia")
                    return conteudo
            logger.warning("vision_retry attempt=%s error=%s", tentativa + 1, ultimo)
            if tentativa < self._max_retries and self._backoff_base > 0:
                time.sleep(self._backoff_base * (2**tentativa))
        raise VisionUnavailable(ultimo)


def get_vision(settings: object) -> VisionClient | None:
    """Monta o leitor configurado. ``None`` significa análise de foto desligada."""

    provider = str(getattr(settings, "vision_provider", "auto"))
    if provider == "auto":
        llm = str(getattr(settings, "llm_provider", "mock"))
        provider = "openrouter" if llm == "openrouter" else "mock"
    if provider == "desligado":
        return None
    if provider == "mock":
        return MockVision()
    return OpenRouterVision(
        api_key=str(getattr(settings, "openrouter_api_key", "") or ""),
        model_name=str(getattr(settings, "openrouter_vision_model", "") or "openai/gpt-4o-mini"),
        base_url=str(
            getattr(settings, "openrouter_base_url", "") or "https://openrouter.ai/api/v1"
        ),
        max_retries=int(getattr(settings, "openrouter_max_retries", 2)),
        min_interval=float(getattr(settings, "llm_min_interval_seconds", 0.0) or 0.0),
        data_collection=str(getattr(settings, "openrouter_data_collection", "deny")),
        zdr=bool(getattr(settings, "openrouter_zdr", True)),
    )


# --------------------------------------------------------------------------- agente
_JSON_RE = re.compile(r"\{.*\}", re.DOTALL)


def _interpretar(bruto: str) -> LeituraImagem:
    """O modelo às vezes embrulha o JSON em ```json ... ```; pega o objeto de fora a fora."""

    achado = _JSON_RE.search(bruto)
    if achado is None:
        raise ValueError("sem JSON")
    return LeituraImagem(**json.loads(achado.group(0)))


class VisionAgent:
    name = "visao"
    responsibility = (
        "Ler a foto de um documento (decisão, intimação, boletim de ocorrência) e devolver o "
        "texto legível sem dados pessoais. Recusa foto de pessoa ou de lesão e leitura incerta."
    )

    def __init__(self, client: VisionClient | None, *, timeout: float = 60) -> None:
        self._client = client
        self._timeout = timeout

    def read(self, imagem: bytes, mime: str, *, trace_id: str = "") -> AgentMessage:
        if self._client is None:
            return self._sem_leitura("visao_desligada", "análise de fotos desligada", trace_id)

        try:
            limpa = remover_metadados(imagem, mime)
        except ImagemInvalida:
            return self._sem_leitura("imagem_ilegivel", "arquivo corrompido", trace_id)
        try:
            bruto = self._client.ler(limpa, mime, timeout=self._timeout)
        except VisionUnavailable:
            return self._sem_leitura(
                "visao_indisponivel", "provedor de visão indisponível", trace_id
            )
        try:
            leitura = _interpretar(bruto).sem_dados_pessoais()
        except (ValueError, ValidationError):
            return self._sem_leitura("visao_indisponivel", "leitura em formato inválido", trace_id)

        if leitura.contem_pessoa_ou_lesao or leitura.tipo_documento == "nao_documento":
            return self._sem_leitura(
                "imagem_fora_do_escopo", "foto sem documento: não analisada", trace_id
            )
        incerta = leitura.confianca == "baixa" or not leitura.texto_extraido.strip()
        if not leitura.legivel or incerta:
            return self._sem_leitura(
                "imagem_ilegivel",
                f"leitura incerta (confiança {leitura.confianca})",
                trace_id,
                leitura=leitura,
            )
        return AgentMessage(
            sender=self.name,
            recipient="recuperacao",
            kind="entrada_normalizada",
            decision=(f"{ROTULOS[leitura.tipo_documento]} lida, confiança {leitura.confianca}"),
            payload={"leitura": leitura},
            trace_id=trace_id,
        )

    def _sem_leitura(
        self,
        motivo: MotivoSemLeitura,
        decisao: str,
        trace_id: str,
        *,
        leitura: LeituraImagem | None = None,
    ) -> AgentMessage:
        return AgentMessage(
            sender=self.name,
            recipient=ORCHESTRATOR,
            kind="entrada_ilegivel" if motivo == "imagem_ilegivel" else "imagem_nao_analisada",
            decision=decisao,
            payload={"motivo": motivo, "leitura": leitura},
            trace_id=trace_id,
        )
