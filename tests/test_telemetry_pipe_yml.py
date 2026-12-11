"""Seção `telemetria` do pipe.yml: validação, precedência e envio real."""

import http.server
import threading
import time
from unittest.mock import patch

import pytest

from src.core import telemetry
from src.core.config import ConfigError
from src.core.telemetry_config import resolve, validate_telemetria
from tests._telemetria_helpers import config_base, isolamento  # noqa: F401


def _cfg(**telemetria):
    return config_base(telemetria=telemetria)


# ── Validação ────────────────────────────────────────────────────────────────

def test_secao_ausente_e_valida():
    validate_telemetria(config_base())


def test_secao_completa_e_valida():
    validate_telemetria(_cfg(
        ativa=True, servidor="coletor.interno", porta=4317, protocolo="grpc", tls=True,
        intervalo_metricas_seg=30, pipe={"id": "pipe-a", "nome": "Pipe A"},
        ambiente="producao", titulo_issue=False, metricas=True, traces=False,
        eventos={"agente": True, "board": False}))


def test_desligada_dispensa_servidor_e_porta():
    validate_telemetria(_cfg(ativa=False))


@pytest.mark.parametrize("bloco, chave", [
    ({"porta": 4318}, "telemetria.servidor"),
    ({"servidor": "coletor"}, "telemetria.porta"),
    ({"servidor": "coletor", "porta": 0}, "telemetria.porta"),
    ({"servidor": "coletor", "porta": 70000}, "telemetria.porta"),
    ({"servidor": "coletor", "porta": "4318"}, "telemetria.porta"),
    ({"servidor": "coletor", "porta": True}, "telemetria.porta"),
    ({"servidor": "http://coletor", "porta": 4318}, "telemetria.servidor"),
    ({"servidor": "coletor:4318", "porta": 4318}, "telemetria.servidor"),
    ({"servidor": "coletor/v1", "porta": 4318}, "telemetria.servidor"),
    ({"servidor": "", "porta": 4318}, "telemetria.servidor"),
    ({"servidor": "coletor", "porta": 4318, "protocolo": "http/json"},
     "telemetria.protocolo"),
    ({"servidor": "coletor", "porta": 4318, "tls": "sim"}, "telemetria.tls"),
    ({"servidor": "coletor", "porta": 4318, "ativa": "true"}, "telemetria.ativa"),
    ({"servidor": "coletor", "porta": 4318, "intervalo_metricas_seg": 0},
     "telemetria.intervalo_metricas_seg"),
    ({"servidor": "coletor", "porta": 4318, "pipe": {"apelido": "x"}},
     "telemetria.pipe.apelido"),
    ({"servidor": "coletor", "porta": 4318, "pipe": {"id": "a,b"}}, "telemetria.pipe.id"),
    ({"servidor": "coletor", "porta": 4318, "ambiente": ""}, "telemetria.ambiente"),
    ({"servidor": "coletor", "porta": 4318, "eventos": {"git": True}},
     "telemetria.eventos.git"),
    ({"servidor": "coletor", "porta": 4318, "eventos": {"sync": "nao"}},
     "telemetria.eventos.sync"),
    ({"servidor": "coletor", "porta": 4318, "endpoint": "x"}, "telemetria.endpoint"),
])
def test_valor_invalido_cita_a_chave(bloco, chave):
    with pytest.raises(ConfigError) as exc:
        validate_telemetria(_cfg(**bloco))
    assert str(exc.value).startswith(chave)


def test_secao_nao_mapa():
    with pytest.raises(ConfigError, match="^telemetria:"):
        validate_telemetria(config_base(telemetria="ligada"))


def test_ipv4_e_ipv6_aceitos():
    validate_telemetria(_cfg(servidor="10.0.0.5", porta=4318))
    validate_telemetria(_cfg(servidor="::1", porta=4318))


def test_check_config_valida_a_secao(tmp_path, monkeypatch):
    import yaml

    from src.core import config as config_mod

    key = tmp_path / "id_key"
    key.write_text("x")
    monkeypatch.setenv("PIPE_SSH_KEY_FILE", str(key))
    monkeypatch.chdir(tmp_path)
    exemplo = config_mod.Path(__file__).resolve().parents[1] / "exemplos" / "minimalista"
    base = yaml.safe_load((exemplo / "pipe.yml").read_text(encoding="utf-8"))
    ctx = tmp_path / "contexts" / "kiro-cli"
    ctx.mkdir(parents=True)
    (ctx / "dev.md").write_text("contexto", encoding="utf-8")
    base["telemetria"] = {"servidor": "coletor", "porta": 99999}
    (tmp_path / "pipe.yml").write_text(yaml.safe_dump(base), encoding="utf-8")
    with pytest.raises(ConfigError, match="^telemetria.porta"):
        config_mod.check_config()
    base["telemetria"]["porta"] = 4318
    (tmp_path / "pipe.yml").write_text(yaml.safe_dump(base), encoding="utf-8")
    assert config_mod.check_config()["telemetria"]["porta"] == 4318


# ── Resolução e precedência ─────────────────────────────────────────────────

def test_sem_secao_usa_o_ambiente():
    env = resolve(config_base(), {"OTEL_EXPORTER_OTLP_ENDPOINT": "http://env:4318"})
    assert env["OTEL_EXPORTER_OTLP_ENDPOINT"] == "http://env:4318"


def test_servidor_e_porta_montam_o_endpoint():
    env = resolve(_cfg(servidor="coletor", porta=4318), {})
    assert env["OTEL_EXPORTER_OTLP_ENDPOINT"] == "http://coletor:4318"
    assert resolve(_cfg(servidor="coletor", porta=443, tls=True), {})[
        "OTEL_EXPORTER_OTLP_ENDPOINT"] == "https://coletor:443"
    assert resolve(_cfg(servidor="::1", porta=4318), {})[
        "OTEL_EXPORTER_OTLP_ENDPOINT"] == "http://[::1]:4318"


def test_pipe_yml_vence_a_variavel_de_ambiente():
    ambiente = {"OTEL_EXPORTER_OTLP_ENDPOINT": "http://env:1",
                "OTEL_EXPORTER_OTLP_PROTOCOL": "http/protobuf",
                "OTEL_METRIC_EXPORT_INTERVAL": "1000", "PIPE_ENVIRONMENT": "dev",
                "ESTEIRA_TELEMETRIA_TITULO": "true"}
    env = resolve(_cfg(servidor="coletor", porta=4317, protocolo="grpc",
                       intervalo_metricas_seg=15, ambiente="producao",
                       titulo_issue=False), ambiente)
    assert env["OTEL_EXPORTER_OTLP_ENDPOINT"] == "http://coletor:4317"
    assert env["OTEL_EXPORTER_OTLP_PROTOCOL"] == "grpc"
    assert env["OTEL_METRIC_EXPORT_INTERVAL"] == "15000"
    assert env["PIPE_ENVIRONMENT"] == "producao"
    assert env["ESTEIRA_TELEMETRIA_TITULO"] == "false"


def test_chave_ausente_cai_no_ambiente():
    env = resolve(_cfg(servidor="coletor", porta=4318),
                  {"OTEL_EXPORTER_OTLP_PROTOCOL": "grpc", "PIPE_ENVIRONMENT": "hml"})
    assert env["OTEL_EXPORTER_OTLP_PROTOCOL"] == "grpc"
    assert env["PIPE_ENVIRONMENT"] == "hml"


def test_identidade_da_pipe_preserva_outros_atributos():
    env = resolve(_cfg(servidor="c", porta=1, pipe={"id": "pipe-a", "nome": "Pipe Produção"}),
                  {"OTEL_RESOURCE_ATTRIBUTES": "team=x,service.instance.id=velho"})
    attrs = telemetry.parse_resource_attributes(env["OTEL_RESOURCE_ATTRIBUTES"])
    assert attrs == {"team": "x", "service.instance.id": "pipe-a",
                     "esteira.pipe.nome": "Pipe Produção"}
    resource = telemetry.resource_attributes(config_base(), env)
    assert resource["service.instance.id"] == "pipe-a"
    assert resource["esteira.pipe.nome"] == "Pipe Produção"


def test_ativa_false_desliga_mesmo_com_endpoint_no_ambiente(isolamento):
    from src.adapters import otel_telemetry

    env = resolve(_cfg(ativa=False), {"OTEL_EXPORTER_OTLP_ENDPOINT": "http://env:4318"})
    assert otel_telemetry.build(config_base(), env) is None


def test_otel_sdk_disabled_sempre_desliga(isolamento):
    from src.adapters import otel_telemetry

    env = resolve(_cfg(servidor="coletor", porta=4318), {"OTEL_SDK_DISABLED": "true"})
    assert otel_telemetry.build(config_base(), env) is None


# ── Exportadores ────────────────────────────────────────────────────────────

def test_exportadores_http_usam_servidor_e_porta(isolamento):
    pytest.importorskip("opentelemetry.exporter.otlp")
    from src.adapters import otel_telemetry

    env = resolve(_cfg(servidor="coletor", porta=4318), {})
    spans, logs, metrics = otel_telemetry._otlp_exporters("http/protobuf", env)
    assert spans._endpoint == "http://coletor:4318/v1/traces"
    assert logs._endpoint == "http://coletor:4318/v1/logs"
    assert metrics._endpoint == "http://coletor:4318/v1/metrics"


def test_exportador_http_preserva_caminho_e_query_do_ambiente(isolamento):
    pytest.importorskip("opentelemetry.exporter.otlp")
    from src.adapters import otel_telemetry

    env = {"OTEL_EXPORTER_OTLP_ENDPOINT": "https://h:4318/otlp?k=v"}
    spans, _, _ = otel_telemetry._otlp_exporters("http/protobuf", env)
    assert spans._endpoint == "https://h:4318/otlp/v1/traces?k=v"


@pytest.mark.parametrize("tls, inseguro", [(False, True), (True, False)])
def test_exportadores_grpc_usam_servidor_porta_e_tls(isolamento, tls, inseguro):
    pytest.importorskip("opentelemetry.exporter.otlp")
    from src.adapters import otel_telemetry

    env = resolve(_cfg(servidor="coletor", porta=4317, protocolo="grpc", tls=tls), {})
    for exporter in otel_telemetry._otlp_exporters("grpc", env):
        assert exporter._endpoint == "coletor:4317"
        assert exporter._insecure is inseguro
        exporter.shutdown()


def test_metricas_false_nao_cria_leitor(isolamento):
    pytest.importorskip("opentelemetry.exporter.otlp")
    from src.adapters import otel_telemetry

    env = resolve(_cfg(servidor="127.0.0.1", porta=1, metricas=False), {})
    with patch.object(otel_telemetry, "OtelTelemetry") as fake:
        otel_telemetry.build(config_base(), env)
    assert fake.call_args.kwargs["metric_readers"] == []


# ── Filtros por família, traces e métricas ──────────────────────────────────

def _instalar_com(bloco):
    from tests._telemetria_helpers import instalar

    coletor = instalar(config_base())
    env = resolve(_cfg(servidor="c", porta=1, **bloco), {})
    telemetry.configure(coletor.port, board_platform="github", environ=env)
    return coletor


def test_familia_desligada_nao_envia(isolamento):
    coletor = _instalar_com({"eventos": {"sync": False}})
    telemetry.emit(telemetry.EV_SYNC_ITEM, {"a": 1})
    telemetry.emit(telemetry.EV_SYNC_BLOQUEIO, {"a": 1})
    telemetry.emit(telemetry.EV_PIPE_CICLO, {"a": 1})
    assert coletor.nomes_eventos() == {telemetry.EV_PIPE_CICLO}


def test_familia_pipe_desligada_corta_incidentes(isolamento):
    coletor = _instalar_com({"eventos": {"pipe": False}})
    telemetry.incidente("preflight_falha")
    assert coletor.eventos() == []


def test_traces_false_nao_gera_span(isolamento):
    coletor = _instalar_com({"traces": False})
    with telemetry.span("x", {"a": 1}):
        telemetry.emit(telemetry.EV_PIPE_CICLO, {})
    assert coletor.spans() == []
    assert coletor.eventos(telemetry.EV_PIPE_CICLO)


def test_metricas_false_nao_registra_gauge(isolamento):
    coletor = _instalar_com({"metricas": False})
    telemetry.register_gauge("esteira.x", "1", "", lambda: [(1, {})])
    assert "esteira.x" not in coletor.metricas()


def test_titulo_issue_vem_do_pipe_yml(isolamento, monkeypatch):
    monkeypatch.setenv("ESTEIRA_TELEMETRIA_TITULO", "false")
    _instalar_com({"titulo_issue": True})
    assert telemetry.titulo_habilitado() is True
    _instalar_com({"titulo_issue": False})
    assert telemetry.titulo_habilitado() is False


# ── Envio real para o servidor/porta do pipe.yml ────────────────────────────

class _Coletor(http.server.BaseHTTPRequestHandler):
    recebidos: list = []

    def do_POST(self):
        tamanho = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(tamanho)
        _Coletor.recebidos.append(self.path)
        self.send_response(200)
        self.send_header("Content-Type", "application/x-protobuf")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args):
        return


def test_envio_real_para_servidor_e_porta_do_pipe_yml(isolamento):
    pytest.importorskip("opentelemetry.exporter.otlp")
    import src.__main__ as m

    _Coletor.recebidos = []
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Coletor)
    porta = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        config = _cfg(servidor="127.0.0.1", porta=porta, pipe={"id": "pipe-e2e"})
        with patch.object(m, "emit_config"):
            m.setup_telemetry(config)
        assert telemetry.enabled() is True
        with telemetry.span("x"):
            telemetry.emit(telemetry.EV_PIPE_CICLO, {"esteira.ciclo.duracao_s": 1.0})
        telemetry.current().force_flush(2000)
        limite = time.time() + 5
        while time.time() < limite and not {"/v1/logs", "/v1/traces"} <= set(
                _Coletor.recebidos):
            time.sleep(0.05)
        assert {"/v1/logs", "/v1/traces"} <= set(_Coletor.recebidos)
    finally:
        port = telemetry.current()
        telemetry.configure(None)
        port.shutdown(1.0)
        server.shutdown()
        server.server_close()
