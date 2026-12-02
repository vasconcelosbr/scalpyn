# M15: incompatibilidade de indicadores após alteração do perfil

## Evidência e correção local

O produtor `compute_mtf_indicators._governed_envelopes` emitia a configuração
inteira da família como `parameters` para RSI e DI, incluindo campos como
`enabled`. O catálogo de perfis usa a identidade da fórmula, com período
separado e parâmetros vazios para esses indicadores. A comparação estrita
do contrato L3 rejeitava essa diferença como `PARAMETERS_MISMATCH`.

Para `rvol_strict`, a resolução pelo prefixo procurava a família `rvol`, não
`rvol_strict`, perdendo o lookback e a identificação do baseline.

A correção usa `calculation_identities` para esses indicadores, como já fazia
para outros blocos. Não altera fórmulas, thresholds, perfis salvos, políticas
de validade, nem enfraquece a comparação de identidade. Afeta somente novas
observações calculadas após implantação; não reescreve registros históricos.

## Validação

Comando executado em `backend`:

```sh
/workspace/venvs/scalpyn/bin/python -m pytest \
  tests/test_profile_block_producer_identities.py \
  tests/test_profile_block_timeframes.py \
  tests/test_h1_block_data_contract.py \
  tests/test_l3_authorization_contract_v3.py -q --tb=short
```

Os novos casos reproduziram as falhas antes da correção. Após a correção,
a suíte passou e a rejeição de períodos realmente incompatíveis foi preservada.

| Número reportado | Origem | Valor literal da fonte |
| --- | --- | --- |
| Casos novos falhando antes | pytest, execução focada | `6 failed, 13 deselected in 0.84s` |
| Suíte após correção | pytest, comando acima | `114 passed in 2.72s` |

## Pendências para o perfil informado pelo usuário: M15

- Sem acesso ao banco/configuração de produção nesta sessão, não foi possível
  confirmar as identidades salvas do perfil, versão implantada, cobertura de
  candles ou atraso das filas.
- `exhaustion_runtime.install_exhaustion` usa o timeframe de
  `contract.config_snapshot`, independente do timeframe geral do perfil.
  Conferir a regra `entry_exhaustion_score` contra a configuração de exaustão
  do usuário; não renomear metadados de um cálculo de outro timeframe.
- `setProfileDefaultTimeframe` atualiza timeframes, mas preserva
  `max_age_seconds`. Conferir a validade salva de `bb_upper_distance_pct`
  e os timestamps reais antes de alterar qualquer política de frescor.
- O coletor MTF atual chama o cálculo inline após coleta bem-sucedida.
  A lentidão observada não demonstra, por si só, uma espera na fila de cálculo.
  Inspecionar logs de coleta/cálculo e os workers da fila de coleta.
- Nenhum deploy, alteração de banco ou operação de trading foi executado.
  A validação local não comprova recuperação do painel em produção.
