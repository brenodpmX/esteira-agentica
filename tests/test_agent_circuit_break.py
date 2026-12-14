"""Testes do núcleo do limitador de reexecuções por contexto (#306 / #358).

Cobre contagem no instante da entrega, janela deslizante, abertura do circuito
da issue por `block_duration` (sem need_human nem comentário — #358), circuito
meio aberto (sucesso fecha e zera; falha reabre e o prazo recomeça), AGENTE
INDISPONÍVEL contando como entrega, descarte do bloqueio no formato antigo,
falha fechada, segurança do estado e isolamento na seleção de issues.

Convenções (fixadas pela QA):
- Offline, sem rede: board fake espião só para provar que nada é sinalizado.
- Relógio controlável: injetado no `CircuitBreaker` (nunca `sleep` real).
- Nunca `monkeypatch` do símbolo sob teste.
"""

import json
from pathlib import Path

import pytest

import src.__main__ as pipe
from src.core.agent_circuit_break import (
    CircuitBreaker,
    CircuitBreakPolicy,
    CircuitBreakStateError,
    STATE_FILE,
    load_state,
    save_state,
)


class FakeClock:
    """Relógio determinístico (segundos). `advance` move o tempo adiante."""

    def __init__(self, start: float = 1_000_000.0):
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeBoard:
    """Board espião: qualquer chamada de sinalização é registrada."""

    def __init__(self):
        self.calls: list[str] = []

    def add_label(self, *a, **k):
        self.calls.append("add_label")

    def set_labels(self, *a, **k):
        self.calls.append("set_labels")

    def add_comment(self, *a, **k):
        self.calls.append("add_comment")

    def list_comments(self, *a, **k):
        self.calls.append("list_comments")
        return []


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    """Isola `.pipe/` por teste (chdir) e limpa caches de módulo."""
    monkeypatch.chdir(tmp_path)
    pipe._rerun_cache.clear()
    yield
    pipe._rerun_cache.clear()


def _policy(executions=3, window=3600, active=True, block_duration=None):
    if not active:
        return CircuitBreakPolicy(active=False)
    return CircuitBreakPolicy(active=True, executions=executions, window=window,
                              block_duration=block_duration)


def _cb(policy, clock, board=None):
    return CircuitBreaker(policy, board, clock)


def _abrir(policy, clock, board=None, col="desenvolvimento", issue="42"):
    """Esgota a franquia e abre o circuito; devolve a decisão da excedente."""
    for _ in range(policy.executions):
        assert _cb(policy, clock, board).admit("entrega", col, issue).admitted
    return _cb(policy, clock, board).admit("entrega", col, issue)


# ══════════════════════════════════════════════════════════════════════════════
# Grupo A — Contagem, janela e isolamento por contexto
# ══════════════════════════════════════════════════════════════════════════════

class TestCT01LimiteAtingidoAbreCircuito:
    def test_limite_bloqueia_quarta_entrega(self):
        clock = FakeClock()
        decision = _abrir(_policy(3, 3600), clock)
        assert decision.admitted is False
        assert decision.blocked is True
        assert decision.event_id

    def test_excedente_nao_conta_como_entrega(self):
        clock = FakeClock()
        admitted = sum(
            1 for _ in range(4)
            if _cb(_policy(3, 3600), clock).admit("entrega", "desenvolvimento", "42").admitted
        )
        assert admitted == 3

    def test_abaixo_do_limite_executa(self):
        d = _cb(_policy(3, 3600), FakeClock()).admit("entrega", "desenvolvimento", "42")
        assert d.admitted is True and d.blocked is False and d.half_open is False


class TestCT358SemSinalizacaoHumana:
    """#358: abrir o circuito não aplica need_human nem publica comentário."""

    def test_abertura_nao_toca_o_board(self):
        board = FakeBoard()
        _abrir(_policy(2, 3600), FakeClock(), board)
        assert board.calls == []

    def test_circuito_aberto_continua_negando_dentro_do_prazo(self):
        clock = FakeClock()
        policy = _policy(2, 3600, block_duration=600)
        _abrir(policy, clock)
        clock.advance(599)
        d = _cb(policy, clock).admit("entrega", "desenvolvimento", "42")
        assert d.admitted is False and d.blocked is True

    def test_block_duration_ausente_vale_a_janela(self):
        clock = FakeClock()
        policy = _policy(2, 300)
        _abrir(policy, clock)
        clock.advance(299)
        assert _cb(policy, clock).admit("entrega", "desenvolvimento", "42").blocked
        clock.advance(1)
        assert _cb(policy, clock).admit("entrega", "desenvolvimento", "42").half_open


class TestCT04BordasDaJanela:
    """CT-04: contam só ocorrências com idade estritamente menor que T."""

    @pytest.mark.parametrize("idade,conta", [(-1, True), (0, False), (1, False)])
    def test_bordas_T_menos_1_T_T_mais_1(self, idade, conta):
        """Com N=2: semeia 1 ocorrência; posiciona o relógio na borda T+idade.

        idade relativo a T: T-1 (idade=-1) conta; T (0) e T+1 (+1) expiram.
        Se a antiga conta, a próxima (2ª dentro da janela) atinge N=2 e, portanto,
        a SEGUINTE seria bloqueada. Verificamos: com a antiga contando, após uma
        nova entrega o contexto fica no limite (próxima bloqueia); sem contar,
        não.
        """
        T = 100
        clock = FakeClock()
        board = None
        policy = _policy(2, T)

        # Semeia 1 ocorrência em t0.
        assert CircuitBreaker(policy, board, clock).admit(
            "entrega", "desenvolvimento", "42"
        ).admitted is True

        # Avança para idade de borda: T + idade (idade<0 → T-1; 0 → T; +1 → T+1).
        clock.advance(T + idade)

        # 2ª entrega.
        d2 = CircuitBreaker(policy, board, clock).admit(
            "entrega", "desenvolvimento", "42"
        )
        assert d2.admitted is True  # 2ª sempre executa (<= N=2 no pior caso)

        # 3ª entrega (mesmo instante): bloqueia SSE a antiga ainda contava.
        d3 = CircuitBreaker(policy, board, clock).admit(
            "entrega", "desenvolvimento", "42"
        )
        if conta:
            # antiga (idade T-1) + a 2ª = 2 dentro da janela → a 3ª bloqueia.
            assert d3.admitted is False
        else:
            # antiga expirou → só a 2ª conta → a 3ª ainda executa.
            assert d3.admitted is True


class TestCT05CT06MudancaDeColuna:
    """CT-05/CT-06: mudar de coluna reinicia; revisitar coluna começa do zero."""

    def test_mudanca_de_coluna_reinicia(self):
        clock = FakeClock()
        board = None
        policy = _policy(2, 3600)
        # 2 ocorrências em desenvolvimento (no limite).
        for _ in range(2):
            CircuitBreaker(policy, board, clock).admit("entrega", "desenvolvimento", "42")
        # Nova coluna: contexto novo, começa em zero.
        d = CircuitBreaker(policy, board, clock).admit("entrega", "execucao-testes", "42")
        assert d.admitted is True

    def test_revisita_de_coluna_comeca_do_zero(self):
        clock = FakeClock()
        board = None
        policy = _policy(2, 3600)
        # desenvolvimento → acumula 2 (no limite)
        for _ in range(2):
            CircuitBreaker(policy, board, clock).admit("entrega", "desenvolvimento", "42")
        # execucao-testes (contexto novo)
        CircuitBreaker(policy, board, clock).admit("entrega", "execucao-testes", "42")
        # volta a desenvolvimento (revisita): começa do zero
        d = CircuitBreaker(policy, board, clock).admit("entrega", "desenvolvimento", "42")
        assert d.admitted is True
        # e aceita mais uma antes de bloquear (franquia 2 reiniciada)
        d2 = CircuitBreaker(policy, board, clock).admit("entrega", "desenvolvimento", "42")
        assert d2.admitted is True
        d3 = CircuitBreaker(policy, board, clock).admit("entrega", "desenvolvimento", "42")
        assert d3.admitted is False




# ══════════════════════════════════════════════════════════════════════════════
# Grupo B — Circuito meio aberto
# ══════════════════════════════════════════════════════════════════════════════

class TestMeioAberto:
    def _meio_aberto(self, clock, policy):
        _abrir(policy, clock)
        clock.advance(policy.duration)
        d = _cb(policy, clock).admit("entrega", "desenvolvimento", "42")
        assert d.admitted is True and d.half_open is True
        return d

    def test_vencido_o_prazo_a_issue_volta_como_execucao_de_teste(self):
        self._meio_aberto(FakeClock(), _policy(2, 3600, block_duration=600))

    def test_sucesso_fecha_e_zera_a_contagem(self):
        clock = FakeClock()
        policy = _policy(2, 3600, block_duration=600)
        self._meio_aberto(clock, policy)
        _cb(policy, clock).record_result("entrega", "desenvolvimento", "42", success=True)
        ctx = load_state()["active_contexts"]["entrega/42"]
        assert ctx["blocked_until"] is None and ctx["occurrences"] == []
        # Franquia completa de novo: 2 admitidas, a 3ª abre.
        assert _cb(policy, clock).admit("entrega", "desenvolvimento", "42").admitted
        assert _cb(policy, clock).admit("entrega", "desenvolvimento", "42").admitted
        assert _cb(policy, clock).admit("entrega", "desenvolvimento", "42").blocked

    def test_falha_reabre_e_o_prazo_recomeca(self):
        clock = FakeClock()
        policy = _policy(2, 3600, block_duration=600)
        self._meio_aberto(clock, policy)
        clock.advance(10)
        _cb(policy, clock).record_result("entrega", "desenvolvimento", "42", success=False)
        clock.advance(599)
        assert _cb(policy, clock).admit("entrega", "desenvolvimento", "42").blocked
        clock.advance(1)
        assert _cb(policy, clock).admit("entrega", "desenvolvimento", "42").half_open

    def test_resultado_com_circuito_fechado_nao_muda_nada(self):
        clock = FakeClock()
        policy = _policy(3, 3600)
        _cb(policy, clock).admit("entrega", "desenvolvimento", "42")
        _cb(policy, clock).record_result("entrega", "desenvolvimento", "42", success=False)
        ctx = load_state()["active_contexts"]["entrega/42"]
        assert ctx["blocked_until"] is None and len(ctx["occurrences"]) == 1


class TestAgenteIndisponivelConta:
    """#358: AGENTE INDISPONÍVEL pesa como uma entrega no circuito da issue."""

    def test_conta_como_entrega_e_abre_no_limite(self):
        clock = FakeClock()
        policy = _policy(2, 3600)
        cb = _cb(policy, clock)
        assert cb.register_unavailable("entrega", "dev", "42").admitted
        assert cb.register_unavailable("entrega", "dev", "42").admitted
        assert cb.register_unavailable("entrega", "dev", "42").blocked
        assert cb.is_open("entrega", "dev", "42")

    def test_no_meio_aberto_reabre(self):
        clock = FakeClock()
        policy = _policy(1, 3600, block_duration=100)
        cb = _cb(policy, clock)
        cb.admit("entrega", "dev", "42")
        cb.admit("entrega", "dev", "42")  # abre
        clock.advance(100)
        assert cb.register_unavailable("entrega", "dev", "42").blocked
        assert cb.is_open("entrega", "dev", "42")


class TestCT21PrecisaoSobRepeticaoIntensa:
    """CT-21 / RNF-01: nunca mais que N execuções entre aberturas."""

    def test_nunca_excede_N_em_40_tentativas_dentro_do_prazo(self):
        clock = FakeClock()
        policy = _policy(5, 10_000, block_duration=10_000)
        admitted = sum(1 for _ in range(40)
                       if _cb(policy, clock).admit("entrega", "dev", "99").admitted)
        assert admitted == 5


# ══════════════════════════════════════════════════════════════════════════════
# Grupo C — Sem política e formato antigo
# ══════════════════════════════════════════════════════════════════════════════

class TestCT11SemPolitica:
    def test_sem_politica_nunca_bloqueia_mas_conta(self):
        clock = FakeClock()
        for _ in range(10):
            assert _cb(_policy(active=False), clock).admit("entrega", "dev", "42").admitted
        assert len(load_state()["active_contexts"]["entrega/42"]["occurrences"]) == 10
        assert not _cb(_policy(active=False), clock).is_open("entrega", "dev", "42")


class TestFormatoAntigo:
    def test_trip_antigo_e_descartado(self):
        save_state({"version": 1, "active_contexts": {"entrega/42": {
            "column": "dev", "occurrences": [],
            "trip": {"event_id": "e1", "executions": 3, "window": 3600,
                     "column": "dev", "step": "signaled"},
        }}})
        clock = FakeClock()
        d = _cb(_policy(3, 3600), clock).admit("entrega", "dev", "42")
        assert d.admitted is True
        ctx = load_state()["active_contexts"]["entrega/42"]
        assert "trip" not in ctx


# ══════════════════════════════════════════════════════════════════════════════
# Grupo E — Falha fechada, recuperação e segurança
# ══════════════════════════════════════════════════════════════════════════════

class TestCT17FalhaFechada:
    def test_persistencia_falha_nega_admissao(self, monkeypatch):
        import src.core.agent_circuit_break as acb

        def _boom(_data):
            raise acb.CircuitBreakStateError("disco cheio (simulado)")

        monkeypatch.setattr(acb, "save_state", _boom)
        with pytest.raises(CircuitBreakStateError):
            _cb(_policy(3, 3600), FakeClock()).admit("entrega", "dev", "42")

    def test_estado_corrompido_nega_admissao(self):
        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        STATE_FILE.write_text("{ isto não é json válido ", encoding="utf-8")
        with pytest.raises(CircuitBreakStateError):
            _cb(_policy(3, 3600), FakeClock()).admit("entrega", "dev", "42")

    def test_versao_desconhecida_nega_admissao(self):
        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        STATE_FILE.write_text(json.dumps({"version": 999, "active_contexts": {}}),
                              encoding="utf-8")
        with pytest.raises(CircuitBreakStateError):
            _cb(_policy(3, 3600), FakeClock()).admit("entrega", "dev", "42")

    def test_consulta_da_selecao_nao_explode_com_estado_corrompido(self):
        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        STATE_FILE.write_text("lixo", encoding="utf-8")
        assert _cb(_policy(3, 3600), FakeClock()).is_open("entrega", "dev", "42") is False


class TestCT19Recuperacao:
    def test_reinicio_mantem_o_circuito_aberto(self):
        clock = FakeClock()
        policy = _policy(2, 3600, block_duration=600)
        _abrir(policy, clock, col="dev")
        # "Reinício": instância nova, mesmo arquivo.
        assert CircuitBreaker(policy, clock=clock).admit("entrega", "dev", "42").blocked

    def test_reinicio_nao_apaga_ocorrencias(self):
        clock = FakeClock()
        now = int(clock.now)
        save_state({"version": 1, "active_contexts": {"entrega/42": {
            "column": "dev", "occurrences": [now, now], "blocked_until": None}}})
        assert _cb(_policy(2, 3600), clock).admit("entrega", "dev", "42").admitted is False


class TestCT20SegurancaDoEstado:
    def test_estado_minimo(self):
        clock = FakeClock()
        _abrir(_policy(2, 3600), clock, col="dev")
        raw = STATE_FILE.read_text(encoding="utf-8")
        ctx = json.loads(raw)["active_contexts"]["entrega/42"]
        assert set(ctx.keys()) <= {"column", "occurrences", "blocked_until"}

    def test_arquivo_de_estado_em_protected_paths(self):
        from src.core.agent import PROTECTED_PATHS
        assert str(STATE_FILE) in PROTECTED_PATHS


class TestCTSRC01FonteUnica:
    def test_uma_ocorrencia_por_entrega(self):
        clock = FakeClock()
        for _ in range(4):
            _cb(_policy(active=False), clock).admit("entrega", "dev", "42")
        occ = load_state()["active_contexts"]["entrega/42"]["occurrences"]
        assert len(occ) == 4, "exatamente uma ocorrência por entrega (fonte única)"


class TestSemChecagemDeLabelNoStartup:
    def test_gate_de_label_removido(self):
        import src.core.agent_circuit_break as acb
        assert not hasattr(acb, "check_label_capability")


# ══════════════════════════════════════════════════════════════════════════════
# Integração com keep_task — isolamento e coexistência com cooldown
# ══════════════════════════════════════════════════════════════════════════════

def _seed_snapshot(board_id: str, issues: list[dict]):
    """Grava um snapshot.json e os -body.md das issues informadas."""
    board_dir = Path(".pipe/boards") / board_id
    for issue in issues:
        col = issue["column"]
        (board_dir / col).mkdir(parents=True, exist_ok=True)
        stem = f"{issue['id']}-tarefa"
        body_path = board_dir / col / f"{stem}-body.md"
        body = issue.pop("_body", "# Tarefa\n\ncorpo\n")
        body_path.write_text(body, encoding="utf-8")
        issue["body_path"] = str(body_path)
        issue.setdefault("body_mtime", str(body_path.stat().st_mtime))
        issue.setdefault("created_at", "2026-08-01T10:00:00Z")
        issue.setdefault("updated_at", "2026-08-01T10:00:00Z")
        issue.setdefault("status", "ok")
    snap = {
        "board": {"desenvolvimento": "Desenvolvimento", "done": "Done"},
        "issues": issues,
        "last_sync": None,
    }
    (board_dir / "snapshot.json").write_text(json.dumps(snap, indent=2))


def _config_board(cooldown=None):
    boards = {
        "platform": "github",
        "entrega": {
            "name": "Entrega",
            "priority": 0,
            "columns": {
                "desenvolvimento": {
                    "name": "Desenvolvimento",
                    "agent": "dev",
                    "change": {"advance": "done"},
                },
                "done": {"name": "Done", "archive": True},
            },
        },
    }
    if cooldown is not None:
        boards["rerun_cooldown"] = cooldown
    return {"boards": boards, "sleep": 60}


def _config_com_limitador(**extra):
    config = _config_board()
    config["agent_circuit_break"] = {"executions": 1, "window": 3600, **extra}
    return config


class TestIsolamentoNaSelecao:
    """#358: sem need_human, quem segura a issue parada é a seleção."""

    def test_issue_com_circuito_aberto_e_pulada_outra_e_selecionada(self):
        _seed_snapshot("entrega", [
            {"id": "42", "column": "desenvolvimento", "_body": "# A\n\ncorpo\n"},
            {"id": "43", "column": "desenvolvimento", "_body": "# B\n\ncorpo\n"},
        ])
        config = _config_com_limitador(block_duration=600)
        policy = pipe_policy(config)
        CircuitBreaker(policy).admit("entrega", "desenvolvimento", "42")
        CircuitBreaker(policy).admit("entrega", "desenvolvimento", "42")  # abre
        task = pipe.keep_task("entrega", config)
        assert task is not None and task is not pipe.AUTO_ADVANCED
        assert task["issue"]["id"] == "43", "a issue bloqueada não trava a fila"

    def test_vencido_o_prazo_a_issue_volta_a_ser_selecionada(self, monkeypatch):
        import src.core.agent_circuit_break as acb

        _seed_snapshot("entrega", [
            {"id": "42", "column": "desenvolvimento", "_body": "# A\n\ncorpo\n"},
        ])
        config = _config_com_limitador(block_duration=600)
        policy = pipe_policy(config)
        agora = [1_000_000.0]
        monkeypatch.setattr(acb.time, "time", lambda: agora[0])
        CircuitBreaker(policy).admit("entrega", "desenvolvimento", "42")
        CircuitBreaker(policy).admit("entrega", "desenvolvimento", "42")  # abre
        assert pipe.keep_task("entrega", config) is None
        agora[0] += 600
        task = pipe.keep_task("entrega", config)
        assert task is not None and task["issue"]["id"] == "42"

    def test_need_human_manual_continua_pulando_a_issue(self):
        _seed_snapshot("entrega", [
            {"id": "42", "column": "desenvolvimento",
             "_body": "# Bloqueada\n\ncorpo\n@---\n/need_human\n"},
            {"id": "43", "column": "desenvolvimento", "_body": "# Elegível\n\ncorpo\n"},
        ])
        task = pipe.keep_task("entrega", _config_board())
        assert task["issue"]["id"] == "43"


class TestCT11bCoexistenciaCooldown:
    def test_cooldown_opera_sem_limitador(self):
        _seed_snapshot("entrega", [
            {"id": "42", "column": "desenvolvimento", "_body": "# T\n\ncorpo\n"},
        ])
        config = _config_board(cooldown=300)
        assert pipe.keep_task("entrega", config) is not None
        assert pipe.keep_task("entrega", config) is None


def pipe_policy(config):
    from src.core.agent_circuit_break import resolve_policy
    return resolve_policy(config)


class TestIndisponivelSemPolitica:
    def test_sem_politica_nao_grava_nada(self):
        cb = _cb(_policy(active=False), FakeClock())
        for _ in range(5):
            assert cb.register_unavailable("entrega", "dev", "42").admitted
        assert not STATE_FILE.exists()
