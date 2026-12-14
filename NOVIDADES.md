# Novidades

O que muda em cada versão da Esteira Agêntica, em poucas linhas. O campo
`acao` diz o que você precisa fazer ao atualizar; `nenhuma` quer dizer que
basta atualizar. A versão mais recente fica no topo.

## 1.32.0

versao: 1.32.0
data: 2026-12-14
destaques: Cada agente pode ter um reserva, que assume quando ele não está disponível, e o reserva pode ter o próprio reserva, na mesma plataforma ou em outra. Um modelo que falha demais fica fora por um tempo, e a plataforma sai inteira quando vários modelos dela caem; depois do prazo, uma execução de teste decide a volta. A issue que bate o limite de execuções agora espera um prazo e volta sozinha, sem pedir ajuda humana.
acao: os nomes dos agentes precisam ser únicos em toda a configuração, mesmo entre plataformas; a esteira avisa no arranque. Issues já marcadas com need_human pelo limite de execuções continuam assim até alguém tirar a marca.

## 1.31.0

versao: 1.31.0
data: 2026-12-11
destaques: A telemetria agora se configura no pipe.yml, na nova seção telemetria: servidor, porta, protocolo, TLS, nome da pipe e ambiente ficam junto do resto da configuração. Também dá para escolher quais grupos de eventos enviar. A esteira passou a enviar mais informação: início de cada execução, novas tentativas, bloqueios do sincronismo, arquivos baixados ou recusados, retirada de colunas, configuração ativa, credenciais do arranque, issues por coluna e uso de CPU e memória.
acao: nenhuma. Quem já usa as variáveis OTEL_* não precisa mudar nada. Para usar o pipe.yml, veja telemetria.* na referência de configuração.

## 1.30.0

versao: 1.30.0
data: 2026-11-20
destaques: Agora dá para acompanhar a esteira em painéis de qualquer ferramenta compatível com OpenTelemetry. Execuções de agentes, fila de sincronismo, limites de consumo e o estado do board chegam ao seu coletor, e um coletor fora do ar nunca atrasa o trabalho das issues.
acao: nenhuma. Para ligar, defina OTEL_EXPORTER_OTLP_ENDPOINT e siga o guia de telemetria.

## 1.29.1

versao: 1.29.1
data: 2026-11-09
destaques: As mensagens do limitador de consumo no log agora mostram o consumo e o limite com no máximo duas casas decimais, por exemplo 144.32, em vez de números longos.
acao: nenhuma.

## 1.29.0

versao: 1.29.0
data: 2026-11-09
destaques: Imagens e arquivos colados ou anexados nas issues agora chegam junto com o texto. A esteira baixa o que está no corpo e nos comentários e guarda ao lado dos arquivos da issue, pronto para o agente usar. Você escolhe, por board, quais tipos e tamanhos aceitar e se um arquivo recusado vira só um aviso ou pede ajuda humana.
acao: nenhuma. Para restringir tipos ou tamanho, use boards.<board_id>.file-sync, descrita na referência de configuração.
