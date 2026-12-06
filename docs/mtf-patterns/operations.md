# Implantação e operação da pesquisa MTF

## Preparar a infraestrutura sem ativar o recurso

Integrar a revisão em `main`, usar checkout limpo e executar os guardrails de `AGENTS.md`. Aplicar a migração aditiva `258_mtf_pattern_analysis` antes de habilitar a API. Ela cria somente tabelas de pesquisa; não altera contratos operacionais. A aplicação pode servir o MTF existente com a flag de pesquisa desligada.

Provisionar serviços separados para análise atual, pesquisa/calibração, controle e beat, com quotas de CPU/memória/conexões. Criar Redis exclusivo de pesquisa; um database index diferente no Redis operacional não garante isolamento e é rejeitado quando o endpoint operacional está declarado nas variáveis. Não usar aliases diferentes para contornar essa verificação.

Provisionar bucket de artefatos com criptografia, versionamento e política de acesso privada. API necessita leitura; workers precisam leitura/gravação no prefixo `mtf-patterns/`. Metadados contêm configurações privadas. Não expor objetos publicamente. Alternativa local é suportada em testes ou volume persistente realmente compartilhado entre todos os consumidores; diretórios efêmeros separados não são válidos.

Variáveis de conexão/capacidade:

- `MTF_PATTERNS_ENABLED`: habilita a capacidade na API e no controle de pesquisa. Ausente significa desativado.
- `MTF_PATTERNS_BROKER_URL`: conexão do Redis dedicado.
- `DATABASE_URL`: credencial de pesquisa com SELECT em OHLCV/configurações e somente os privilégios necessários nas tabelas de pesquisa. API continua usando sua conexão atual; consumidores não compartilham o pool da API.
- `MTF_PATTERNS_BUCKET`, `MTF_PATTERNS_S3_ENDPOINT` e credenciais AWS compatíveis por identidade do serviço; ou `MTF_PATTERNS_LOCAL_ARTIFACT_DIR` para desenvolvimento/volume compartilhado.
- `MTF_PATTERNS_ROLE`: `current`, `research`, `control` ou `beat`. Iniciar a partir de `backend/` com `../scripts/start_mtf_patterns.sh`.

Limites técnicos editáveis por ambiente: `MTF_PATTERNS_CONCURRENCY`, `MTF_PATTERNS_MEMORY_KB`, `MTF_PATTERNS_TASKS_PER_CHILD`, `MTF_PATTERNS_BLAS_THREADS`, `MTF_PATTERNS_JOB_SECONDS`, `MTF_PATTERNS_MAX_CANDLES`, `MTF_PATTERNS_MAX_WINDOWS`, `MTF_PATTERNS_MAX_PENDING_PER_USER`, `MTF_PATTERNS_MAX_PENDING_TOTAL`, `MTF_PATTERNS_MAX_ATTEMPTS`, `MTF_PATTERNS_DISPATCH_BATCH`, `MTF_PATTERNS_DISPATCH_SECONDS`, `MTF_PATTERNS_RETRY_SECONDS`, `MTF_PATTERNS_FEATURE_CACHE_ENTRIES`, `MTF_PATTERNS_MAX_ARTIFACT_BYTES` e `MTF_PATTERNS_PRUNE_BATCH`. Os valores efetivos devem ser inventariados no rollout, a partir do ambiente e dos schemas; este documento não os declara como orçamento aprovado para produção.

## Piloto controlado

1. Registrar revisão canônica, flags, quotas, métricas do MTF básico e orçamento de desempenho aceito. Não compartilhar workers com live/control/trading/coleta.
2. Confirmar migração, acesso privado aos artefatos, consumers das filas corretas e beat único. Testar indisponibilidade do Redis/artefatos e saturação usando o ambiente de homologação.
3. Habilitar a capacidade do servidor e, na interface, salvar explicitamente um estudo de usuário. A validação apresenta a configuração antes de gravar. As preferências operacionais não são reescritas.
4. Selecionar ativo/timeframe, abrir **Formações gráficas**, conferir timestamps, cobertura, fonte, geometria e estado. O backend usa a lista autorizada corrente; a consulta histórica não reconstrói a elegibilidade antiga da watchlist.
5. Verificar que gráficos/avaliações oficiais mantêm seu SLO com índice frio/quente, treino concorrente, fila saturada e falhas de dependências. Registrar comparação com a mesma carga e orçamento pré-declarado. Benchmark sintético não substitui esta etapa.
6. Só depois de definir contrato de preço e política de validação, solicitar **Calibrar com histórico**. Conferir relatório e razões de rejeição. Modelo reprovado é resultado válido; não publicar um percentual substituto.
7. Com artefato aprovado, solicitar nova análise de uma janela posterior ao teste. Conferir identidade do modelo, validade, drift, N efetivo e intervalo. Capturar prova autenticada em produção antes de considerar o rollout concluído.

## Monitoramento e rollback

Monitorar pendências por estado/idade, leases vencidos, falhas e duração por tipo de job, conexões, CPU/memória, tamanho dos artefatos, idade dos candles e amostra efetiva. Os resultados incluem cobertura, tempos de cálculo, hashes e situação da calibração. Alertas de infraestrutura devem acionar `MTF_PATTERNS_PAUSE_RESEARCH` primeiro; sob pressão continuada, `MTF_PATTERNS_PAUSE_ALL`. Suspensão não limpa dados nem modifica decisões operacionais. A fila de controle é independente para não esperar um treino terminar.

Rollback funcional: desligar a capacidade na API, interromper o despacho e os consumidores de pesquisa e recolher o painel. Preservar tabelas/artefatos para auditoria. Não fazer downgrade destrutivo em produção como mecanismo de rollback. A flag não interrompe um processo já em execução por si só; parar/reiniciar o serviço de pesquisa aplica a suspensão e o lease impede publicação tardia.

`retention_days` remove metadados de solicitações encerradas e seus snapshots/eventos, preservando runs de modelos e seus datasets. Datasets e objetos não são apagados automaticamente: manter inventário de referências, retenção auditável e limpeza de órfãos por procedimento controlado. Não aplicar TTL cego no bucket que apague dados usados por um modelo vigente.

## Reproduzir verificações locais

Com dependências Python do backend e Node do frontend instaladas:

```bash
PYTHONPATH=backend python -m pytest backend/tests/test_mtf_patterns.py
MTF_TEST_DATABASE_URL=postgresql+psycopg://USER:PASSWORD@HOST/mtf_chart_test PYTHONPATH=backend python -m pytest backend/tests/test_mtf_patterns_postgres.py
PYTHONPATH=backend python backend/scripts/benchmark_mtf_patterns.py --output /tmp/mtf-patterns-benchmark.json
cd frontend
npm run build
npm run start -- -p 3000
```

Em outro terminal, no frontend:

```bash
npx playwright install chromium
MTF_PATTERN_FIXTURE=/tmp/mtf-patterns-benchmark.json.fixture.json MTF_PATTERN_UI_OUTPUT=/tmp/mtf-patterns-ui.json node tests/mtfPatterns.ui.cjs
```

O teste PostgreSQL recusa database sem o nome de teste esperado e cria/remove seu próprio schema. O teste de navegador usa dados sintéticos e não envia alterações ao ambiente de produção.
