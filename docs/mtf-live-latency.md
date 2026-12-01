# Avaliação atual MTF

O consolidado continua sendo escolhido por `load_l3_profile_consolidation`. Uma decisão do perfil grava a solicitação atual na mesma transação; a publicação no broker ocorre depois do commit. O controle recupera publicações perdidas e detecta fechamentos/configurações alteradas sem executar manutenção histórica.

## Consumidores

| Serviço | Fila | Responsabilidade |
|---|---|---|
| `scalpyn-worker-mtf-live` | `mtf_live` | Avaliação atual e persistência atômica da observação, replay e solicitação Shadow |
| `scalpyn-worker-mtf-control` | `mtf_control` | Reconciliação, despacho e recuperação de leases |
| `scalpyn-worker-mtf-history` | `mtf_history` | Outras listas, resultados futuros, exportações e retenção |

Os consumidores atuais exigem fila exclusiva e `CELERY_CONCURRENCY` explícita no Railway. A concorrência não é parâmetro da estratégia. O beat restrito de observação inclui o controle atual; ele não habilita execução de ordens.

## Identidade e publicação

`mtf_live_evaluation_jobs` mantém a solicitação mais recente por usuário/símbolo. Geração e tentativa protegem também contra um worker antigo que retome após recuperação do lease. Antes de publicar, o worker bloqueia a configuração e a solicitação e verifica novamente representante, hash do perfil, configuração e compatibilidade/validade da aprovação. Reprovação, mudança de representante e rollback impedem gravações tardias.

O produtor histórico verifica a propriedade do consolidado novamente antes da persistência. Ao ativar o produtor atual, trabalhos antigos do consolidado terminam sem publicar. As outras listas e o histórico já existente permanecem disponíveis.

O cache contém apenas cálculos determinísticos. Sua identidade inclui usuário, mercado, símbolo, configuração, versão do cálculo e conteúdo dos candles fechados. A trava compartilhada é renovada durante o cálculo. Séries podem ser reaproveitadas apenas no prefixo de candles idênticos; uma correção invalida o sufixo afetado. Fluxo, livro e aprovação são lidos/validados separadamente. Nenhuma autorização é armazenada nesse cache.

## Leitura e interface

- `/api/mtf/evaluation` consulta a observação oficial através do mesmo validador do consolidado. Candidato presente sem observação recebe estado pendente com resposta de sucesso.
- `/api/mtf/chart/candles` fornece o primeiro desenho sem indicadores ou prévia.
- `/api/mtf/chart` mantém compatibilidade e aceita `include_preview=false`.
- A interface progressiva carrega avaliação e candles em consultas independentes. Séries lentas não substituem o status oficial; a validade expira também no cliente. Contexto, perfil, configuração e geração protegem contra respostas atrasadas.
- O WebSocket pode usar a observação validada e seus insumos congelados como semente. A prévia recalcula as amostras alteradas e nunca publica autorização oficial.

## Controles e ativação

`mtf_analysis.live_processing`, editável em **Configurar análise MTF → Avançado**, contém ativação do produtor, ativação da interface, intervalos de reconciliação/consulta, lease, retry, lote de despacho e duração do cache/trava. O objeto é excluído de `engine_dump`: ajustes operacionais não alteram a identidade das regras.

Publicar a partir do checkout limpo igual a `origin/main`, com produtor e interface inicialmente desativados. Aplicar a migração e publicar os consumidores existentes que leem a configuração MTF; iniciar os consumidores exclusivos; verificar recuperação e comparar decisões sem efeitos operacionais. Depois ativar o produtor pelo serviço/API de configuração e conferir leitura em processo novo, antes de ativar a interface progressiva.

Em rollback, salvar `live_processing.enabled=false` e `progressive_ui=false` pelo serviço/API de configuração. A gravação cancela as gerações pendentes/em andamento na mesma transação. O histórico volta a produzir o consolidado no ciclo seguinte. Não apagar outbox, observações ou evidências.

## Validação e medição

Testes `test_mtf_live_jobs`, `test_mtf_live_calculation` e `test_mtf_progressive_read` cobrem transações, recuperação, substituição, expiração, identidade do cache, cruzamentos e equivalência numérica. A integração PostgreSQL exige `MTF_TEST_DATABASE_URL` apontando para banco de testes isolado. Também executar a regressão MTF/Shadow, os testes de interface, TypeScript e build.

Consultar `processing.timings` e os eventos `MTF_LIVE_PUBLISHED`. Separar espera de fila, candles, cálculo, contexto/decisão, persistência e validade restante da aprovação. Falhas de fonte e solicitações substituídas ficam na outbox. Medir consultas HTTP e primeiro desenho no navegador autenticado, mantendo quantidade de amostras, janela e disponibilidade das fontes. O relógio `requested_at` mede a solicitação na transação; não deve ser apresentado como timestamp exato de commit PostgreSQL.

As metas propostas de percentis permanecem pendentes de aceite até haver amostras suficientes. Uma comparação isolada ou um build bem-sucedido não prova desempenho ponta a ponta. Se não houver candidato elegível, registrar a limitação sem forçar aprovação, captura ou ordem.
