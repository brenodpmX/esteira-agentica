# Runbook — Limitador de reexecuções de agente por contexto (#306, #358)

Guia do operador para o **limitador de reexecuções** (`agent_circuit_break`): o
que ele faz, como configurar, o que acontece num bloqueio e — ponto crítico — como
ele se **distingue do cooldown** (`boards.rerun_cooldown`).

## O que o limitador faz

A esteira entrega cada issue elegível a um agente. Uma issue que permanece no
mesmo board e coluna após a execução volta a ser elegível e pode ser reexecutada
indefinidamente — inclusive quando cada execução termina com sucesso técnico sem
que a issue avance. Isso queima capacidade de agente e quota/tokens sem
progresso.

O limitador **conta toda execução entregue ao agente** por contexto
`(board, coluna, issue)`, no instante da entrega (independe do resultado). Quando
o operador configura uma **política opcional** de limite por janela de tempo, a
esteira **impede a execução excedente antes de ela começar** e **abre o circuito**
da issue: ela fica indisponível por um prazo (`block_duration`). Vencido o
prazo, o circuito fica **meio aberto** e a primeira execução decide: sucesso
fecha o circuito e zera a contagem; falha reabre o circuito e o prazo recomeça.

Desde a 1.32.0 (#358) o bloqueio **não aplica `need_human` nem publica
comentário**. Num fim de créditos, por exemplo, todas as issues que tentaram
executar seriam marcadas e o humano teria de revisar uma por uma; agora elas só
esperam o prazo e voltam sozinhas.

Uma entrega em que nenhum agente da corrente está disponível (**AGENTE
INDISPONÍVEL**: modelo ou plataforma com circuito aberto, ou limite de consumo
atingido, inclusive nos reservas) conta como uma entrega comum.

- **Opt-in:** sem a política configurada, nada é bloqueado e o comportamento
  atual é integralmente preservado (a contagem interna continua ocorrendo).
- **Isolamento:** uma issue bloqueada **não trava a fila** — as demais issues
  elegíveis seguem sendo processadas.
- **Mudança de coluna reinicia:** mover a issue de coluna é contexto novo, sem
  herança — a contagem recomeça do zero.
- **Persistente:** o estado de contagem e de bloqueio sobrevive a reinício do
  processo (ao contrário do cooldown, que é por processo).

## Cooldown × Limitador — a diferença (leia antes de configurar)

São **dois mecanismos distintos e complementares**. Confundir os dois leva a
configuração errada.

| Aspecto | **Cooldown** (`boards.rerun_cooldown`) | **Limitador** (`agent_circuit_break`) |
|---|---|---|
| O que faz | **Espaça** reexecuções: impõe um intervalo mínimo entre entregas da mesma issue no mesmo `(board, coluna)` | **Conta e contém**: impõe um **teto** de execuções por janela de tempo |
| Impõe teto? | **Não** — a issue pode ser reexecutada para sempre, só mais devagar | **Sim** — ao atingir `N` execuções em `T`, bloqueia a próxima |
| Efeito ao disparar | Pula a issue no ciclo; ela volta a ser elegível depois do intervalo | Abre o circuito: a issue fica fora da seleção por `block_duration`; depois, uma execução de teste fecha ou reabre o circuito |
| Persistência | **Por processo** (em memória): reiniciar a esteira libera tudo | **Persistente** em arquivo: reiniciar NÃO libera uma issue bloqueada antes do prazo |
| Escopo da config | Por board (`boards.<board>.rerun_cooldown`) | Único para a instância (raiz do `pipe.yml`) |
| Quando usar | Reduzir pressão de loop apertado sem parar o trabalho | Conter repetição que não avança e dar uma pausa longa à issue |

Resumo: **o cooldown desacelera; o limitador contém e dá uma pausa.** Os dois podem
estar ativos ao mesmo tempo, sem interferência mútua.

## Como configurar

Bloco **opcional** na **raiz** do `pipe.yml` (fora do mapa `boards`):

```yaml
agent_circuit_break:
  executions: 5         # N: máximo de execuções permitidas no contexto
  window: 3600          # T: janela em segundos (3600 = 1h)
  block_duration: 1800  # tempo com o circuito aberto, em segundos (opcional)
```

| Chave | Tipo | Regra |
|---|---|---|
| `agent_circuit_break` | objeto | Ausente = política **inativa**. Se presente, exige `executions` e `window` juntos; `block_duration` é opcional; rejeita campos desconhecidos |
| `agent_circuit_break.executions` | inteiro | `>= 1`. É o limite `N`. Booleano não é aceito |
| `agent_circuit_break.window` | inteiro (segundos) | `>= 1`. É a janela `T`. Booleano não é aceito |
| `agent_circuit_break.block_duration` | inteiro (segundos) | `>= 1`. Tempo com o circuito aberto. Ausente = o mesmo valor de `window` |

- **Não há default** para `executions` e `window`: a ausência do bloco desativa
  apenas o bloqueio, **nunca** a contagem interna.
- A validação ocorre na **verificação de configuração**, antes de qualquer
  alteração de estado. Configuração parcial ou inválida **impede o início** da
  esteira com uma mensagem que cita o caminho completo do campo (ex.:
  `agent_circuit_break.window: deve ser inteiro >= 1 (segundos)`).

### Semântica da janela (bordas)

Contam **somente** as execuções com idade **estritamente menor que `T`**. Uma
ocorrência com idade **igual a `T`** já expira e não conta. Ex.: com `window:
3600`, uma execução de exatamente 3600 s atrás não pesa na decisão.

## O que acontece em um bloqueio

Quando um contexto atinge `N` execuções dentro de `T`, a execução excedente não
começa: o circuito da issue abre por `block_duration` segundos e as ocorrências
do contexto são esvaziadas. A seleção de issues pula a issue enquanto o prazo
corre, e as demais seguem normalmente.

Vencido o prazo, o circuito fica **meio aberto**: a issue volta a ser
escolhida e a primeira execução é o teste.

- **Sucesso:** o circuito fecha e a contagem recomeça do zero (franquia
  completa de `N`).
- **Falha** (inclusive AGENTE INDISPONÍVEL): o circuito reabre e o prazo
  recomeça.

> O bloqueio **não move** a issue de coluna e não toca o board: sem label, sem
> comentário. Issues que receberam `need_human` em versões anteriores continuam
> com a label até alguém removê-la. Um `need_human` aplicado à mão continua
> tirando a issue da seleção, como sempre.

## Observabilidade

Os eventos do limitador são emitidos no log diário da esteira
(`logs/<data>.json`), **sem** expor estado interno protegido:

| Evento | Nível | Significado |
|---|---|---|
| `agent_circuit_break_trip` | WARNING | Circuito aberto (board, issue, coluna, `N`, `T`, `block_duration`, `event_id`) |
| `agent_circuit_break_reopened` | WARNING | Execução de teste falhou no meio aberto; circuito reaberto |
| `agent_circuit_break_closed` | INFO | Execução de teste com sucesso; circuito fechado e contagem zerada |
| `agente_indisponivel` | ERROR | AGENTE INDISPONÍVEL: nenhum agente da corrente pôde executar; conta como entrega |
| `agent_circuit_break_admission_error` | ERROR | Admissão negada por erro de integridade/persistência (fail-closed) |
| `agent_circuit_break_count_write_skipped` | WARNING | Contagem interna não persistida (política inativa, best-effort) |

O arquivo de estado (`.pipe/agentCircuitBreak.json`) é **estado interno
protegido**: não é editável por agente ou operador e seu conteúdo nunca aparece
em prompts, comentários ou logs. Ele contém apenas identificação de contexto,
timestamps das ocorrências e o fim do prazo do circuito — nunca corpo de issue,
prompt, conversa, token ou credencial.

## Limitações conhecidas

- A política é **única para a instância** nesta versão — sem limites diferentes
  por board, coluna ou agente.
- Sem política, as ocorrências do contexto ativo não são podadas por tempo; o
  crescimento é linear e termina em mudança de coluna, remoção da issue ou
  ativação da janela.
- Transições remotas de coluna que ocorram inteiramente entre duas leituras e
  deixem a issue na coluna original não são observáveis; a contagem pode não
  reiniciar nesses casos.
