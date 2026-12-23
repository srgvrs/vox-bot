"""Cliente async para APIs compatibles con OpenAI Chat Completions.

- Sin dependencias nuevas: usa aiohttp.
- AIChain prueba entradas en orden, con circuit breaker por entrada.
- 429: pausa según Retry-After (o 60 s) y pasa a la siguiente.
- 401/403: desactiva la entrada hasta reiniciar.
- Timeout/5xx: un reintento y luego la siguiente.
- No registra el contenido de los mensajes.
"""
import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Any

import aiohttp

from ai import estado
from config import settings

logger = logging.getLogger(__name__)

# Mensaje genérico cuando todos los proveedores fallan.
AI_UNAVAILABLE_MESSAGE = "Ahora mismo no puedo responder, intenta en un rato"

# Mensaje cuando Groq falla y DeepSeek está desactivado por comando.
DEEPSEEK_OFF_ERROR = (
    "Groq no respondió y DeepSeek está desactivado (usa /deepseek on)"
)

# Mensajes específicos según la causa real del fallo (los usa cogs.chat).
AI_QUOTA_BOTH_MESSAGE = (
    "Me quedé sin tokens en las dos APIs. Intenta más tarde."
)
AI_QUOTA_GROQ_DEEPSEEK_OFF_MESSAGE = (
    "Groq llegó a su límite y DeepSeek está desactivado. "
    "Usa /deepseek on o intenta más tarde."
)
AI_CONNECT_ERROR_MESSAGE = (
    "No pude conectar con la IA. Intenta de nuevo en un momento."
)


def deepseek_activo() -> bool:
    """True si DeepSeek está permitido (clave 'deepseek' en estado.json).

    Se comprueba en cada petición, no solo al arrancar.
    """
    return bool(estado.leer("deepseek", True))


def openrouter_model_override() -> str | None:
    """Modelo de OpenRouter elegido con /modelo, o None si no hay override.

    Se lee de estado.json en cada construcción de la cadena, así que un
    cambio con /modelo aplica sin reiniciar el bot.
    """
    value = estado.leer("openrouter_model", None)
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def set_deepseek(valor: bool) -> None:
    """Activa o desactiva DeepSeek y persiste el estado."""
    estado.guardar("deepseek", bool(valor))
    logger.info("DeepSeek %s.", "activado" if valor else "desactivado")

_DEFAULT_RETRY_AFTER_S = 60
_CIRCUIT_FAILURES = 3
_CIRCUIT_SECONDS = 300

# Tope de tokens de salida para las respuestas del chat. Configurable en un
# solo lugar. Los modelos de razonamiento (p. ej. openai/gpt-oss-* en Groq)
# cuentan sus tokens internos contra este límite, por eso es holgado.
CHAT_MAX_TOKENS = 1500

# Modelos de Groq que son de razonamiento y aceptan `reasoning_effort`.
_GROQ_REASONING_PREFIXES = ("openai/gpt-oss-",)

# Nombres legibles para mostrar en el pie de los embeds.
_PROVIDER_LABELS = {
    "groq": "Groq",
    "groq_qwen": "Groq · Qwen",
    "groq_openai": "Groq · OpenAI",
    "gemini": "Gemini",
    "openrouter": "OpenRouter",
    "deepseek": "DeepSeek",
}

# Precios estimados en USD por 1M de tokens (entrada, salida).
# Actualizar si el proveedor cambia sus tarifas. Solo se usa para mostrar
# un costo aproximado en Discord; no es un dato de facturación.
_PRICING_PER_MILLION: dict[str, tuple[float, float]] = {
    "deepseek-chat": (0.27, 1.10),
    "deepseek-reasoner": (0.55, 2.19),
}

# Acumulado diario en memoria (UTC) por proveedor: tokens y costo estimado.
# Se reinicia al cambiar de día o al reiniciar el bot.
_daily_usage: dict[str, dict[str, float]] = {}
_daily_usage_date: str = ""


def _today_utc() -> str:
    return time.strftime("%Y-%m-%d", time.gmtime())


def record_usage(
    provider: str,
    prompt_tokens: int,
    completion_tokens: int,
    cost_usd: float | None,
) -> None:
    """Acumula el uso del día para el proveedor indicado."""
    global _daily_usage_date
    today = _today_utc()
    if _daily_usage_date != today:
        _daily_usage.clear()
        _daily_usage_date = today
    bucket = _daily_usage.setdefault(
        provider,
        {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "cost_usd": 0.0},
    )
    bucket["calls"] += 1
    bucket["prompt_tokens"] += prompt_tokens
    bucket["completion_tokens"] += completion_tokens
    if cost_usd is not None:
        bucket["cost_usd"] += cost_usd


def daily_usage() -> dict[str, dict[str, float]]:
    """Devuelve una copia del acumulado del día actual."""
    if _daily_usage_date != _today_utc():
        return {}
    return {k: dict(v) for k, v in _daily_usage.items()}


class AIError(Exception):
    """Error del cliente de IA con causa estructurada.

    `kind` distingue los casos que el usuario debe ver con mensajes
    distintos:
      - "quota_both": Groq y DeepSeek fallaron por límite/saldo.
      - "quota_groq_deepseek_off": Groq por límite y DeepSeek desactivado.
      - "other": cualquier otro fallo (red, 5xx, timeout, etc.).

    `failures` guarda, por proveedor, el último fallo observado
    (status HTTP y detalle) para el log. Nunca contiene API keys.
    """

    def __init__(
        self,
        message: str,
        *,
        kind: str = "other",
        failures: dict[str, "ProviderFailure"] | None = None,
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.failures: dict[str, ProviderFailure] = failures or {}


@dataclass
class ProviderFailure:
    """Último fallo observado de un proveedor (para log y diagnóstico)."""

    provider: str
    status: int | None = None
    detail: str = ""
    # True si el fallo fue por límite de cuota/saldo (429 o 402).
    quota: bool = False


@dataclass
class AIEntry:
    """Una entrada de proveedor+modelo configurada."""

    provider: str
    base_url: str
    api_key: str
    model: str
    # Estado del circuit breaker.
    failures: int = 0
    skip_until: float = 0.0
    disabled: bool = False

    @property
    def label(self) -> str:
        return f"{self.provider}:{self.model}"


@dataclass
class AIResult:
    """Resultado de una consulta a la cadena."""

    text: str
    provider: str
    model: str
    elapsed_s: float
    provider_label: str = ""
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cost_usd: float | None = None
    # Mensaje crudo del asistente (para reenviarlo en el bucle de tool calls).
    raw_message: dict[str, Any] | None = None
    # Lista de tool_calls si el modelo pidió herramientas; None si no.
    tool_calls: list[dict[str, Any]] | None = None
    # True si la respuesta se truncó por límite de tokens (finish_reason=length).
    truncated: bool = False


@dataclass
class AIChain:
    """Cadena de proveedores con circuit breaker y fallback."""

    entries: list[AIEntry] = field(default_factory=list)
    last_provider: str | None = None
    last_model: str | None = None

    def __post_init__(self) -> None:
        if not self.entries:
            self.entries = _build_entries()

    # --- Estado -----------------------------------------------------------

    def _is_skipped(self, entry: AIEntry) -> bool:
        if entry.disabled:
            return True
        return time.monotonic() < entry.skip_until

    def _record_failure(self, entry: AIEntry) -> None:
        entry.failures += 1
        if entry.failures >= _CIRCUIT_FAILURES:
            entry.skip_until = time.monotonic() + _CIRCUIT_SECONDS
            logger.warning(
                "IA: %s en pausa %ss tras %d fallos",
                entry.label,
                _CIRCUIT_SECONDS,
                entry.failures,
            )

    def _record_success(self, entry: AIEntry) -> None:
        entry.failures = 0
        entry.skip_until = 0.0

    def _disable(self, entry: AIEntry, reason: str) -> None:
        entry.disabled = True
        logger.warning("IA: %s desactivado hasta reiniciar (%s)", entry.label, reason)

    def clear_disabled(self, provider: str) -> None:
        """Limpia la marca 'desactivado hasta reiniciar' de un proveedor.

        Se usa al reactivar DeepSeek con /deepseek on para reintentar sin
        reiniciar el bot.
        """
        target = provider.strip().lower()
        for entry in self.entries:
            if entry.provider == target and entry.disabled:
                entry.disabled = False
                entry.failures = 0
                entry.skip_until = 0.0
                logger.info("IA: %s reactivado manualmente.", entry.label)

    def is_disabled(self, provider: str) -> bool:
        """True si el proveedor está marcado como desactivado hasta reiniciar."""
        target = provider.strip().lower()
        return any(
            e.provider == target and e.disabled for e in self.entries
        )

    def _order_entries(self, preferred_provider: str | None) -> list[AIEntry]:
        """Reordena las entradas para intentar primero el proveedor preferido."""
        if not preferred_provider:
            return list(self.entries)
        preferred = preferred_provider.strip().lower()
        first = [e for e in self.entries if e.provider == preferred]
        rest = [e for e in self.entries if e.provider != preferred]
        return first + rest

    def status(self) -> dict[str, Any]:
        """Resumen para /chat estado."""
        now = time.monotonic()
        paused: list[str] = []
        disabled: list[str] = []
        for entry in self.entries:
            if entry.disabled:
                disabled.append(entry.label)
            elif entry.skip_until > now:
                paused.append(f"{entry.label} ({int(entry.skip_until - now)}s)")
        return {
            "last_provider": self.last_provider,
            "last_model": self.last_model,
            "paused": paused,
            "disabled": disabled,
        }

    # --- Consulta ---------------------------------------------------------

    async def ask(
        self,
        messages: list[dict[str, Any]],
        session: aiohttp.ClientSession,
        preferred_provider: str | None = None,
        tools: list[dict[str, Any]] | None = None,
        model_override: str | None = None,
    ) -> AIResult:
        """Prueba las entradas en orden. Lanza AIError si todas fallan.

        Si `preferred_provider` está indicado, se intenta primero esa entrada
        y luego el resto de la cadena como respaldo.

        Si `tools` está indicado, se envía al modelo como herramientas
        disponibles (formato OpenAI). La respuesta puede traer `tool_calls`
        en lugar de texto; el llamador decide qué hacer con ellas.
        """
        if not self.entries:
            raise AIError("No hay proveedores de IA configurados.")

        ordered = self._order_entries(preferred_provider)
        deepseek_on = deepseek_activo()
        failures: dict[str, ProviderFailure] = {}
        for entry in ordered:
            if entry.provider == "deepseek" and not deepseek_on:
                continue
            if self._is_skipped(entry):
                continue
            # Si el llamador pide un modelo concreto para el proveedor
            # preferido, se usa solo en esa entrada (no en los respaldos).
            effective_entry = entry
            if (
                model_override
                and preferred_provider
                and entry.provider == preferred_provider.strip().lower()
            ):
                effective_entry = AIEntry(
                    provider=entry.provider,
                    base_url=entry.base_url,
                    api_key=entry.api_key,
                    model=model_override,
                    failures=entry.failures,
                    skip_until=entry.skip_until,
                    disabled=entry.disabled,
                )
            try:
                result = await self._ask_entry(
                    effective_entry, messages, session, tools
                )
            except _PermanentError as exc:
                failures[entry.provider] = ProviderFailure(
                    provider=entry.provider,
                    status=exc.status,
                    detail=str(exc),
                    quota=False,
                )
                self._disable(entry, str(exc))
                continue
            except _RateLimited as exc:
                wait = exc.retry_after or _DEFAULT_RETRY_AFTER_S
                entry.skip_until = time.monotonic() + wait
                failures[entry.provider] = ProviderFailure(
                    provider=entry.provider,
                    status=exc.status,
                    detail=str(exc),
                    quota=True,
                )
                logger.warning(
                    "IA: %s limitado (HTTP %s); pausa %ss · detalle=%s",
                    entry.label,
                    exc.status,
                    wait,
                    exc.detail,
                )
                continue
            except _TransientError as exc:
                failures[entry.provider] = ProviderFailure(
                    provider=entry.provider,
                    status=exc.status,
                    detail=str(exc),
                    quota=False,
                )
                logger.warning(
                    "IA: %s fallo transitorio (HTTP %s): %s",
                    entry.label,
                    exc.status,
                    exc,
                )
                self._record_failure(entry)
                continue
            self._record_success(entry)
            self.last_provider = effective_entry.provider
            self.last_model = effective_entry.model
            record_usage(
                effective_entry.provider,
                result.prompt_tokens,
                result.completion_tokens,
                result.cost_usd,
            )
            logger.info(
                "IA: respondió %s (modelo=%s) en %.2fs",
                effective_entry.label,
                effective_entry.model,
                result.elapsed_s,
            )
            return result

        # Clasificar la causa real del fallo para que el llamador muestre
        # el mensaje adecuado al usuario.
        kind = _classify_failure(failures, deepseek_on)
        if kind == "quota_both":
            raise AIError(
                AI_QUOTA_BOTH_MESSAGE, kind=kind, failures=failures
            )
        if kind == "quota_groq_deepseek_off":
            raise AIError(
                AI_QUOTA_GROQ_DEEPSEEK_OFF_MESSAGE,
                kind=kind,
                failures=failures,
            )
        # Si Groq falló y DeepSeek está desactivado, mensaje específico.
        if not deepseek_on and any(
            e.provider.startswith("groq") for e in self.entries
        ):
            raise AIError(
                DEEPSEEK_OFF_ERROR, kind="other", failures=failures
            )
        raise AIError(
            AI_CONNECT_ERROR_MESSAGE, kind="other", failures=failures
        )

    async def _ask_entry(
        self,
        entry: AIEntry,
        messages: list[dict[str, Any]],
        session: aiohttp.ClientSession,
        tools: list[dict[str, Any]] | None = None,
    ) -> AIResult:
        """Una llamada con un reintento ante timeout/5xx.

        Si la respuesta se trunca por límite de tokens (finish_reason=length),
        se reintenta una vez con el doble de max_tokens. Si vuelve a truncarse,
        se devuelve marcada con `truncated=True`.
        """
        last_exc: Exception | None = None
        max_tokens = CHAT_MAX_TOKENS
        for attempt in range(2):
            start = time.monotonic()
            try:
                (
                    text,
                    usage,
                    raw_message,
                    tool_calls,
                    finish_reason,
                ) = await _post_chat(
                    entry, messages, session, tools, max_tokens=max_tokens
                )
            except _PermanentError:
                raise
            except _RateLimited:
                raise
            except _TransientError as exc:
                last_exc = exc
                if attempt == 0:
                    await asyncio.sleep(1.0)
                    continue
                raise
            logger.info(
                "IA: %s finish_reason=%s completion_tokens=%d max_tokens=%d",
                entry.label,
                finish_reason,
                usage[1],
                max_tokens,
            )
            truncated = finish_reason == "length"
            if truncated and attempt == 0:
                # Reintentar una vez con el doble de tokens.
                max_tokens = CHAT_MAX_TOKENS * 2
                logger.warning(
                    "IA: %s respuesta truncada (finish_reason=length); "
                    "reintentando con max_tokens=%d",
                    entry.label,
                    max_tokens,
                )
                continue
            return AIResult(
                text=text,
                provider=entry.provider,
                model=entry.model,
                elapsed_s=time.monotonic() - start,
                provider_label=_PROVIDER_LABELS.get(
                    entry.provider, entry.provider
                ),
                prompt_tokens=usage[0],
                completion_tokens=usage[1],
                cost_usd=_estimate_cost(entry.model, usage[0], usage[1]),
                raw_message=raw_message,
                tool_calls=tool_calls,
                truncated=truncated,
            )
        raise _TransientError(str(last_exc) if last_exc else "fallo desconocido")


class _PermanentError(Exception):
    """401/403: no reintentar, desactivar."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class _RateLimited(Exception):
    """429/402: pausar según Retry-After (o saldo insuficiente)."""

    def __init__(
        self,
        retry_after: int | None,
        status: int = 429,
        detail: str = "",
    ) -> None:
        super().__init__("rate limited")
        self.retry_after = retry_after
        self.status = status
        self.detail = detail


class _TransientError(Exception):
    """Timeout, 5xx o error de red."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


def _classify_failure(
    failures: dict[str, ProviderFailure], deepseek_on: bool
) -> str:
    """Clasifica el fallo agregado de todos los proveedores.

    - "quota_both": todos los proveedores activos fallaron por límite/saldo.
    - "quota_groq_deepseek_off": Groq por límite y DeepSeek desactivado
      (sin otros proveedores activos que hayan respondido).
    - "other": cualquier otro caso.
    """
    groq_failures = [
        f for p, f in failures.items() if p.startswith("groq")
    ]
    deepseek_failure = failures.get("deepseek")
    groq_quota = bool(groq_failures) and all(f.quota for f in groq_failures)
    if groq_quota and not deepseek_on:
        return "quota_groq_deepseek_off"
    # "Sin tokens" solo si TODOS los proveedores que fallaron lo hicieron
    # por cuota/saldo (Groq, Gemini, OpenRouter, DeepSeek...).
    if failures and all(f.quota for f in failures.values()):
        return "quota_both"
    return "other"


def _is_groq_reasoning_model(entry: AIEntry) -> bool:
    """True si es un modelo de razonamiento de Groq (openai/gpt-oss-*)."""
    if not entry.provider.startswith("groq"):
        return False
    model = (entry.model or "").lower()
    return any(model.startswith(p) for p in _GROQ_REASONING_PREFIXES)


async def _post_chat(
    entry: AIEntry,
    messages: list[dict[str, Any]],
    session: aiohttp.ClientSession,
    tools: list[dict[str, Any]] | None = None,
    max_tokens: int | None = None,
) -> tuple[
    str,
    tuple[int, int],
    dict[str, Any],
    list[dict[str, Any]] | None,
    str | None,
]:
    url = entry.base_url.rstrip("/") + "/chat/completions"
    payload: dict[str, Any] = {
        "model": entry.model,
        "messages": messages,
        "max_tokens": max_tokens if max_tokens is not None else CHAT_MAX_TOKENS,
        "temperature": 0.6,
    }
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = "auto"
    if _is_groq_reasoning_model(entry):
        # Los modelos de razonamiento de Groq aceptan reasoning_effort; con
        # "low" gastan menos tokens internos y dejan más para la respuesta.
        payload["reasoning_effort"] = "low"
    headers = {
        "Authorization": f"Bearer {entry.api_key}",
        "Content-Type": "application/json",
    }
    timeout = aiohttp.ClientTimeout(total=settings.ai_timeout_seconds)
    try:
        async with session.post(
            url, json=payload, headers=headers, timeout=timeout
        ) as resp:
            if resp.status in (401, 403):
                body = await resp.text()
                raise _PermanentError(
                    f"HTTP {resp.status}: {body[:200]}", status=resp.status
                )
            if resp.status in (429, 402):
                # 429 = límite de cuota; 402 = saldo insuficiente (DeepSeek).
                body = await resp.text()
                retry_after = _parse_retry_after(
                    resp.headers.get("Retry-After")
                )
                raise _RateLimited(
                    retry_after,
                    status=resp.status,
                    detail=body[:200],
                )
            if resp.status >= 500:
                body = await resp.text()
                raise _TransientError(
                    f"HTTP {resp.status}: {body[:200]}", status=resp.status
                )
            if resp.status >= 400:
                body = await resp.text()
                raise _TransientError(
                    f"HTTP {resp.status}: {body[:200]}", status=resp.status
                )
            data = await resp.json()
    except asyncio.TimeoutError as exc:
        raise _TransientError("timeout") from exc
    except aiohttp.ClientError as exc:
        raise _TransientError(f"red: {exc}") from exc

    try:
        choice = data["choices"][0]
        message = choice["message"]
    except (KeyError, IndexError, TypeError) as exc:
        raise _TransientError("respuesta inválida") from exc
    if not isinstance(message, dict):
        raise _TransientError("respuesta inválida")
    finish_reason = choice.get("finish_reason") if isinstance(choice, dict) else None

    content = message.get("content")
    tool_calls = message.get("tool_calls")
    if tool_calls:
        # El modelo pidió herramientas: no exigimos texto.
        if not isinstance(tool_calls, list):
            raise _TransientError("tool_calls inválido")
        text = content if isinstance(content, str) else ""
    else:
        if not isinstance(content, str) or not content.strip():
            raise _TransientError("respuesta vacía")
        text = content.strip()
        tool_calls = None

    usage_data = data.get("usage") or {}
    prompt_tokens = int(usage_data.get("prompt_tokens") or 0)
    completion_tokens = int(usage_data.get("completion_tokens") or 0)
    return (
        text,
        (prompt_tokens, completion_tokens),
        message,
        tool_calls,
        finish_reason,
    )


def _estimate_cost(
    model: str, prompt_tokens: int, completion_tokens: int
) -> float | None:
    """Costo aproximado en USD según la tabla de precios. None si no hay tarifa."""
    rates = _PRICING_PER_MILLION.get(model)
    if rates is None:
        return None
    in_rate, out_rate = rates
    return (
        prompt_tokens * in_rate + completion_tokens * out_rate
    ) / 1_000_000


def _mask_key(key: str) -> str:
    """Enmascara una API key para el log: primeros 4, últimos 2 y longitud.

    Nunca devuelve la key completa. Si es muy corta, solo indica la longitud.
    """
    if not key:
        return "(vacía)"
    if len(key) <= 6:
        return f"*** (len={len(key)})"
    return f"{key[:4]}…{key[-2:]} (len={len(key)})"


def _parse_retry_after(value: str | None) -> int | None:
    if not value:
        return None
    try:
        return max(1, int(float(value)))
    except ValueError:
        return None


def _build_entries() -> list[AIEntry]:
    """Construye las entradas a partir de la configuración.

    Registra en el log, por cada proveedor, el base_url, la variable de
    entorno usada y la key enmascarada (nunca la key completa). Si falta la
    key, emite un WARNING claro y omite el proveedor.

    Groq se registra como dos entradas independientes (``groq_qwen`` y
    ``groq_openai``) con claves propias. Si ``AI_PROVIDERS`` incluye
    ``groq`` (nombre genérico), se expande a ambas en el orden
    Qwen → OpenAI para que Qwen tenga prioridad.
    """
    entries: list[AIEntry] = []
    for raw in settings.ai_providers:
        provider = raw.strip().lower()
        if not provider:
            continue
        if provider == "groq":
            # Expandir a las dos entradas de Groq, Qwen primero.
            for sub in ("groq_qwen", "groq_openai"):
                entry = _build_groq_entry(sub)
                if entry is not None:
                    entries.append(entry)
            continue
        if provider in ("groq_qwen", "groq_openai"):
            entry = _build_groq_entry(provider)
            if entry is not None:
                entries.append(entry)
            continue
        if provider == "gemini":
            env_var = "GEMINI_API_KEY"
            api_key = settings.gemini_api_key
            base_url = settings.gemini_base_url
            model = settings.gemini_model
        elif provider == "openrouter":
            env_var = "OPENROUTER_API_KEY"
            api_key = settings.openrouter_api_key
            base_url = settings.openrouter_base_url
            model = openrouter_model_override() or settings.openrouter_model
        elif provider == "deepseek":
            env_var = "DEEPSEEK_API_KEY"
            api_key = settings.deepseek_api_key
            base_url = settings.deepseek_base_url
            model = settings.deepseek_model
        else:
            logger.warning("IA: proveedor desconocido en AI_PROVIDERS: %r", raw)
            continue

        if not api_key or not api_key.strip():
            logger.warning(
                "IA: %s omitido: falta %s (vacía o no definida). "
                "No se intentarán llamadas a este proveedor.",
                provider,
                env_var,
            )
            continue

        logger.info(
            "IA: proveedor %s configurado · base_url=%s · env=%s · key=%s · model=%s",
            provider,
            base_url,
            env_var,
            _mask_key(api_key),
            model,
        )
        entries.append(
            AIEntry(
                provider=provider,
                base_url=base_url,
                api_key=api_key,
                model=model,
            )
        )
    return entries


def _build_groq_entry(provider: str) -> AIEntry | None:
    """Construye una entrada de Groq (``groq_qwen`` o ``groq_openai``).

    Usa la clave específica del proveedor; si está vacía, cae a
    ``GROQ_API_KEY`` para no romper configuraciones antiguas.
    """
    if provider == "groq_qwen":
        env_var = "GROQ_QWEN_API_KEY"
        api_key = settings.groq_qwen_api_key or settings.groq_api_key
        model = settings.groq_qwen_model
    elif provider == "groq_openai":
        env_var = "GROQ_OPENAI_API_KEY"
        api_key = settings.groq_openai_api_key or settings.groq_api_key
        model = settings.groq_openai_model
    else:
        logger.warning("IA: proveedor Groq desconocido: %r", provider)
        return None

    if not api_key or not api_key.strip():
        logger.warning(
            "IA: %s omitido: falta %s (vacía o no definida). "
            "No se intentarán llamadas a este proveedor.",
            provider,
            env_var,
        )
        return None

    logger.info(
        "IA: proveedor %s configurado · base_url=%s · env=%s · key=%s · model=%s",
        provider,
        settings.groq_base_url,
        env_var,
        _mask_key(api_key),
        model,
    )
    return AIEntry(
        provider=provider,
        base_url=settings.groq_base_url,
        api_key=api_key,
        model=model,
    )
