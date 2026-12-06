# Pesquisa observacional no Gráfico MTF

O painel **Formações gráficas** estende `/grafico-mtf` por carregamento sob demanda. Seu contrato é `operational_effect=false`. Configuração, solicitações, filas, artefatos e modelos pertencem à pesquisa; não participam do score, dos vetos, do hash operacional, do plano simulado, de admissões Shadow ou de ordens.

O recurso nasce desativado. A existência do código não significa que exista um modelo aprovado ou que a infraestrutura de pesquisa esteja ativa em produção. Porcentagens do mockup não são parâmetros nem resultados reais.

## Contratos implementados

- `mtf_pattern_analysis`: configuração por usuário, validada pelo mesmo schema tanto no endpoint dedicado quanto no serviço genérico de configurações. A interface permite editar habilitação, famílias e contrato de desfecho; o JSON completo e seu schema expõem todos os demais parâmetros, incluindo a política de validação.
- As rotas autenticadas em `/api/mtf/pattern-analysis` oferecem bootstrap, validação e salvamento de configuração, solicitação assíncrona, consulta de estado, snapshots e exemplos paginados. GET não agenda trabalho. A seleção deve pertencer a uma watchlist autorizada. Jobs, snapshots e exemplos têm verificação de proprietário.
- Solicitações são deduplicadas por usuário, seleção, configurações congeladas, cutoff e disponibilidade dos candles canônicos. O candle fechado que chega atrasado muda a identidade. Há limite de pendências por usuário e global.
- PostgreSQL guarda metadados e auditoria. JSON compactado, com checksum e orçamento de tamanho, guarda dataset, entradas congeladas e artefatos de modelo. Não há pickle nem execução de objetos serializados. Um replay pode reconstruir `analyze(raw, source, study, timeframe, cutoff)` a partir do artefato do dataset.
- Snapshots não são atualizados por revisões posteriores dos dados. A publicação exige lease vigente e a mesma configuração de estudo ainda salva. Alterações de configuração cancelam trabalho antigo.

## Catálogo de detecção

Todas as famílias abaixo têm parâmetros em `DetectorConfig`; nenhuma é validada como lucrativa pela presença do detector. Os presets são experimentais.

| Família | Critérios geométricos |
|---|---|
| Estrutura | Pivôs altos e baixos confirmados; classificação ascendente, descendente ou mista; ajuste das bordas dentro da tolerância |
| Range | Bordas aproximadamente horizontais, largura positiva e toques suficientes |
| Canal | Bordas aproximadamente paralelas com inclinação comum |
| Bandeira | Impulso inicial, consolidação com retração limitada e bordas aproximadamente paralelas, sem inclinação favorável excessiva |
| Flâmula | Impulso inicial, retração limitada e bordas convergentes de inclinações opostas |
| Triângulo | Convergência com borda aproximadamente horizontal ou inclinações opostas |
| Cunha | Bordas convergentes inclinadas no mesmo sentido |
| Topo/fundo duplo ou triplo | Extremos separados e próximos em preço, com profundidade e linha de pescoço entre eles |
| OCO / OCO invertido | Cabeça proeminente, ombros próximos e assimetria temporal limitada |

Rompimento exige fechamento além da borda e da margem ATR configurada. Reteste só pode ocorrer depois do rompimento. Retorno para dentro ou cruzamento da borda oposta registra falso rompimento/invalidação conforme a janela do evento. Pullback registra proximidade da borda estrutural. Expiração usa validade configurada.

A geometria de uma ocorrência fica congelada: novas avaliações avançam seus eventos sem reajustar suas bordas com pivôs futuros. A pesquisa mantém snapshots e eventos imutáveis. Lacunas na continuidade suspendem a avaliação do evento; falta de pivôs não comprova lateralidade. O reconhecimento usa o fechamento da janela como instante mínimo conhecido, pois o ATR e a seleção da janela só estão disponíveis nesse instante. Uma consulta inicial reconstitui as janelas anteriores ainda dentro da validade, com seus próprios ATRs, para recuperar eventos posteriores sem backdating. Selecionar outra figura só muda o desenho; **a probabilidade é da janela do estudo**, não de uma figura escolhida posteriormente.

Limites do catálogo: detector determinístico com janela e pontos canônicos disponíveis, sem classificação visual humana, otimização automática ou alegação de cobertura de todas as variações de análise técnica. Formações que saem do conjunto limitado exibido permanecem nos snapshots anteriores. Uma investigação retrospectiva não substitui o registro contínuo de todas as ocorrências ao vivo.

## Features e similaridade

A busca usa o mesmo ativo, Gate.io Spot e timeframe. Geometria OHLC relativa ao início e normalizada pelo ATR, volume relativo, indicadores canônicos e contexto MTF são blocos separados. Parâmetros, outputs e janelas de aquecimento dos indicadores vêm da configuração MTF efetiva. Outputs percentuais não recebem normalização de preço; níveis de preço e amplitudes são normalizados conforme sua unidade.

Dados não finitos, preços incoerentes, duplicatas e candles abertos são excluídos. Lacunas quebram a confirmação de pivôs e invalidam janelas de indicadores. Contexto de cada exemplo usa apenas candles superiores fechados e pivôs já confirmados naquele instante. Ausência de contexto impede matching, mas não impede desenhar formações quando há ATR e pivôs do timeframe principal.

A escala é ajustada somente no histórico anterior à janela consultada. A distância é a raiz da média ponderada dos erros quadráticos padronizados por bloco. Uma distância menor indica maior semelhança; não há conversão arbitrária para porcentagem. A ordenação nunca usa sucesso, lucro ou desfecho. Exclusão temporal e deduplicação abrangem janela e horizonte do rótulo. A seleção gulosa é determinística por distância e início, com limite de vizinhos configurado.

O índice é limitado, persistido e reaproveitado por identidade exata. Um cache de amostras de indicadores reaproveita resultados entre avaliações; mudanças nos dados/parâmetros alteram sua chave. A preparação histórica nunca ocorre na requisição HTTP. Cobertura informa período solicitado, período efetivo dos candles e das janelas, gaps, descartes e disponibilidade dos blocos. A fonte é identificada como reconstrução retrospectiva de OHLCV fechado, sem alegar disponibilidade intradiária histórica perfeita.

## Desfecho e estimativa

O contrato inicial é um estudo de **preço para alta**, com referência no fechamento, alvo e stop percentuais fixos e horizonte em candles. Não há fill, custos, trailing, parciais ou equivalência com a simulação operacional. Ausência de contrato mantém figuras/similaridade, mas não publica probabilidade.

Classes: `TARGET_FIRST`, `STOP_FIRST`, `TIMEOUT`, `AMBIGUOUS`, `INCOMPLETE`. O horizonte completo deve estar encerrado e contínuo. Abertura além de uma barreira é temporalmente anterior ao high/low. Se ambas forem tocadas no mesmo candle, tenta-se uma granularidade inferior já persistida, da mesma fonte, contínua e consistente com o OHLC agregado. Persistindo dúvida, a classe continua ambígua, não vira stop conhecido. Incompletos não entram no denominador. Ambíguos completos contam como não sucesso; o relatório inclui a frequência alternativa otimista.

O estimador bruto pondera vizinhos por distância e suaviza para a taxa-base. Apenas uma calibração sigmoidal separada, aprovada em teste temporal, pode produzir o percentual exibido. A política não tem aprovação presumida: o usuário deve preencher os campos obrigatórios antes de solicitar calibração.

A validação inclui eventos não sobrepostos, purga e embargo, folds cronológicos, treino da escala/index separado da calibração e teste posterior. Registra Brier, log loss, erro de calibração, confiabilidade, cobertura, classes, resultados por regime, taxa-base, baseline técnico por contexto e ablação dos blocos. Ablação é diagnóstico; não escolhe pesos no teste. Ganho sobre ambos os baselines exige limite inferior favorável na reamostragem temporal em blocos. O bootstrap da calibração produz incerteza **condicionada ao índice de treino**, não um intervalo de preço nem toda a incerteza do mercado.

A publicação também exige que o regime atual tenha a amostra mínima e os limites de erro atendidos no bloco final de teste. O bootstrap rejeita blocos que ocupem toda a amostra, evitando uma reamostragem degenerada. Modelo reprovado, insuficiência de amostra, distribuição incompatível, mudança de estudo, janela usada na validação ou modelo vencido resultam em `probability=null`. Resultados posteriores ao treino, já maturados, monitoram deterioração do erro/calibração. Sem amostra suficiente, o monitor declara essa limitação. Falha nos limites suspende o percentual. Não há retreino automático nem promoção para trading.

## Desempenho e disponibilidade

O gráfico básico não aguarda o painel. O painel carrega somente ao abrir, consulta a cada novo candle/seleção e faz polling apenas durante trabalho pendente. Ao fechar/trocar seleção, aborta chamadas. Respostas incompatíveis são descartadas; validade vencida retira o percentual e o overlay. Os exemplos só carregam quando solicitados. A primitiva selecionada é atualizada sem recriar gráfico/séries.

Aplicação Celery própria, broker dedicado e consumidores separados de análise atual, calibração e controle. Conexões usam `NullPool` e timeout próprio. Nenhuma tarefa é roteada para filas operacionais. Leases e tentativas limitadas permitem recuperar workers interrompidos; resultados de leases antigos não publicam. Falha de broker mantém pendência com retry limitado por disponibilidade, sem travar HTTP ou gráfico.

Há suspensão explícita de novas pesquisas e de treinamento. A automação de pressão de CPU/memória depende dos limites/alertas da plataforma que hospeda os serviços: as flags são o ponto de controle, não um autoscaler implementado. Backfill não é disparado automaticamente; deve usar o coletor de pesquisa existente com autorização e orçamento próprios. Fonte ausente é relatada como lacuna.

## Validação e limites de liberação

Testes unitários exercitam famílias, cutoff, estados congelados, gap, normalização, desfechos/refinamento, ranking sem rótulos, calibração temporal, checksum, modelo inválido e comparação diferencial do motor oficial. A integração PostgreSQL aplica a migração real e verifica deduplicação, autorização, publicação assíncrona, fencing, filas, suspensão e falha de broker.

O script `backend/scripts/benchmark_mtf_patterns.py` gera um workload **sintético local**, tempos brutos, cobertura, cache e hash do resultado oficial antes/depois. O teste `frontend/tests/mtfPatterns.ui.cjs` intercepta APIs com fixtures declaradas e verifica carregamento independente, exemplos, configuração inválida, troca de ativo/tema, vencimento e cancelamento do polling. Nenhum desses artefatos comprova calibração sobre mercado real ou latência de produção.

A liberação piloto depende de infraestrutura isolada, orçamento de recursos, medição com a carga real e avaliação do SLO operacional existente. A publicação de probabilidade depende adicionalmente de histórico suficiente e de um artefato aprovado para a identidade exata do estudo. Não ajustar critérios retrospectivamente para fazer um modelo passar. Não prometer percentual enquanto essas evidências não existirem.
