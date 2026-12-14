"""Circuit breaker de modelo e de plataforma de IA (issue #358).

Política declarada em `agents.<plataforma>.circuit_breaker` (chave irmã dos
agentes e de `limits`). Sem o bloco, nada é contado nem bloqueado.

Modelo (identidade: plataforma + modelo):
- toda execução que não termina em sucesso conta 1 falha, com o mesmo peso
  (falha, timeout, resultado ambíguo, ferramenta que não iniciou);
- `max_failures` falhas com idade menor que `window` abrem o circuito do modelo
  por `block_duration` segundos (janela deslizante: sucesso não zera falhas que
  ainda estão na janela);
- vencido o prazo, o circuito fica MEIO ABERTO: o modelo volta a ser usado e a
  primeira execução decide — sucesso fecha o circuito e zera a contagem; falha
  reabre o circuito e o prazo recomeça.

Plataforma:
- opcional (`circuit_breaker.platform`); quando `max_blocked_models` modelos da
  plataforma estão com o circuito aberto ao mesmo tempo, a plataforma inteira
  abre por `platform.block_duration` segundos;
- vencido o prazo, fica meio aberta: a primeira execução em qualquer modelo da
  plataforma decide, como no modelo.

Estado local em `.pipe/aiCircuitBreaker.json` (protegido; nunca vai a prompt).
Falha aberta: estado ilegível é reiniciado com registro e a escrita que falha é
só registrada — um arquivo de estado ruim não para a esteira.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from src.core import telemetry
from src.core.log import log

CIRCUIT_KEY = "circuit_breaker"

STATE_FILE = Path(".pipe/aiCircuitBreaker.json")
STATE_VERSION = 1

DEFAULT_MODEL_KEY = "(padrão)"

MODEL_DEFAULTS = {"max_failures": 3, "window": 600, "block_duration": 900}
PLATFORM_DEFAULTS = {"max_blocked_models": 2, "block_duration": 1800}

SCOPE_MODEL = "modelo"
SCOPE_PLATFORM = "plataforma"

STATE_OPENED = "aberto"
STATE_REOPENED = "reaberto"
STATE_CLOSED = "fechado"


# ══════════════════════════════════════════════════════════════════════════════
# Configuração
# ══════════════════════════════════════════════════════════════════════════════

@dataclass(frozen=True)
class AiCircuitPolicy:
    active: bool
    max_failures: int = MODEL_DEFAULTS["max_failures"]
    window: int = MODEL_DEFAULTS["window"]
    model_block_duration: int = MODEL_DEFAULTS["block_duration"]
    platform_active: bool = False
    max_blocked_models: int = PLATFORM_DEFAULTS["max_blocked_models"]
    platform_block_duration: int = PLATFORM_DEFAULTS["block_duration"]


def _positive_int(value) -> bool:
    return not isinstance(value, bool) and isinstance(value, int) and value >= 1


def _validate_section(path: str, block, allowed: dict) -> None:
    from src.core.config import ConfigError

    if not isinstance(block, dict):
        raise ConfigError(f"{path}: deve ser um mapa (valor recebido: {block!r})")
    for key, value in block.items():
        if key not in allowed:
            raise ConfigError(
                f"{path}.{key}: campo desconhecido (permitidos: "
                f"{', '.join(repr(k) for k in allowed)})"
            )
        if not _positive_int(value):
            raise ConfigError(
                f"{path}.{key}: deve ser inteiro >= 1 (valor recebido: {value!r})"
            )


def validate_platform_circuit_breaker(platform_id: str, block) -> None:
    from src.core.config import ConfigError

    path = f"agents.{platform_id}.{CIRCUIT_KEY}"
    if not isinstance(block, dict):
        raise ConfigError(
            f"{path}: deve ser um mapa com 'model' e/ou 'platform' "
            f"(valor recebido: {block!r})"
        )
    for key in block:
        if key not in ("model", "platform"):
            raise ConfigError(
                f"{path}.{key}: campo desconhecido (permitidos: 'model', 'platform')"
            )
    if "model" in block:
        _validate_section(f"{path}.model", block["model"], MODEL_DEFAULTS)
    if "platform" in block:
        _validate_section(f"{path}.platform", block["platform"], PLATFORM_DEFAULTS)


def validate_ai_circuit_breakers(config: dict) -> None:
    for platform_id, platform in ((config or {}).get("agents") or {}).items():
        if isinstance(platform, dict) and CIRCUIT_KEY in platform:
            validate_platform_circuit_breaker(platform_id, platform[CIRCUIT_KEY])


def resolve_policy(config: dict, platform_id: str) -> AiCircuitPolicy:
    """Política da plataforma. Não valida (assume `check_config`)."""
    platform = (((config or {}).get("agents") or {}).get(platform_id)) or {}
    block = platform.get(CIRCUIT_KEY) if isinstance(platform, dict) else None
    if not isinstance(block, dict):
        return AiCircuitPolicy(active=False)
    model = block.get("model") or {}
    plat = block.get("platform")
    plat_cfg = plat if isinstance(plat, dict) else {}
    return AiCircuitPolicy(
        active=True,
        max_failures=model.get("max_failures", MODEL_DEFAULTS["max_failures"]),
        window=model.get("window", MODEL_DEFAULTS["window"]),
        model_block_duration=model.get("block_duration", MODEL_DEFAULTS["block_duration"]),
        platform_active=isinstance(plat, dict),
        max_blocked_models=plat_cfg.get("max_blocked_models",
                                        PLATFORM_DEFAULTS["max_blocked_models"]),
        platform_block_duration=plat_cfg.get("block_duration",
                                             PLATFORM_DEFAULTS["block_duration"]),
    )


def model_key(model: str | None) -> str:
    return model or DEFAULT_MODEL_KEY


# ══════════════════════════════════════════════════════════════════════════════
# Estado
# ══════════════════════════════════════════════════════════════════════════════

def _empty_state() -> dict:
    return {"version": STATE_VERSION, "platforms": {}}


def load_state() -> dict:
    """Carrega o estado; ilegível/corrompido é reiniciado (falha aberta)."""
    if not STATE_FILE.exists():
        return _empty_state()
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        if (not isinstance(data, dict) or data.get("version") != STATE_VERSION
                or not isinstance(data.get("platforms"), dict)):
            raise ValueError("formato inválido")
        return data
    except (OSError, ValueError) as exc:
        log.warning(
            "CircuitoIA",
            f"estado do circuit breaker de IA ilegível ({exc.__class__.__name__}) - "
            f"reiniciado sem bloqueios",
            event="ia_circuito_estado_reiniciado",
        )
        telemetry.incidente("ia_circuito_estado_reiniciado")
        return _empty_state()


def save_state(data: dict) -> None:
    """Persiste atomicamente; falha de escrita é registrada e não interrompe."""
    directory = STATE_FILE.parent
    try:
        directory.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(dir=directory, prefix=".aiCircuitBreaker-",
                                        suffix=".tmp")
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2, ensure_ascii=False)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, STATE_FILE)
        except OSError:
            tmp_path.unlink(missing_ok=True)
            raise
    except OSError as exc:
        log.warning(
            "CircuitoIA",
            f"estado do circuit breaker de IA não gravado: {exc.__class__.__name__}",
            event="ia_circuito_persistencia_falha",
        )
        telemetry.incidente("ia_circuito_persistencia_falha")


def _platform_entry(data: dict, platform_id: str) -> dict:
    plat = data["platforms"].setdefault(platform_id, {})
    plat.setdefault("blocked_until", None)
    plat.setdefault("models", {})
    return plat


def _model_entry(plat: dict, key: str) -> dict:
    entry = plat["models"].setdefault(key, {})
    entry.setdefault("failures", [])
    entry.setdefault("blocked_until", None)
    return entry


def _is_open(entry: dict, now: float) -> bool:
    until = entry.get("blocked_until")
    return until is not None and now < until


def _is_half_open(entry: dict, now: float) -> bool:
    until = entry.get("blocked_until")
    return until is not None and now >= until


# ══════════════════════════════════════════════════════════════════════════════
# Núcleo
# ══════════════════════════════════════════════════════════════════════════════

class AiCircuitBreaker:
    """Disponibilidade e registro de resultado por plataforma + modelo."""

    def __init__(self, clock=None):
        self._clock = clock or time.time

    def unavailable_reason(self, platform_id: str, model: str | None,
                           policy: AiCircuitPolicy) -> str | None:
        """Motivo de indisponibilidade (circuito aberto) ou None se disponível.

        Circuito meio aberto conta como disponível: a próxima execução decide.
        """
        if not policy.active:
            return None
        now = self._clock()
        data = load_state()
        plat = data["platforms"].get(platform_id) or {}
        if policy.platform_active and _is_open(plat, now):
            return f"plataforma {platform_id} com circuito aberto"
        entry = (plat.get("models") or {}).get(model_key(model)) or {}
        if _is_open(entry, now):
            return f"modelo {model_key(model)} ({platform_id}) com circuito aberto"
        return None

    def record(self, platform_id: str, model: str | None, policy: AiCircuitPolicy,
               success: bool) -> None:
        """Registra o resultado de uma execução no modelo e na plataforma."""
        if not policy.active:
            return
        now = self._clock()
        data = load_state()
        plat = _platform_entry(data, platform_id)
        key = model_key(model)
        entry = _model_entry(plat, key)

        changed = self._record_model(platform_id, key, entry, policy, success, now)
        if policy.platform_active:
            changed = self._record_platform(platform_id, plat, policy, success, now) or changed
        elif plat.get("blocked_until") is not None:
            plat["blocked_until"] = None
            changed = True
        if changed:
            save_state(data)

    # ── modelo ───────────────────────────────────────────────────────────────

    def _record_model(self, platform_id: str, key: str, entry: dict,
                      policy: AiCircuitPolicy, success: bool, now: float) -> bool:
        if _is_half_open(entry, now):
            if success:
                entry["blocked_until"] = None
                entry["failures"] = []
                self._emit(SCOPE_MODEL, STATE_CLOSED, platform_id, key, policy)
            else:
                entry["blocked_until"] = now + policy.model_block_duration
                entry["failures"] = []
                self._emit(SCOPE_MODEL, STATE_REOPENED, platform_id, key, policy)
            return True
        if _is_open(entry, now):
            # Execução que já estava em curso quando o circuito abriu: não
            # altera o prazo em andamento.
            return False
        if success:
            return False
        failures = [ts for ts in entry["failures"] if (now - ts) < policy.window]
        failures.append(now)
        entry["failures"] = failures
        if len(failures) >= policy.max_failures:
            entry["blocked_until"] = now + policy.model_block_duration
            entry["failures"] = []
            self._emit(SCOPE_MODEL, STATE_OPENED, platform_id, key, policy,
                       falhas=len(failures))
        return True

    # ── plataforma ───────────────────────────────────────────────────────────

    def _record_platform(self, platform_id: str, plat: dict, policy: AiCircuitPolicy,
                         success: bool, now: float) -> bool:
        if _is_half_open(plat, now):
            if success:
                plat["blocked_until"] = None
                self._emit(SCOPE_PLATFORM, STATE_CLOSED, platform_id, None, policy)
            else:
                plat["blocked_until"] = now + policy.platform_block_duration
                self._emit(SCOPE_PLATFORM, STATE_REOPENED, platform_id, None, policy)
            return True
        if _is_open(plat, now) or success:
            return False
        blocked = sorted(k for k, m in plat["models"].items() if _is_open(m, now))
        if len(blocked) >= policy.max_blocked_models:
            plat["blocked_until"] = now + policy.platform_block_duration
            self._emit(SCOPE_PLATFORM, STATE_OPENED, platform_id, None, policy,
                       modelos=blocked)
            return True
        return False

    # ── observabilidade ──────────────────────────────────────────────────────

    def _emit(self, scope: str, state: str, platform_id: str, key: str | None,
              policy: AiCircuitPolicy, falhas: int | None = None,
              modelos: list | None = None) -> None:
        if scope == SCOPE_MODEL:
            alvo = f"modelo {key} ({platform_id})"
            duracao = policy.model_block_duration
        else:
            alvo = f"plataforma {platform_id}"
            duracao = policy.platform_block_duration
        if state == STATE_CLOSED:
            msg = f"{alvo}: circuito fechado (execução de teste com sucesso)"
            log.info("CircuitoIA", msg, event="ia_circuito_fechado",
                     escopo=scope, plataforma=platform_id, modelo=key)
        else:
            motivo = {
                STATE_OPENED: (f"{falhas} falha(s) em {policy.window}s"
                               if scope == SCOPE_MODEL
                               else f"{len(modelos or [])} modelo(s) bloqueado(s): "
                                    f"{', '.join(modelos or [])}"),
                STATE_REOPENED: "execução de teste falhou",
            }[state]
            msg = f"{alvo}: circuito {state} por {duracao}s - {motivo}"
            log.warning("CircuitoIA", msg, event=f"ia_circuito_{state}",
                        escopo=scope, plataforma=platform_id, modelo=key,
                        duracao=duracao)
        telemetry.emit(telemetry.EV_CIRCUITO_IA, {
            "esteira.ia.plataforma": platform_id,
            "gen_ai.request.model": key,
            "esteira.ia.circuito.escopo": scope,
            "esteira.ia.circuito.estado": state,
            "esteira.ia.circuito.falhas": falhas,
            "esteira.ia.circuito.limite": (policy.max_failures if scope == SCOPE_MODEL
                                           else policy.max_blocked_models),
            "esteira.ia.circuito.janela_s": policy.window if scope == SCOPE_MODEL else None,
            "esteira.ia.circuito.duracao_s": duracao if state != STATE_CLOSED else None,
            "esteira.ia.circuito.modelos": modelos,
        })
