from src.core.log import log
from src.core.config import (check_config as validate_config, ConfigError,
                             SSH_KEY_ENV, CONTEXTS_DIR, resolve_agent_timeout,
                             iter_agents, fallback_of, PLATFORM_RESERVED_KEYS)
from src.core.preflight import preflight
from src.core.board import Board, PenaltyException, BoardAccessError
from src.core.snapshot import Snapshot, SnapshotGuard, SnapshotIntegrityError
from src.core.change_queue import ChangeQueue, QUEUE_FILE
from src.core.sync import sync_remote, detect_local_changes, apply_changes
from src.core.sync_circuit_breaker import SyncCircuitBreaker, SyncCircuitBreakerFatal
from src.core.version import VERSION
from src.core.agent import (AgentParams, build_prompt, build_continuation_prompt,
                            build_sync_escalation_prompt, resolve_agent_id,
                            resolve_repo_id, resolve_work_dir)
from src.core.context_generator import generate_context, ensure_steering_integrity, STEERING_FILE
from src.core import composition
from src.core import participation
from src.core import telemetry
from src.core import telemetry_metrics
from src.core.lock import InstanceLock, LockHeldError
from src.adapters.github_board import GitHubBoardAdapter
from src.adapters.kiro_cli_agent import KiroCliAgent
from src.adapters import otel_telemetry
from pathlib import Path
from datetime import datetime, timedelta
from typing import NoReturn
import subprocess
import shutil
import os
import signal
import time
import uuid

REPO_DIR = Path("repo")
SSH_DIR = Path.home() / ".ssh"

board: Board = None


class _Shutdown(Exception):
    """Sinaliza SIGTERM recebido: encerra o loop de forma limpa.

    Erguida a partir do handler de SIGTERM para interromper o time.sleep do
    loop ocioso (PEP 475 só reergue o sleep se o handler não levanta exceção),
    garantindo shutdown rápido em vez de esperar o grace period estourar."""
    pass


def _handle_sigterm(signum, frame):
    raise _Shutdown()


ADAPTERS = {
    "github": GitHubBoardAdapter,
}


def check_config():
    log.info("Config", "Validando pipe.yml")
    try:
        config = validate_config()
        log.configure(config)
        log.cleanup()
        # Expurgo próprio dos registros de execução (#307), independente do TTL
        # do log detalhado. Sem `registro.retencao_dias` configurado, não remove
        # nada (estado seguro por padrão — RN-09).
        from src.core import execution_record
        execution_record.purge_expired(
            execution_record.resolve_retencao_dias(config)
        )
        log.info("Config", "pipe.yml válido")
        return config
    except ConfigError as e:
        log.error("Config", str(e))
        raise SystemExit(1)


def _normalize_key_bytes(data: bytes) -> bytes:
    """Normaliza o material da chave privada para o formato que o OpenSSH aceita.

    O erro "Load key ...: error in libcrypto" ocorre quando o parser do OpenSSH
    rejeita o arquivo da chave por questões de formatação — mesmo quando o
    material da chave é válido. As duas causas mais comuns são:

      1. Ausência de quebra de linha final após a linha "-----END ... KEY-----".
      2. Terminadores de linha CRLF (\\r\\n) herdados de edição/transporte em
         ambientes Windows.

    Cópia byte-a-byte (read_bytes/write_bytes) preserva esses defeitos vindos da
    origem (secret montado, copy/paste, etc.). Aqui normalizamos: removemos os
    \\r e garantimos exatamente uma quebra de linha final.
    """
    normalized = data.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    if normalized and not normalized.endswith(b"\n"):
        normalized += b"\n"
    return normalized


def _setup_ssh():
    SSH_DIR.mkdir(mode=0o700, exist_ok=True)
    key_file = SSH_DIR / "id_pipe"
    source_key = Path(os.environ[SSH_KEY_ENV]).expanduser()
    key_file.write_bytes(_normalize_key_bytes(source_key.read_bytes()))
    key_file.chmod(0o600)
    
    # Configura SSH para usar essa chave no github
    ssh_config = SSH_DIR / "config"
    config_block = "\nHost github.com\n  IdentityFile ~/.ssh/id_pipe\n  StrictHostKeyChecking no\n"
    if ssh_config.exists():
        content = ssh_config.read_text()
        if "id_pipe" not in content:
            ssh_config.write_text(content + config_block)
    else:
        ssh_config.write_text(config_block)


def startup(config: dict):
    log.info("Startup", "Verificando repositórios")
    _setup_ssh()
    preflight()
    REPO_DIR.mkdir(exist_ok=True)

    # Evidência de execução (#310 / RF-14): registra versão/commit/ambiente/
    # início logo no startup. Campo ausente é sinalizado explicitamente, sem
    # inferir sucesso (RN-10). Pré-condição para iniciar a janela de observação.
    participation.rollout_evidence(VERSION)
    # Zera a deduplicação de despacho bloqueado (nova execução do processo).
    participation.reset_dispatch_dedup()

    # Gerar CONTEXT.md para instruir agentes sobre regras e estrutura do sistema
    generate_context(config)
    log.info("Startup", "CONTEXT.md gerado/atualizado")

    # Limpa a fila de mudanças de execuções anteriores
    if QUEUE_FILE.exists():
        log.info("Startup", "Removendo fila de mudanças anterior")
        QUEUE_FILE.unlink()

    expected = set(config["git"]["repo"].keys())
    existing = {d.name for d in REPO_DIR.iterdir() if d.is_dir()}
    
    # Clonar faltantes
    for repo_id in expected - existing:
        url = config["git"]["repo"][repo_id]
        log.info("Startup", f"Clonando {repo_id}")
        subprocess.run(["git", "clone", url, repo_id], cwd=REPO_DIR, check=True)
    
    # Remover extras
    for repo_id in existing - expected:
        log.info("Startup", f"Removendo {repo_id}")
        shutil.rmtree(REPO_DIR / repo_id)


def board_startup_sync(config: dict):
    global board
    log.info("Board", "Sincronizando estrutura local")

    # Criar diretórios locais por board/coluna (config desejada). Diretórios de
    # origens retidas (publicadas remotamente mas fora da config) são preservados
    # mais abaixo, após a reconciliação remota.
    for board_id in board.board_ids(config):
        board_cfg = config["boards"][board_id]
        columns = board_cfg.get("columns", {})
        board_dir = Path(".pipe/boards") / board_id
        board_dir.mkdir(parents=True, exist_ok=True)
        for col_id in columns:
            (board_dir / col_id).mkdir(exist_ok=True)

    # ── Reconciliação remota ANTES de gravar o snapshot (RF-17 / CA-13) ────────
    # A estrutura remota é reconciliada primeiro (preparação não destrutiva +
    # retirada segura de colunas: validar/drenar/confirmar/contrair). Só então o
    # snapshot é gravado, refletindo a ESTRUTURA REMOTA EFETIVA (incluindo
    # origens retidas por bloqueio/interrupção). Uma falha de reconciliação NÃO
    # pode sobrescrever o snapshot anterior.
    from src.core.column_withdrawal import reconcile_structure

    log.info("Board", "Reconciliando estrutura remota")
    attempt = 0
    while True:
        try:
            attempt += 1
            if attempt > 1:
                log.info("Board", f"Reconciliando estrutura remota - tentativa {attempt}")
            reconcile_structure(board, config)
            break
        except PenaltyException as e:
            back_at = (datetime.now() + timedelta(seconds=e.wait_seconds)).strftime('%H:%M:%S')
            log.warning("Board", f"Rate limit - retorna às {back_at}")
            time.sleep(e.wait_seconds)

    # Grava o snapshot com a estrutura remota EFETIVA (não a config desejada
    # quando divergem por retenção). Preserva diretórios locais de origens
    # retidas que permanecem publicadas no board remoto.
    for board_id in board.board_ids(config):
        board_cfg = config["boards"][board_id]
        columns = board_cfg.get("columns", {})
        board_dir = Path(".pipe/boards") / board_id

        try:
            published = board.remote_columns(board_id)
        except PenaltyException:
            published = []
        # Estrutura efetiva: colunas da config + origens retidas (publicadas mas
        # fora da config). Nome: usa o da config quando houver, senão o próprio id.
        effective: dict[str, str] = {
            col_id: col["name"] for col_id, col in columns.items()
        }
        for col_name in published:
            if col_name not in effective:
                effective[col_name] = col_name
                # Preserva o diretório local da origem retida (não apaga).
                (board_dir / col_name).mkdir(parents=True, exist_ok=True)

        snap = Snapshot(board_id).load()
        snap.board = effective
        snap.save()

    # Recuperar issues com status pendente (sistema caiu antes de processar)
    queue = ChangeQueue()
    recovered = 0
    for board_id in board.board_ids(config):
        snap = Snapshot(board_id).load()
        for issue in snap.issues:
            status = issue.get("status", "ok")
            if status != "ok":
                from src.core.board import ChangeItem
                # Remédio 3: na inicialização, toda mudança detectada/recuperada
                # é reconciliada como fullsync (reconcilia também as deps).
                item = ChangeItem.of(status, id=issue.get("id"),
                                     board=board_id, fullsync=True)
                if queue.add(item):
                    recovered += 1
    if recovered:
        log.info("Board", f"{recovered} item(ns) recuperado(s) de execução anterior")

    # Detectar mudanças remotas
    log.info("Board", "Detectando mudanças remotas")
    for board_id in board.board_ids(config):
        attempt = 0
        while True:
            try:
                attempt += 1
                log.info("Board", f"Analisando board '{board_id}'"
                         + (f" - tentativa {attempt}" if attempt > 1 else ""))
                sync_remote(board_id, board, queue)
                break
            except PenaltyException as e:
                cycle_info["desfecho"] = "penalty"
                back_at = (datetime.now() + timedelta(seconds=e.wait_seconds)).strftime('%H:%M:%S')
                log.warning("Board", f"Rate limit em '{board_id}' - retoma às {back_at}")
                time.sleep(e.wait_seconds)

    # Migração de legados (#310 / RF-11): antes da primeira seleção de tarefas,
    # issues sem o campo `participation_intent` recebem a intenção conforme a
    # regra de unicidade/duplicidade. Idempotente e nunca sobrescreve.
    participation.migrate_legacy_intents(config)


def get_board_ids(config: dict) -> list[str]:
    """Retorna lista de board_ids ordenados por prioridade (menor = mais prioritário)."""
    boards_cfg = config["boards"]
    return sorted(
        (
            bid for bid, cfg in boards_cfg.items()
            if bid != "platform" and isinstance(cfg, dict)
        ),
        key=lambda bid: boards_cfg[bid].get("priority", 999),
    )


def detect_local_all(config: dict) -> bool:
    """Descoberta local (up) em TODOS os boards a cada ciclo.

    Os efeitos colaterais de um agente são cross-board: atuando em um board
    ele pode criar/editar/remover arquivos em outro (ex.: abrir uma issue
    bloqueante em outro board). Se a descoberta local ficasse presa ao board
    da rotação priorizada, esses artefatos só seriam vistos quando a rotação
    chegasse lá — e boards de baixa prioridade podem ser inanidos enquanto os
    de cima têm atividade, atrasando indefinidamente a criação (inclusive de
    bloqueios). Por isso a descoberta local é global e desacoplada da rotação
    usada para o sync remoto e a execução.

    É barata (varredura de filesystem), sem custo de API do provider.

    Retorna True se alguma mudança local foi enfileirada.
    """
    queue = ChangeQueue()
    before = queue.size()
    breaker = SyncCircuitBreaker(config)
    for board_id in get_board_ids(config):
        if breaker.platform_blocked(breaker.platform_of(board_id)):
            continue
        detect_local_changes(board_id, queue)
    return queue.size() > before


def sync_remote_board(board_id: str, config: dict = None) -> bool:
    """Descoberta remota (down) de um único board (rotação priorizada).

    O sync remoto consome API do provider (sujeito a rate limit), então
    permanece por board, na ordem de prioridade da rotação — diferente da
    descoberta local, que é global por ser barata.

    Retorna True se houve mudança remota enfileirada para este board.
    Penalty não propaga — apenas interrompe e retorna o que já descobriu.
    """
    global board
    queue = ChangeQueue()
    breaker = SyncCircuitBreaker(config)
    if breaker.platform_blocked(breaker.platform_of(board_id)):
        return False
    try:
        sync_remote(board_id, board, queue)
        # Remoção externa (#310 / RF-13 / CT-22): observa pendências que
        # desapareceram do quadro sem reconciliação automática registrada e
        # emite `participation_removed_externally` (sem inferir autoria). Não
        # bloqueia a descoberta — falha de consulta mantém a pendência.
        from src.core import participation_reconcile
        participation_reconcile.detect_external_removal(board, config)
    except PenaltyException:
        log.warning("Sync", f"[{board_id}] Penalty no sync remoto")

    return queue.has_board(board_id)


def sync_board(board_id: str, config: dict) -> bool:
    """Descoberta combinada de um board: local global (up) + remota (down).

    Mantida por compatibilidade. O loop principal usa `detect_local_all` +
    `sync_remote_board` diretamente para desacoplar as duas fases.

    Retorna True se houve qualquer mudança detectada (up global ou down deste
    board).
    """
    local = detect_local_all(config)
    remote = sync_remote_board(board_id, config)
    return local or remote


def process_queue(config: dict):
    """Consome toda a fila de mudanças (qualquer board).

    Penalty não propaga — interrompe e retorna para o próximo ciclo.
    """
    global board
    queue = ChangeQueue()
    if queue.size() == 0:
        return []
    try:
        return apply_changes(board, queue, config) or []
    except PenaltyException:
        log.warning("Sync", "Penalty no process_queue")
        return []


def queue_has_actionable(config: dict, queue: ChangeQueue) -> bool:
    breaker = SyncCircuitBreaker(config)
    for item in queue.items():
        if breaker.platform_blocked(breaker.platform_of(item.board)):
            continue
        if breaker.issue_blocked(item.board, item.id or item.identifier):
            continue
        return True
    return False


# Sentinela de retorno do keep_task: distingue "nada a fazer" (None → avança
# para o próximo board) de "fiz um auto-advance" (AUTO_ADVANCED → reinicia o
# loop, pois há trabalho a caminho após o sync propagar a movimentação).
AUTO_ADVANCED = object()


def _build_task_for_target(config: dict, board_id: str, issue_id: str) -> dict | None:
    """Reconstrói o `task` de uma issue (por board+id) a partir do snapshot.

    Usado pela remediação (E4): a issue que falhou o sync não é necessariamente
    a selecionada por keep_task, então montamos o task diretamente do snapshot.
    Retorna None se a issue/coluna não puder ser resolvida.
    """
    boards_cfg = config.get("boards", {})
    board_cfg = boards_cfg.get(board_id)
    if not isinstance(board_cfg, dict):
        return None
    snap = Snapshot(board_id).load()
    issue = next((i for i in snap.issues if str(i.get("id")) == str(issue_id)), None)
    if not issue:
        return None
    col_id = issue.get("column")
    col = (board_cfg.get("columns", {}) or {}).get(col_id)
    if not col:
        return None
    return {
        "board_id": board_id,
        "issue": issue,
        "column": col,
        "col_id": col_id,
        "board": board_cfg,
    }


def _sync_fatal(esc, reason: str) -> NoReturn:
    log.error(
        "SyncCircuitBreaker",
        f"[{esc.board_id}] #{esc.issue_id} escalação impossível - encerrando a "
        f"esteira: {reason}",
        event="sync_circuit_breaker_fatal", board=esc.board_id,
        issue=esc.issue_id, erro=reason, tentativas=esc.blocks,
        agente_que_corrigiu=esc.agent_id,
    )
    raise SyncCircuitBreakerFatal(
        esc.board_id, esc.issue_id, reason, esc.blocks, esc.agent_id
    )


def escalate_pending(config: dict, escalations: list) -> None:
    for esc in escalations or []:
        configured = any(aid == esc.agent_id for _p, aid, _c in iter_agents(config))
        if not configured:
            _sync_fatal(esc, f"agente dedicado '{esc.agent_id}' não configurado em 'agents'")

        task = _build_task_for_target(config, esc.board_id, esc.issue_id)
        if not task:
            _sync_fatal(esc, "issue ou coluna não resolvível para a escalação")

        log.warning(
            "SyncCircuitBreaker",
            f"[{esc.board_id}] #{esc.issue_id} sync bloqueado - acionando o agente "
            f"dedicado '{esc.agent_id}'",
            board=esc.board_id, issue=esc.issue_id, agente_dedicado=esc.agent_id,
        )
        call_agent(config, task, escalation_errors=esc.error_log, agent_id=esc.agent_id)


# Cache de cooldown de reexecução.
#
# Mapeia (board_id, col_id, issue_id) -> timestamp (time.time()) da última vez
# que a issue foi entregue para execução pelo keep_task. Enquanto não decorrer
# boards.rerun_cooldown segundos, a mesma issue (no mesmo board E coluna) é
# pulada e o keep_task busca a próxima elegível. Passado o período, a entrada é
# removida e a issue volta a ser elegível.
#
# A chave inclui a coluna de propósito: se a issue anda no board, o par
# (board, id) se mantém mas col_id muda, gerando uma chave nova — portanto a
# issue fica imediatamente elegível na nova coluna, sem esperar o cooldown.
_rerun_cache: dict[tuple[str, str, str], float] = {}


def _cooldown_seconds(config: dict) -> int:
    """Lê boards.rerun_cooldown (segundos). 0/ausente = desabilitado."""
    boards_cfg = config.get("boards", {})
    return boards_cfg.get("rerun_cooldown", 0) or 0


def _in_rerun_cooldown(board_id: str, col_id: str, issue_id, cooldown: int) -> bool:
    """True se a issue foi executada há menos de `cooldown` segundos.

    Efeito colateral: remove a entrada expirada (retornando False) para manter
    o cache enxuto e liberar a issue para reexecução.
    """
    if cooldown <= 0:
        return False
    key = (board_id, col_id, str(issue_id))
    ts = _rerun_cache.get(key)
    if ts is None:
        return False
    if (time.time() - ts) >= cooldown:
        del _rerun_cache[key]
        return False
    return True


def _mark_rerun(board_id: str, col_id: str, issue_id) -> None:
    """Registra que a issue foi entregue para execução agora."""
    _rerun_cache[(board_id, col_id, str(issue_id))] = time.time()


def _purge_expired_rerun(cooldown: int) -> None:
    """Remove TODAS as entradas expiradas do cache de cooldown.

    Chamado a cada acionamento do keep_task. Sem isso, entradas de issues que
    saíram do board (fechadas/arquivadas/removidas) nunca seriam reavaliadas e
    permaneceriam no cache indefinidamente, fazendo-o crescer sem limite.

    Com cooldown desabilitado (<= 0) o cache é esvaziado por completo.
    """
    if cooldown <= 0:
        _rerun_cache.clear()
        return
    now = time.time()
    expired = [k for k, ts in _rerun_cache.items() if (now - ts) >= cooldown]
    for k in expired:
        del _rerun_cache[k]


def keep_task(board_id: str, config: dict) -> dict | object | None:
    """Seleciona a próxima tarefa elegível no board indicado.

    Retorno:
    - dict          → tarefa elegível para execução imediata
    - AUTO_ADVANCED → nenhuma tarefa pronta, mas uma issue do 'todo' foi
                      avançada localmente (loop deve reiniciar; trabalho a caminho)
    - None          → nada a fazer neste board (loop pode avançar ao próximo)

    Lógica:
    - Varre coluna a coluna, da última para a primeira (backlog/todo por último)
    - Dentro de cada coluna, pega a issue elegível mais antiga (created_at,
      com fallback para updated_at)
    - Se issue está em 'todo', faz auto-advance local e retorna AUTO_ADVANCED
      (exceto se bloqueada: /need_human ou /blocked_by no body → é pulada, e o
      auto-advance passa para a próxima issue elegível do todo)
    - Elegível se: status=='ok', coluna tem 'agent', coluna tem 'change.advance'
    - parallel:false → bloqueia auto-advance se já existe issue ativa
    - /need_human ou /blocked_by no body → bloqueada
    - boards.rerun_cooldown → pula issue reexecutada há pouco (mesmo board+coluna)
    """
    boards_cfg = config["boards"]
    board_cfg = boards_cfg[board_id]
    cooldown = _cooldown_seconds(config)
    # A cada acionamento, limpa entradas expiradas para o cache não crescer
    # indefinidamente (issues que saíram do board nunca seriam reavaliadas).
    _purge_expired_rerun(cooldown)

    snap = Snapshot(board_id).load()
    columns = board_cfg.get("columns", {})
    todo_col = board_cfg.get("todo")
    issues = [i for i in snap.issues if i.get("id") and i.get("status") == "ok"]

    # parallel:false → bloquear auto-advance se issue ativa fora de todo/terminais
    block_auto_advance = False
    if board_cfg.get("parallel") is False:
        terminal = {col_id for col_id, col in columns.items() if col.get("archive")}
        inactive = (terminal | {todo_col}) if todo_col else terminal
        block_auto_advance = any(i["column"] not in inactive for i in issues)

    # Ordenar coluna a coluna (última coluna primeiro, backlog/todo por último)
    # e, dentro de cada coluna, pela mais antiga (created_at, fallback updated_at).
    # col_rank: índice da coluna na config (backlog=0 ... encerrado=N).
    # Colunas desconhecidas caem para o fim (rank -1 → chave positiva).
    col_rank = {col_id: idx for idx, col_id in enumerate(columns)}
    issues.sort(key=lambda i: (
        -col_rank.get(i["column"], -1),
        i.get("created_at") or i.get("updated_at") or "",
    ))

    for issue in issues:
        col_id = issue["column"]

        # Gate final de participação (#310 / RF-10): só prossegue issue com
        # intenção confirmada (origin/authorized) no snapshot. As demais
        # (propagated/unresolved/ausente) são ignoradas para seleção E para
        # avanço automático, emitindo um evento deduplicado. O gate NÃO faz
        # chamada de rede — lê apenas o campo do snapshot local (RNF-04).
        # Backfill tardio de legados sem o campo (consistente com a migração
        # de startup RF-11): single-board ⇒ origem; duplicado ⇒ não resolvido.
        participation.backfill_intent_if_absent(board_id, issue, config)
        if not participation.gate_keep(board_id, col_id, issue):
            continue

        # Auto-advance do todo
        if todo_col and col_id == todo_col:
            if block_auto_advance:
                continue
            # Respeita o bloqueio: uma issue em 'todo' com /blocked_by ou            # /need_human NÃO deve ser avançada. Pular deixa o loop seguir para
            # a próxima issue elegível do todo (tipicamente a bloqueante), que
            # avança em seu lugar — preservando a ordem da fila por bloqueios.
            if _is_blocked(issue):
                continue
            advance_col = columns.get(todo_col, {}).get("change", {}).get("advance")
            if advance_col:
                _auto_advance(board_id, issue, advance_col, snap)
                return AUTO_ADVANCED
            continue

        col = columns.get(col_id, {})
        if not col.get("agent"):
            continue
        if not col.get("change", {}).get("advance"):
            continue
        if _is_blocked(issue):
            continue
        if _in_rerun_cooldown(board_id, col_id, issue["id"], cooldown):
            _emit_admission_denied(config, board_id, col_id, issue,
                                   resolve_agent_id(col, issue), "cooldown")
            continue
        if _issue_circuit_open(config, board_id, col_id, issue):
            continue
        titular = resolve_agent_id(col, issue)
        agent_id, motivos = _select_agent(config, board_cfg, board_id, col_id, issue,
                                          titular)
        if agent_id is None:
            _agent_unavailable(config, board_id, col_id, issue, titular, motivos)
            continue

        reserva = f" (reserva '{agent_id}' no lugar de '{titular}')" if agent_id != titular else ""
        log.info("KeepTask", f"[{board_id}] #{issue['id']} selecionada em '{col_id}'{reserva}")
        if cooldown > 0:
            _mark_rerun(board_id, col_id, issue["id"])
        return {
            "board_id": board_id,
            "issue": issue,
            "column": col,
            "col_id": col_id,
            "board": board_cfg,
            "agent_id": agent_id,
        }

    return None


def _is_blocked(issue: dict) -> bool:
    """Verifica se a issue está bloqueada via comandos no body.

    Bloqueada se: tem /need_human, ou tem /blocked_by com pelo menos uma issue.
    """
    body_path = Path(issue.get("body_path", ""))
    if not body_path.exists():
        return False
    content = body_path.read_text(encoding="utf-8")
    # Remove a primeira linha (título) e faz parse do bloco @---
    raw_body = content.split("\n", 1)[1] if "\n" in content else ""
    from src.core.commands import split_body
    _, cmds = split_body(raw_body)
    return cmds.need_human or bool(cmds.blocked_by)


def _auto_advance(board_id: str, issue: dict, target_col: str, snap: Snapshot):
    """Move issue do todo para a próxima coluna e enfileira o change-up.

    Além de mover os 3 arquivos para a coluna de destino, atualiza o snapshot
    e informa a ChangeQueue que há uma mudança local a subir para o board.
    A coluna no snapshot permanece a de origem de propósito: _apply_change_up
    compara o path atual (coluna de destino) com ela para detectar e propagar
    a movimentação ao board. A issue é marcada como change-up pendente, o que
    também a exclui de novas seleções em keep_task até o sync concluir.
    """
    from src.core.board import ChangeItem, SyncEvent

    old_col = issue["column"]
    old_path = Path(issue["body_path"])
    new_dir = Path(".pipe/boards") / board_id / target_col
    new_dir.mkdir(parents=True, exist_ok=True)

    # Mover os 3 arquivos
    stem = old_path.stem.rsplit("-body", 1)[0]
    new_body_path = new_dir / f"{stem}-body.md"
    for suffix in ("-body.md", "-history.md", "-addcomment.md"):
        src = old_path.parent / f"{stem}{suffix}"
        dst = new_dir / f"{stem}{suffix}"
        if src.exists():
            src.rename(dst)

    # Atualiza body_path para a nova localização e marca change-up pendente.
    # (column permanece old_col para que _apply_change_up propague o movimento.)
    issue["body_path"] = str(new_body_path)
    if new_body_path.exists():
        issue["body_mtime"] = str(new_body_path.stat().st_mtime)
    issue["status"] = SyncEvent.CHANGE_UP.value
    snap.save()

    # Informa a ChangeQueue que a alteração foi realizada localmente.
    ChangeQueue().add(ChangeItem.of(SyncEvent.CHANGE_UP, id=issue["id"], board=board_id))

    log.info("KeepTask", f"[{board_id}] auto-advance #{issue['id']}: {old_col} → {target_col}")


def _build_agent_params(config: dict, task: dict, agent_id: str, titular: str,
                        escalation_errors: str | None = None) -> AgentParams:
    """Monta os parâmetros de execução para o agente efetivo (titular ou reserva).

    O reserva roda com tudo que é dele: nome no prompt e na assinatura, persona
    (`contexts/<plataforma>/<agente>.md`), modelo e plataforma.
    """
    board_id = task["board_id"]
    col_id = task["col_id"]
    col = task["column"]
    issue = task["issue"]
    platform, agent_cfg = _resolve_platform(config, agent_id)
    task = {**task, "agent_id": agent_id}

    board_cfg = task["board"]
    repo_id = resolve_repo_id(config, board_cfg)
    work_dir = resolve_work_dir(config, board_cfg)

    if escalation_errors:
        prompt = build_sync_escalation_prompt(config, task, escalation_errors)
        continuation_prompt = None
    else:
        prompt = build_prompt(config, task)
        continuation_prompt = build_continuation_prompt(config, task)

    # Persona do agente (P1.4): injetada por código via AgentParams.context.
    # A persona vive em contexts/<platform>/<agent_id>.md (NÃO vai para steering).
    # O adapter (_compose_input) concatena context + prompt no input do agente.
    persona = ""
    persona_file = CONTEXTS_DIR / platform / f"{agent_id}.md"
    if persona_file.exists():
        persona = persona_file.read_text(encoding="utf-8").strip()

    # Extrair título da issue (primeira linha não-vazia do body, sem prefixo '# ')
    title = ""
    body_path = Path(issue.get("body_path", ""))
    if body_path.exists():
        first_line = body_path.read_text(encoding="utf-8").split("\n", 1)[0]
        title = first_line.lstrip("# ").strip()

    return AgentParams(
        platform=platform,
        agent_id=agent_id,
        agent_name=agent_cfg.get("name", agent_id),
        model=agent_cfg.get("model", ""),
        issue_id=issue["id"],
        board_id=board_id,
        col_id=col_id,
        prompt=prompt,
        work_dir=str(work_dir),
        repo_id=repo_id,
        context=persona or None,
        continuation_prompt=continuation_prompt,
        col_name=col.get("name", col_id),
        title=title,
        participation_intent=issue.get("participation_intent"),
        origin_board=board_id,
        timeout_seg=resolve_agent_timeout(config),
        titular_id=titular if agent_id != titular else None,
    )


def _composition_check(config: dict, adapter, params, task: dict) -> dict | None:
    """Medição da composição; None (fail-closed) sem as instruções obrigatórias."""
    board_id, col_id, issue = task["board_id"], task["col_id"], task["issue"]
    record = compose_execution_record(adapter, params.prompt, params.continuation_prompt,
                                      task["column"], issue)
    log.trace(
        "Composicao",
        f"[{board_id}] #{issue['id']} medição da composição",
        event="composicao_medicao", **record,
    )
    if not record["instrucoes_obrigatorias_carregadas"]:
        log.error(
            "Composicao",
            f"[{board_id}] #{issue['id']} composição recusada - instruções "
            f"obrigatórias não carregadas: {record.get('motivo', '')}",
            event="composicao_fail_closed",
            instrucoes_obrigatorias_carregadas=False,
            motivo=record.get("motivo", ""),
        )
        _emit_admission_denied(config, board_id, col_id, issue, params.agent_id,
                               "composicao_recusada")
        return None
    return record


def _log_fallback(task: dict, titular: str, agent_id: str, motivos: list) -> None:
    detalhe = "; ".join(f"{a}: {m}" for a, m in motivos) or "indisponível"
    log.warning(
        "Agent",
        f"[{task['board_id']}] #{task['issue']['id']} titular '{titular}' "
        f"indisponível ({detalhe}) - executando com o reserva '{agent_id}'",
        event="agent_fallback", board_id=task["board_id"],
        issue_id=str(task["issue"]["id"]), col_id=task["col_id"],
        agente_titular=titular, agente_reserva=agent_id,
    )


def call_agent(config: dict, task: dict | None, escalation_errors: str | None = None,
               agent_id: str | None = None):
    if not task:
        return
    board_id = task["board_id"]
    col_id = task["col_id"]
    col = task["column"]
    issue = task["issue"]
    board_cfg = task["board"]

    # Titular: agente explícito (escalação) ou o da coluna (default/agent-hub).
    titular = agent_id or resolve_agent_id(col, issue)
    platform, _agent_cfg = _resolve_platform(config, titular)
    if not platform:
        log.warning("Agent", f"Agente '{titular}' não encontrado na config")
        return

    # Agente efetivo (#358): primeiro disponível da corrente titular → reservas.
    # A seleção de issues já escolheu; a escolha é refeita aqui, a partir do
    # titular, porque o estado (limite de consumo, circuitos) pode ter mudado.
    chosen, motivos = _select_agent(config, board_cfg, board_id, col_id, issue, titular)
    if chosen is None:
        _agent_unavailable(config, board_id, col_id, issue, titular, motivos)
        return None
    if chosen != titular:
        _log_fallback(task, titular, chosen, motivos)

    params = _build_agent_params(config, task, chosen, titular, escalation_errors)

    adapter = KiroCliAgent()

    # P1.5 (F0.9): guarda de integridade do steering ANTES de despachar o agente.
    # Se o steering foi corrompido/divergiu, reescreve com o conteúdo autoritativo.
    if ensure_steering_integrity(config):
        log.warning("Steering", "steering divergente detectado - reescrito antes "
                    "de despachar o agente", event="steering_integrity_rewrite")
        telemetry.incidente("steering_reescrito", board=board_id, issue=issue["id"])

    record = _composition_check(config, adapter, params, task)
    if record is None:
        return None

    if not _admit_circuit_break(config, board_id, col_id, issue):
        _emit_admission_denied(config, board_id, col_id, issue, chosen, "circuit_break")
        return None

    # ── Correlação de despacho (#310 / RF-15) ─────────────────────────────────
    # Enriquece o log de execução com a intenção da participação e o quadro de
    # origem, para correlacionar o despacho com a classificação de intenção.
    log.trace(
        "Participation",
        f"[{board_id}] #{issue['id']} despacho com intenção confirmada",
        event="dispatch_participation",
        issue=str(issue["id"]), board=board_id, column=col_id,
        participation_intent=issue.get("participation_intent"),
        origin_board=board_id,
    )

    from src.core import execution

    tried: list[str] = []
    while True:
        result = _execute_once(config, adapter, params, task, record)
        tried.append(params.agent_id)

        # Ferramenta que não iniciou nem depois das novas tentativas: nada rodou,
        # então o próximo disponível da corrente assume na mesma entrega (#358).
        if result is None or result.classe != execution.FALHA_PERSISTENTE:
            break
        nxt, mais = _select_agent(config, board_cfg, board_id, col_id, issue, titular,
                                  skip=tried)
        if nxt is None:
            break
        _log_fallback(task, params.agent_id, nxt,
                      [(params.agent_id, "a ferramenta não iniciou")] + mais)
        params = _build_agent_params(config, task, nxt, titular, escalation_errors)
        record = _composition_check(config, adapter, params, task)
        if record is None:
            break

    _record_issue_result(config, board_id, col_id, issue,
                         success=result is None or result.sucesso)
    return result


def _execute_once(config: dict, adapter, params, task: dict, record: dict):
    """Uma execução do agente efetivo: despacho, registro, telemetria e contas."""
    board_id, col_id, issue = task["board_id"], task["col_id"], task["issue"]
    base_attrs = _execution_base_attributes(params, issue, record)
    inicio = time.time()
    with telemetry.span(f"invoke_agent {params.agent_name}", base_attrs) as span:
        telemetry.emit(telemetry.EV_DESPACHO, {
            **base_attrs,
            "esteira.participacao.intencao": issue.get("participation_intent"),
        })
        telemetry_metrics.execucao_iniciada(board_id, col_id, params.agent_id)
        try:
            result = _dispatch_with_recovery(config, adapter, params, board_id, col_id)
        except (Exception, KeyboardInterrupt) as exc:
            telemetry_metrics.execucao_terminada()
            _emit_execution(span, base_attrs, params, issue, None, None, False,
                            inicio, time.time(), error=exc)
            raise
        telemetry_metrics.execucao_terminada()
        fim = time.time()

        avancou = _issue_advanced(board_id, col_id, issue)
        exec_record = _write_execution_record(
            config, result=result, params=params, issue=issue,
            board_id=board_id, col_id=col_id, avancou=avancou,
            inicio=inicio, fim=fim,
        )
        _emit_execution(span, base_attrs, params, issue, result, exec_record, avancou,
                        inicio, fim)
    _record_consumption(config, task["board"], params, result)
    _record_ai_result(config, params, result)
    return result


def _iso(ts: float | None) -> str | None:
    if ts is None:
        return None
    return datetime.fromtimestamp(ts).astimezone().isoformat()


def _execution_base_attributes(params, issue: dict, composition_record: dict) -> dict:
    if not telemetry.enabled():
        return {}
    contexto = composition_record.get("contexto_sempre_carregado") or {}
    return {
        "gen_ai.operation.name": "invoke_agent",
        **telemetry.contexto(board=params.board_id, coluna=params.col_id,
                             issue=params.issue_id, pai=issue.get("parent"),
                             titulo=params.title or None),
        "esteira.ia.plataforma": params.platform,
        "gen_ai.agent.id": params.agent_id,
        "gen_ai.agent.name": params.agent_name,
        "esteira.agente.titular": getattr(params, "titular_id", None),
        "gen_ai.request.model": params.model or None,
        "esteira.execucao.timeout_s": params.timeout_seg,
        "esteira.composicao.tokens_entrada": composition_record.get("tokens_entrada"),
        "esteira.composicao.caracteres_sempre_carregado": contexto.get("caracteres"),
    }


def _current_column(board_id: str, issue_id, fallback: str) -> str:
    from src.core.sync import _find_issue_files

    try:
        body = _find_issue_files(board_id, str(issue_id))
    except Exception:
        body = None
    return body.parent.name if body else fallback


def _emit_execution(span, base_attrs: dict, params, issue: dict, result, exec_record,
                    avancou: bool, inicio: float, fim: float, error=None) -> None:
    if not telemetry.enabled():
        return
    try:
        from src.core import execution, execution_record

        if error is not None:
            interrupted = isinstance(error, (KeyboardInterrupt, _Shutdown))
            resultado = (execution_record.INTERROMPIDA if interrupted
                         else execution_record.DESCONHECIDA)
        elif exec_record is not None:
            resultado = exec_record.resultado
        elif result is None:
            resultado = execution_record.CONCLUIDA
        else:
            resultado = execution_record.map_resultado(result.classe, result.origem)
        consumo = getattr(result, "consumo", None) or \
            execution_record.Consumo.indisponivel(origem=params.platform)
        attrs = {
            **base_attrs,
            "esteira.execucao.id": (exec_record.execucao_id if exec_record is not None
                                    else uuid.uuid4().hex),
            "esteira.coluna.destino": _current_column(params.board_id, params.issue_id,
                                                      params.col_id),
            "esteira.execucao.resultado": resultado,
            "esteira.execucao.avancou": bool(avancou),
            "esteira.execucao.repeticao_sem_avanco": bool(
                exec_record.repeticao_sem_avanco if exec_record is not None else False),
            "esteira.execucao.classe": (result.classe if result is not None
                                        else (None if error is not None else execution.SUCEDIDO)),
            "esteira.execucao.origem": getattr(result, "origem", None),
            "esteira.execucao.tentativas": getattr(result, "tentativas", None) or 1,
            "esteira.execucao.sessao": getattr(result, "sessao", None) or "nova",
            "esteira.execucao.inicio": _iso(inicio),
            "esteira.execucao.fim": _iso(fim),
            "esteira.execucao.duracao_s": max(0.0, fim - inicio),
            "esteira.consumo.disponivel": bool(consumo.disponivel),
            "esteira.consumo.valor": consumo.valor if consumo.disponivel else None,
            "esteira.consumo.unidade": consumo.unidade,
            "esteira.consumo.origem": consumo.origem,
            "error.type": type(error).__name__ if error is not None else None,
        }
        span.set_attributes(attrs)
        if error is not None:
            span.set_error(type(error).__name__)
        telemetry.emit(telemetry.EV_EXECUCAO, attrs)
    except Exception:
        return


def _emit_admission_denied(config: dict, board_id: str, col_id: str, issue: dict,
                           agent_id: str, motivo: str, periodo: str | None = None) -> None:
    if not telemetry.enabled():
        return
    platform, _ = _resolve_platform(config, agent_id)
    telemetry.emit(telemetry.EV_ADMISSAO_NEGADA, {
        **telemetry.contexto(board=board_id, coluna=col_id, issue=issue.get("id"),
                             pai=issue.get("parent"), body_path=issue.get("body_path")),
        "esteira.ia.plataforma": platform,
        "esteira.admissao.motivo": motivo,
        "esteira.consumo.periodo": periodo if motivo == "limite_consumo" else None,
    })


def _resolve_platform(config: dict, agent_id: str) -> tuple[str | None, dict]:
    if agent_id in PLATFORM_RESERVED_KEYS:
        return None, {}
    for platform_id, aid, agent_cfg in iter_agents(config):
        if aid == agent_id:
            return platform_id, agent_cfg
    return None, {}


def _agent_unavailable_reason(config: dict, board_cfg: dict, board_id: str, col_id: str,
                              issue: dict, agent_id: str) -> str | None:
    """Motivo de o agente não poder executar agora, ou None se disponível (#358).

    Indisponível quando a plataforma ou o modelo estão com o circuito aberto, ou
    quando o limitador de consumo da plataforma nega a execução.
    """
    from src.core import ai_circuit_breaker as aicb

    platform, agent_cfg = _resolve_platform(config, agent_id)
    if not platform:
        # Agente fora de `agents`: não há circuito nem limite a consultar. A
        # seleção segue como antes e `call_agent` avisa que ele não existe.
        return None
    reason = aicb.AiCircuitBreaker().unavailable_reason(
        platform, agent_cfg.get("model", ""), aicb.resolve_policy(config, platform))
    if reason:
        return reason
    if not _consumption_allows(config, board_cfg, board_id, col_id, issue, agent_id):
        return f"limite de consumo da plataforma {platform}"
    return None


def _select_agent(config: dict, board_cfg: dict, board_id: str, col_id: str, issue: dict,
                  start: str, skip=()) -> tuple[str | None, list]:
    """Primeiro agente disponível da corrente `start` → fallback → ... (#358).

    `skip` pula agentes já tentados nesta entrega. Devolve `(agente, motivos)`,
    onde `motivos` lista `(agente, motivo)` de quem foi pulado por
    indisponibilidade; `agente` é None quando ninguém da corrente está disponível.
    A corrente não forma ciclo (validado no startup); o conjunto `seen` só
    protege contra uma config alterada em memória.
    """
    motivos: list = []
    seen: set = set()
    current = start
    while current and current not in seen:
        seen.add(current)
        if current not in skip:
            reason = _agent_unavailable_reason(config, board_cfg, board_id, col_id,
                                               issue, current)
            if reason is None:
                return current, motivos
            motivos.append((current, reason))
        current = fallback_of(config, current)
    return None, motivos


def _agent_unavailable(config: dict, board_id: str, col_id: str, issue: dict,
                       titular: str, motivos: list) -> None:
    """AGENTE INDISPONÍVEL: ninguém da corrente pode executar (#358).

    Registra o erro e conta a entrega no circuit breaker da issue, que pode
    abrir o circuito dela como numa entrega comum.
    """
    from src.core.agent_circuit_break import (
        CircuitBreaker, CircuitBreakStateError, resolve_policy,
    )

    detalhe = "; ".join(f"{a}: {m}" for a, m in motivos) or "nenhum agente na corrente"
    log.error(
        "Agent",
        f"[{board_id}] #{issue['id']} AGENTE INDISPONÍVEL em '{col_id}' - {detalhe}",
        event="agente_indisponivel", board_id=board_id, issue_id=str(issue["id"]),
        col_id=col_id, agente_titular=titular,
    )
    _emit_admission_denied(config, board_id, col_id, issue, titular, "agente_indisponivel")
    try:
        CircuitBreaker(resolve_policy(config)).register_unavailable(
            board_id, col_id, issue["id"])
    except CircuitBreakStateError as exc:
        log.error(
            "CircuitBreak",
            f"[{board_id}] #{issue['id']} indisponibilidade não contada - erro de "
            f"integridade do limitador: {exc}",
            event="agent_circuit_break_admission_error",
            board_id=board_id, issue_id=str(issue["id"]),
        )
        telemetry.incidente("circuit_break_admissao_erro", board=board_id,
                            issue=issue["id"])


def _record_ai_result(config: dict, params, result) -> None:
    """Conta o resultado no circuito do modelo e da plataforma (#358).

    Todo resultado que não é sucesso pesa igual (falha, timeout, ambíguo,
    ferramenta que não iniciou). Adapter sem resultado classificado (contrato
    antigo, `None`) conta como sucesso, como no resto da esteira.
    """
    from src.core import ai_circuit_breaker as aicb

    success = result is None or result.sucesso
    aicb.AiCircuitBreaker().record(params.platform, params.model,
                                   aicb.resolve_policy(config, params.platform), success)


def _consumption_limiter(config: dict, board_cfg: dict):
    from src.core import consumption_limit

    return consumption_limit.ConsumptionLimiter(
        consumption_limit.instance_id(config, (board_cfg or {}).get("repo"))
    )


def _consumption_allows(config: dict, board_cfg: dict, board_id: str, col_id: str,
                        issue: dict, agent_id: str) -> bool:
    """Gate do limitador de consumo por plataforma (#311), antes do agente."""
    from src.core import consumption_limit

    platform, _ = _resolve_platform(config, agent_id)
    if not platform:
        return True
    policy = consumption_limit.read_policy_from_disk(config, platform)
    if not policy.active:
        return True
    decision = _consumption_limiter(config, board_cfg).admit(
        platform, policy, board=board_id, coluna=col_id, issue=issue.get("id"),
        agente=agent_id,
    )
    if not decision.admitted:
        _emit_admission_denied(config, board_id, col_id, issue, agent_id, "limite_consumo",
                               consumption_limit.PERIOD_LABEL.get(decision.period))
    return decision.admitted


def _record_consumption(config: dict, board_cfg: dict, params, result) -> None:
    """Acumula o consumo da execução concluída no limitador (#311)."""
    from src.core import consumption_limit

    policy = consumption_limit.read_policy_from_disk(config, params.platform)
    if not policy.active:
        return
    motivo = ("execução sem resultado do adapter" if result is None
              else "plataforma não reportou consumo")
    _consumption_limiter(config, board_cfg).record(
        params.platform, policy, getattr(result, "consumo", None), motivo=motivo,
        board=params.board_id, coluna=params.col_id, issue=params.issue_id,
        agente=params.agent_id,
    )


def _issue_advanced(board_id: str, col_id: str, issue: dict) -> bool:
    """Observa se a issue AVANÇOU de etapa como consequência da execução (RN-01).

    O agente move os 3 arquivos da issue para a coluna de destino ao concluir a
    etapa (bloco "Transição de coluna" do prompt). Detectamos o avanço pela
    AUSÊNCIA do `-body.md` na coluna de origem: se ele não está mais lá, a issue
    saiu da etapa (avançou). Observação independente do resultado técnico.

    Fallback seguro: se não há `body_path` conhecido, assume que não avançou.
    """
    body_path = issue.get("body_path")
    if not body_path:
        return False
    return not Path(body_path).exists()


def _write_execution_record(config, *, result, params, issue, board_id, col_id,
                            avancou: bool, inicio: float, fim: float):
    """Grava o registro de negócio da execução (#307), fail-safe.

    O `issue_parent` capturado é o parentesco OBSERVADO no momento da execução
    (campo `parent` do snapshot/issue). Nunca replica prompt/conversa (RN-13):
    apenas uma referência lógica ao diretório de log detalhado da issue.
    """
    from src.core import execution_record

    issue_id = issue.get("id")
    issue_parent = issue.get("parent")
    log_ref = f"logs/{issue_id}"

    try:
        # Consumo medido pelo adapter (ExecutionResult.consumo). Quando o adapter
        # não o fornece (result None, ou canal sem medição), degrada para
        # indisponível preservando a proveniência da plataforma.
        consumo = getattr(result, "consumo", None) or \
            execution_record.Consumo.indisponivel(origem=params.platform)
        return execution_record.record_from_execution_result(
            result=result,
            issue_id=issue_id,
            board=board_id,
            etapa=col_id,
            avancou=avancou,
            issue_parent=issue_parent,
            plataforma=params.platform,
            agente=params.agent_id,
            modelo=params.model,
            inicio=inicio,
            fim=fim,
            consumo=consumo,
            log_ref=log_ref,
        )
    except execution_record.ExecutionRecordStoreError as exc:
        log.error(
            "ExecutionRecord",
            f"[{board_id}] #{issue_id} falha ao gravar registro de execução: {exc}",
            event="execution_record_write_error",
            board_id=board_id, issue_id=str(issue_id),
        )
        telemetry.incidente("registro_execucao_falha", board=board_id, issue=issue_id)
        return None


def _admit_circuit_break(config: dict, board_id: str, col_id: str, issue: dict) -> bool:
    """Avalia a admissão da entrega no limitador da issue (#306/#358).

    Retorna True se o agente pode ser despachado (inclusive a execução de teste
    do circuito meio aberto); False se o circuito está aberto ou se a admissão
    foi negada por falha fechada (persistência/integridade).
    """
    from src.core.agent_circuit_break import (
        CircuitBreaker, CircuitBreakStateError, resolve_policy,
    )

    issue_id = issue["id"]
    try:
        decision = CircuitBreaker(resolve_policy(config)).admit(board_id, col_id, issue_id)
    except CircuitBreakStateError as exc:
        # Fail-closed: erro de integridade/persistência nega a admissão desta
        # issue, sem assumir contagem vazia e sem iniciar o agente.
        log.error(
            "CircuitBreak",
            f"[{board_id}] #{issue_id} admissão negada - erro de integridade do "
            f"limitador: {exc}",
            event="agent_circuit_break_admission_error",
            board_id=board_id, issue_id=str(issue_id),
        )
        telemetry.incidente("circuit_break_admissao_erro", board=board_id, issue=issue_id)
        return False
    return decision.admitted


def _issue_circuit_open(config: dict, board_id: str, col_id: str, issue: dict) -> bool:
    """True se o circuito da issue está aberto: a seleção pula a issue (#358)."""
    from src.core.agent_circuit_break import CircuitBreaker, resolve_policy

    return CircuitBreaker(resolve_policy(config)).is_open(board_id, col_id, issue["id"])


def _record_issue_result(config: dict, board_id: str, col_id: str, issue: dict,
                         success: bool) -> None:
    """Resultado da entrega no circuito da issue (fecha/reabre o meio aberto)."""
    from src.core.agent_circuit_break import (
        CircuitBreaker, CircuitBreakStateError, resolve_policy,
    )

    try:
        CircuitBreaker(resolve_policy(config)).record_result(
            board_id, col_id, issue["id"], success)
    except CircuitBreakStateError as exc:
        log.error(
            "CircuitBreak",
            f"[{board_id}] #{issue['id']} resultado não registrado no limitador: {exc}",
            event="agent_circuit_break_result_error",
            board_id=board_id, issue_id=str(issue["id"]),
        )
        telemetry.incidente("circuit_break_admissao_erro", board=board_id,
                            issue=issue["id"])


def compose_execution_record(adapter, prompt: str, continuation_prompt: str | None,
                             col: dict, issue: dict) -> dict:
    """Monta o registro de medição por execução (contrato observável #308).

    Função de orquestração que mede o prompt dinâmico e o contexto SEMPRE
    carregado (steering) e verifica o contrato de instruções obrigatórias. Não
    aciona o agente. O manual `@---` vive exclusivamente no steering, logo
    ``referencias_sob_demanda_incluidas`` é sempre uma lista vazia (#325).

    O adapter kiro-cli NÃO expõe contagem de tokens de entrada; logo
    ``tokens_entrada`` é ``None`` (CA-17), sem falhar.
    """
    # Contexto SEMPRE carregado = steering (.kiro/steering/esteira.md).
    try:
        steering_text = STEERING_FILE.read_text(encoding="utf-8")
    except OSError:
        steering_text = ""

    check = composition.check_required_instructions(STEERING_FILE)

    # Capacidade de tokens do adapter: hoje o kiro-cli não expõe tokens de
    # entrada antes de executar — degradação suave para None (CA-17).
    tokens = getattr(adapter, "input_token_count", None)
    if callable(tokens):
        try:
            tokens = tokens(prompt)
        except Exception:
            tokens = None

    return composition.compose_measurement(
        execucao=str(issue.get("id", "")),
        adapter=getattr(adapter, "name", adapter.__class__.__name__),
        prompt_dinamico=prompt,
        contexto_sempre_carregado=steering_text,
        instrucoes_obrigatorias_carregadas=check.carregadas,
        tokens_entrada=tokens if isinstance(tokens, int) else None,
        motivo=check.motivo,
    )


def _log_execution_outcome(board_id: str, issue_id, result) -> None:
    """Observabilidade (CT-13) no nível do orquestrador.

    Registra, de forma acionável, o resultado classificado que a entrega vai
    devolver ao loop — com a CAUSA real e a ORIGEM (canal estruturado), nunca a
    narrativa do agente. Distingue o UNKNOWN_OUTCOME (ambíguo, fail-closed) de
    sucesso e de falha definitiva. É complementar ao log do adapter: garante a
    evidência mesmo que o resultado venha de outro caminho (ex.: adapter fake
    em teste, ou futura reclassificação no core).
    """
    from src.core import execution

    prefix = f"[{board_id}] #{issue_id}"
    if result.classe == execution.SUCEDIDO:
        return  # sucesso já é logado pelo adapter (contrato da suíte congelada)
    if result.classe == execution.UNKNOWN_OUTCOME:
        log.error(
            "Kiro",
            f"{prefix} resultado ambíguo (UNKNOWN_OUTCOME) - fail-closed, "
            f"reconciliação pelo loop normal: {result.causa}",
            event="unknown_outcome", classe=execution.UNKNOWN_OUTCOME,
            origem=result.origem, causa=result.causa,
            request_id=result.request_id, session_id=result.session_id,
        )
        return
    # FALHA (definitiva por canal estruturado).
    log.error(
        "Kiro", f"{prefix} falhou ({result.classe}): {result.causa}",
        event="falha_classificada", classe=result.classe,
        origem=result.origem, causa=result.causa,
    )


def _emit_retry(params, board_id: str, col_id: str, tipo: str, tentativa: int,
                max_tentativas: int, origem, backoff_s: int | None = None) -> None:
    """Retry inline de não-inicialização (`nova_tentativa`) ou limite esgotado."""
    if not telemetry.enabled():
        return
    telemetry.emit(telemetry.EV_RETRY, {
        **telemetry.contexto(board=board_id, coluna=col_id, issue=params.issue_id),
        "esteira.retry.tipo": tipo,
        "esteira.execucao.tentativas": tentativa,
        "esteira.retry.max_tentativas": max_tentativas,
        "esteira.retry.backoff_s": backoff_s,
        "esteira.execucao.origem": origem,
        "esteira.ia.plataforma": getattr(params, "platform", None),
        "gen_ai.agent.id": getattr(params, "agent_id", None),
    })


def _dispatch_with_recovery(config: dict, adapter, params, board_id: str,
                            col_id: str):
    """Despacha o agente com recuperação segura de interrupção (issue #303).

    Alinhado à ADR #217 (sem a fronteira idempotente da seção 4):

    - `UNKNOWN_OUTCOME` (dispatch failure / InternalServerError após output
      parcial / timeout): FAIL-CLOSED — uma ÚNICA invocação por entrega, SEM
      retry inline nem backoff. Evidências (output/request ID/causa/session_id)
      ficam preservadas no ExecutionResult; a reconciliação e a eventual
      retomada via --resume-id ficam a cargo do loop normal.
    - `DEFINITE_NOT_STARTED` (não-inicialização comprovada mecanicamente, ex.:
      kiro-cli ausente no PATH): ÚNICO caso de retry inline. Reexecuta com
      backoff crescente (backoff_inicial_seg * backoff_fator^n) até sucesso ou
      até `max_tentativas` invocações; esgotado o limite, resultado = FALHA
      PERSISTENTE e o log registra o total de tentativas e a última causa.
    - Demais classes (SUCEDIDO / FALHA): retornadas na primeira invocação.

    Retorna o ExecutionResult final da entrega.
    """
    from src.core.agent_guard import AgentGuard
    from src.core import execution
    from src.core.config import resolve_retry

    retry = resolve_retry(config)
    prefix = f"[{board_id}] #{params.issue_id}"

    result = None
    ultima_causa = None
    for tentativa in range(1, retry.max_tentativas + 1):
        with AgentGuard(board_id, col_id):
            with SnapshotGuard(board_id):
                result = adapter.execute(params)

        # Compatibilidade: um adapter que ainda honra o contrato antigo
        # (execute -> None) não é classificável — tratamos como execução
        # concluída (sem retry inline), preservando o comportamento anterior.
        if result is None:
            return None

        result.tentativas = tentativa
        ultima_causa = result.causa

        # Retry inline SOMENTE para não-inicialização comprovada.
        if result.classe != execution.DEFINITE_NOT_STARTED:
            _log_execution_outcome(board_id, params.issue_id, result)
            return result

        # Última tentativa: não dorme, encerra em falha persistente.
        if tentativa >= retry.max_tentativas:
            break

        espera = retry.backoff_inicial_seg * (retry.backoff_fator ** (tentativa - 1))
        log.warning(
            "Kiro",
            f"{prefix} não-inicialização (DEFINITE_NOT_STARTED) - "
            f"retry {tentativa + 1}/{retry.max_tentativas} em {int(espera)}s: "
            f"{result.causa}",
            event="retry_definite_not_started", tentativa=tentativa,
            backoff=int(espera), causa=result.causa, origem=result.origem,
        )
        _emit_retry(params, board_id, col_id, "nova_tentativa", tentativa,
                    retry.max_tentativas, result.origem, backoff_s=int(espera))
        time.sleep(int(espera))

    # Esgotou o limite de tentativas em DEFINITE_NOT_STARTED → falha persistente.
    log.error(
        "Kiro",
        f"{prefix} falha persistente após {retry.max_tentativas} tentativa(s) - "
        f"última causa: {ultima_causa}",
        event="retry_exhausted", tentativas=retry.max_tentativas,
        ultima_causa=ultima_causa,
    )
    _emit_retry(params, board_id, col_id, "esgotado", retry.max_tentativas,
                retry.max_tentativas, result.origem if result else None)
    return execution.ExecutionResult(
        classe=execution.FALHA_PERSISTENTE,
        output=result.output if result else "",
        causa=ultima_causa, origem=result.origem if result else None,
        session_id=result.session_id if result else None,
        request_id=result.request_id if result else None,
        tentativas=retry.max_tentativas,
    )


def sleep_time(config: dict):
    """Dorme pelo tempo configurado quando não há atividade."""
    seconds = config["sleep"]
    back_at = (datetime.now() + timedelta(seconds=seconds)).strftime('%H:%M:%S')
    log.info("Sleep", f"Nenhuma atividade - dormindo {seconds}s (retorna às {back_at})")
    time.sleep(seconds)
    return seconds


_telemetry_state: dict = {"revision": None, "snapshot_day": None}


def setup_telemetry(config: dict) -> None:
    from src.core import telemetry_config

    env = telemetry_config.resolve(config)
    port = otel_telemetry.build(config, env)
    telemetry.configure(port, board_platform=(config.get("boards") or {}).get("platform"),
                        environ=env)
    if port is None:
        log.trace("Telemetria", "telemetria desligada (sem telemetria.servidor/porta no "
                  "pipe.yml nem OTEL_EXPORTER_OTLP_ENDPOINT, telemetria.ativa: false ou "
                  "OTEL_SDK_DISABLED=true)", event="telemetria_desligada")
        return
    attrs = port.resource_attributes
    off = sorted(telemetry_config.familias_desligadas(env))
    log.info(
        "Telemetria",
        f"telemetria ligada - service.instance.id={attrs.get(telemetry.INSTANCE_ATTR)} "
        f"esteira.pipe.nome={attrs.get(telemetry.PIPE_NOME_ATTR)} "
        f"endpoint={telemetry.endpoint_for_log(env)} protocolo={otel_telemetry.protocol(env)}"
        + (f" familias_desligadas={','.join(off)}" if off else ""),
        event="telemetria_ligada",
    )
    emit_config(config)


def _revision() -> str | None:
    if _telemetry_state["revision"] is None and telemetry.enabled():
        try:
            _telemetry_state["revision"] = participation._resolve_commit() or ""
        except Exception:
            _telemetry_state["revision"] = ""
    return _telemetry_state["revision"] or None


def emit_lifecycle(fase: str) -> None:
    if not telemetry.enabled():
        return
    telemetry.emit(telemetry.EV_PIPE_CICLO_VIDA, {
        "esteira.pipe.fase": fase,
        "vcs.ref.head.revision": _revision(),
    })


def emit_cycle(started: float, had_changes: bool, slept, info: dict | None = None) -> None:
    """Fim de uma volta do loop.

    `info` (opcional) traz o que a volta fez: board da rotação, desfecho
    (`tarefa`, `sem_tarefa`, `mudancas`, `fila_pendente`, `escalacao`,
    `auto_avanco`, `penalty`, `erro`, `encerramento`) e a duração das fases.
    """
    if not telemetry.enabled():
        return
    slept = slept if isinstance(slept, (int, float)) else 0
    info = info or {}
    telemetry.emit(telemetry.EV_PIPE_CICLO, {
        "esteira.ciclo.duracao_s": max(0.0, time.monotonic() - started - slept),
        "esteira.ciclo.houve_mudanca": bool(had_changes),
        "esteira.ciclo.dormiu_s": slept,
        "esteira.board": info.get("board"),
        "esteira.ciclo.desfecho": info.get("desfecho"),
        "esteira.ciclo.mudancas_locais": info.get("mudancas_locais"),
        "esteira.ciclo.mudancas_remotas": info.get("mudancas_remotas"),
        "esteira.ciclo.escalacoes": info.get("escalacoes"),
        "esteira.ciclo.descoberta_s": info.get("descoberta_s"),
        "esteira.ciclo.fila_s": info.get("fila_s"),
        "esteira.ciclo.tarefa_s": info.get("tarefa_s"),
        "error.type": info.get("error.type"),
    })


def _config_fingerprint(config: dict) -> str:
    import hashlib
    import json

    raw = json.dumps(config, sort_keys=True, default=str, ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def emit_config(config: dict) -> None:
    """Retrato da configuração ativa no startup: só contagens, ids e chaves ligadas.

    O hash permite ao consumidor detectar mudança de configuração entre
    execuções sem receber o conteúdo do pipe.yml.
    """
    if not telemetry.enabled():
        return
    from src.core.config import resolve_retry
    from src.core.consumption_limit import LIMITS_KEY
    from src.core.ai_circuit_breaker import CIRCUIT_KEY

    try:
        boards = {bid: cfg for bid, cfg in (config.get("boards") or {}).items()
                  if bid != "platform" and isinstance(cfg, dict)}
        colunas = [c for b in boards.values() for c in (b.get("columns") or {}).values()
                   if isinstance(c, dict)]
        agents = config.get("agents") or {}
        n_agentes = sum(1 for _ in iter_agents(config))
        com_limite = sorted(pid for pid, plat in agents.items()
                            if isinstance(plat, dict) and plat.get(LIMITS_KEY))
        com_circuito = sorted(pid for pid, plat in agents.items()
                              if isinstance(plat, dict) and plat.get(CIRCUIT_KEY))
        com_reserva = sum(1 for _p, _a, c in iter_agents(config)
                          if isinstance(c, dict) and c.get("fallback"))
        sync_cfg = config.get("sync") or {}
        registro = config.get("registro") or {}
        telemetry.emit(telemetry.EV_PIPE_CONFIG, {
            "esteira.board.plataforma": telemetry.board_platform(),
            "esteira.config.hash": _config_fingerprint(config),
            "esteira.config.boards": sorted(boards),
            "esteira.config.boards.total": len(boards),
            "esteira.config.colunas.total": len(colunas),
            "esteira.config.colunas.com_agente": sum(1 for c in colunas if c.get("agent")),
            "esteira.config.agentes.total": n_agentes,
            "esteira.config.ia.plataformas": sorted(agents),
            "esteira.config.ia.plataformas_com_limite": com_limite,
            "esteira.config.ia.plataformas_com_circuit_breaker": com_circuito,
            "esteira.config.agentes.com_reserva": com_reserva,
            "esteira.config.sleep_s": config.get("sleep"),
            "esteira.config.agent_timeout_s": resolve_agent_timeout(config),
            "esteira.config.retry.max_tentativas": resolve_retry(config).max_tentativas,
            "esteira.config.registro.retencao_dias": registro.get("retencao_dias"),
            "esteira.config.agent_circuit_break": "agent_circuit_break" in config,
            "esteira.config.sync_circuit_breaker": "circuit_breaker" in sync_cfg,
            "esteira.config.sync.max_attempts": sync_cfg.get("max_attempts"),
            "esteira.config.cross_board_parent_links":
                (config.get("safety") or {}).get("cross_board_parent_links", "enabled"),
            "esteira.config.file_sync.boards": sorted(
                bid for bid, b in boards.items() if b.get("file-sync")),
        })
    except Exception:
        return


def emit_daily_snapshot(config: dict, today=None) -> bool:
    if not telemetry.enabled():
        return False
    from src.core.sync import emit_full_snapshot

    today = today or datetime.now().date()
    if _telemetry_state["snapshot_day"] == today:
        return False
    _telemetry_state["snapshot_day"] = today
    emit_full_snapshot(get_board_ids(config))
    return True


def shutdown_telemetry() -> None:
    emit_lifecycle("shutdown")
    telemetry.shutdown(otel_telemetry.SHUTDOWN_TIMEOUT_S)


_BANNER = r"""
            ___     ___    _____    ___     ___     ___     ___             ___     ___     ___    _  _    _____    ___     ___     ___   
    o O O  | __|   / __|  |_   _|  | __|   |_ _|   | _ \   /   \    ___    /   \   / __|   | __|  | \| |  |_   _|  |_ _|   / __|   /   \  
   o       | _|    \__ \    | |    | _|     | |    |   /   | - |   |___|   | - |  | (_ |   | _|   | .` |    | |     | |   | (__    | - |  
  TS__[O]  |___|   |___/   _|_|_   |___|   |___|   |_|_\   |_|_|   _____   |_|_|   \___|   |___|  |_|\_|   _|_|_   |___|   \___|   |_|_|  
 {======|_|*****|_|*****|_|*****|_|*****|_|*****|_|*****|_|*****|_|     |_|*****|_|*****|_|*****|_|*****|_|*****|_|*****|_|*****|_|*****| 
./o--000´*`-0-0-´*`-0-0-´*`-0-0-´*`-0-0-´*`-0-0-´*`-0-0-´*`-0-0-´*`-0-0-´*`-0-0-´*`-0-0-´*`-0-0-´*`-0-0-´*`-0-0-´*`-0-0-´*`-0-0-´*`-0-0-´ 
"""


def main():
    global board
    print(_BANNER)
    log.separator()
    log.info("Pipe", f"Iniciando esteira agêntica v{VERSION}")

    config = check_config()
    setup_telemetry(config)
    emit_lifecycle("startup")

    lock = InstanceLock()
    try:
        lock.acquire()
    except LockHeldError as e:
        log.error(
            "Startup", str(e),
            event="instance_lock_refused",
            lock_path=str(e.path),
            holder_pid=e.holder_pid,
            holder_started_at=e.holder_started_at,
        )
        telemetry.incidente("instance_lock_recusado")
        shutdown_telemetry()
        raise SystemExit(1)

    try:
        startup(config)

        platform = config["boards"]["platform"]
        if platform not in ADAPTERS:
            log.error("Config", f"Plataforma '{platform}' não suportada. Use: {list(ADAPTERS.keys())}")
            raise SystemExit(1)

        adapter = ADAPTERS[platform]()
        board = Board(adapter)
        board.connect(config)
        telemetry_metrics.register(config, adapter)

        try:
            board.check_access(config)
        except BoardAccessError as e:
            log.error("Startup", f"Permissões insuficientes - esteira não iniciada: {e}")
            raise SystemExit(1)

        board_startup_sync(config)
        emit_daily_snapshot(config)

        board_ids = get_board_ids(config)
        index = 0

        log.info("Pipe", "Esteira agêntica iniciada")

        # Handler de SIGTERM: docker compose down/stop envia SIGTERM. Como o Python
        # roda como PID 1 (ou sob tini via init:true), sem handler o sinal é
        # ignorado/mata sujo (SIGKILL/137). Aqui encerramos o loop de forma limpa,
        # simétrico ao tratamento de SIGINT (KeyboardInterrupt). Ver issue #70.
        signal.signal(signal.SIGTERM, _handle_sigterm)

        running = True
        while running:
            cycle_started = time.monotonic()
            had_changes = False
            slept = 0
            cycle_info: dict = {}
            try:
                emit_daily_snapshot(config)
                current_board = board_ids[index]
                cycle_info["board"] = current_board

                # Fase 1: Descoberta
                # 1a. Local (up) em TODOS os boards — efeitos colaterais de agentes
                #     são cross-board (ex.: issue bloqueante criada em outro board).
                phase_started = time.monotonic()
                local_changes = detect_local_all(config)
                # 1b. Remota (down) apenas no board atual da rotação priorizada.
                remote_changes = sync_remote_board(current_board, config)
                had_changes = local_changes or remote_changes
                cycle_info["descoberta_s"] = time.monotonic() - phase_started
                cycle_info["mudancas_locais"] = bool(local_changes)
                cycle_info["mudancas_remotas"] = bool(remote_changes)

                phase_started = time.monotonic()
                escalations = process_queue(config)
                cycle_info["fila_s"] = time.monotonic() - phase_started
                if escalations:
                    cycle_info["desfecho"] = "escalacao"
                    cycle_info["escalacoes"] = len(escalations)
                    escalate_pending(config, escalations)
                    index = 0
                    continue

                queue = ChangeQueue()
                if had_changes or (queue.size() > 0 and queue_has_actionable(config, queue)):
                    cycle_info["desfecho"] = "mudancas" if had_changes else "fila_pendente"
                    index = 0
                    continue

                # Sem mudanças e fila vazia: buscar tarefa no board atual
                task = keep_task(current_board, config)

                if task is AUTO_ADVANCED:
                    cycle_info["desfecho"] = "auto_avanco"
                    # Auto-advance local: mantém o board atual (não avança nem
                    # reinicia em 0). A próxima iteração força a descoberta deste
                    # board (detect_local_all + sync_remote_board + process_queue),
                    # propagando o movimento ao board e reconciliando o estado —
                    # deixando-o realmente pronto antes de selecionar a tarefa.
                    continue
                elif task:
                    cycle_info["desfecho"] = "tarefa"
                    phase_started = time.monotonic()
                    try:
                        call_agent(config, task)
                    finally:
                        cycle_info["tarefa_s"] = time.monotonic() - phase_started
                    index = 0
                else:
                    # Nenhuma tarefa neste board, avança para o próximo
                    cycle_info["desfecho"] = "sem_tarefa"
                    index += 1
                    if index >= len(board_ids):
                        index = 0
                        slept = sleep_time(config)

            except PenaltyException as e:
                cycle_info["desfecho"] = "penalty"
                back_at = (datetime.now() + timedelta(seconds=e.wait_seconds)).strftime('%H:%M:%S')
                log.warning("Pipe", f"Penalty - aguardando até {back_at}")
                time.sleep(e.wait_seconds)
                slept = e.wait_seconds
            except KeyboardInterrupt:
                cycle_info["desfecho"] = "encerramento"
                log.info("Pipe", "Interrompido pelo usuário")
                running = False
            except _Shutdown:
                cycle_info["desfecho"] = "encerramento"
                log.info("Pipe", "Interrompido (SIGTERM) - encerrando de forma limpa")
                running = False
            except SyncCircuitBreakerFatal:
                cycle_info["desfecho"] = "erro"
                cycle_info["error.type"] = "SyncCircuitBreakerFatal"
                raise SystemExit(1)
            except SnapshotIntegrityError as e:
                cycle_info["desfecho"] = "erro"
                cycle_info["error.type"] = "SnapshotIntegrityError"
                log.error(
                    "Pipe",
                    f"[{e.board_id}] Falha fatal ao restaurar integridade do snapshot "
                    f"- encerrando o processo: {e.cause}",
                )
                raise
            except Exception as e:
                cycle_info["desfecho"] = "erro"
                cycle_info["error.type"] = type(e).__name__
                log.error("Pipe", f"Erro no ciclo (não fatal): {e}")
                time.sleep(config.get("sleep", 60))
                slept = config.get("sleep", 60)
            finally:
                telemetry_metrics.ciclo_concluido()
                emit_cycle(cycle_started, had_changes, slept, cycle_info)
    finally:
        shutdown_telemetry()
        lock.release()


if __name__ == "__main__":
    main()
