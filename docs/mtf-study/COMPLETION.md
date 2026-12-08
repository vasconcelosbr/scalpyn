# Continuação spot com M15 L3 atual

Atualização: [INTEGRATIONS.md](INTEGRATIONS.md) registra a conclusão das pendências locais de transformação, anatomia, inferência corrente e poder no desenho planejado, além das dependências externas restantes. As descrições de implementação abaixo documentam a entrega anterior.

## Contrato efetivo

A instrução do operador substitui o perpétuo e o congelamento do perfil: spot BTC_USDT, referência LAST, funding NOT_APPLICABLE_SPOT. O perfil vinculado à watchlist e o score são consultados novamente em cada captura/leitura. Preservar uma evidência histórica não impede editar o perfil.

O JSON `approved_smoke_contract.json` é arquivo histórico da fumaça; suas descrições de mark/funding não são o contrato de execução spot. Os parâmetros técnicos aprovados são preservados. O contrato efetivo é implementado em `labels.py` (E0), `execution.py` (E1) e `spot_null.py` (nulo spot), e todos integram o hash de código do estudo.

- E0 continua explicitamente **condicional OHLC**: primeira abertura de minuto após decisão e atraso declarado, rechecagem de geometria, entrada integral hipotética, stop LAST, alvo LAST, timeout contado do preenchimento, taxa e slippage da configuração corrente. Ambiguidade usa o pior caso. Não comprova IOC, fila, quantidade ou latência real.
- E1 é um **replay puro de eventos**: rejeição post-only por cotação, travessia de tick comprovada, parciais ponderadas por nocional, proteção em cada preenchimento, corrida até cancelamento, relógio comum desde o primeiro preenchimento e saída taker no timeout. Nenhum cliente de ordens é importado. Sem eventos observados ou parâmetros de execução, retorna UNAVAILABLE. Não produz eventos artificiais a partir de OHLC.
- Nulo spot reamostra blocos de barras LAST anteriores à decisão, centra log-retornos, preserva OHLC conjunto e usa exatamente o rotulador E0. Sem funding ou série mark fictícia. O nulo não certifica as hipóteses de execução condicional.

## Implementação desta continuação

Coleta observada de sentimento Alternative.me, adaptador de fluxo agregado do universo Scalpyn, contrato validado do mdatahub incondicional, produtores das features numéricas, confluência por famílias, replay E1 e nulo spot. O contexto derivativo não é transferido para o spot.

Modelo logístico com offset do nulo, zona/ATR em terços ajustados somente no treino e efeitos gaussianos por dia. Amostragem Metropolis com precondicionamento, diagnóstico split R-hat e ESS da posterior; integração do efeito de dia não observado. Nenhum score é feature. Candidatos são examinados um por família, com diagnóstico regularizado separado; não são automaticamente incorporados ao modelo. A anatomia é um vetor categorizado e não entra automaticamente nesse teste escalar.

Purga/embargo e disponibilidade do rótulo respeitam o corte. Calibrador de confluência e calibração do modelo são separados. O relatório registra populações, preenchimentos, exclusões, timeouts, bootstrap por calendário, variâncias e N efetivo de retorno. O ESS da posterior é separado. Planejamento sequencial usa gasto de alfa conjunto simulado; o poder por bootstrap no desenho observado não é chamado de poder validado no N planejado.

Os parâmetros faltantes foram aprovados pelo operador antes de resultados desta implementação [config: mtf_study_v1.policy]:

```json
{"development_min_observations":119,"day_effect_prior_sigma":0.5,"confluence_min_coverage":0.6666666666666666}
```

O mínimo é aplicado separadamente ao treino e à validação, após purga/embargo. Valores do amostrador e produtores estão na configuração de pesquisa, editável pela API/UI. Essa configuração não altera o perfil operacional.

Gráfico executivo com candles, zonas e plano hipotético; modo analista com EMA, RSI e pivôs confirmados. Histórico e replay acessíveis na auditoria, com editor dos parâmetros de pesquisa. O frontend não apresenta resultados estatísticos ausentes como probabilidades.

## Dependências que impedem declarar o plano integralmente concluído

- O feed mdatahub existente é seletivo. O adaptador recusa seleção por aprovação e requer endpoint incondicional configurado, com instrumento, universo, horário, versões e grupos G0–G6. Sem esse produtor externo, a integração fica UNAVAILABLE.
- A configuração de taxas é hipótese; a taxa efetiva da conta e a distribuição de latência/execução não foram verificadas nesta implementação. E1 não pode ser validado sem eventos de ordens; o escopo não autoriza enviar ordens para fabricar essa evidência.
- Modelo/calibradores e diagnóstico de poder precisam de rótulos elegíveis. Fixtures validam implementação, não oferecem evidência de mercado. A coleta usada no desenvolvimento nunca vira retrospectivamente teste final.
- A política M15 L3 mutável é observacional. Não se emite APPROVED de uma política fixa enquanto ela muda. A análise final forward, probabilidade corrente validada e aceite de todos os estados reais dependem de evidência futura; não foram concluídos por publicar código.
- A associação do gatilho em P1 é ajustada separadamente, com o mesmo offset e efeito de dia; não é chamada de efeito causal. Validação integral do modelo E1 e poder empírico no N planejado permanecem dependentes de dados. Não são substituídos pelos diagnósticos implementados.

## Validação

`python -m pytest tests/test_mtf_study.py tests/test_mtf_study_completion.py tests/test_mtf_study_postgres.py`; teste PostgreSQL apenas em banco local descartável. `python -m scripts.verify_mtf_study_local` valida coleta spot pública, armazenamento append-only, deduplicação e replay. O score indisponível da fixture é declarado.

`node --import tsx --test lib/mtfStudy.test.ts`; TypeScript; CI; guard de origem; deployment terminal e verificação autenticada da tela. O relatório de implantação registra a evidência efetivamente observada, inclusive limitações.

## Ledger

| Número | Origem | Literal |
|---|---|---|
| Parâmetros novos da política | [config: aprovação do operador] | JSON acima |
| Contagens e resultados empíricos | [ABERTO] | Consultar relatório de runtime da implantação; não estimados neste documento |
