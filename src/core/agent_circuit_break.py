"""Limitador de reexecuções de agente por contexto (issues #306 e #358).

Mecanismo opt-in e complementar ao cooldown (`boards.rerun_cooldown`): enquanto
o cooldown apenas ESPAÇA reexecuções da mesma issue no mesmo
`(board, coluna, issue)`, este limitador impõe um TETO de execuções por janela
de tempo. Ao atingir o limite, a próxima execução não começa e o circuito da
issue ABRE: ela fica indisponível por `block_duration` segundos (#358 — sem
need_human nem comentário; um fim de créditos não obriga mais o humano a revisar
cada issue que tentou executar).

Vencido o prazo, o circuito fica MEIO ABERTO: a issue volta a ser escolhida e a
primeira execução decide. Sucesso fecha o circuito e zera a contagem; falha
reabre o circuito e o prazo recomeça.

Fonte única da contagem (nota de integração #307/#315): este módulo é a ÚNICA
fonte de verdade para "quantas execuções houve neste contexto". Toda entrega de
uma issue ao agente é contabilizada aqui, no instante da entrega, independente do
resultado. Uma entrega que não acha agente disponível (AGENTE INDISPONÍVEL, #358)
também conta.

Contratos:
- Identidade do contexto: `(board, coluna, issue)`. Mudar de coluna é contexto
  novo, sem herança (há no máximo um contexto ativo por `(board, issue)`).
- Janela: só contam ocorrências com idade ESTRITAMENTE menor que `T` (idade `==T`
  já expira).
- Sem política configurada (`agent_circuit_break` ausente): nada é bloqueado, mas
  a contagem interna continua ocorrendo.
- Estado persistido de forma atômica (arquivo temporário + fsync + os.replace) em
  arquivo JSON local protegido; conteúdo nunca exposto a agente/comentário/log.
- Fail-closed: falha ao persistir a ocorrência ou estado corrompido NEGA a
  admissão da issue (não executa) — nunca assume contagem vazia.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from src.core import telemetry
from src.core.log import log

# Arquivo de estado interno protegido (entra em PROTECTED_PATHS — src/core/agent.py).
STATE_FILE = Path(".pipe/agentCircuitBreak.json")

# Versão do formato lógico do estado persistido.
STATE_VERSION = 1

# Passos do circuito da issue (atributo `esteira.circuit_break.passo`).
STEP_OPENED = "aberto"
STEP_REOPENED = "reaberto"
STEP_CLOSED = "fechado"

_FIELDS = ("executions", "window", "block_duration")


# ══════════════════════════════════════════════════════════════════════════════
# Configuração (validação de forma + resolução da política)
# ══════════════════════════════════════════════════════════════════════════════

@dataclass
class CircuitBreakPolicy:
    """Política resolvida do limitador. `active=False` quando o bloco é ausente.

    `block_duration` ausente na config vale o mesmo que `window`.
    """
    active: bool
    executions: int | None = None
    window: int | None = None
    block_duration: int | None = None

    @property
    def duration(self) -> int:
        return self.block_duration or self.window


def validate_agent_circuit_break(config: dict) -> None:
    """Valida a chave opcional de raiz `agent_circuit_break` (#306/#358).

    Importa `ConfigError` localmente para evitar ciclo de importação com
    `src.core.config` (que chama esta função em `check_config`).

    Regras (cada violação levanta ConfigError citando o caminho completo):
    - ausência do bloco é válida (política inativa);
    - se presente, deve ser um mapa com `executions` e `window` (obrigatórios
      juntos) e `block_duration` opcional; campos desconhecidos são rejeitados;
    - os três: inteiro >= 1 (segundos para `window`/`block_duration`; bool
      rejeitado ANTES de int — True/False são instâncias de int em Python).
    """
    from src.core.config import ConfigError

    if "agent_circuit_break" not in config:
        return

    block = config["agent_circuit_break"]
    if not isinstance(block, dict):
        raise ConfigError(
            f"agent_circuit_break: deve ser um mapa com 'executions' e 'window' "
            f"(valor recebido: {block!r})"
        )

    for key in block:
        if key not in _FIELDS:
            raise ConfigError(
                f"agent_circuit_break.{key}: campo desconhecido "
                f"(permitidos: 'executions', 'window', 'block_duration')"
            )

    for key in ("executions", "window"):
        if key not in block:
            raise ConfigError(
                f"agent_circuit_break.{key}: campo obrigatório quando o bloco "
                f"'agent_circuit_break' está presente"
            )

    executions = block["executions"]
    if isinstance(executions, bool) or not isinstance(executions, int) or executions < 1:
        raise ConfigError(
            f"agent_circuit_break.executions: deve ser inteiro >= 1 "
            f"(valor recebido: {executions!r})"
        )

    for key in ("window", "block_duration"):
        if key not in block:
            continue
        value = block[key]
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise ConfigError(
                f"agent_circuit_break.{key}: deve ser inteiro >= 1 (segundos) "
                f"(valor recebido: {value!r})"
            )


def resolve_policy(config: dict) -> CircuitBreakPolicy:
    """Resolve a política a partir do config.

    Não valida — assume que `validate_agent_circuit_break` já rodou em
    `check_config`. Ausência do bloco = política inativa (`active=False`).
    """
    block = config.get("agent_circuit_break")
    if not isinstance(block, dict):
        return CircuitBreakPolicy(active=False)
    return CircuitBreakPolicy(
        active=True,
        executions=block["executions"],
        window=block["window"],
        block_duration=block.get("block_duration"),
    )


# ══════════════════════════════════════════════════════════════════════════════
# Erros de integridade / persistência
# ══════════════════════════════════════════════════════════════════════════════

class CircuitBreakStateError(Exception):
    """Erro de integridade/persistência do estado do limitador.

    Levantado quando o estado está ilegível/corrompido ou não pode ser
    persistido. A mensagem é acionável e NÃO expõe o conteúdo interno. O ponto
    de entrega trata este erro como fail-closed: nega a admissão da issue.
    """
    pass


# ══════════════════════════════════════════════════════════════════════════════
# Persistência atômica do estado
# ══════════════════════════════════════════════════════════════════════════════

def _context_key(board_id: str, issue_id) -> str:
    """Chave lógica do contexto ativo: `<board>/<issue>` (a coluna completa a
    identidade e vive dentro do registro)."""
    return f"{board_id}/{issue_id}"


def load_state() -> dict:
    """Carrega o estado persistido (dict). Vazio-padrão se o arquivo não existir.

    Levanta `CircuitBreakStateError` se o arquivo existir mas estiver ilegível,
    com JSON inválido ou com `version` desconhecida (integridade explícita — não
    assume contagem vazia).
    """
    if not STATE_FILE.exists():
        return {"version": STATE_VERSION, "active_contexts": {}}
    try:
        raw = STATE_FILE.read_text(encoding="utf-8")
    except OSError as exc:
        raise CircuitBreakStateError(
            f"estado do limitador ilegível em {STATE_FILE.name}: {exc.__class__.__name__}"
        ) from exc
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, ValueError) as exc:
        raise CircuitBreakStateError(
            f"estado do limitador corrompido em {STATE_FILE.name}: JSON inválido"
        ) from exc
    if not isinstance(data, dict) or data.get("version") != STATE_VERSION:
        raise CircuitBreakStateError(
            f"estado do limitador com versão inválida em {STATE_FILE.name}: "
            f"esperada {STATE_VERSION}, encontrada {data.get('version') if isinstance(data, dict) else '?'}"
        )
    data.setdefault("active_contexts", {})
    if not isinstance(data["active_contexts"], dict):
        raise CircuitBreakStateError(
            f"estado do limitador corrompido em {STATE_FILE.name}: "
            f"'active_contexts' inválido"
        )
    return data


def save_state(data: dict) -> None:
    """Persiste o estado atomicamente (arquivo temporário + fsync + os.replace).

    Levanta `CircuitBreakStateError` em falha de I/O (fail-closed no chamador).
    """
    directory = STATE_FILE.parent
    try:
        directory.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            dir=directory, prefix=".agentCircuitBreak-", suffix=".tmp"
        )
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
        raise CircuitBreakStateError(
            f"falha ao persistir o estado do limitador em {STATE_FILE.name}: "
            f"{exc.__class__.__name__}"
        ) from exc


def _get_or_reset_context(data: dict, board_id: str, col_id: str, issue_id) -> dict:
    """Retorna o registro do contexto ativo `(board, issue)`, reiniciando-o se a
    coluna mudou (contexto novo, sem herança — RN-02).

    Muta `data` in-place (substituindo o registro quando a coluna diverge).
    """
    key = _context_key(board_id, issue_id)
    ctx = data["active_contexts"].get(key)
    if ctx is None or ctx.get("column") != col_id:
        # Transição de coluna (ou primeiro registro): substitui por contexto vazio.
        ctx = {"column": col_id, "occurrences": [], "blocked_until": None}
        data["active_contexts"][key] = ctx
    # Formato anterior (#306): o bloqueio vivia em `trip` e era segurado pela
    # label need_human. Esse bloqueio é descartado; issues que já receberam a
    # label continuam com ela até alguém removê-la.
    ctx.pop("trip", None)
    ctx.setdefault("occurrences", [])
    ctx.setdefault("blocked_until", None)
    return ctx


def _count_within_window(occurrences: list, now: float, window: int) -> int:
    """Conta ocorrências com idade ESTRITAMENTE menor que `window` (RN-03/RF-04).

    Idade == window já expira (borda fechada em T).
    """
    return sum(1 for ts in occurrences if (now - ts) < window)


# ══════════════════════════════════════════════════════════════════════════════
# Admissão: contagem no instante da entrega + circuito da issue
# ══════════════════════════════════════════════════════════════════════════════

@dataclass
class AdmissionDecision:
    """Resultado da avaliação de admissão de uma entrega.

    - `admitted`: True se o agente pode ser despachado; False se bloqueado ou
      negado por falha fechada.
    - `blocked`: True quando a negação é por circuito aberto.
    - `half_open`: True quando a entrega é a execução de teste do circuito meio
      aberto (o resultado dela fecha ou reabre o circuito).
    - `event_id`: id do evento de abertura (quando o circuito abriu agora).
    """
    admitted: bool
    blocked: bool = False
    half_open: bool = False
    event_id: str | None = None


def _is_open(ctx: dict, now: float) -> bool:
    until = ctx.get("blocked_until")
    return until is not None and now < until


def _is_half_open(ctx: dict, now: float) -> bool:
    until = ctx.get("blocked_until")
    return until is not None and now >= until


class CircuitBreaker:
    """Núcleo do limitador: contagem por contexto e circuito da issue.

    O `clock` é injetável para testes de janela (default: `time.time`). O
    segundo argumento (`board`) é mantido por compatibilidade de assinatura e
    não é mais usado: o circuito não aplica label nem publica comentário.
    """

    def __init__(self, policy: CircuitBreakPolicy, board=None, clock=None):
        self._policy = policy
        self._clock = clock or time.time

    # ── Consulta (seleção de issues) ─────────────────────────────────────────

    def is_open(self, board_id: str, col_id: str, issue_id) -> bool:
        """True se o circuito da issue está aberto (prazo ainda correndo).

        Leitura sem efeito colateral, usada pela seleção de issues para pular a
        issue bloqueada. Estado ilegível devolve False: a admissão, que é
        fail-closed, decide na entrega.
        """
        if not self._policy.active:
            return False
        try:
            data = load_state()
        except CircuitBreakStateError:
            return False
        ctx = data["active_contexts"].get(_context_key(board_id, issue_id))
        if not ctx or ctx.get("column") != col_id:
            return False
        return _is_open(ctx, self._clock())

    # ── Admissão (contagem + abertura) ───────────────────────────────────────

    def admit(self, board_id: str, col_id: str, issue_id) -> AdmissionDecision:
        """Avalia a admissão de uma entrega ao agente.

        1. Circuito aberto: nega, sem contar.
        2. Circuito meio aberto: admite como execução de teste (o resultado,
           informado por `record_result`, fecha ou reabre o circuito).
        3. Sem política: registra a ocorrência (contagem interna) e admite.
        4. Com política: abaixo do limite conta e admite; no limite abre o
           circuito por `block_duration` e NEGA (a excedente não conta).

        Levanta `CircuitBreakStateError` em falha de integridade/persistência —
        o chamador trata como fail-closed (não despacha).
        """
        now = self._clock()
        data = load_state()
        ctx = _get_or_reset_context(data, board_id, col_id, issue_id)

        if self._policy.active and _is_open(ctx, now):
            return AdmissionDecision(admitted=False, blocked=True)
        if self._policy.active and _is_half_open(ctx, now):
            return AdmissionDecision(admitted=True, half_open=True)
        if not self._policy.active and ctx.get("blocked_until") is not None:
            # Política desligada: um circuito que ficou de antes não segura a issue.
            ctx["blocked_until"] = None

        if not self._policy.active:
            # Sem política: contagem interna continua, nunca bloqueia. Como não
            # há teto a proteger, a persistência da ocorrência é best-effort: uma
            # falha de escrita NÃO nega a admissão (não há risco de execução
            # excedente sem limite). A integridade de leitura (corrupção) acima
            # continua fail-closed, pois representa estado inconsistente.
            ctx["occurrences"].append(int(now))
            try:
                save_state(data)
            except CircuitBreakStateError as exc:
                log.warning(
                    "CircuitBreak",
                    f"[{board_id}] #{issue_id} contagem interna não persistida "
                    f"(política inativa, best-effort): {exc.__class__.__name__}",
                    event="agent_circuit_break_count_write_skipped",
                    board_id=board_id, issue_id=str(issue_id),
                )
                telemetry.incidente("circuit_break_contagem_nao_gravada",
                                    board=board_id, issue=issue_id)
            return AdmissionDecision(admitted=True)

        # Política ativa: decide ANTES de registrar a ocorrência excedente.
        within = _count_within_window(ctx["occurrences"], now, self._policy.window)
        if within >= self._policy.executions:
            event_id = self._open(data, board_id, col_id, issue_id, ctx, now,
                                  STEP_OPENED, contagem=within)
            return AdmissionDecision(admitted=False, blocked=True, event_id=event_id)

        ctx["occurrences"].append(int(now))
        save_state(data)
        return AdmissionDecision(admitted=True)

    # ── Resultado da execução (fecha ou reabre o meio aberto) ────────────────

    def record_result(self, board_id: str, col_id: str, issue_id, success: bool) -> None:
        """Informa o resultado da entrega. Só tem efeito no circuito meio aberto:
        sucesso fecha e zera a contagem; falha reabre e o prazo recomeça.

        Levanta `CircuitBreakStateError` em falha de integridade/persistência.
        """
        if not self._policy.active:
            return
        now = self._clock()
        data = load_state()
        ctx = data["active_contexts"].get(_context_key(board_id, issue_id))
        if not ctx or ctx.get("column") != col_id or not _is_half_open(ctx, now):
            return
        if success:
            ctx["blocked_until"] = None
            ctx["occurrences"] = []
            save_state(data)
            log.info(
                "CircuitBreak",
                f"[{board_id}] #{issue_id} circuito fechado em '{col_id}' - "
                f"execução de teste com sucesso, contagem zerada",
                event="agent_circuit_break_closed", board_id=board_id,
                issue_id=str(issue_id), col_id=col_id,
            )
            _emit_step(board_id, col_id, issue_id, self._policy, STEP_CLOSED, None)
            return
        self._open(data, board_id, col_id, issue_id, ctx, now, STEP_REOPENED)

    def register_unavailable(self, board_id: str, col_id: str, issue_id) -> AdmissionDecision:
        """Conta uma entrega sem agente disponível (AGENTE INDISPONÍVEL).

        Pesa como uma entrega comum: fechado, conta (e abre o circuito no
        limite); meio aberto, é a execução de teste e falhou (reabre); aberto,
        nada muda. Sem política não há circuito a somar: nada é gravado (evita
        crescer o estado a cada ciclo enquanto o agente segue indisponível).
        """
        if not self._policy.active:
            return AdmissionDecision(admitted=True)
        decision = self.admit(board_id, col_id, issue_id)
        if decision.admitted and decision.half_open:
            self.record_result(board_id, col_id, issue_id, success=False)
            return AdmissionDecision(admitted=False, blocked=True)
        return decision

    # ── Abertura ─────────────────────────────────────────────────────────────

    def _open(self, data: dict, board_id: str, col_id: str, issue_id, ctx: dict,
              now: float, step: str, contagem: int | None = None) -> str:
        duration = self._policy.duration
        event_id = uuid.uuid4().hex[:12]
        ctx["blocked_until"] = now + duration
        ctx["occurrences"] = []
        save_state(data)
        motivo = (
            f"limite {self._policy.executions} execução(ões) em "
            f"{self._policy.window}s atingido" if step == STEP_OPENED
            else "execução de teste falhou"
        )
        log.warning(
            "CircuitBreak",
            f"[{board_id}] #{issue_id} circuito {step} em '{col_id}' por "
            f"{duration}s - {motivo}",
            event=("agent_circuit_break_trip" if step == STEP_OPENED
                   else "agent_circuit_break_reopened"),
            board_id=board_id, issue_id=str(issue_id), col_id=col_id,
            executions=self._policy.executions, window=self._policy.window,
            block_duration=duration, event_id=event_id,
        )
        _emit_step(board_id, col_id, issue_id, self._policy, step, contagem)
        return event_id


def _emit_step(board_id: str, col_id: str, issue_id, policy: CircuitBreakPolicy,
               step: str, contagem: int | None) -> None:
    telemetry.emit(telemetry.EV_CIRCUIT_BREAK, {
        **telemetry.contexto(board=board_id, coluna=col_id, issue=issue_id),
        "esteira.circuit_break.contagem": contagem,
        "esteira.circuit_break.limite": policy.executions,
        "esteira.circuit_break.janela_s": policy.window,
        "esteira.circuit_break.duracao_s": (policy.duration if step != STEP_CLOSED
                                            else None),
        "esteira.circuit_break.passo": step,
    })
