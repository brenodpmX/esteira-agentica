# Runbook — Telemetria OpenTelemetry (OTLP)

Guia do operador para ligar a telemetria da esteira e levá-la a uma ferramenta
de dashboard compatível com OpenTelemetry (Grafana, Datadog, Elastic, New Relic,
OpenObserve e outras). A esteira publica eventos crus, métricas de estado e
traces no padrão **OTLP**. Dashboard, coletor e armazenamento ficam fora da
esteira: ela envia o que tem e quem consome se adapta.

## Princípio: monitorar é secundário

- **Perda de telemetria é aceitável; atraso no processamento das tasks não é.**
- Os sinais ficam numa fila **só em memória** (até 2048 itens por sinal). Com a
  fila cheia, o excedente é descartado. Não há arquivo de reserva nem reenvio.
- Cada exportação tem teto de **2 s**, roda em segundo plano e é agendada a cada
  **5 s** (métricas: a cada 60 s, ou `OTEL_METRIC_EXPORT_INTERVAL` em ms).
- Nenhum erro da telemetria chega ao processamento. Coletor fora do ar gera no
  máximo **um aviso no log a cada 10 minutos** (`event=telemetria_export_falha`).
- No encerramento (SIGTERM), a esteira tenta enviar o que está na fila por no
  máximo **2 s** e encerra.

## Ligar e desligar

O jeito principal é a seção `telemetria` do `pipe.yml`. Servidor, porta e o resto
dos parâmetros ficam junto da configuração da esteira:

```yaml
telemetria:
  servidor: esteira-otlp     # host ou IP do coletor, sem protocolo nem porta
  porta: 4318                # 4318 para http/protobuf, 4317 para grpc
  protocolo: http/protobuf   # opcional; http/protobuf (padrão) ou grpc
  tls: false                 # opcional; true usa https / gRPC seguro
  intervalo_metricas_seg: 60 # opcional; padrão 60
  pipe:                      # opcional; identidade da pipe nos painéis
    id: minha-pipe           # service.instance.id
    nome: Minha pipe         # esteira.pipe.nome
  ambiente: producao         # opcional; deployment.environment.name
  titulo_issue: false        # opcional; inclui esteira.issue.titulo
  metricas: true             # opcional; false não envia nenhuma métrica
  traces: true               # opcional; false não envia nenhum span
  eventos:                   # opcional; família → true/false (padrão: todas ligadas)
    agente: true
    consumo: true
    sync: true
    board: true
    issue: true
    pipe: true
    participacao: true
    registro: true
```

Com a seção presente, `servidor` e `porta` são obrigatórios. `ativa: false`
desliga a telemetria sem apagar a seção. Valor inválido encerra a esteira no
startup com a chave no início da mensagem (ex.: `telemetria.porta: deve ser
inteiro entre 1 e 65535`). A referência de cada chave está em
`doc/configuracao/referencia.md`.

A família de um evento é o segundo segmento do nome: `esteira.sync.item` é da
família `sync`, `esteira.pipe.incidente` é da família `pipe`.

### Precedência

1. Chave presente no `pipe.yml` vence a variável de ambiente equivalente.
2. Chave ausente no `pipe.yml` cai na variável de ambiente.
3. `OTEL_SDK_DISABLED=true` desliga tudo, sempre (chave de emergência).
4. Cabeçalhos do exportador (autenticação do coletor) ficam só em
   `OTEL_EXPORTER_OTLP_HEADERS`. Segredo não vai para o `pipe.yml`.

### Variáveis de ambiente

Continuam valendo, para quem não usa a seção ou para as chaves que ela não
declara.

| Variável | Chave equivalente no `pipe.yml` | Efeito |
|---|---|---|
| `OTEL_EXPORTER_OTLP_ENDPOINT` | `servidor` + `porta` + `tls` | Liga a telemetria. Exemplo: `http://esteira-otlp:4318` |
| `OTEL_EXPORTER_OTLP_PROTOCOL` | `protocolo` | `http/protobuf` (padrão, porta `4318`) ou `grpc` (porta `4317`) |
| `OTEL_SDK_DISABLED=true` | `ativa: false` | Desliga a telemetria mesmo com o endpoint definido |
| `OTEL_EXPORTER_OTLP_HEADERS` | (nenhuma) | Cabeçalhos do exportador (ex.: autenticação do coletor). Nunca são registrados no log |
| `OTEL_RESOURCE_ATTRIBUTES` | `pipe.id`, `pipe.nome` | Atributos extras de recurso; aceita `service.instance.id` e `esteira.pipe.nome` |
| `OTEL_METRIC_EXPORT_INTERVAL` | `intervalo_metricas_seg` | Intervalo de exportação das métricas, em ms (padrão 60000) |
| `PIPE_ENVIRONMENT` | `ambiente` | Vira `deployment.environment.name` |
| `ESTEIRA_TELEMETRIA_TITULO=true` | `titulo_issue: true` | Inclui o título da issue (`esteira.issue.titulo`). Sem ela, o título nunca sai |

Sem endpoint (ou com `OTEL_SDK_DISABLED=true`) a telemetria é no-op: nenhuma
conexão é aberta, o SDK de exportação nem é carregado e a saída de terminal é a
mesma de antes.

Com a telemetria ligada, o startup registra uma linha `[Telemetria]` com
`service.instance.id`, `esteira.pipe.nome`, o endpoint, o protocolo e as
famílias desligadas, se houver. O endpoint aparece sem usuário, senha e query
string.

## Rede do coletor (`compose.telemetria.yml`)

O coletor roda fora da esteira, numa rede Docker externa chamada
`esteira-telemetria`, onde ele responde pelo nome `esteira-otlp`. O serviço
`pipe` compartilha a rede do serviço `dind`, então é o `dind` que entra na rede
do coletor:

```bash
docker network create esteira-telemetria   # uma vez, pelo dono do coletor
docker compose -f docker-compose.yml -f compose.telemetria.yml up -d
```

O compose base continua funcionando sem o override e sem a rede.

Para conferir o que chega, um OTel Collector com o exportador `debug` na mesma
rede, com alias `esteira-otlp`, mostra cada evento, métrica e span recebido.

## Contrato de telemetria v1

Todo sinal leva os atributos de recurso abaixo.

| Atributo | Valor |
|---|---|
| `service.name` | `esteira-agentica` |
| `service.version` | versão da esteira |
| `service.instance.id` | `OTEL_RESOURCE_ATTRIBUTES`; padrão: URL do repositório de trabalho, sem credencial |
| `esteira.pipe.nome` | `OTEL_RESOURCE_ATTRIBUTES`; padrão: nome do repositório |
| `deployment.environment.name` | `PIPE_ENVIRONMENT`; **ausente** quando a variável não existe (OTel não aceita atributo nulo, então "nulo" é representado pela ausência) |
| `esteira.contrato` | `1` (texto) |

Duas pipes ligadas ao mesmo coletor se distinguem por `service.instance.id`.

### Eventos

Cada evento é um log record OTel com `event.name` (no campo de evento e também
como atributo). Os atributos de contexto são `esteira.board.plataforma`,
`esteira.board`, `esteira.coluna`, `esteira.issue` e `esteira.issue.pai`.

| `event.name` | Quando |
|---|---|
| `esteira.agente.execucao` | fim de toda execução de agente, qualquer desfecho |
| `esteira.agente.admissao_negada` | execução não despachada (`cooldown`, `limite_consumo`, `circuit_break`, `composicao_recusada`, `agente_indisponivel`) |
| `esteira.agente.circuit_break` | mudança do circuito da issue (`esteira.circuit_break.passo` = `aberto`, `reaberto` ou `fechado`), com `esteira.circuit_break.duracao_s` quando abre |
| `esteira.consumo.limite` | `bloqueio`, `retomada`, `unidade_divergente`, `virada_periodo` (`esteira.consumo.tipo`) |
| `esteira.sync.item` | fim do processamento de cada item da fila (`aplicado`, `reenfileirado`, `dead_letter`) |
| `esteira.board.api` | cada chamada ao provider do board (`ok`, `erro`, `rate_limit`) |
| `esteira.board.throttle` | mudança do throttle (`aumento`, `cooldown`) |
| `esteira.board.penalty` | ativação e desativação do penalty |
| `esteira.sync.circuit_breaker` | transição de estado do breaker (escopo `plataforma` ou `issue`) |
| `esteira.sync.escalacao` | escalação de erro de sync ao agente |
| `esteira.issue.upsert` | sync aplicado (`origem=incremental`) e snapshot completo diário (`origem=full_sync`) |
| `esteira.issue.transicao` | issue mudou de coluna (`esteira.coluna.de`, `esteira.coluna.para`) |
| `esteira.pipe.ciclo` | fim de cada volta do loop |
| `esteira.pipe.ciclo_vida` | `startup` e `shutdown`, com `vcs.ref.head.revision` |
| `esteira.pipe.incidente` | fatos anormais (`esteira.incidente.tipo`) |
| `esteira.agente.despacho` | início de cada execução de agente, antes do trabalho; mesmos atributos de identidade de `esteira.agente.execucao` e `esteira.participacao.intencao` |
| `esteira.agente.retry` | retry inline de não-inicialização (`esteira.retry.tipo` = `nova_tentativa` ou `esgotado`), com `esteira.execucao.tentativas`, `esteira.retry.max_tentativas`, `esteira.retry.backoff_s` e `esteira.execucao.origem` |
| `esteira.sync.bloqueio` | proteção do sync por issue e plataforma (`esteira.sync.bloqueio.tipo` = `falha`, `issue_bloqueada`, `plataforma_bloqueada` ou `fatal`) |
| `esteira.sync.arquivo` | cada arquivo do corpo ou dos comentários (`esteira.arquivo.resultado` = `sincronizado`, `recusado` ou `falha`), com motivo, extensão e política |
| `esteira.sync.retirada_coluna` | cada tentativa de retirada de coluna (`esteira.coluna.de`, `.para`, `esteira.retirada.resultado`, `.motivo`, `.inicial`, `.movidas`, `.restantes`) |
| `esteira.participacao.evento` | participação da issue nos quadros (`esteira.participacao.tipo` = `classificada`, `reconciliada`, `reconciliacao_falha`, `removida_externamente`, `rotulo_invalido`, `despacho_bloqueado` ou `legado_migrado`) |
| `esteira.registro.expurgo` | expurgo dos registros de execução por retenção (`esteira.registro.removidos`, `.mantidos`, `.retencao_dias`) |
| `esteira.pipe.config` | retrato da configuração no startup: hash (`esteira.config.hash`), contagens de boards, colunas e agentes, plataformas e chaves ligadas. Nunca o conteúdo do `pipe.yml` |
| `esteira.pipe.preflight` | resultado de cada credencial no arranque (`esteira.preflight.credencial` = `ssh`, `gh` ou `kiro`; `esteira.preflight.ok`) |
| `esteira.agente.circuito_ia` | mudança do circuito de um modelo ou de uma plataforma de IA (`esteira.ia.circuito.escopo` = `modelo` ou `plataforma`; `esteira.ia.circuito.estado` = `aberto`, `reaberto` ou `fechado`), com `esteira.ia.plataforma`, `gen_ai.request.model`, `esteira.ia.circuito.falhas`, `.limite`, `.janela_s`, `.duracao_s` e `.modelos` |

Regras de leitura:

- Atributo sem valor conhecido não é enviado. Exemplos: `esteira.consumo.valor`
  só existe com consumo disponível; `esteira.composicao.tokens_entrada` só existe
  quando o adapter do agente mede tokens (o kiro-cli não mede);
  `esteira.execucao.origem` só existe quando houve canal estruturado de falha.
- Listas (`esteira.issue.filhos`, `.bloqueada_por`, `.bloqueia`, `.labels`) são
  sempre enviadas, mesmo vazias.
- `esteira.execucao.inicio` e `.fim` são datas ISO 8601 com fuso.
- `esteira.ciclo.duracao_s` é o tempo de trabalho da volta, **sem** o tempo
  dormido, que vem em `esteira.ciclo.dormiu_s`.
- O snapshot completo (`origem=full_sync`) é enviado no startup e na primeira
  volta de cada novo dia.
- Em `esteira.consumo.limite`, `retomada` usa o período que bloqueou;
  `unidade_divergente` gera um evento por período configurado.
- `esteira.pipe.incidente` usa os tipos `instance_lock_recusado`,
  `preflight_falha`, `steering_reescrito`, `snapshot_restaurado`,
  `arquivo_fantasma` (arquivo com prefixo numérico indevido renomeado),
  `cross_board_bloqueado` e `registro_execucao_falha`. A extensão acrescenta
  `consumo_estado_recuperado` (acumulado de consumo ausente ou corrompido,
  zerado), `consumo_persistencia_falha`, `consumo_fuso_invalido` (uma vez por
  plataforma e fuso), `consumo_config_invalida` (limites ilegíveis em runtime),
  `circuit_break_admissao_erro`, `circuit_break_contagem_nao_gravada`,
  `sync_breaker_estado_reiniciado`, `ia_circuito_estado_reiniciado` (estado do
  circuito de modelo/plataforma ilegível, reiniciado sem bloqueios) e
  `ia_circuito_persistencia_falha`.
- `esteira.pipe.ciclo` traz também `esteira.board` (board da rotação),
  `esteira.ciclo.desfecho` (`tarefa`, `sem_tarefa`, `mudancas`, `fila_pendente`,
  `escalacao`, `auto_avanco`, `penalty`, `erro` ou `encerramento`),
  `esteira.ciclo.mudancas_locais`, `.mudancas_remotas`, `.escalacoes` e a
  duração das fases `esteira.ciclo.descoberta_s`, `.fila_s` e `.tarefa_s`.
  Volta com erro leva `error.type`.
- Os eventos e métricas marcados como extensão foram somados ao contrato v1
  sem renomear nem remover nada. `esteira.contrato` continua `1`. A única
  exceção são os valores de `esteira.circuit_break.passo`, que mudaram na 1.32.0
  junto com o próprio circuito da issue (não aplica mais `need_human`).
- `esteira.agente.execucao` e `esteira.agente.despacho` trazem
  `esteira.agente.titular` quando quem executou foi um agente reserva: o valor é
  o id do titular que ele substituiu.
- A esteira não reenvia execuções agrupadas. Quem consome correlaciona
  `esteira.agente.execucao` com o último `esteira.issue.upsert` pelo par
  (`service.instance.id`, `esteira.issue`).

### Métricas

Gauges observáveis, lidos do estado em memória ou dos arquivos de `.pipe/`.
O id da issue **nunca** é atributo de métrica.

| Métrica | Unidade | Atributos |
|---|---|---|
| `esteira.board.throttle` | `s` | `esteira.board.plataforma` |
| `esteira.board.penalty` | `h` | `esteira.board.plataforma` (`0` inativo) |
| `esteira.sync.circuit_breaker.estado` | `1` | `esteira.board.plataforma` (`0` closed, `1` half_open, `2` open) |
| `esteira.sync.circuit_breaker.issues_abertas` | `{issue}` | `esteira.board.plataforma` |
| `esteira.consumo.acumulado` | `{consumo}` | `esteira.ia.plataforma`, `esteira.consumo.periodo`, `esteira.consumo.unidade` |
| `esteira.consumo.limite` | `{consumo}` | idem; ausente quando não há limite |
| `esteira.consumo.bloqueado` | `1` | `esteira.ia.plataforma` |
| `esteira.sync.fila.profundidade` | `{item}` | `esteira.board`, `esteira.sync.evento` |
| `esteira.sync.fila.idade_maxima` | `s` | `esteira.board` |
| `esteira.sync.dead_letter.total` | `{item}` | `esteira.sync.dead_letter.categoria` |
| `esteira.sync.orfaos.total` | `{arquivo}` | `esteira.board` |
| `esteira.board.rate_limit.restante` | `{requisicao}` | `esteira.board.plataforma`, `esteira.board.rate_limit.recurso` (último header visto) |
| `esteira.board.rate_limit.limite` | `{requisicao}` | idem |
| `esteira.board.rate_limit.reset_s` | `s` | idem; segundos até a janela reiniciar |
| `esteira.board.issues` | `{issue}` | `esteira.board`, `esteira.coluna`, `esteira.issue.estado` (`aberta`, `fechada`, `arquivada`), do snapshot local |
| `esteira.board.issues.need_human` | `{issue}` | `esteira.board`, `esteira.coluna` |
| `esteira.agente.execucao.em_andamento` | `s` | duração da execução em curso; `esteira.board`, `esteira.coluna`, `gen_ai.agent.id`; `0` sem atributos quando não há execução |
| `esteira.pipe.uptime` | `s` | tempo desde o início do processo |
| `esteira.pipe.ultimo_ciclo.idade` | `s` | segundos desde o fim da última volta; ausente antes da primeira |
| `process.cpu.time` | `s` | `cpu.mode` (`user`, `system`); acumulado |
| `process.memory.usage` | `By` | memória residente |
| `process.thread.count` | `{thread}` | threads ativas |

Métrica sem dado observado não gera ponto (ex.: rate limit antes da primeira
chamada ao board, issues antes do primeiro snapshot).

A unidade nativa do consumo (ex.: `credit`) vai no atributo
`esteira.consumo.unidade`, porque a unidade de um instrumento OTel é fixa.

### Traces

| Span | Quando |
|---|---|
| `invoke_agent {gen_ai.agent.name}` | cada execução; `gen_ai.operation.name=invoke_agent` e os atributos de `esteira.agente.execucao` |
| `esteira.sync.item {esteira.sync.evento}` | cada item da fila |
| `esteira.board.api {operacao}` | filho do span de item |

Todo evento emitido dentro de um span leva o `trace_id`/`span_id` dele. Span com
erro recebe status `ERROR` e `error.type`, sem a mensagem da exceção.

**Versão das convenções GenAI:** os nomes `gen_ai.*` seguem as convenções
semânticas do OpenTelemetry **v1.44.0** (status *development*), as mesmas do
pacote `opentelemetry-semantic-conventions` 0.66b2 instalado com o SDK 1.45.2.
O schema `https://opentelemetry.io/schemas/1.44.0` vai junto em cada sinal.

## Dados que nunca saem

Prompt, conversa, body, comentários, conteúdo de arquivos, tokens e
credenciais, URL com usuário e senha, e mensagem de erro bruta. A mensagem de
erro (`esteira.erro.mensagem`) passa sempre pela mesma sanitização do
dead-letter. O título da issue só sai com `ESTEIRA_TELEMETRIA_TITULO=true`
ou `telemetria.titulo_issue: true`. Dos arquivos sincronizados sai só a
extensão, nunca nome nem URL. Do `pipe.yml` sai só o retrato em
`esteira.pipe.config` (hash, contagens, ids de board e chaves ligadas), nunca o
conteúdo de prompts ou URLs. Do preflight sai só `ok` por credencial, nunca a
identidade verificada.

## Diagnóstico rápido

| Sintoma | O que verificar |
|---|---|
| Nada chega ao coletor | `telemetria.servidor`/`porta` no `pipe.yml` (ou `OTEL_EXPORTER_OTLP_ENDPOINT` no `.env`), `telemetria.ativa`, linha `[Telemetria]` no startup, rede `esteira-telemetria` criada e override aplicado |
| Uma família não aparece | `telemetria.eventos.<familia>: false` no `pipe.yml`; a linha `[Telemetria]` lista as famílias desligadas |
| Aviso `falha ao exportar telemetria` no log | Coletor parado ou inacessível. O processamento segue normal; os sinais do período são descartados |
| `telemetria desativada - falha ao inicializar` | Pacotes OTel ausentes na imagem; reconstrua a imagem |
| Porta errada | `http/protobuf` usa `4318`; `grpc` usa `4317` |
