"""Agente reserva (fallback) e circuit breaker de modelo/plataforma (#358).

Cobre:
- config: ids únicos entre plataformas, `fallback` válido, corrente sem ciclo,
  bloco `agents.<plataforma>.circuit_breaker`;
- circuito do modelo e da plataforma: abertura, janela, meio aberto;
- escolha do agente: titular disponível, reserva(s), AGENTE INDISPONÍVEL;
- execução com o reserva (nome, persona, modelo, plataforma, telemetria);
- reserva na mesma entrega quando a ferramenta não inicia;
- sessão por plataforma.
"""

import json
from unittest.mock import MagicMock, patch

import pytest

import src.__main__ as pipe
from src.core import ai_circuit_breaker as aicb
from src.core import agent_circuit_break as acb
from src.core import execution
from src.core.agent import build_prompt
from src.core.config import (
    ConfigError, _validate_fallbacks, _validate_unique_agent_ids, fallback_of, iter_agents,
)
from src.core.execution import ExecutionResult
from src.core.session import SessionIndex

BOARD_ID = "entrega"
COL_ID = "desenvolvimento"
ISSUE_ID = "42"


class FakeClock:
    def __init__(self, start: float = 1_000_000.0):
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".pipe").mkdir(exist_ok=True)
    pipe._rerun_cache.clear()
    yield
    pipe._rerun_cache.clear()


def _agents(circuit=None, circuit_outra=None):
    agents = {
        "kiro-cli": {
            "dev-sonnet": {"name": "Dev Sonnet", "model": "claude-sonnet-5",
                           "fallback": "dev-haiku"},
            "dev-haiku": {"name": "Dev Haiku", "model": "claude-haiku-4.5",
                          "fallback": "dev-outra"},
        },
        "outra": {
            "dev-outra": {"name": "Dev Outra", "model": "modelo-x"},
        },
    }
    if circuit is not None:
        agents["kiro-cli"]["circuit_breaker"] = circuit
    if circuit_outra is not None:
        agents["outra"]["circuit_breaker"] = circuit_outra
    return agents


def _config(circuit=None, circuit_outra=None, issue_breaker=None):
    config = {
        "git": {
            "repo": {"main": "git@github.com:user/repo.git"},
            "flow": {
                "base": "main",
                "feature": {"prefix": "feature/", "create": "main",
                            "merge": "main", "branch_pattern": "feature/{id}-{slug}"},
            },
        },
        "agents": _agents(circuit, circuit_outra),
    }
    if issue_breaker is not None:
        config["agent_circuit_break"] = issue_breaker
    return config


def _task(tmp_path, agent="dev-sonnet"):
    issue_dir = tmp_path / ".pipe" / "boards" / BOARD_ID / COL_ID
    issue_dir.mkdir(parents=True, exist_ok=True)
    body_path = issue_dir / f"{ISSUE_ID}-minha-tarefa-body.md"
    body_path.write_text("# Minha Tarefa\n\nDescrição.\n", encoding="utf-8")
    for platform, agent_id in (("kiro-cli", "dev-sonnet"), ("kiro-cli", "dev-haiku"),
                               ("outra", "dev-outra")):
        ctx = tmp_path / "contexts" / platform
        ctx.mkdir(parents=True, exist_ok=True)
        (ctx / f"{agent_id}.md").write_text(f"persona de {agent_id}", encoding="utf-8")
    return {
        "board_id": BOARD_ID,
        "board": {"flow": "feature", "repo": "main"},
        "col_id": COL_ID,
        "column": {
            "name": "Desenvolvimento", "agent": agent, "gitevents": "no-branch",
            "target-prompt": "Execute", "change": {"advance": "revisao"},
        },
        "issue": {"id": ISSUE_ID, "body_path": str(body_path), "parent": None},
    }


def _run(config, task, results):
    """call_agent com só as fronteiras controladas; devolve os params despachados."""
    despachados = []

    def _dispatch(_config, _adapter, params, _board, _col):
        despachados.append(params)
        return results.pop(0)

    with patch.object(pipe, "KiroCliAgent", return_value=MagicMock()), \
         patch.object(pipe, "ensure_steering_integrity", return_value=False), \
         patch.object(pipe, "compose_execution_record",
                      return_value={"instrucoes_obrigatorias_carregadas": True}), \
         patch.object(pipe, "_dispatch_with_recovery", side_effect=_dispatch):
        ret = pipe.call_agent(config, task)
    return ret, despachados


def _abrir_modelo(platform, model, policy, clock=None):
    breaker = aicb.AiCircuitBreaker(clock)
    for _ in range(policy.max_failures):
        breaker.record(platform, model, policy, success=False)


CIRCUITO = {"model": {"max_failures": 2, "window": 600, "block_duration": 900}}


# ══════════════════════════════════════════════════════════════════════════════
# Configuração
# ══════════════════════════════════════════════════════════════════════════════

class TestConfig:
    def test_iter_agents_pula_chaves_reservadas(self):
        config = {"agents": _agents(circuit=CIRCUITO)}
        config["agents"]["kiro-cli"]["limits"] = {"daily": {"limit": 1}}
        ids = sorted(aid for _p, aid, _c in iter_agents(config))
        assert ids == ["dev-haiku", "dev-outra", "dev-sonnet"]

    def test_fallback_of(self):
        config = {"agents": _agents()}
        assert fallback_of(config, "dev-sonnet") == "dev-haiku"
        assert fallback_of(config, "dev-outra") is None

    def test_id_repetido_entre_plataformas_e_recusado(self):
        agents = _agents()
        agents["outra"]["dev-haiku"] = {"name": "Duplicado"}
        with pytest.raises(ConfigError, match=r"dev-haiku.*agents\.kiro-cli.*agents\.outra"):
            _validate_unique_agent_ids(agents)

    def test_ids_unicos_passam(self):
        _validate_unique_agent_ids(_agents())

    @pytest.mark.parametrize("valor", ["", "  ", 3, None, ["x"]])
    def test_fallback_invalido(self, valor):
        agents = _agents()
        agents["kiro-cli"]["dev-sonnet"]["fallback"] = valor
        with pytest.raises(ConfigError, match=r"agents\.kiro-cli\.dev-sonnet\.fallback"):
            _validate_fallbacks(agents)

    def test_fallback_inexistente(self):
        agents = _agents()
        agents["kiro-cli"]["dev-sonnet"]["fallback"] = "fantasma"
        with pytest.raises(ConfigError, match="'fantasma' não definido"):
            _validate_fallbacks(agents)

    def test_fallback_para_si_mesmo(self):
        agents = _agents()
        agents["kiro-cli"]["dev-sonnet"]["fallback"] = "dev-sonnet"
        with pytest.raises(ConfigError, match="reserva de si mesmo"):
            _validate_fallbacks(agents)

    def test_corrente_em_ciclo_e_recusada(self):
        agents = _agents()
        agents["outra"]["dev-outra"]["fallback"] = "dev-sonnet"
        with pytest.raises(ConfigError, match="ciclo"):
            _validate_fallbacks(agents)

    def test_corrente_longa_sem_ciclo_passa(self):
        agents = _agents()
        for i in range(10):
            agents["outra"][f"extra-{i}"] = {"name": f"E{i}"}
            agents["outra"]["dev-outra" if i == 0 else f"extra-{i - 1}"]["fallback"] = f"extra-{i}"
        _validate_fallbacks(agents)

    def test_reserva_na_mesma_plataforma_passa(self):
        agents = _agents()
        agents["outra"]["dev-outra"]["fallback"] = None
        del agents["outra"]["dev-outra"]["fallback"]
        _validate_fallbacks(agents)

    def test_circuit_breaker_valido_e_defaults(self):
        config = {"agents": _agents(circuit={"model": {"max_failures": 5}})}
        aicb.validate_ai_circuit_breakers(config)
        policy = aicb.resolve_policy(config, "kiro-cli")
        assert policy.active and policy.max_failures == 5
        assert policy.window == 600 and policy.model_block_duration == 900
        assert policy.platform_active is False
        assert aicb.resolve_policy(config, "outra").active is False

    def test_circuit_breaker_vazio_ativa_o_modelo_com_defaults(self):
        policy = aicb.resolve_policy({"agents": _agents(circuit={})}, "kiro-cli")
        assert policy.active and policy.max_failures == 3

    @pytest.mark.parametrize("bloco,trecho", [
        ("x", r"circuit_breaker: deve ser um mapa"),
        ({"outro": {}}, r"circuit_breaker\.outro: campo desconhecido"),
        ({"model": {"max_failures": 0}}, r"model\.max_failures: deve ser inteiro >= 1"),
        ({"model": {"window": True}}, r"model\.window: deve ser inteiro >= 1"),
        ({"model": {"limite": 1}}, r"model\.limite: campo desconhecido"),
        ({"platform": {"max_blocked_models": "2"}}, r"platform\.max_blocked_models"),
        ({"platform": []}, r"platform: deve ser um mapa"),
    ])
    def test_circuit_breaker_invalido(self, bloco, trecho):
        with pytest.raises(ConfigError, match=trecho):
            aicb.validate_ai_circuit_breakers({"agents": _agents(circuit=bloco)})


# ══════════════════════════════════════════════════════════════════════════════
# Circuito do modelo
# ══════════════════════════════════════════════════════════════════════════════

def _policy(**kw):
    block = {"model": {"max_failures": 2, "window": 600, "block_duration": 900}}
    if kw.get("platform"):
        block["platform"] = kw["platform"]
    return aicb.resolve_policy({"agents": {"p": {"circuit_breaker": block}}}, "p")


class TestCircuitoModelo:
    def test_abre_apos_max_falhas_na_janela(self):
        clock = FakeClock()
        b = aicb.AiCircuitBreaker(clock)
        policy = _policy()
        b.record("p", "m", policy, success=False)
        assert b.unavailable_reason("p", "m", policy) is None
        b.record("p", "m", policy, success=False)
        assert "modelo m (p) com circuito aberto" in b.unavailable_reason("p", "m", policy)

    def test_falha_fora_da_janela_nao_conta(self):
        clock = FakeClock()
        b = aicb.AiCircuitBreaker(clock)
        policy = _policy()
        b.record("p", "m", policy, success=False)
        clock.advance(600)
        b.record("p", "m", policy, success=False)
        assert b.unavailable_reason("p", "m", policy) is None

    def test_sucesso_nao_zera_falhas_dentro_da_janela(self):
        clock = FakeClock()
        b = aicb.AiCircuitBreaker(clock)
        policy = _policy()
        b.record("p", "m", policy, success=False)
        b.record("p", "m", policy, success=True)
        b.record("p", "m", policy, success=False)
        assert b.unavailable_reason("p", "m", policy) is not None

    def test_todos_os_erros_pesam_igual_e_outro_modelo_segue_disponivel(self):
        clock = FakeClock()
        b = aicb.AiCircuitBreaker(clock)
        policy = _policy()
        _abrir_modelo("p", "m", policy, clock)
        assert b.unavailable_reason("p", "outro", policy) is None

    def test_meio_aberto_sucesso_fecha_e_zera(self):
        clock = FakeClock()
        b = aicb.AiCircuitBreaker(clock)
        policy = _policy()
        _abrir_modelo("p", "m", policy, clock)
        clock.advance(900)
        assert b.unavailable_reason("p", "m", policy) is None  # meio aberto = disponível
        b.record("p", "m", policy, success=True)
        entry = json.loads(aicb.STATE_FILE.read_text())["platforms"]["p"]["models"]["m"]
        assert entry["blocked_until"] is None and entry["failures"] == []
        b.record("p", "m", policy, success=False)
        assert b.unavailable_reason("p", "m", policy) is None  # contagem recomeçou do zero

    def test_meio_aberto_falha_reabre_e_o_prazo_recomeca(self):
        clock = FakeClock()
        b = aicb.AiCircuitBreaker(clock)
        policy = _policy()
        _abrir_modelo("p", "m", policy, clock)
        clock.advance(950)
        b.record("p", "m", policy, success=False)
        clock.advance(899)
        assert b.unavailable_reason("p", "m", policy) is not None
        clock.advance(1)
        assert b.unavailable_reason("p", "m", policy) is None

    def test_sem_politica_nada_e_contado(self):
        b = aicb.AiCircuitBreaker(FakeClock())
        inativa = aicb.AiCircuitPolicy(active=False)
        for _ in range(10):
            b.record("p", "m", inativa, success=False)
        assert b.unavailable_reason("p", "m", inativa) is None
        assert not aicb.STATE_FILE.exists()

    def test_modelo_vazio_usa_chave_padrao(self):
        clock = FakeClock()
        b = aicb.AiCircuitBreaker(clock)
        policy = _policy()
        _abrir_modelo("p", "", policy, clock)
        assert b.unavailable_reason("p", None, policy) is not None

    def test_estado_corrompido_e_reiniciado_sem_bloquear(self):
        aicb.STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        aicb.STATE_FILE.write_text("lixo", encoding="utf-8")
        b = aicb.AiCircuitBreaker(FakeClock())
        assert b.unavailable_reason("p", "m", _policy()) is None

    def test_arquivo_de_estado_protegido(self):
        from src.core.agent import PROTECTED_PATHS
        assert str(aicb.STATE_FILE) in PROTECTED_PATHS


# ══════════════════════════════════════════════════════════════════════════════
# Circuito da plataforma
# ══════════════════════════════════════════════════════════════════════════════

class TestCircuitoPlataforma:
    PLAT = {"max_blocked_models": 2, "block_duration": 1800}

    def test_abre_com_x_modelos_bloqueados(self):
        clock = FakeClock()
        b = aicb.AiCircuitBreaker(clock)
        policy = _policy(platform=self.PLAT)
        _abrir_modelo("p", "m1", policy, clock)
        assert b.unavailable_reason("p", "m3", policy) is None
        _abrir_modelo("p", "m2", policy, clock)
        assert "plataforma p com circuito aberto" in b.unavailable_reason("p", "m3", policy)

    def test_sem_bloco_platform_a_plataforma_nunca_abre(self):
        clock = FakeClock()
        b = aicb.AiCircuitBreaker(clock)
        policy = _policy()
        for m in ("m1", "m2", "m3"):
            _abrir_modelo("p", m, policy, clock)
        assert b.unavailable_reason("p", "m4", policy) is None

    def test_meio_aberto_sucesso_fecha(self):
        clock = FakeClock()
        b = aicb.AiCircuitBreaker(clock)
        policy = _policy(platform=self.PLAT)
        _abrir_modelo("p", "m1", policy, clock)
        _abrir_modelo("p", "m2", policy, clock)
        clock.advance(1800)
        assert b.unavailable_reason("p", "m3", policy) is None
        b.record("p", "m3", policy, success=True)
        plat = json.loads(aicb.STATE_FILE.read_text())["platforms"]["p"]
        assert plat["blocked_until"] is None

    def test_meio_aberto_falha_reabre(self):
        clock = FakeClock()
        b = aicb.AiCircuitBreaker(clock)
        policy = _policy(platform=self.PLAT)
        _abrir_modelo("p", "m1", policy, clock)
        _abrir_modelo("p", "m2", policy, clock)
        clock.advance(1800)
        b.record("p", "m3", policy, success=False)
        clock.advance(1799)
        assert "plataforma" in b.unavailable_reason("p", "m3", policy)
        clock.advance(1)
        assert b.unavailable_reason("p", "m3", policy) is None


# ══════════════════════════════════════════════════════════════════════════════
# Escolha do agente
# ══════════════════════════════════════════════════════════════════════════════

class TestEscolha:
    def _select(self, config, start="dev-sonnet"):
        return pipe._select_agent(config, {}, BOARD_ID, COL_ID, {"id": ISSUE_ID}, start)

    def test_titular_disponivel(self):
        assert self._select(_config(circuit=CIRCUITO)) == ("dev-sonnet", [])

    def test_modelo_do_titular_aberto_usa_reserva_da_mesma_plataforma(self):
        config = _config(circuit=CIRCUITO)
        _abrir_modelo("kiro-cli", "claude-sonnet-5", aicb.resolve_policy(config, "kiro-cli"))
        agente, motivos = self._select(config)
        assert agente == "dev-haiku"
        assert motivos[0][0] == "dev-sonnet"

    def test_corrente_de_varios_niveis_chega_em_outra_plataforma(self):
        config = _config(circuit=CIRCUITO)
        policy = aicb.resolve_policy(config, "kiro-cli")
        _abrir_modelo("kiro-cli", "claude-sonnet-5", policy)
        _abrir_modelo("kiro-cli", "claude-haiku-4.5", policy)
        agente, motivos = self._select(config)
        assert agente == "dev-outra"
        assert [a for a, _m in motivos] == ["dev-sonnet", "dev-haiku"]

    def test_limite_de_consumo_torna_o_agente_indisponivel(self, monkeypatch):
        monkeypatch.setattr(
            pipe, "_consumption_allows",
            lambda config, bcfg, b, c, i, agent_id: agent_id == "dev-outra")
        agente, motivos = self._select(_config())
        assert agente == "dev-outra"
        assert "limite de consumo da plataforma kiro-cli" in motivos[0][1]

    def test_ninguem_disponivel(self, monkeypatch):
        monkeypatch.setattr(pipe, "_consumption_allows", lambda *a, **k: False)
        agente, motivos = self._select(_config())
        assert agente is None
        assert [a for a, _m in motivos] == ["dev-sonnet", "dev-haiku", "dev-outra"]


# ══════════════════════════════════════════════════════════════════════════════
# Execução (call_agent)
# ══════════════════════════════════════════════════════════════════════════════

class TestExecucao:
    def test_reserva_roda_com_tudo_que_e_dele(self, tmp_path):
        config = _config(circuit=CIRCUITO)
        _abrir_modelo("kiro-cli", "claude-sonnet-5", aicb.resolve_policy(config, "kiro-cli"))
        _, desp = _run(config, _task(tmp_path), [ExecutionResult(classe=execution.SUCEDIDO)])
        assert len(desp) == 1
        p = desp[0]
        assert (p.agent_id, p.platform, p.model, p.agent_name) == (
            "dev-haiku", "kiro-cli", "claude-haiku-4.5", "Dev Haiku")
        assert p.context == "persona de dev-haiku"
        assert p.prompt.startswith("Você é: Dev Haiku.")
        assert "— Dev Haiku" in p.prompt
        assert p.titular_id == "dev-sonnet"

    def test_titular_disponivel_nao_marca_titular(self, tmp_path):
        _, desp = _run(_config(), _task(tmp_path), [ExecutionResult(classe=execution.SUCEDIDO)])
        assert desp[0].agent_id == "dev-sonnet" and desp[0].titular_id is None

    def test_falhas_abrem_o_modelo_e_a_proxima_entrega_vai_para_o_reserva(self, tmp_path):
        config = _config(circuit=CIRCUITO)
        for _ in range(2):
            _, desp = _run(config, _task(tmp_path), [ExecutionResult(classe=execution.FALHA)])
            assert [p.agent_id for p in desp] == ["dev-sonnet"], "falha comum não troca na hora"
        _, desp = _run(config, _task(tmp_path), [ExecutionResult(classe=execution.SUCEDIDO)])
        assert [p.agent_id for p in desp] == ["dev-haiku"]

    def test_ambiguo_e_timeout_contam_como_falha(self, tmp_path):
        config = _config(circuit=CIRCUITO)
        _run(config, _task(tmp_path), [ExecutionResult(classe=execution.UNKNOWN_OUTCOME)])
        _run(config, _task(tmp_path), [ExecutionResult(classe=execution.UNKNOWN_OUTCOME,
                                                       origem="timeout")])
        policy = aicb.resolve_policy(config, "kiro-cli")
        assert aicb.AiCircuitBreaker().unavailable_reason(
            "kiro-cli", "claude-sonnet-5", policy) is not None

    def test_ferramenta_que_nao_inicia_passa_para_o_reserva_na_mesma_entrega(self, tmp_path):
        ret, desp = _run(_config(), _task(tmp_path), [
            ExecutionResult(classe=execution.FALHA_PERSISTENTE),
            ExecutionResult(classe=execution.SUCEDIDO),
        ])
        assert [p.agent_id for p in desp] == ["dev-sonnet", "dev-haiku"]
        assert ret.sucesso

    def test_corrente_inteira_sem_iniciar_para_no_ultimo(self, tmp_path):
        ret, desp = _run(_config(), _task(tmp_path), [
            ExecutionResult(classe=execution.FALHA_PERSISTENTE) for _ in range(3)
        ])
        assert [p.agent_id for p in desp] == ["dev-sonnet", "dev-haiku", "dev-outra"]
        assert ret.classe == execution.FALHA_PERSISTENTE

    def test_agente_indisponivel_nao_despacha_e_conta_na_issue(self, tmp_path, monkeypatch):
        monkeypatch.setattr(pipe, "_consumption_allows", lambda *a, **k: False)
        config = _config(issue_breaker={"executions": 1, "window": 3600})
        logs = []
        monkeypatch.setattr(pipe.log, "error", lambda tag, msg, **k: logs.append(msg))
        ret, desp = _run(config, _task(tmp_path), [])
        assert ret is None and desp == []
        assert any("AGENTE INDISPONÍVEL" in m for m in logs)
        ctx = acb.load_state()["active_contexts"][f"{BOARD_ID}/{ISSUE_ID}"]
        assert len(ctx["occurrences"]) == 1
        _run(config, _task(tmp_path), [])  # segunda: no limite, abre o circuito
        assert acb.CircuitBreaker(acb.resolve_policy(config)).is_open(BOARD_ID, COL_ID, ISSUE_ID)

    def test_resultado_da_issue_fecha_o_meio_aberto(self, tmp_path, monkeypatch):
        config = _config(issue_breaker={"executions": 1, "window": 3600,
                                        "block_duration": 60})
        agora = [1_000_000.0]
        monkeypatch.setattr(acb.time, "time", lambda: agora[0])
        _run(config, _task(tmp_path), [ExecutionResult(classe=execution.FALHA)])
        _run(config, _task(tmp_path), [])  # excedente: abre
        agora[0] += 60
        _, desp = _run(config, _task(tmp_path), [ExecutionResult(classe=execution.SUCEDIDO)])
        assert len(desp) == 1
        ctx = acb.load_state()["active_contexts"][f"{BOARD_ID}/{ISSUE_ID}"]
        assert ctx["blocked_until"] is None and ctx["occurrences"] == []

    def test_telemetria_traz_o_titular(self, tmp_path, monkeypatch):
        config = _config(circuit=CIRCUITO)
        _abrir_modelo("kiro-cli", "claude-sonnet-5", aicb.resolve_policy(config, "kiro-cli"))
        monkeypatch.setattr(pipe.telemetry, "enabled", lambda: True)
        attrs = pipe._execution_base_attributes(
            pipe._build_agent_params(config, _task(tmp_path), "dev-haiku", "dev-sonnet"),
            {"id": ISSUE_ID}, {})
        assert attrs["esteira.agente.titular"] == "dev-sonnet"


class TestSelecaoDeIssues:
    def _seed(self, tmp_path):
        board_dir = tmp_path / ".pipe" / "boards" / BOARD_ID / COL_ID
        board_dir.mkdir(parents=True, exist_ok=True)
        body = board_dir / f"{ISSUE_ID}-t-body.md"
        body.write_text("# T\n\ncorpo\n", encoding="utf-8")
        snap = {"board": {COL_ID: "Dev"}, "last_sync": None, "issues": [{
            "id": ISSUE_ID, "column": COL_ID, "status": "ok", "body_path": str(body),
            "body_mtime": str(body.stat().st_mtime), "created_at": "2026-08-01T10:00:00Z",
            "updated_at": "2026-08-01T10:00:00Z", "participation_intent": "origin",
        }]}
        (tmp_path / ".pipe" / "boards" / BOARD_ID / "snapshot.json").write_text(json.dumps(snap))

    def _config(self, **kw):
        config = _config(**kw)
        config["boards"] = {"platform": "github", BOARD_ID: {
            "name": "Entrega", "columns": {
                COL_ID: {"name": "Dev", "agent": "dev-sonnet", "change": {"advance": "fim"}},
                "fim": {"name": "Fim", "archive": True},
            }}}
        return config

    def test_reserva_vai_na_task(self, tmp_path):
        self._seed(tmp_path)
        config = self._config(circuit=CIRCUITO)
        _abrir_modelo("kiro-cli", "claude-sonnet-5", aicb.resolve_policy(config, "kiro-cli"))
        task = pipe.keep_task(BOARD_ID, config)
        assert task["agent_id"] == "dev-haiku"

    def test_sem_agente_a_issue_e_pulada_e_contada(self, tmp_path, monkeypatch):
        self._seed(tmp_path)
        monkeypatch.setattr(pipe, "_consumption_allows", lambda *a, **k: False)
        config = self._config(issue_breaker={"executions": 5, "window": 3600})
        assert pipe.keep_task(BOARD_ID, config) is None
        ctx = acb.load_state()["active_contexts"][f"{BOARD_ID}/{ISSUE_ID}"]
        assert len(ctx["occurrences"]) == 1


# ══════════════════════════════════════════════════════════════════════════════
# Prompt e sessão
# ══════════════════════════════════════════════════════════════════════════════

class TestPromptESessao:
    def test_build_prompt_usa_o_agente_efetivo(self, tmp_path):
        task = {**_task(tmp_path), "agent_id": "dev-outra"}
        prompt = build_prompt(_config(), task)
        assert prompt.startswith("Você é: Dev Outra.")

    def test_sessao_separada_por_plataforma(self):
        idx = SessionIndex()
        idx.set("42", "dev", "sessao-kiro", "kiro-cli")
        assert idx.get("42", "dev", "kiro-cli") == "sessao-kiro"
        assert idx.get("42", "dev", "outra") is None

    def test_sessao_antiga_vale_so_para_o_kiro_cli_e_migra(self, tmp_path):
        (tmp_path / ".pipe" / "sessions.json").write_text(json.dumps(
            {"42/dev": {"session_id": "antiga", "updated_at": "x"}}))
        idx = SessionIndex()
        assert idx.get("42", "dev", "kiro-cli") == "antiga"
        assert idx.get("42", "dev", "outra") is None
        idx.set("42", "dev", "nova", "kiro-cli")
        data = json.loads((tmp_path / ".pipe" / "sessions.json").read_text())
        assert "42/dev" not in data and data["kiro-cli/42/dev"]["session_id"] == "nova"
