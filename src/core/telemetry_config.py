"""Seção opcional `telemetria` do pipe.yml.

Concentra os parâmetros do envio OTLP (servidor, porta, protocolo, TLS,
intervalo das métricas, identidade da pipe e o que é enviado). A seção é
opcional: sem ela, vale a configuração por variáveis `OTEL_*` de antes.

Precedência, chave a chave:
- chave presente no `pipe.yml` vence a variável de ambiente equivalente;
- chave ausente cai na variável de ambiente (comportamento anterior);
- `OTEL_SDK_DISABLED=true` desliga tudo, sempre (chave de emergência);
- cabeçalhos do exportador (autenticação) seguem só em
  `OTEL_EXPORTER_OTLP_HEADERS`: segredo não vai para o `pipe.yml`.

O resultado é um mapa no formato das variáveis `OTEL_*`, que o adaptador OTLP
e a porta de telemetria já sabem ler.
"""

from __future__ import annotations

import ipaddress
import os
import re

from src.core.config import ConfigError

SECTION = "telemetria"

PROTOCOLOS = ("http/protobuf", "grpc")

# Famílias de evento = segundo segmento do nome (`esteira.<familia>.*`).
FAMILIAS = ("agente", "consumo", "sync", "board", "issue", "pipe", "participacao",
            "registro")

# Variáveis efetivas produzidas pela resolução.
ENDPOINT_ENV = "OTEL_EXPORTER_OTLP_ENDPOINT"
PROTOCOL_ENV = "OTEL_EXPORTER_OTLP_PROTOCOL"
DISABLED_ENV = "OTEL_SDK_DISABLED"
METRIC_INTERVAL_ENV = "OTEL_METRIC_EXPORT_INTERVAL"
RESOURCE_ATTRIBUTES_ENV = "OTEL_RESOURCE_ATTRIBUTES"
ENVIRONMENT_ENV = "PIPE_ENVIRONMENT"
TITULO_ENV = "ESTEIRA_TELEMETRIA_TITULO"
FAMILIAS_OFF_ENV = "ESTEIRA_TELEMETRIA_FAMILIAS_OFF"
METRICAS_OFF_ENV = "ESTEIRA_TELEMETRIA_METRICAS_OFF"
TRACES_OFF_ENV = "ESTEIRA_TELEMETRIA_TRACES_OFF"

_KNOWN = ("ativa", "servidor", "porta", "protocolo", "tls", "intervalo_metricas_seg",
          "pipe", "ambiente", "titulo_issue", "metricas", "traces", "eventos")
_PIPE_KNOWN = ("id", "nome")
_HOSTNAME = re.compile(r"^(?=.{1,253}$)[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
                       r"(\.[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$")


def _is_bool(value) -> bool:
    return isinstance(value, bool)


def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _texto(value, chave: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{chave}: deve ser texto não vazio (valor recebido: {value!r})")
    if any(c in value for c in ",="):
        raise ConfigError(f"{chave}: não aceita ',' nem '=' (valor recebido: {value!r})")
    return value.strip()


def _servidor_valido(value: str) -> bool:
    try:
        ipaddress.ip_address(value.strip("[]"))
        return True
    except ValueError:
        return bool(_HOSTNAME.match(value))


def validate_telemetria(config: dict) -> None:
    """Valida a seção opcional `telemetria` (erro cita o caminho da chave)."""
    if SECTION not in config:
        return
    block = config[SECTION]
    if not isinstance(block, dict):
        raise ConfigError(f"telemetria: deve ser um mapa (valor recebido: {block!r})")

    for key in block:
        if key not in _KNOWN:
            raise ConfigError(
                f"telemetria.{key}: campo desconhecido (permitidos: {', '.join(_KNOWN)})")

    for key in ("ativa", "tls", "titulo_issue", "metricas", "traces"):
        if key in block and not _is_bool(block[key]):
            raise ConfigError(f"telemetria.{key}: deve ser true ou false "
                              f"(valor recebido: {block[key]!r})")

    ativa = block.get("ativa", True)
    if ativa:
        for key in ("servidor", "porta"):
            if key not in block:
                raise ConfigError(
                    f"telemetria.{key}: obrigatório quando a telemetria está ativa "
                    f"(use telemetria.ativa: false para desligar)")

    if "servidor" in block:
        servidor = block["servidor"]
        if not isinstance(servidor, str) or not _servidor_valido(servidor.strip()):
            raise ConfigError(
                f"telemetria.servidor: deve ser um nome de host ou IP, sem protocolo, "
                f"porta ou caminho (valor recebido: {servidor!r})")

    if "porta" in block:
        porta = block["porta"]
        if not _is_int(porta) or not 1 <= porta <= 65535:
            raise ConfigError(f"telemetria.porta: deve ser inteiro entre 1 e 65535 "
                              f"(valor recebido: {porta!r})")

    if "protocolo" in block and block["protocolo"] not in PROTOCOLOS:
        raise ConfigError(f"telemetria.protocolo: deve ser {' ou '.join(PROTOCOLOS)} "
                          f"(valor recebido: {block['protocolo']!r})")

    if "intervalo_metricas_seg" in block:
        value = block["intervalo_metricas_seg"]
        if not _is_int(value) or value <= 0:
            raise ConfigError(f"telemetria.intervalo_metricas_seg: deve ser inteiro > 0 "
                              f"(valor recebido: {value!r})")

    if "pipe" in block:
        pipe = block["pipe"]
        if not isinstance(pipe, dict):
            raise ConfigError(f"telemetria.pipe: deve ser um mapa com 'id' e/ou 'nome' "
                              f"(valor recebido: {pipe!r})")
        for key in pipe:
            if key not in _PIPE_KNOWN:
                raise ConfigError(f"telemetria.pipe.{key}: campo desconhecido "
                                  f"(permitidos: id, nome)")
            _texto(pipe[key], f"telemetria.pipe.{key}")

    if "ambiente" in block:
        _texto(block["ambiente"], "telemetria.ambiente")

    if "eventos" in block:
        eventos = block["eventos"]
        if not isinstance(eventos, dict):
            raise ConfigError(f"telemetria.eventos: deve ser um mapa família → true/false "
                              f"(valor recebido: {eventos!r})")
        for key, value in eventos.items():
            if key not in FAMILIAS:
                raise ConfigError(f"telemetria.eventos.{key}: família desconhecida "
                                  f"(permitidas: {', '.join(FAMILIAS)})")
            if not _is_bool(value):
                raise ConfigError(f"telemetria.eventos.{key}: deve ser true ou false "
                                  f"(valor recebido: {value!r})")


def _endpoint(block: dict) -> str:
    servidor = block["servidor"].strip()
    if ":" in servidor and not servidor.startswith("["):
        servidor = f"[{servidor}]"  # IPv6 literal
    esquema = "https" if block.get("tls", False) else "http"
    return f"{esquema}://{servidor}:{block['porta']}"


def _merge_resource_attributes(raw: str | None, extra: dict) -> str:
    from urllib.parse import quote

    pares = [p for p in (raw or "").split(",") if "=" in p
             and p.split("=", 1)[0].strip() not in extra]
    pares += [f"{k}={quote(v, safe='')}" for k, v in extra.items()]
    return ",".join(pares)


def resolve(config: dict | None, environ=None) -> dict:
    """Devolve as variáveis efetivas de telemetria (pipe.yml sobre o ambiente).

    Nunca valida: assume que `validate_telemetria` já rodou em `check_config`.
    Sem a seção, devolve uma cópia do ambiente (comportamento anterior).
    """
    env = dict(os.environ if environ is None else environ)
    block = (config or {}).get(SECTION)
    if not isinstance(block, dict):
        return env

    if block.get("ativa", True) is False:
        env[DISABLED_ENV] = "true"
        return env

    if "servidor" in block and "porta" in block:
        env[ENDPOINT_ENV] = _endpoint(block)
    if "protocolo" in block:
        env[PROTOCOL_ENV] = block["protocolo"]
    if "intervalo_metricas_seg" in block:
        env[METRIC_INTERVAL_ENV] = str(block["intervalo_metricas_seg"] * 1000)
    if "ambiente" in block:
        env[ENVIRONMENT_ENV] = block["ambiente"].strip()
    if "titulo_issue" in block:
        env[TITULO_ENV] = "true" if block["titulo_issue"] else "false"

    pipe = block.get("pipe") or {}
    extra = {}
    if "id" in pipe:
        extra["service.instance.id"] = pipe["id"].strip()
    if "nome" in pipe:
        extra["esteira.pipe.nome"] = pipe["nome"].strip()
    if extra:
        env[RESOURCE_ATTRIBUTES_ENV] = _merge_resource_attributes(
            env.get(RESOURCE_ATTRIBUTES_ENV), extra)

    eventos = block.get("eventos") or {}
    off = sorted(f for f, ligado in eventos.items() if ligado is False)
    env[FAMILIAS_OFF_ENV] = ",".join(off)
    env[METRICAS_OFF_ENV] = "true" if block.get("metricas", True) is False else ""
    env[TRACES_OFF_ENV] = "true" if block.get("traces", True) is False else ""
    return env


def familias_desligadas(environ) -> frozenset:
    raw = (environ or {}).get(FAMILIAS_OFF_ENV) or ""
    return frozenset(f.strip() for f in raw.split(",") if f.strip())


def flag(environ, name: str) -> bool:
    return ((environ or {}).get(name) or "").strip().lower() == "true"
