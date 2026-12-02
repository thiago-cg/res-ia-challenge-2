"""Structured, privacy-aware logging for the legal RAG service.

Logs must identify a request through ``request_id``/``session_id`` instead of
user text. Question text is dropped unless ``LOG_QUESTION_TEXT=true`` and, even
then, PII is redacted. ``LOG_RETENTION_DAYS`` defaults to 7; ``0`` means no
persistence. The optional file sink (``LOG_FILE``) honors :func:`retention_days`
by rotating daily and keeping that many old files; this module never writes
question text on its own.
"""

from __future__ import annotations

import contextvars
import json
import logging
import os
import re
import uuid
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path
from typing import Any

DEFAULT_LOG_RETENTION_DAYS = 7
LOG_QUESTION_TEXT_ENV = "LOG_QUESTION_TEXT"
LOG_RETENTION_DAYS_ENV = "LOG_RETENTION_DAYS"
LOG_FILE_ENV = "LOG_FILE"
SERVICE_LOGGER_NAME = "src.obs"

request_id_var: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "request_id", default=None
)
session_id_var: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "session_id", default=None
)

_LOGGER = logging.getLogger(SERVICE_LOGGER_NAME)


class _RedactExceptionFilter(logging.Filter):
    """Replace tracebacks with a PII-redacted text before any handler formats."""

    _formatter = logging.Formatter()

    def filter(self, record: logging.LogRecord) -> bool:
        if record.exc_info:
            record.exc_text = redact_pii(self._formatter.formatException(record.exc_info))
            record.exc_info = None
        return True


_LOGGER.addFilter(_RedactExceptionFilter())

_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_CPF_RE = re.compile(r"(?<!\d)\d{3}[ .-]?\d{3}[ .-]?\d{3}[ .-]?\d{2}(?!\d)")
_PHONE_RE = re.compile(r"(?<!\d)\(?\d{2}\)?\s?9?\d{4}-?\d{4}(?!\d)")
_CEP_RE = re.compile(r"(?<!\d)\d{5}-?\d{3}(?!\d)")

_RESERVED_ATTRS = frozenset(
    {
        "name",
        "msg",
        "args",
        "levelname",
        "levelno",
        "pathname",
        "filename",
        "module",
        "exc_info",
        "exc_text",
        "stack_info",
        "lineno",
        "funcName",
        "created",
        "msecs",
        "relativeCreated",
        "thread",
        "threadName",
        "processName",
        "process",
        "taskName",
        "message",
        "asctime",
    }
)

_DROP = object()

_CONTENT_KEY_NAMES = frozenset(
    {
        "question",
        "questiontext",
        "userquestion",
        "pergunta",
        "perguntatexto",
        "query",
        "querytext",
        "message",
        "messagebody",
        "msg",
        "text",
        "input",
        "inputtext",
        "userinput",
        "utterance",
        "userutterance",
        "payload",
        "content",
        "body",
        "raw",
        "rawtext",
        "prompt",
        "systemprompt",
        "userprompt",
        "answer",
        "output",
        "resposta",
        "respostatexto",
        "conversation",
        "conversa",
        "history",
        "chatmessage",
        "transcript",
    }
)

_PII_KEY_NAMES = frozenset(
    {
        "cpf",
        "cpfnumber",
        "phone",
        "phonenumber",
        "telefone",
        "telefonenumber",
        "celular",
        "mobile",
        "email",
        "mail",
        "cep",
        "postalcode",
        "address",
        "endereco",
    }
)

_SAFE_FIELD_NAMES = frozenset(
    {
        "request_id",
        "session_id",
        "method",
        "path",
        "status",
        "status_code",
        "duration_ms",
        "elapsed_ms",
        "latency_ms",
        "error",
        "error_type",
        "source",
        "sources",
        "stage",
        "step",
        "model",
        "model_name",
        "prompt_version",
        "retrieval_path",
        "embedding_provider",
        "risk_level",
        "risk_classification",
        "risk_kind",
        "immediate",
        "signals",
        "subquestions",
        "retrieved_ids",
        "used_ids",
        "citation_ids",
        "doc_ids",
        "ids",
        "scores",
        "rerank_scores",
        "search_scores",
        "base_updated_at",
        "index_version",
        "verifier_result",
        "passed",
        "abstained",
        "abstencao",
        "motivo_abstencao",
        "count",
        "total",
        "offset",
        "limit",
        "cache_hit",
        "cached_tokens",
        "tokens",
        "token_count",
        "retry",
        "attempt",
        "found",
        "reason",
        "version",
        "duration",
        "n",
        "size",
        "bytes",
        # Monitoramento dos agentes (src/obs/monitor.py): rótulos fixos, nunca texto livre.
        "route",
        "outcome",
        "agent",
        "agents",
        "to",
        "kind",
        "decision",
    }
)

_SAFE_FIELD_SUFFIXES = (
    "_id",
    "_ids",
    "_ms",
    "_count",
    "_score",
    "_scores",
    "_version",
    "_at",
    "_length",
    "_tokens",
    "_model",
    "_provider",
    "_status",
)

_MANAGED_FIELDS = frozenset(
    {"ts", "level", "logger", "message", "request_id", "session_id", "event"}
)

_TRUTHY = frozenset({"1", "true", "yes", "on"})


def new_request_id() -> str:
    """Return an opaque request identifier without PII."""
    return uuid.uuid4().hex


def question_text_enabled() -> bool:
    """Whether opt-in question text logging is enabled (default: false)."""
    return os.getenv(LOG_QUESTION_TEXT_ENV, "false").strip().lower() in _TRUTHY


def retention_days() -> int:
    """Return the log retention window from ``LOG_RETENTION_DAYS``.

    Defaults to 7 days. ``0`` means no persistence; invalid values fall back to
    the default and negative values are clamped to zero.
    """
    raw = os.getenv(LOG_RETENTION_DAYS_ENV, str(DEFAULT_LOG_RETENTION_DAYS)).strip()
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_LOG_RETENTION_DAYS
    return max(value, 0)


def _valid_cpf(digits: str) -> bool:
    if len(digits) != 11 or len(set(digits)) == 1:
        return False
    for index in (9, 10):
        total = sum(
            int(digit) * (index + 1 - position) for position, digit in enumerate(digits[:index])
        )
        check = (total * 10) % 11
        if check == 10:
            check = 0
        if check != int(digits[index]):
            return False
    return True


def _looks_like_mobile(digits: str) -> bool:
    if len(digits) != 11:
        return False
    area_code = int(digits[:2])
    return 11 <= area_code <= 99 and digits[2] == "9"


def _replace_cpf(match: re.Match[str]) -> str:
    raw = match.group(0)
    digits = re.sub(r"\D", "", raw)
    if any(separator in raw for separator in " .-") or _valid_cpf(digits):
        return "[CPF]"
    if _looks_like_mobile(digits):
        return raw
    return "[CPF]"


def redact_pii(text: str) -> str:
    """Redact CPF, phone, e-mail and CEP from ``text``."""
    if not text:
        return text
    text = _EMAIL_RE.sub("[EMAIL]", text)
    text = _CPF_RE.sub(_replace_cpf, text)
    text = _PHONE_RE.sub("[TELEFONE]", text)
    text = _CEP_RE.sub("[CEP]", text)
    return text


def _normalize_key(key: str) -> str:
    return re.sub(r"[^a-z0-9]", "", key.lower())


def _is_safe_field_name(name: str) -> bool:
    lowered = name.strip().lower()
    return lowered in _SAFE_FIELD_NAMES or lowered.endswith(_SAFE_FIELD_SUFFIXES)


#: Identificadores gerados pelo próprio servidor: ``uuid4().hex`` (request_id) e o
#: ``trace_id`` de 12 caracteres. São hexadecimais aleatórios e não carregam PII, mas 15% deles
#: têm uma sequência de 8 a 11 dígitos que o redact_pii confundia com CEP, telefone ou CPF
#: (``6cc[TELEFONE]ca1a…``), e o log deixava de bater com o X-Request-ID devolvido. IDs vindos
#: do cliente já chegam redigidos por ``_sanitize_header_identifier`` no middleware.
_OWN_IDENTIFIER_RE = re.compile(r"[0-9a-f]{32}|[0-9a-f]{12}")


def _redact_identifier(value: Any) -> str:
    text = str(value)
    return text if _OWN_IDENTIFIER_RE.fullmatch(text) else redact_pii(text)


def _redact_optional_text(value: Any) -> str | None:
    if value is None:
        return None
    return redact_pii(str(value))


def _redact_message(message: str, request_id: str | None) -> str:
    """Filtra a mensagem sem mutilar o request_id desta requisição citado nela.

    Só o ID exato da requisição, no formato gerado pelo servidor, é preservado; qualquer
    outro texto da mensagem (inclusive um session_id vindo do cliente) passa pelo filtro.
    """

    if request_id and _OWN_IDENTIFIER_RE.fullmatch(request_id) and request_id in message:
        return request_id.join(redact_pii(parte) for parte in message.split(request_id))
    return redact_pii(message)


def _redact_optional_identifier(value: Any) -> str | None:
    if value is None:
        return None
    return _redact_identifier(value)


def _sanitize_value(value: Any, allow_question_text: bool) -> Any:
    if isinstance(value, str):
        return redact_pii(value)
    if isinstance(value, Mapping):
        return _sanitize_mapping(value, allow_question_text)
    if isinstance(value, (list, tuple, set, frozenset)):
        items: list[Any] = []
        for item in value:
            sanitized = _sanitize_value(item, allow_question_text)
            if sanitized is not _DROP:
                items.append(sanitized)
        return items
    if isinstance(value, (bool, int, float)) or value is None:
        return value
    return redact_pii(str(value))


def _sanitize_mapping(mapping: Mapping[Any, Any], allow_question_text: bool) -> dict[str, Any]:
    sanitized: dict[str, Any] = {}
    for key, value in mapping.items():
        name = str(key)
        normalized = _normalize_key(name)
        if normalized in _PII_KEY_NAMES:
            nested = _sanitize_value(value, allow_question_text)
            if nested is not _DROP:
                sanitized[name] = redact_pii(str(nested))
        elif normalized in _CONTENT_KEY_NAMES:
            if allow_question_text:
                sanitized[name] = redact_pii(str(value))
        else:
            nested = _sanitize_value(value, allow_question_text)
            if nested is not _DROP:
                sanitized[name] = nested
    return sanitized


def _sanitize_fields(fields: Mapping[str, Any]) -> dict[str, Any]:
    allow_question_text = question_text_enabled()
    sanitized: dict[str, Any] = {}
    for key, value in fields.items():
        name = str(key)
        normalized = _normalize_key(name)
        if normalized in _PII_KEY_NAMES:
            nested = _sanitize_value(value, allow_question_text)
            if nested is not _DROP:
                sanitized[name] = redact_pii(str(nested))
            continue
        if normalized in _CONTENT_KEY_NAMES:
            if allow_question_text:
                sanitized[name] = redact_pii(str(value))
            continue
        if not _is_safe_field_name(name):
            continue
        if isinstance(value, str) and name.lower().endswith("_id"):
            sanitized[name] = _redact_identifier(value)
            continue
        nested = _sanitize_value(value, allow_question_text)
        if nested is not _DROP:
            sanitized[name] = nested
    return sanitized


def _safe_extra_key(key: str) -> str:
    if key in _RESERVED_ATTRS or key == "event":
        return f"field_{key}"
    return key


def _record_extras(record: logging.LogRecord) -> dict[str, Any]:
    fields = {
        key: value
        for key, value in vars(record).items()
        if key not in _RESERVED_ATTRS and key not in _MANAGED_FIELDS and not key.startswith("_")
    }
    return _sanitize_fields(fields)


def log_event(event: str, *, level: int = logging.INFO, **fields: Any) -> None:
    """Log one structured event, redacting PII and dropping user content.

    Question/answer/body fields are omitted unless ``LOG_QUESTION_TEXT=true``;
    when enabled they are still passed through :func:`redact_pii`.
    """
    safe = _sanitize_fields(fields)
    extra: dict[str, Any] = {"event": event}
    for key, value in safe.items():
        extra[_safe_extra_key(key)] = value
    _LOGGER.log(level, event, extra=extra)


def _utc_timestamp() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class JsonFormatter(logging.Formatter):
    """Emit one JSON object per record with request/session context."""

    def format(self, record: logging.LogRecord) -> str:
        request_id = getattr(record, "request_id", None) or request_id_var.get()
        payload: dict[str, Any] = {
            "ts": _utc_timestamp(),
            "level": record.levelname,
            "logger": record.name,
            "message": _redact_message(record.getMessage(), request_id),
            "request_id": _redact_optional_identifier(request_id),
            "session_id": _redact_optional_identifier(
                getattr(record, "session_id", None) or session_id_var.get()
            ),
            "event": _redact_optional_text(getattr(record, "event", None)),
        }
        payload.update(_record_extras(record))
        exception_text = _exception_text(record, self)
        if exception_text:
            payload["exception"] = exception_text
        return json.dumps(payload, ensure_ascii=False, default=str)


def _exception_text(record: logging.LogRecord, formatter: logging.Formatter) -> str | None:
    if record.exc_info:
        return redact_pii(formatter.formatException(record.exc_info))
    if record.exc_text:
        return redact_pii(record.exc_text)
    return None


def _render_extra_value(value: Any) -> str:
    if isinstance(value, (str, int, float, bool)) or value is None:
        rendered = str(value)
    else:
        rendered = json.dumps(value, ensure_ascii=False, default=str)
    return rendered.replace("\r", " ").replace("\n", " ").replace("\t", " ")


class TextFormatter(logging.Formatter):
    """Human-readable fallback that still redacts PII and keeps safe extras."""

    def format(self, record: logging.LogRecord) -> str:
        request_id = _redact_optional_identifier(request_id_var.get()) or "-"
        session_id = _redact_optional_identifier(session_id_var.get()) or "-"
        parts = [
            _utc_timestamp(),
            record.levelname,
            record.name,
            f"request_id={request_id}",
            f"session_id={session_id}",
        ]
        event = _redact_optional_text(getattr(record, "event", None))
        if event:
            parts.append(f"event={event}")
        for key, value in _record_extras(record).items():
            parts.append(f"{key}={_render_extra_value(value)}")
        line = " ".join(parts) + " " + _redact_message(record.getMessage(), request_id_var.get())
        exception_text = _exception_text(record, self)
        if exception_text:
            line += "\n" + exception_text
        return line


def _coerce_level(level: str) -> int:
    resolved = logging.getLevelNamesMapping().get(str(level).upper())
    return resolved if resolved is not None else logging.INFO


class _ServiceHandler(logging.StreamHandler):
    """Stderr handler tagged so reconfigure replaces only our own handler."""

    _res_ia_obs = True


class _ServiceFileHandler(TimedRotatingFileHandler):
    """Arquivo JSON diário; guarda ``LOG_RETENTION_DAYS`` arquivos antigos e apaga o resto."""

    _res_ia_obs = True


def log_file_path() -> Path | None:
    """Destino do sink em arquivo (``LOG_FILE``), ou ``None`` quando não há persistência.

    ``LOG_RETENTION_DAYS=0`` vence ``LOG_FILE``: zero dias significa não gravar nada.
    """

    raw = os.getenv(LOG_FILE_ENV, "").strip()
    if not raw or retention_days() == 0:
        return None
    return Path(raw)


def configure_logging(level: str = "INFO", json_output: bool = True) -> None:
    """Configure one stderr handler on the root logger, plus the optional file sink.

    Idempotent: repeated calls replace the handlers installed by this module
    instead of stacking handlers. With ``LOG_FILE`` set, the same JSON lines go to
    a file rotated at midnight that keeps ``LOG_RETENTION_DAYS`` old files.
    """
    root = logging.getLogger()
    root.setLevel(_coerce_level(level))
    for handler in list(root.handlers):
        if getattr(handler, "_res_ia_obs", False):
            root.removeHandler(handler)
            handler.close()
    handler = _ServiceHandler()
    handler.setFormatter(JsonFormatter() if json_output else TextFormatter())
    root.addHandler(handler)

    destino = log_file_path()
    if destino is not None:
        destino.parent.mkdir(parents=True, exist_ok=True)
        arquivo = _ServiceFileHandler(
            destino, when="midnight", backupCount=retention_days(), encoding="utf-8", utc=True
        )
        arquivo.setFormatter(JsonFormatter())
        root.addHandler(arquivo)


@contextmanager
def bind_request_context(
    request_id: str | None = None, session_id: str | None = None
) -> Iterator[tuple[str, str | None]]:
    """Bind request/session IDs to the current context for downstream logs."""
    bound_request_id = request_id or new_request_id()
    request_token = request_id_var.set(bound_request_id)
    session_token = session_id_var.set(session_id)
    try:
        yield bound_request_id, session_id
    finally:
        session_id_var.reset(session_token)
        request_id_var.reset(request_token)
