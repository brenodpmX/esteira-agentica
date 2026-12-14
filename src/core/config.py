"""Config core - carrega e valida pipe.yml."""

from pathlib import Path
from dataclasses import dataclass
import os
import yaml

PIPE_FILE = Path("pipe.yml")
SSH_KEY_ENV = "PIPE_SSH_KEY_FILE"


class ConfigError(Exception):
    """Erro de configuração do pipe.yml."""
    pass


def _require(data: dict, key: str, context: str):
    if key not in data:
        raise ConfigError(f"{context}: campo '{key}' é obrigatório")
    return data[key]


def _validate_env():
    key_path = os.environ.get(SSH_KEY_ENV, "").strip()
    if not key_path:
        raise ConfigError(
            "✗ SSH  variável PIPE_SSH_KEY_FILE não definida ou vazia\n"
            "    Causa:  o clone via SSH no arranque precisa saber onde está a chave privada.\n"
            "    Ação:   defina PIPE_SSH_KEY_FILE no serviço apontando para o secret montado.\n"
            "            ex.: PIPE_SSH_KEY_FILE=/run/secrets/ssh_key\n"
            "    Onde:   monte a chave como Docker secret (ver docker-compose / runbook)."
        )
    if not Path(key_path).expanduser().exists():
        raise ConfigError(
            f"✗ SSH  arquivo de chave não encontrado em {key_path}\n"
            "    Causa:  PIPE_SSH_KEY_FILE aponta para um caminho que não existe no container.\n"
            "    Ação:   confira se o secret/volume da chave está montado nesse caminho.\n"
            "    Onde:   seção 'secrets' do docker-compose (ver runbook)."
        )


def _validate_git(git: dict):
    _require(git, "repo", "git")
    _require(git, "flow", "git")
    
    flow = git["flow"]
    _require(flow, "base", "git.flow")
    
    for flow_id, flow_cfg in flow.items():
        if flow_id == "base":
            continue
        if "name" not in flow_cfg and "prefix" not in flow_cfg:
            raise ConfigError(f"git.flow.{flow_id}: requer 'name' ou 'prefix'")
        # E1 (F1.1): branch_pattern por flow — template legível do nome da branch,
        # no formato `<prefix>/<id>-<slug>`. OBRIGATÓRIO em todo flow (exceto
        # 'base'): o agent.py não monta mais o nome; passa o padrão como
        # instrução e o agente cria a branch conforme (E3). Deve ser string
        # não-vazia.
        if "branch_pattern" not in flow_cfg:
            raise ConfigError(
                f"git.flow.{flow_id}: campo 'branch_pattern' é obrigatório "
                f"(template legível do nome da branch, ex.: 'story/{{id}}-{{slug}}')"
            )
        bp = flow_cfg["branch_pattern"]
        if not isinstance(bp, str) or not bp.strip():
            raise ConfigError(
                f"git.flow.{flow_id}.branch_pattern: deve ser uma string não-vazia "
                f"(template do nome da branch, ex.: 'story/{{id}}-{{slug}}')"
            )


CONTEXTS_DIR = Path("contexts")

# Chaves de plataforma que NÃO são agentes: convivem com os agentes dentro de
# `agents.<plataforma>` (limitador de consumo #311 e circuit breaker de
# modelo/plataforma). Toda iteração de agentes deve pulá-las.
PLATFORM_RESERVED_KEYS = frozenset({"limits", "circuit_breaker"})

FALLBACK_KEY = "fallback"


def iter_agents(config: dict):
    """Itera `(platform_id, agent_id, agent_cfg)` de todos os agentes declarados,
    pulando as chaves reservadas da plataforma (`limits`, `circuit_breaker`)."""
    for platform_id, platform in ((config or {}).get("agents") or {}).items():
        if not isinstance(platform, dict):
            continue
        for agent_id, agent_cfg in platform.items():
            if agent_id in PLATFORM_RESERVED_KEYS:
                continue
            yield platform_id, agent_id, agent_cfg


def fallback_of(config: dict, agent_id: str) -> str | None:
    """Id do reserva declarado para o agente (`fallback`), ou None."""
    for _platform_id, aid, agent_cfg in iter_agents(config):
        if aid == agent_id:
            value = agent_cfg.get(FALLBACK_KEY) if isinstance(agent_cfg, dict) else None
            return value or None
    return None


def _validate_unique_agent_ids(agents: dict) -> None:
    """Ids de agente são únicos na config inteira, mesmo entre plataformas.

    O agente é referenciado só pelo id (colunas, agent-hub, fallback, escalação),
    então um id repetido em duas plataformas seria ambíguo.
    """
    seen: dict[str, list[str]] = {}
    for platform_id, agent_id, _cfg in iter_agents({"agents": agents}):
        seen.setdefault(agent_id, []).append(platform_id)
    repeated = {aid: plats for aid, plats in seen.items() if len(plats) > 1}
    if repeated:
        detail = "; ".join(
            f"'{aid}' em " + ", ".join(f"agents.{p}" for p in plats)
            for aid, plats in sorted(repeated.items())
        )
        raise ConfigError(
            f"agents: id de agente repetido ({detail}). O id precisa ser único "
            f"mesmo entre plataformas; um sufixo ajuda na leitura (ex.: dev-kiro, dev-outra)"
        )


def _validate_fallbacks(agents: dict) -> None:
    """Valida `agents.<plataforma>.<agente>.fallback` (agente reserva).

    - opcional; quando presente, string não-vazia com o id de um agente declarado;
    - não pode apontar para o próprio agente;
    - a corrente de reservas não tem limite de níveis, mas não pode formar ciclo.
    """
    cfg = {"agents": agents}
    known = {aid for _p, aid, _c in iter_agents(cfg)}
    chain_of: dict[str, str] = {}
    for platform_id, agent_id, agent_cfg in iter_agents(cfg):
        if not isinstance(agent_cfg, dict) or FALLBACK_KEY not in agent_cfg:
            continue
        path = f"agents.{platform_id}.{agent_id}.{FALLBACK_KEY}"
        value = agent_cfg[FALLBACK_KEY]
        if not isinstance(value, str) or not value.strip():
            raise ConfigError(
                f"{path}: deve ser o id de um agente declarado em 'agents' "
                f"(valor recebido: {value!r})"
            )
        if value == agent_id:
            raise ConfigError(f"{path}: o agente não pode ser reserva de si mesmo")
        if value not in known:
            raise ConfigError(f"{path}: agente '{value}' não definido em 'agents'")
        chain_of[agent_id] = value

    for start in chain_of:
        path = [start]
        current = chain_of.get(start)
        while current is not None:
            if current in path:
                cycle = " → ".join(path[path.index(current):] + [current])
                raise ConfigError(
                    f"agents: a corrente de reservas forma um ciclo ({cycle})"
                )
            path.append(current)
            current = chain_of.get(current)


def _validate_agents(agents: dict):
    missing = []
    empty = []
    for platform_id, agent_id, agent_cfg in iter_agents({"agents": agents}):
        _require(agent_cfg, "name", f"agents.{platform_id}.{agent_id}")
        ctx_file = CONTEXTS_DIR / platform_id / f"{agent_id}.md"
        if not ctx_file.exists():
            missing.append(str(ctx_file))
        elif not ctx_file.read_text(encoding="utf-8").strip():
            empty.append(str(ctx_file))
    if missing or empty:
        parts = []
        if missing:
            parts.append("Arquivos de contexto ausentes (crie e preencha):\n  - "
                         + "\n  - ".join(missing))
        if empty:
            parts.append("Arquivos de contexto vazios (preencha antes de executar):\n  - "
                         + "\n  - ".join(empty))
        raise ConfigError("\n".join(parts))


def validate_column_migrations(board_id: str, board_cfg: dict) -> None:
    """Valida a chave opcional `boards.<board>.column-migrations` (issue #305).

    Validação de FORMA apenas (a validação semântica — destino existir no mesmo
    board, ser diferente da origem e não ser outra coluna também em retirada no
    ciclo — é feita em tempo de reconciliação pelo núcleo de decisão).

    Regras (cada violação levanta ConfigError citando o caminho e a entrada):
    - quando presente, deve ser um mapa (dict);
    - cada chave (origem) e cada valor (destino) deve ser string não-vazia após
      remoção de espaços; tipo diferente, nulo ou vazio é rejeitado.

    A ausência da chave é configuração válida (declaração opcional).
    """
    path = f"boards.{board_id}.column-migrations"
    if "column-migrations" not in board_cfg:
        return
    migrations = board_cfg["column-migrations"]
    if not isinstance(migrations, dict):
        raise ConfigError(
            f"{path}: deve ser um mapa (origem -> destino) "
            f"(valor recebido: {migrations!r})"
        )
    for source, destination in migrations.items():
        if not isinstance(source, str) or not source.strip():
            raise ConfigError(
                f"{path}: chave de origem inválida — deve ser string não-vazia "
                f"(entrada: {source!r})"
            )
        if not isinstance(destination, str) or not destination.strip():
            raise ConfigError(
                f"{path}: destino inválido para '{source.strip()}' — deve ser "
                f"string não-vazia (entrada: {destination!r})"
            )


FILE_SYNC_KEY = "file-sync"
DEFAULT_ALLOWED_FILE_TYPES = ("png", "jpg", "jpeg", "gif", "webp", "pdf",
                              "txt", "md", "csv", "json", "log", "zip")
ON_REJECT_SILENT = "silencioso"
ON_REJECT_WARN = "aviso"
ON_REJECT_BLOCK = "bloqueante"
ON_REJECT_MODES = (ON_REJECT_SILENT, ON_REJECT_WARN, ON_REJECT_BLOCK)


@dataclass(frozen=True)
class FileSyncPolicy:
    allowed_types: frozenset
    max_size: int | None
    on_reject: str


def _normalize_type(value: str) -> str:
    return value.strip().lower().lstrip(".")


def validate_file_sync(board_id: str, board_cfg: dict) -> None:
    path = f"boards.{board_id}.{FILE_SYNC_KEY}"
    if FILE_SYNC_KEY not in board_cfg:
        return
    cfg = board_cfg[FILE_SYNC_KEY]
    if not isinstance(cfg, dict):
        raise ConfigError(f"{path}: deve ser um mapa (valor recebido: {cfg!r})")

    if "allowed-types" in cfg:
        types = cfg["allowed-types"]
        if not isinstance(types, list) or not types:
            raise ConfigError(
                f"{path}.allowed-types: deve ser uma lista não-vazia de extensões "
                f"(valor recebido: {types!r})"
            )
        for entry in types:
            if not isinstance(entry, str) or not _normalize_type(entry):
                raise ConfigError(
                    f"{path}.allowed-types: extensão inválida — deve ser string "
                    f"não-vazia (entrada: {entry!r})"
                )

    if "max-size" in cfg:
        size = cfg["max-size"]
        if isinstance(size, bool) or not isinstance(size, int) or size <= 0:
            raise ConfigError(
                f"{path}.max-size: deve ser inteiro > 0, em bytes "
                f"(valor recebido: {size!r})"
            )

    if "on-reject" in cfg:
        mode = cfg["on-reject"]
        if mode not in ON_REJECT_MODES:
            raise ConfigError(
                f"{path}.on-reject: deve ser um de {', '.join(ON_REJECT_MODES)} "
                f"(valor recebido: {mode!r})"
            )


def resolve_file_sync_policy(config: dict, board_id: str) -> FileSyncPolicy:
    board_cfg = ((config or {}).get("boards", {}) or {}).get(board_id) or {}
    cfg = board_cfg.get(FILE_SYNC_KEY) if isinstance(board_cfg, dict) else None
    cfg = cfg if isinstance(cfg, dict) else {}
    types = cfg.get("allowed-types") or DEFAULT_ALLOWED_FILE_TYPES
    return FileSyncPolicy(
        allowed_types=frozenset(_normalize_type(t) for t in types),
        max_size=cfg.get("max-size"),
        on_reject=cfg.get("on-reject") or ON_REJECT_WARN,
    )


def _validate_boards(boards: dict, known_agents: set[str] | None = None):
    known_agents = known_agents or set()
    _require(boards, "platform", "boards")

    # boards.rerun_cooldown (opcional): tempo mínimo, em segundos, antes de
    # reexecutar a mesma issue (mesmo board, coluna e id). 0 desabilita.
    cooldown = boards.get("rerun_cooldown")
    if cooldown is not None and (
        isinstance(cooldown, bool) or not isinstance(cooldown, int) or cooldown < 0
    ):
        raise ConfigError("boards.rerun_cooldown: deve ser inteiro >= 0 (segundos)")

    for board_id, board in boards.items():
        if board_id == "platform":
            continue
        # Chaves escalares de configuração (ex.: rerun_cooldown) convivem com os
        # boards dentro de 'boards'; só validamos entradas que são boards (dict).
        if not isinstance(board, dict):
            continue
        _require(board, "name", f"boards.{board_id}")
        columns = _require(board, "columns", f"boards.{board_id}")

        validate_column_migrations(board_id, board)
        validate_file_sync(board_id, board)
        
        for col_id, col in columns.items():
            _require(col, "name", f"boards.{board_id}.columns.{col_id}")
            for ev in ("on_in", "on_out"):
                if ev in col and not isinstance(col[ev], list):
                    raise ConfigError(
                        f"boards.{board_id}.columns.{col_id}.{ev}: deve ser uma lista"
                    )

            ctx = f"boards.{board_id}.columns.{col_id}"

            # Agente default da coluna deve existir
            agent = col.get("agent")
            if agent and known_agents and agent not in known_agents:
                raise ConfigError(f"{ctx}.agent: agente '{agent}' não definido em 'agents'")

            # agent-hub: mapa <valor> → agente (roteamento por hub)
            override = col.get("agent-hub")
            if override is not None:
                if not isinstance(override, dict):
                    raise ConfigError(f"{ctx}.agent-hub: deve ser um mapa <valor>: <agente>")
                if not col.get("agent"):
                    raise ConfigError(
                        f"{ctx}.agent-hub: requer um 'agent' default na coluna"
                    )
                for value, ov_agent in override.items():
                    if known_agents and ov_agent not in known_agents:
                        raise ConfigError(
                            f"{ctx}.agent-hub.{value}: agente '{ov_agent}' não definido em 'agents'"
                        )


def _validate_project(project: dict):
    """Valida a seção `project` do pipe.yml (E — 'Visão geral').

    `name` e `summary` são OBRIGATÓRIOS (strings não-vazias). `humans` é
    OPCIONAL: se presente, deve ser lista de mapas com `name`/`role` não-vazios.
    O gerador de contexto (context_generator) injeta esses valores nas seções
    'Projeto' e 'Papéis humanos' do steering.
    """
    if not isinstance(project, dict):
        raise ConfigError("project: deve ser um mapa com 'name' e 'summary'")
    for key in ("name", "summary"):
        value = project.get(key)
        if not isinstance(value, str) or not value.strip():
            raise ConfigError(
                f"project.{key}: campo obrigatório (string não-vazia)"
            )
    humans = project.get("humans")
    if humans is not None:
        if not isinstance(humans, list):
            raise ConfigError("project.humans: deve ser uma lista de {name, role}")
        for i, human in enumerate(humans):
            if not isinstance(human, dict):
                raise ConfigError(
                    f"project.humans[{i}]: deve ser um mapa com 'name' e 'role'"
                )
            for key in ("name", "role"):
                value = human.get(key)
                if not isinstance(value, str) or not value.strip():
                    raise ConfigError(
                        f"project.humans[{i}].{key}: campo obrigatório (string não-vazia)"
                    )


def _validate_log(log_cfg: dict):
    ttl = log_cfg.get("ttl")
    if ttl is not None and (not isinstance(ttl, int) or ttl < 1):
        raise ConfigError("log.ttl: deve ser inteiro >= 1")


def _validate_sleep(sleep_val):
    """Valida campo sleep (segundos entre ciclos quando ocioso)."""
    if not isinstance(sleep_val, (int, float)) or sleep_val <= 0:
        raise ConfigError("sleep: deve ser número > 0 (segundos)")


DEFAULT_MAX_ATTEMPTS = 3


def validate_max_attempts(config: dict) -> None:
    """Valida a chave opcional sync.max_attempts do pipe.yml.

    Se presente, deve ser um int >= 1 (rejeita 0, negativos, floats e
    strings não numéricas). Levanta ConfigError identificando a chave.
    """
    sync_cfg = config.get("sync") or {}
    if "max_attempts" not in sync_cfg:
        return
    value = sync_cfg["max_attempts"]
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ConfigError(
            f"sync.max_attempts: deve ser inteiro >= 1 (valor recebido: {value!r})"
        )


def resolve_max_attempts(config: dict) -> int:
    """Retorna o limite de tentativas configurado (sync.max_attempts).

    Default seguro de DEFAULT_MAX_ATTEMPTS quando a chave está ausente.
    Não valida — assume que validate_max_attempts já rodou em check_config.
    """
    sync_cfg = config.get("sync") or {}
    return sync_cfg.get("max_attempts", DEFAULT_MAX_ATTEMPTS)


# ── retry.* (issue #303) ──────────────────────────────────────────────────────
# Parâmetros do retry inline SEGURO, aplicáveis SOMENTE ao caso
# DEFINITE_NOT_STARTED (não-inicialização comprovada mecanicamente, ex.:
# kiro-cli ausente no PATH). NÃO se aplicam ao UNKNOWN_OUTCOME (fail-closed, sem
# retry inline — ver ADR doc/architecture/retry-kiro-cli/idempotencia.md).
DEFAULT_RETRY_MAX_TENTATIVAS = 3
DEFAULT_RETRY_BACKOFF_INICIAL_SEG = 30
DEFAULT_RETRY_BACKOFF_FATOR = 2.0


@dataclass
class RetryConfig:
    """Configuração resolvida do retry seguro (DEFINITE_NOT_STARTED)."""
    max_tentativas: int = DEFAULT_RETRY_MAX_TENTATIVAS
    backoff_inicial_seg: int = DEFAULT_RETRY_BACKOFF_INICIAL_SEG
    backoff_fator: float = DEFAULT_RETRY_BACKOFF_FATOR


def validate_retry(config: dict) -> None:
    """Valida a chave opcional `retry` do pipe.yml (issue #303).

    Restrições (cada violação levanta ConfigError nomeando a chave):
    - `retry.max_tentativas`: inteiro > 0 (rejeita 0, negativos, bool, float, str);
    - `retry.backoff_inicial_seg`: inteiro >= 0 (rejeita negativos, bool, float, str);
    - `retry.backoff_fator`: número >= 1.0 (rejeita < 1.0, bool, str).

    Ausência da chave `retry` (ou de qualquer subchave) é válida: os defaults
    são aplicados por `resolve_retry`. `bool` é rejeitado ANTES de int/number
    (True/False são instâncias de int em Python).
    """
    retry_cfg = config.get("retry") or {}

    if "max_tentativas" in retry_cfg:
        value = retry_cfg["max_tentativas"]
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise ConfigError(
                f"retry.max_tentativas: deve ser inteiro > 0 (valor recebido: {value!r})"
            )

    if "backoff_inicial_seg" in retry_cfg:
        value = retry_cfg["backoff_inicial_seg"]
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ConfigError(
                f"retry.backoff_inicial_seg: deve ser inteiro >= 0 "
                f"(valor recebido: {value!r})"
            )

    if "backoff_fator" in retry_cfg:
        value = retry_cfg["backoff_fator"]
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 1.0:
            raise ConfigError(
                f"retry.backoff_fator: deve ser número >= 1.0 "
                f"(valor recebido: {value!r})"
            )


def resolve_retry(config: dict) -> RetryConfig:
    """Resolve os parâmetros `retry.*` com defaults seguros.

    Default quando a chave (ou subchave) está ausente:
    `max_tentativas=3`, `backoff_inicial_seg=30`, `backoff_fator=2.0`.
    Não valida — assume que `validate_retry` já rodou em `check_config`.
    """
    retry_cfg = config.get("retry") or {}
    return RetryConfig(
        max_tentativas=retry_cfg.get("max_tentativas", DEFAULT_RETRY_MAX_TENTATIVAS),
        backoff_inicial_seg=retry_cfg.get(
            "backoff_inicial_seg", DEFAULT_RETRY_BACKOFF_INICIAL_SEG),
        backoff_fator=retry_cfg.get("backoff_fator", DEFAULT_RETRY_BACKOFF_FATOR),
    )


DEFAULT_AGENT_TIMEOUT_SEG = 3600


def validate_agent_timeout(config: dict) -> None:
    if "agent_timeout_seg" not in config:
        return
    value = config["agent_timeout_seg"]
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ConfigError(
            f"agent_timeout_seg: deve ser inteiro > 0 (valor recebido: {value!r})"
        )


def resolve_agent_timeout(config: dict) -> int:
    return config.get("agent_timeout_seg", DEFAULT_AGENT_TIMEOUT_SEG)


# ── registro.* (issue #307) ───────────────────────────────────────────────────
# Retenção PRÓPRIA dos registros de execução, independente do TTL do log
# detalhado (`log.ttl`). São dois controles distintos que coexistem.


def validate_registro(config: dict) -> None:
    """Valida a chave opcional `registro` do pipe.yml (issue #307).

    Contrato (`registro.retencao_dias`):
    - opcional; ausente ⇒ nenhum expurgo automático (estado seguro por padrão);
    - quando presente, inteiro > 0 (rejeita 0, negativos, bool, float, str).

    `bool` é rejeitado ANTES de int (True/False são instâncias de int em
    Python), seguindo o padrão de `validate_retry`/`validate_agent_circuit_break`.
    Campos desconhecidos sob `registro` são rejeitados citando o caminho.
    """
    if "registro" not in config:
        return

    block = config["registro"]
    if not isinstance(block, dict):
        raise ConfigError(
            f"registro: deve ser um mapa com 'retencao_dias' "
            f"(valor recebido: {block!r})"
        )

    known = {"retencao_dias"}
    for key in block:
        if key not in known:
            raise ConfigError(
                f"registro.{key}: campo desconhecido (permitidos: 'retencao_dias')"
            )

    if "retencao_dias" in block:
        value = block["retencao_dias"]
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise ConfigError(
                f"registro.retencao_dias: deve ser inteiro > 0 "
                f"(valor recebido: {value!r})"
            )


# ── safety.cross_board_parent_links (issue #310) ──────────────────────────────
# Contingência reversível que suspende a criação de NOVOS vínculos pai/filho
# entre issues de quadros DISTINTOS. É relida do arquivo a cada tentativa de
# novo vínculo (por data de modificação, sem cache em memória), de modo que
# ativar/desativar tem efeito sem reiniciar o processo.
SAFETY_ENABLED = "enabled"
SAFETY_SUSPENDED = "suspended"
_SAFETY_VALID = (SAFETY_ENABLED, SAFETY_SUSPENDED)


def validate_safety(config: dict) -> None:
    """Valida a chave opcional `safety.cross_board_parent_links` (issue #310).

    Contrato:
    - opcional; ausência da chave ou da seção `safety` equivale a `enabled`;
    - quando presente, deve ser EXATAMENTE `enabled` ou `suspended` — comparação
      exata, sem normalizar caixa/espaços (`"Enabled"`, `" enabled "` são
      rejeitados). Qualquer outro valor, vazio ou não-string é rejeitado com
      `ConfigError` citando a chave e o valor recebido (CT-20).
    """
    if "safety" not in config:
        return
    safety = config["safety"]
    if not isinstance(safety, dict):
        raise ConfigError(
            f"safety: deve ser um mapa com 'cross_board_parent_links' "
            f"(valor recebido: {safety!r})"
        )
    if "cross_board_parent_links" not in safety:
        return
    value = safety["cross_board_parent_links"]
    if not isinstance(value, str) or value not in _SAFETY_VALID:
        raise ConfigError(
            f"safety.cross_board_parent_links: deve ser exatamente "
            f"'{SAFETY_ENABLED}' ou '{SAFETY_SUSPENDED}' "
            f"(valor recebido: {value!r})"
        )


def resolve_cross_board_links(config: dict) -> str:
    """Resolve o estado da contingência a partir de um config em memória.

    Default seguro `enabled` quando a chave/seção está ausente. Não valida —
    assume que `validate_safety` já rodou em `check_config`.
    """
    safety = config.get("safety") or {}
    return safety.get("cross_board_parent_links", SAFETY_ENABLED)


def read_cross_board_links_from_disk() -> str:
    """Relê a contingência DIRETO do `pipe.yml` em disco, sem cache em memória.

    Usada a cada tentativa de novo vínculo entre quadros (RNF-06 / CT-19): a
    leitura reflete o estado atual do arquivo mesmo que a config carregada no
    início do processo seja outra — ativar/desativar não exige reinício. Valor
    inválido/ausente degrada para `enabled` (estado seguro), pois a validação
    acionável já ocorre em `check_config` no startup.
    """
    try:
        with open(PIPE_FILE, encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
    except (OSError, yaml.YAMLError):
        return SAFETY_ENABLED
    safety = (data.get("safety") or {}) if isinstance(data, dict) else {}
    value = safety.get("cross_board_parent_links", SAFETY_ENABLED)
    return value if value in _SAFETY_VALID else SAFETY_ENABLED


def check_config() -> dict:
    """Valida e retorna configuração do pipe.yml."""
    _validate_env()
    
    if not PIPE_FILE.exists():
        raise ConfigError(f"Arquivo {PIPE_FILE} não encontrado")
    
    with open(PIPE_FILE, encoding="utf-8") as f:
        config = yaml.safe_load(f)
    
    if not config:
        raise ConfigError("pipe.yml está vazio")
    
    if "log" in config:
        _validate_log(config["log"])
    
    _require(config, "sleep", "pipe.yml")
    _validate_sleep(config["sleep"])

    validate_max_attempts(config)
    from src.core.sync_circuit_breaker import validate_sync_circuit_breaker
    validate_sync_circuit_breaker(config)
    validate_retry(config)
    validate_registro(config)
    validate_agent_timeout(config)
    validate_safety(config)
    from src.core.telemetry_config import validate_telemetria
    validate_telemetria(config)

    # agent_circuit_break (#306): bloco opcional de RAIZ (fora de `boards`, que
    # enumera todo dict como board). Validado antes de qualquer alteração de
    # estado (check_config roda antes de InstanceLock.acquire em main()).
    from src.core.agent_circuit_break import validate_agent_circuit_break
    validate_agent_circuit_break(config)

    project = _require(config, "project", "pipe.yml")
    _validate_project(project)

    git = _require(config, "git", "pipe.yml")
    _validate_git(git)
    
    agents = _require(config, "agents", "pipe.yml")
    from src.core.consumption_limit import validate_consumption_limits
    validate_consumption_limits(config)
    from src.core.ai_circuit_breaker import validate_ai_circuit_breakers
    validate_ai_circuit_breakers(config)
    _validate_agents(agents)
    _validate_unique_agent_ids(agents)
    _validate_fallbacks(agents)

    known_agents = {agent_id for _p, agent_id, _c in iter_agents(config)}
    escalation_agent = ((config.get("sync") or {}).get("circuit_breaker") or {}).get(
        "escalation_agent")
    if escalation_agent is not None and escalation_agent not in known_agents:
        raise ConfigError(
            f"sync.circuit_breaker.escalation_agent: agente '{escalation_agent}' "
            f"não existe em 'agents'"
        )
    boards = _require(config, "boards", "pipe.yml")
    _validate_boards(boards, known_agents)
    
    return config
