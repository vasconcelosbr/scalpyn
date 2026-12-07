# MTF: resumo visual e estudo de uma hora

A tela existente apresenta as regras ARMADO/GATILHO, o gate de score e os vetos separadamente da situação final. Aprovação utiliza os diagnósticos congelados e expira com a avaliação. Alternativas de grupos OU continuam no detalhamento do grupo, sem virar vetos adicionais. Stop pendente identifica a dependência do plano.

O mapa de preços seleciona suporte e resistência confirmados pelo tipo e pela posição em relação ao fechamento. Período do gráfico e período da zona têm proveniência explícita. Enquadrar faixas é uma ação do usuário; atualizações preservam a navegação. O candle aberto usa as cores direcionais da série; confirmação continua dependendo do fechamento.

## Pesquisa independente

O contrato pode copiar target_pct e target_pct/gross_rr do dimensionamento da estratégia para uma configuração independente. `horizon_seconds` permite um horizonte decorrido: uma hora, conforme solicitado. A resolução precisa dividir exatamente o horizonte e respeitar o limite do contrato; períodos incompatíveis não produzem probabilidade. Estudos antigos sem esse campo mantêm seu horizonte em candles.

A política `validation` continua obrigatória para calibrar. O formulário expõe seus campos sem escolher limites em nome do operador. Nenhum percentual ilustrativo é usado. O modelo precisa passar pelos critérios existentes e corresponder à configuração, ao período e à validade.

## Preparação de histórico

No serviço isolado de pesquisa, executar `python -m app.mtf_patterns.history --user UUID --symbol BTC_USDT --timeframe 1h` prepara apenas o ativo autorizado. Primeiro copie o contrato, valide e salve pelo formulário autenticado; depois atualize a pesquisa para registrar a autorização da API. A preparação exige essa solicitação recente com configuração compatível. O serviço de pesquisa mantém suas permissões restritas, sem acesso às watchlists operacionais. A rotina consulta candles nativos fechados e respeita `history_preparation` e `processing.max_candles` da configuração do estudo. O contrato da API está documentado em https://www.gate.com/docs/developers/apiv4/en/spot/ .

Artefatos privados e manifests ficam em `mtf_pattern_datasets`; nenhuma tabela OHLCV operacional é escrita. A leitura canônica vence conflitos. Horário real de ingestão, contrato de captura, lacunas e proveniência ficam preservados. Uma importação posterior não pode aparecer numa consulta anterior. A identidade das solicitações inclui os artefatos disponíveis; cobertura é consultável no painel.

Preparar histórico não aprova modelo. Lacunas ou critérios ausentes permanecem visíveis. A rotina para em erros/quota e não dispara operações financeiras.
