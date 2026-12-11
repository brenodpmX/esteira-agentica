"""Extensão do contrato v1: eventos, incidentes e métricas novos."""

import json
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

pytest.importorskip("opentelemetry.sdk")

from src.core import execution, telemetry, telemetry_metrics  # noqa: E402
from src.core.execution import ExecutionResult  # noqa: E402
from tests._telemetria_helpers import (BOARD_ID, COL_ID, config_base,  # noqa: E402,F401
                                       escrever_issue, escrever_snapshot, instalar,
                                       isolamento, issue_snapshot, todos_os_valores)
from tests.test_telemetry_contract import _medicao, _run, _task  # noqa: E402


@pytest.fixture(autouse=True)
def _estado_limpo():
    telemetry_metrics.reset_estado()
    yield
    telemetry_metrics.reset_estado()


# ── Agente ──────────────────────────────────────────────────────────────────

def test_despacho_antes_da_execucao_com_identidade_do_agente(isolamento, tmp_path):
    import src.__main__ as m

    coletor = instalar(config_base())
    body = escrever_issue(tmp_path)
    vistos = {}

    def _dispatch(config, adapter, params, board_id, col_id):
        vistos["em_andamento"] = telemetry_metrics.MetricReaders(config).execucao_em_andamento()
        return ExecutionResult(classe=execution.SUCEDIDO)

    _run(m, config_base(), _task(body), _dispatch)
    despacho = coletor.eventos(telemetry.EV_DESPACHO)
    assert len(despacho) == 1
    ev = despacho[0]
    assert ev["gen_ai.agent.id"] == "dev" and ev["gen_ai.agent.name"] == "engineering"
    assert ev["esteira.board"] == BOARD_ID and ev["esteira.coluna"] == COL_ID
    assert ev["esteira.issue"] == "42"
    nomes = [r.log_record.attributes["event.name"] for r in coletor.registros()]
    assert nomes.index(telemetry.EV_DESPACHO) < nomes.index(telemetry.EV_EXECUCAO)
    # durante a execução o gauge mostra a execução em curso; depois volta a 0
    (valor, attrs), = vistos["em_andamento"]
    assert attrs["gen_ai.agent.id"] == "dev" and valor >= 0
    assert telemetry_metrics.MetricReaders(config_base()).execucao_em_andamento() == [(0.0, {})]
    # o despacho fica dentro do span do agente
    span = coletor.spans("invoke_agent")[0]
    registro = coletor.registros_de(telemetry.EV_DESPACHO)[0]
    assert registro.log_record.trace_id == span.context.trace_id


def test_retry_nova_tentativa_e_esgotado(isolamento):
    import src.__main__ as m
    from src.core.agent import AgentParams

    coletor = instalar(config_base())
    adapter = MagicMock()
    adapter.execute.return_value = ExecutionResult(
        classe=execution.DEFINITE_NOT_STARTED, causa="kiro-cli ausente", origem="spawn")
    params = AgentParams(platform="kiro-cli", agent_id="dev", agent_name="engineering",
                         model="m", issue_id="42", board_id=BOARD_ID, col_id=COL_ID,
                         prompt="p", work_dir=".")
    config = config_base(retry={"max_tentativas": 3, "backoff_inicial_seg": 0})
    with patch("src.core.agent_guard.AgentGuard"), patch.object(m, "SnapshotGuard"), \
         patch.object(m.time, "sleep"):
        resultado = m._dispatch_with_recovery(config, adapter, params, BOARD_ID, COL_ID)
    assert resultado.classe == execution.FALHA_PERSISTENTE
    eventos = coletor.eventos(telemetry.EV_RETRY)
    assert [e["esteira.retry.tipo"] for e in eventos] == [
        "nova_tentativa", "nova_tentativa", "esgotado"]
    assert [e["esteira.execucao.tentativas"] for e in eventos] == [1, 2, 3]
    assert all(e["esteira.retry.max_tentativas"] == 3 for e in eventos)
    assert eventos[0]["esteira.execucao.origem"] == "spawn"
    assert all("kiro-cli ausente" not in str(v) for e in eventos for v in e.values())


# ── Participação ────────────────────────────────────────────────────────────

def test_participacao_todos_os_tipos(isolamento):
    from src.core import participation as p
    from src.core import participation_reconcile as pr

    coletor = instalar(config_base())
    pr.event_classified("42", BOARD_ID, p.Classification(
        intent=p.PROPAGATED, evidence={"column": COL_ID, "archived": False}))
    pr.event_reconciled("42", "origem", BOARD_ID, "2026-11-01T00:00:00Z")
    pr.event_reconcile_failed("42", BOARD_ID, 2, "2026-11-01T01:00:00Z", "query")
    pr.event_removed_externally("42", BOARD_ID, "a", "b")
    p.emit_participacao("legado_migrado", migradas=3)
    eventos = coletor.eventos(telemetry.EV_PARTICIPACAO)
    tipos = [e["esteira.participacao.tipo"] for e in eventos]
    assert tipos == ["classificada", "reconciliada", "reconciliacao_falha",
                     "removida_externamente", "legado_migrado"]
    assert eventos[0]["esteira.participacao.intencao"] == p.PROPAGATED
    assert eventos[0]["esteira.participacao.evidencia.column"] == COL_ID
    assert eventos[1]["esteira.participacao.board_origem"] == "origem"
    assert eventos[2]["esteira.participacao.tentativa"] == 2
    assert eventos[2]["esteira.participacao.erro_tipo"] == "query"
    assert eventos[4]["esteira.participacao.migradas"] == 3


def test_participacao_rotulo_invalido_e_despacho_bloqueado(isolamento):
    from src.core import participation as p

    coletor = instalar(config_base())
    p.reset_dispatch_dedup()
    p.gate_block_event(BOARD_ID, COL_ID, {"id": "42", "participation_intent": None})
    eventos = coletor.eventos(telemetry.EV_PARTICIPACAO)
    assert eventos[-1]["esteira.participacao.tipo"] == "despacho_bloqueado"
    assert eventos[-1]["esteira.coluna"] == COL_ID
    assert eventos[-1]["esteira.participacao.intencao"] == "absent"
    p.authorized_boards([p.BOARD_INTENT_PREFIX + "fantasma"], config_base())
    ev = coletor.eventos(telemetry.EV_PARTICIPACAO)[-1]
    assert ev["esteira.participacao.tipo"] == "rotulo_invalido"
    assert ev["esteira.board"] == "fantasma"


# ── Sync ────────────────────────────────────────────────────────────────────

def _breaker_config():
    return {"boards": {"platform": "github"}, "sync": {"circuit_breaker": {
        "persistence": "memory",
        "issue": {"max_failures": 2, "block_duration": 10, "max_blocks": 5},
        "platform": {"max_blocked_issues": 1, "block_window": 600, "block_duration": 20},
        "half_open": {"success_threshold": 1},
    }}}


def test_sync_bloqueio_falha_issue_e_plataforma(isolamento):
    from src.core.sync_circuit_breaker import SyncCircuitBreaker

    coletor = instalar(config_base())
    breaker = SyncCircuitBreaker(_breaker_config(), clock=lambda: 1000.0)
    breaker.record_failure(BOARD_ID, "42", "erro")
    breaker.record_failure(BOARD_ID, "42", "erro")
    eventos = coletor.eventos(telemetry.EV_SYNC_BLOQUEIO)
    tipos = [e["esteira.sync.bloqueio.tipo"] for e in eventos]
    assert tipos == ["falha", "falha", "issue_bloqueada", "plataforma_bloqueada"]
    assert eventos[1]["esteira.sync.bloqueio.falhas_consecutivas"] == 2
    issue = eventos[2]
    assert issue["esteira.issue"] == "42" and issue["esteira.sync.bloqueio.duracao_s"] == 10
    assert issue["esteira.sync.bloqueio.bloqueado_ate"].startswith("1970-01-01T00:16:50")
    plat = eventos[3]
    assert plat["esteira.sync.bloqueio.issues_bloqueadas"] == 1
    assert "esteira.issue" not in plat


def test_sync_arquivo_sincronizado_recusado_e_falha(isolamento, tmp_path):
    from src.core import file_sync
    from src.core.board import Issue

    coletor = instalar(config_base())
    board = MagicMock()
    board.download_attachment.side_effect = [b"png", RuntimeError("rede")]
    refs = [file_sync.FileRef("https://h/u/SEGREDO-a.png", "SEGREDO-a.png"),
            file_sync.FileRef("https://h/u/SEGREDO-b.exe", "SEGREDO-b.exe"),
            file_sync.FileRef("https://h/u/SEGREDO-c.png", "SEGREDO-c.png")]
    body = escrever_issue(tmp_path)
    config = config_base()
    config["boards"][BOARD_ID]["file-sync"] = {"allowed-types": ["png"], "on-reject": "silent"}
    with patch.object(file_sync, "extract_file_refs", return_value=refs):
        file_sync.sync_issue_files(BOARD_ID, Issue(id="42", title="t", body="b", column=COL_ID), [],
                                   body, board, config)
    eventos = coletor.eventos(telemetry.EV_SYNC_ARQUIVO)
    assert [e["esteira.arquivo.resultado"] for e in eventos] == [
        "sincronizado", "recusado", "falha"]
    assert eventos[1]["esteira.arquivo.motivo"] == "tipo_nao_permitido"
    assert eventos[1]["esteira.arquivo.extensao"] == "exe"
    assert eventos[2]["error.type"] == "RuntimeError"
    assert [v for v in todos_os_valores(coletor) if "SEGREDO" in v] == []


def test_sync_retirada_coluna(isolamento):
    from src.core import column_withdrawal as cw

    coletor = instalar(config_base())
    cw._emit(cw.WithdrawalAttempt(board=BOARD_ID, source="antiga", destination="nova",
                                  initial_count=3, moved_count=2, remaining_count=1,
                                  result=cw.RESULT_INTERRUPTED,
                                  reason=cw.REASON_SEM_PROGRESSO))
    ev, = coletor.eventos(telemetry.EV_SYNC_RETIRADA_COLUNA)
    assert ev["esteira.coluna.de"] == "antiga" and ev["esteira.coluna.para"] == "nova"
    assert (ev["esteira.retirada.inicial"], ev["esteira.retirada.movidas"],
            ev["esteira.retirada.restantes"]) == (3, 2, 1)
    assert ev["esteira.retirada.resultado"] == "interrupted"
    assert ev["esteira.retirada.motivo"] == "sem_progresso"


# ── Registro e pipe ─────────────────────────────────────────────────────────

def test_registro_expurgo(isolamento):
    from src.core import execution_record as er

    coletor = instalar(config_base())
    agora = time.time()
    er.save_store({"version": er.STORE_VERSION,
                   "records": [{"id": "a", "inicio": agora - 10 * 86400},
                               {"id": "b", "inicio": agora}]})
    removidos = er.purge_expired(5, now=agora)
    assert removidos == 1
    ev, = coletor.eventos(telemetry.EV_REGISTRO_EXPURGO)
    assert ev["esteira.registro.removidos"] == 1
    assert ev["esteira.registro.mantidos"] == 1
    assert ev["esteira.registro.retencao_dias"] == 5


def test_config_retrato_sem_conteudo(isolamento):
    import src.__main__ as m

    coletor = instalar(config_base())
    config = config_base(retry={"max_tentativas": 4})
    config["git"]["repo"] = {"main": "https://u:TOKEN-XYZ@github.com/acme/x.git"}
    m.emit_config(config)
    ev, = coletor.eventos(telemetry.EV_PIPE_CONFIG)
    assert list(ev["esteira.config.boards"]) == [BOARD_ID]
    assert ev["esteira.config.boards.total"] == 1
    assert ev["esteira.config.colunas.total"] == 3
    assert ev["esteira.config.colunas.com_agente"] == 1
    assert ev["esteira.config.agentes.total"] == 1
    assert ev["esteira.config.retry.max_tentativas"] == 4
    assert len(ev["esteira.config.hash"]) == 16
    m.emit_config(config_base())
    outro = coletor.eventos(telemetry.EV_PIPE_CONFIG)[1]
    assert outro["esteira.config.hash"] != ev["esteira.config.hash"]
    assert [v for v in todos_os_valores(coletor) if "TOKEN-XYZ" in v or "Execute" in v] == []


def test_preflight_por_credencial(isolamento):
    from src.core import preflight

    coletor = instalar(config_base())
    with patch.object(preflight, "_check_ssh", return_value=(True, "id SECRETO")), \
         patch.object(preflight, "_check_gh", return_value=(False, "x")), \
         patch.object(preflight, "_check_kiro", return_value=(True, "z")):
        with pytest.raises(SystemExit):
            preflight.preflight()
    eventos = coletor.eventos(telemetry.EV_PIPE_PREFLIGHT)
    assert {e["esteira.preflight.credencial"]: e["esteira.preflight.ok"] for e in eventos} == {
        "ssh": True, "gh": False, "kiro": True}
    assert [v for v in todos_os_valores(coletor) if "SECRETO" in v] == []


def test_ciclo_traz_board_desfecho_e_fases(isolamento):
    import src.__main__ as m

    coletor = instalar(config_base())
    config = config_base()
    calls = {"n": 0}

    def _keep(board_id, cfg):
        calls["n"] += 1
        if calls["n"] == 1:
            return {"issue": {"id": "42"}}
        if calls["n"] == 2:
            return None
        raise KeyboardInterrupt

    with patch.object(m, "check_config", return_value=config), \
         patch.object(m, "setup_telemetry"), \
         patch.object(m, "InstanceLock"), patch.object(m, "startup"), \
         patch.dict(m.ADAPTERS, {"github": MagicMock()}), patch.object(m, "Board"), \
         patch("src.core.agent_circuit_break.check_label_capability"), \
         patch.object(m, "board_startup_sync"), \
         patch.object(m, "detect_local_all", return_value=False), \
         patch.object(m, "sync_remote_board", return_value=False), \
         patch.object(m, "process_queue", return_value=[]), \
         patch.object(m, "keep_task", side_effect=_keep), \
         patch.object(m, "call_agent"), \
         patch.object(m, "sleep_time", return_value=60), \
         patch.object(m, "shutdown_telemetry"), \
         patch("signal.signal"), patch("builtins.print"):
        m.main()
    ciclos = coletor.eventos(telemetry.EV_PIPE_CICLO)
    assert [c["esteira.ciclo.desfecho"] for c in ciclos] == [
        "tarefa", "sem_tarefa", "encerramento"]
    assert all(c["esteira.board"] == BOARD_ID for c in ciclos)
    assert "esteira.ciclo.tarefa_s" in ciclos[0] and "esteira.ciclo.tarefa_s" not in ciclos[1]
    assert all(c["esteira.ciclo.mudancas_locais"] is False for c in ciclos)
    assert all(c["esteira.ciclo.descoberta_s"] >= 0 for c in ciclos)
    leitores = telemetry_metrics.MetricReaders(config)
    (idade, _), = leitores.ultimo_ciclo_idade()
    assert idade >= 0


def test_ciclo_com_erro_leva_tipo_do_erro(isolamento):
    import src.__main__ as m

    coletor = instalar(config_base())
    m.emit_cycle(time.monotonic(), False, 0, {"desfecho": "erro", "error.type": "ValueError"})
    ev, = coletor.eventos(telemetry.EV_PIPE_CICLO)
    assert ev["esteira.ciclo.desfecho"] == "erro" and ev["error.type"] == "ValueError"


# ── Incidentes novos ────────────────────────────────────────────────────────

def _tipos(coletor):
    return [e["esteira.incidente.tipo"] for e in coletor.eventos(telemetry.EV_PIPE_INCIDENTE)]


def test_incidente_consumo_estado_recuperado(isolamento):
    from src.core import consumption_limit as cl

    coletor = instalar(config_base())
    Path(cl.STATE_FILE).parent.mkdir(parents=True, exist_ok=True)
    Path(cl.STATE_FILE).write_text("{corrompido", encoding="utf-8")
    cl.load_state()
    assert _tipos(coletor) == ["consumo_estado_recuperado"]


def test_incidente_fuso_invalido_sai_uma_vez(isolamento):
    from src.core import consumption_limit as cl

    coletor = instalar(config_base())
    cl._TZ_INCIDENTE_EMITIDO.clear()
    for _ in range(3):
        cl.resolve_tz("Fuso/Inexistente", "kiro-cli")
    assert _tipos(coletor) == ["consumo_fuso_invalido"]


def test_incidente_sync_breaker_estado_reiniciado(isolamento):
    from src.core import sync_circuit_breaker as scb

    coletor = instalar(config_base())
    Path(scb.STATE_FILE).parent.mkdir(parents=True, exist_ok=True)
    Path(scb.STATE_FILE).write_text("{x", encoding="utf-8")
    config = {"boards": {"platform": "github"},
              "sync": {"circuit_breaker": {"persistence": "file"}}}
    scb.SyncCircuitBreaker(config).issue_blocked(BOARD_ID, "42")
    assert "sync_breaker_estado_reiniciado" in _tipos(coletor)


def test_incidentes_novos_pertencem_ao_contrato():
    assert set(telemetry.INCIDENTES_EXTENSAO) <= set(telemetry.INCIDENTES)
    assert not set(telemetry.INCIDENTES_EXTENSAO) & set(telemetry.INCIDENTES_V1)


# ── Métricas novas ──────────────────────────────────────────────────────────

def test_rate_limit_lido_dos_headers_do_github(isolamento):
    from src.adapters.github_board import GitHubBoardAdapter

    adapter = GitHubBoardAdapter()
    reset = int(time.time()) + 120
    adapter._log_rate_limit_headers({"x-ratelimit-remaining": "4321",
                                     "x-ratelimit-limit": "5000",
                                     "x-ratelimit-reset": str(reset),
                                     "x-ratelimit-resource": "graphql"})
    coletor = instalar(config_base())
    telemetry_metrics.register(config_base(), adapter)
    metricas = coletor.metricas()
    attrs = {"esteira.board.plataforma": "github", "esteira.board.rate_limit.recurso": "graphql"}
    assert metricas["esteira.board.rate_limit.restante"] == [(4321, attrs)]
    assert metricas["esteira.board.rate_limit.limite"] == [(5000, attrs)]
    (falta, a), = metricas["esteira.board.rate_limit.reset_s"]
    assert a == attrs and 0 < falta <= 120


def test_issues_por_board_coluna_e_estado(isolamento):
    escrever_snapshot(BOARD_ID, [
        issue_snapshot("1"), issue_snapshot("2", labels=["need_human"]),
        issue_snapshot("3", col_id="backlog"),
        issue_snapshot("4", state="closed"), issue_snapshot("5", archived=True)])
    coletor = instalar(config_base())
    telemetry_metrics.register(config_base())
    metricas = coletor.metricas()
    contagem = {(a["esteira.coluna"], a["esteira.issue.estado"]): v
                for v, a in metricas["esteira.board.issues"]}
    assert contagem == {(COL_ID, "aberta"): 2, ("backlog", "aberta"): 1,
                        (COL_ID, "fechada"): 1, (COL_ID, "arquivada"): 1}
    need = {a["esteira.coluna"]: v for v, a in metricas["esteira.board.issues.need_human"]}
    assert need == {COL_ID: 1, "backlog": 0}
    valores = [str(v) for pts in metricas.values() for _, a in pts for v in a.values()]
    assert "1" not in valores and "2" not in valores


def test_metricas_do_processo(isolamento):
    coletor = instalar(config_base())
    telemetry_metrics.register(config_base())
    metricas = coletor.metricas()
    modos = {a["cpu.mode"] for _, a in metricas["process.cpu.time"]}
    assert modos == {"user", "system"}
    (rss, _), = metricas["process.memory.usage"]
    assert rss > 0
    (threads, _), = metricas["process.thread.count"]
    assert threads >= 1
    (uptime, _), = metricas["esteira.pipe.uptime"]
    assert uptime >= 0
    assert metricas["esteira.agente.execucao.em_andamento"] == [(0.0, {})]
    assert "esteira.pipe.ultimo_ciclo.idade" not in metricas


def test_snapshot_corrompido_nao_quebra_metricas(isolamento):
    board_dir = Path(".pipe/boards") / BOARD_ID
    board_dir.mkdir(parents=True, exist_ok=True)
    (board_dir / "snapshot.json").write_text("{x", encoding="utf-8")
    coletor = instalar(config_base())
    telemetry_metrics.register(config_base())
    assert "esteira.board.issues" not in coletor.metricas()
    json.dumps(coletor.metricas(), default=str)
