# Estudo MTF spot com perfil ativo — implantação de coleta e pesquisa

**Continuação:** este arquivo descreve a primeira implantação. As implementações adicionais, contratos spot efetivos, parâmetros aprovados e dependências remanescentes estão em [COMPLETION.md](COMPLETION.md). A coleta permanece observacional, sem congelar o perfil/score.

Esta entrega inicia a coleta observada e expõe o candidato de pesquisa. **Não conclui todas as fases da especificação nem aprova um perfil para negociar.** O replay histórico sem candidatos não produz modelo, calibração ou teste forward final.

## Escopo entregue

- Contrato spot próprio, separado dos estudos anteriores, com os parâmetros aprovados preservados; `mtf_study_v1` não usa `analysis_only_v1`.
- Tabelas próprias append-only, com instrumento, fonte, disponibilidade observada, versão do produtor, hashes e identidade de execução.
- Coleta pública Gate de candles spot fechados e spread, sem seleção por sinal.
- Avaliações atualizadas com o perfil e score correntes, com P1/P2/P3 separadas. Horário de fechamento e horário de decisão são campos diferentes.
- Replay das decisões persistidas; os mesmos snapshots e código devem reproduzir o mesmo resultado.
- Rótulos E0 OHLC condicionais posteriores, sem retorno dos desfechos como features; ausências não viram retorno nulo.
- Tela de pesquisa independente em `/grafico-mtf/estudo`, com sinal, situação da observação, funil, critérios e auditoria.
- Processo dedicado sem broker operacional, cliente autenticado da exchange ou chamadas de ordens; requer papel de banco restrito e `RECOVERY_OBSERVATION_ONLY=1`.

## Situação das fases

| Fase | Situação e limite |
|---|---|
| Contratos | Instrumento alterado para spot por instrução do operador; parâmetros do setup preservados; execução completa E0/E1, prior do efeito de dia e dimensionamento do desenvolvimento ainda precisam ser fechados. |
| Coleta e replay | Coletor público e armazenamento implementados. Score corrente integrado ao M15 L3; fluxo, sentimento observado e contrato incondicional do mdatahub permanecem contextos indisponíveis. |
| Candidato shadow | Avaliação técnica e gates implementados; o gate segue a configuração e o score atual do M15 L3. Rótulos são proxies, sem evidência de execução real. |
| Estudo estatístico | Planejamento analítico e avaliabilidade implementados. Modelo com offset, posterior, calibrador, bootstrap de poder e análises sequenciais finais não foram executados nem certificados. O código não apresenta estimativas no lugar dessas etapas. |
| Features e confluência | Catálogo e núcleo disponíveis; candidatos ainda sem produtor ficam UNAVAILABLE. Confluência exige política de cobertura registrada e não gera probabilidade. |
| Interface | Tela de pesquisa entregue. Aceite integral das telas reais, gráfico executivo/analista e todos os estados operacionais segue pendente. |

## Restrições científicas

A coleta pertence a `LIVE_PROFILE_OBSERVATIONAL`, conforme a escolha de acompanhar o perfil atual. Mudanças de configuração são registradas para análise, sem travar o perfil. Esse fluxo não estabelece evidência de uma estratégia fixa. Os dados da fumaça e da coleta usada para desenvolver um modelo nunca se tornam retrospectivamente teste final.

O backend devolve `NOT_EVALUABLE`, probabilidade e retorno indisponíveis enquanto faltarem evidências. Não existe rota de promoção, alteração de sizing, alavancagem, ordem ou gate operacional neste módulo. O candidato não é inscrito em uma watchlist operacional.

A direção posterior do operador substitui a exigência de congelamento: usar spot e o M15 L3 atual, sem travar configuração ou score. O perfil vinculado à watchlist é resolvido em cada leitura. Os registros históricos preservam a configuração consultada para auditoria; isso não impede edições no perfil nem reaproveita valores antigos como score atual. Uma troca de versão é visível nas evidências e não equivale a teste estatístico de política fixa.

A execução spot usa last como referência do stop hipotético e não tem funding. Os custos vêm da configuração atual `mtf_analysis`, não da taxa de perpétuos do contrato original. O stop é exclusivamente contrafactual; nenhuma ordem é enviada, inclusive uma venda com prejuízo.

A coleta técnica permanece restrita ao BTC_USDT autorizado, sem expandir automaticamente o universo para todos os ativos da watchlist.

## Implantação

Aplicar a migração nova pelo caminho normal Alembic. Criar um serviço com `python -m app.mtf_study.worker`, CPU/memória limitadas e credenciais de pesquisa. O papel de banco recebe somente SELECT em `config_profiles`, `profiles`, `pipeline_watchlists` e `decisions_log`, SELECT/INSERT nas tabelas `mtf_study_*`, e não recebe acesso às credenciais da exchange ou escrita em tabelas operacionais. Não reutilizar um usuário administrador do banco no worker.

Configuração por usuário em `config_profiles`, tipo `mtf_study_v1`, administrada pela API `/api/mtf/study/config` e pela tela. Habilitar coleta não inicia teste final. Pausar preserva evidências.

Uma atualização de algoritmo muda o hash do estudo. `run_id` inclui manifesto, hash do código, commit e semente. Evidências antigas permanecem armazenadas; replay de versão anterior exige o código correspondente.

## Validação

Testes: `python -m pytest tests/test_mtf_study.py tests/test_mtf_study_postgres.py` no backend. O teste PostgreSQL exige `MTF_STUDY_TEST_DB_URL`, aceita somente host local e banco descartável `mtf_study_test`. `python -m scripts.verify_mtf_study_local` verifica coleta pública real, persistência, replay e deduplicação nesse banco local.

Frontend: `node --import tsx --test lib/mtfStudy.test.ts` e `tsc --noEmit --incremental false`. Verificar também a tela autenticada depois do deploy. Build ou rota protegida não substituem o aceite visual.

## Pendências para completar a especificação

Não considerar a lista abaixo como concluída por ter sido documentada: integração dos produtores ausentes; contrato e simulador de execução E1 com rejeições/parciais/cancelamentos; evidência de custos/latência; política completa de desenvolvimento; modelo e calibrador; null completo de execução; validação de poder e sequencial; candidatos de features; gráfico e aceite completo da interface. Após essas implementações, a coleta de uma amostra final forward ainda requer passagem de tempo e decisões elegíveis.
