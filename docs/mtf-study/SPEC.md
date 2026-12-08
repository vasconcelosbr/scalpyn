# PROMPT ÚNICO — Gráfico MTF do Scalpyn: setup de repique em suporte, probabilidade empírica e visão executiva

> **Como executar:** comece **somente pela Fase 0**, que é só leitura, e **pare** ao entregar o relatório. Nenhuma fase seguinte começa sem aprovação explícita do operador. Nada deste documento foi executado ainda.
>
> **Escopo:** pesquisa, coleta, perfil candidato em shadow e UI.
>
> **Fora do escopo (decisões de arquitetura separadas):**
> - mudanças de execução (ex.: IOC → POC);
> - promoção de perfil;
> - integração operacional;
> - alteração do gate de score ou do dimensionamento em produção.

---

## 1. Contexto

### 1.1 Operador (contexto, não parâmetro)

- Opera comprado (long) em perpétuos USDT da Gate, normalmente a 10×, buscando **+0,3% de variação de preço**.
- Alavancagem, tamanho e gate de score **operacionais** permanecem como estão.
- Taxas informadas: **maker 0%**, **taker 0,0375% por lado**. Confirmar na Fase 0.

### 1.2 Setup estudado: repique em suporte (reversão em range)

| Camada | TF | Papel |
|---|---|---|
| Regime | 1D e 4H | taxonomia da seção 6.2 |
| Zona (ARMADO) | 1H | preço perto do suporte, com espaço até a resistência |
| Gatilho | 15m (5m se 15m não for viável) | padrão de rejeição/engolfo de alta no candle fechado |
| Alvo | — | +0,3% |
| Stop | — | estrutural (seção 6.5) |

### 1.3 Execução identificada em revisão de código (worktree `mtf-visual-summary`; **não confirmada em produção**)

- Entrada `tif="ioc"` (taker).
- Stop disparado por **mark price**.
- Alvos são gatilhos que enviam **ordem a mercado**.
- Há saídas parciais e trailing (`futures_position_manager.py`).
- O contrato de pesquisa atual é **spot**, com desfecho no preço de fechamento e sem custos (`mtf_patterns/config.py`).

Cenários usados no estudo:
- **E0:** "setup proposto simulado com as características de execução atuais" (IOC, disparo por mark, saídas a mercado). **Não** é a reprodução da estratégia operacional, que tem parciais e trailing.
- **E1:** hipótese maker (POC). Só é reportado; **não aprova nada**.

### 1.4 Referência simplificada de empate (só para UI; TP ou SL, sem timeout, funding nem slippage)

| Stop | Nulo simplificado (primeira passagem) | Empate E0 | Empate E1 (hipotético) |
|---|---|---|---|
| 0,20% | 40,0% | 55,0% | 44,2% |
| 0,30% | 50,0% | 62,5% | 52,9% |
| 0,50% | 62,5% | 71,9% | 64,2% |

Esta tabela **não é critério de aprovação** (ver 7.6).

---

## 2. Regras invioláveis

1. Shadow e pesquisa **sem acesso a caminhos de ordem** (com teste).
2. **Temporalidade**
   - Features: só valores com `available_at ≤ decision_time`.
   - Rótulos: calculados depois da decisão; **nunca** voltam como entrada.
   - Treino: só rótulos resolvidos **e** disponíveis ao sistema até o corte (`label_resolved_at ≤ training_cutoff` e `label_available_at ≤ training_cutoff`).
   - Distinguir `available_at_reconstructed` (backfill) de `available_at_observed` (produção). Backfill não prova quando o sistema teria recebido o dado, e features só reconstruídas não sustentam veredito de validação completa.
   - Pivôs, zonas e formações só existem após os candles de confirmação.
3. **Nada imputado.** Ausência = `UNAVAILABLE` + `absence_reason`. Nunca usar valor atual no lugar de histórico (ex.: spread).
4. **"Probabilidade"** só com a condição explícita (cenário, horizonte, população), N efetivo e status de calibração. **A confluência nunca é probabilidade.**
5. **Versionamento**
   - `spec_hash` = contratos + política + catálogo de features + versão do simulador. Identifica o estudo.
   - `run_id` = `spec_hash` + manifesto de dados + commit + sementes. Identifica cada execução; configurações diferentes nunca compartilham `run_id`. A coleta contínua gera novos `run_id`, não novos estudos.
6. **Política estatística própria `mtf_study_v1`.** Não reutilizar a `analysis_only_v1`, que pertence ao módulo bayesiano e proíbe criação de candidato e shadow.
7. Elegibilidade, N mínimo, limiar econômico, priors, intervalos e critérios de calibração são **fixados antes** de qualquer contagem ou exame de resultado. **Não podem ser ajustados** para aumentar amostra ou passar em gates.
8. Veredito pré-registrado e mutuamente exclusivo (7.7).

---

## 3. Fase 0 — Descoberta (read-only; parar e aguardar aprovação)

Responder com caminho de arquivo, linha e evidência (query ou trecho), **confirmando em produção**.

**Execução**
1. TIF, tipo e preço de gatilho da entrada, do alvo e do stop; saídas parciais e trailing; distribuição de latência entre sinal e envio; tratamento de rejeições, parciais e cancelamentos.
2. Taxas efetivas de futuros via API da conta. Regra de funding: cobrança pela posição mantida no **instante da liquidação**, não por rateio de tempo.
3. Independência entre o motor de dimensionamento, o gate de score e o perfil MTF.
4. Qual instrumento o MTF usa hoje (spot `BTC_USDT` ou perpétuo).

**Dados**

5. Para o perpétuo BTC_USDT: cobertura, lacunas e **interseção** entre trades/last 1m e 5m, mark 1m e 5m, funding e OI históricos. Para cada série, dizer se o `available_at` é observado ou só reconstruível. A existência de um endpoint não comprova a profundidade histórica.
6. Se indicadores e padrões de gatilho podem ser avaliados em 15m. O catálogo atual tem instâncias em 1H/4H/5M; em 15M, só ATR.
7. Causa do alerta "Indicadores canônicos ou histórico incompletos".
8. Onde a extensão 1D (EMA50 em ATR) é calculada e se é persistida com `available_at`.

**Regras, taxonomia e UI**

9. Campos existentes de direção, classificação, suficiência de pivôs e integridade. Confirmar que pivôs insuficientes retornam RANGE (`mtf_chart_engine.py`) e que "Estrutura mista" é apresentação de RANGE (`mtfStructure.ts`). Registrar que `structure.force` identifica padrões de candle, **não** integridade.
10. Instabilidade do score do perfil no mesmo candle fechado (observado: 60,8 → 37,6 → 63,2 entre 11:10 e 11:18) e a origem nos componentes 5M/15M (`ms_above_ema200_5m`, `zn_low15m_*`).
11. Bug de UI: itens desativados (ex.: `near_support`) listados como pendentes.
12. Formações conflitantes no mesmo candle (fundo duplo e topo duplo "em formação" ao mesmo tempo).

**Viabilidade amostral**

13. **Antes da contagem**, aprovar a configuração provisória (5.5) e o dimensionamento por poder (5.4).
14. Três contagens distintas:
    - **(a) Histórica parcial:** decisões do candidato com os filtros sem histórico (spread, score congelado) declarados como ausentes.
    - **(b) Taxa forward completa:** decisões do candidato desde o início da coleta.
    - **(c) Projeção de prazo:** até o N do teste forward, condicionada a (b), ou a (a) com ressalva explícita enquanto (b) não existir.
15. Opções de pooling multiativo (efeito por ativo, dependência de calendário compartilhada), **sem** expandir o universo automaticamente.

**Entregável:** `RELATORIO_FASE0_MTF.md`. **Parar.**

---

## 4. Fase 0.5 — Contrato mínimo e teste de fumaça (decisão de continuidade, não veredito)

**4.1 Contrato mínimo congelado (antes de rodar)**
- entrada E0;
- stop (mark se houver; senão, declarar "last como proxy");
- alvo;
- relógio da operação (5.2);
- custos;
- configuração provisória (5.5).

**4.2 Fumaça:** replay nos dados existentes, uma posição por vez, sem tuning. Reportar N, P&L líquido médio aritmético com intervalo bootstrap e comparação com o nulo.

**4.3 Classificação:**
- **completa:** todos os insumos essenciais presentes;
- **parcial:** insumo ausente declarado;
- **não avaliável.**

**4.4 Isolamento:** os dados da fumaça pertencem ao **desenvolvimento** e nunca ao teste final, que é forward.

Se o limite superior ficar claramente abaixo de τ, apresentar ao operador antes de seguir.

**Entregável:** `RELATORIO_FUMACA_MTF.md`.

---

## 5. Fase 1 — Contratos

### 5.1 Instrumento

Contrato de perpétuo versionado, **separado** dos estudos spot existentes, que são preservados. Exchange, mercado, contrato, moeda de liquidação e tipo de preço (last/mark/index) são propagados para coleta, consultas, caches, features, rótulos, chaves e hashes.

### 5.2 Execução (E0 e E1)

| Item | Definição |
|---|---|
| Relógio único | **Validade da ordem** a partir da decisão (W). **Encerramento** a partir do **primeiro preenchimento** (H). Métricas por operação e por oportunidade usam o **mesmo resultado executado**; muda só o denominador. Horizontes diferentes só em contrafactuais rotulados |
| Entrada E0 | IOC no próximo preço após `decision_time` + latência (distribuição da Fase 0) + slippage |
| Entrada E1 | POC enviada após o `available_at` do gatilho; rejeição post-only; preenchimento só por **travessia ≥ 1 tick**; parciais; cancelamento por validade, com corrida cancelamento × execução; proteção imediata da quantidade preenchida |
| Stop | Disparo pela série de **mark price**; execução ao **last** + slippage (taker) |
| Alvo | Referência = last. E0: gatilho → mercado (taker + slippage). E1: POC com modelo de travessia; sem execução até H → saída a mercado |
| Parciais | Preenchimentos adicionais só até o fim de W; o lote inteiro fecha no mesmo relógio; P&L ponderado pela quantidade |
| Rejeição ou sem preenchimento | Resultado "sem posição": P&L 0, custo 0 (POC). Entra no denominador por oportunidade, não no por operação preenchida |
| Timeout | Saída a mercado em H |
| Funding | Por evento de liquidação, se houver posição aberta no instante |
| Ambiguidade | Entrada e saída, ou TP e SL, na mesma vela → TF menor. Se persistir: **pior caso** no critério econômico e melhor caso reportado à parte |
| Dados incompletos | Observação excluída com motivo e contada na cobertura. Acima do limite da política → `NOT_EVALUABLE: coverage` |
| Nomenclatura | Comparação preenchidas × não preenchidas = **resultado contrafactual simulado** (investiga seleção adversa; não mede execução real). OHLCV não prova fila nem quantidade: o E1 só se valida em forward com evidência de ordens, e o modo dessa validação é decisão do operador |

### 5.3 Nulo (mesmo evento do estimador)

- **Processo conjunto** last + mark: bootstrap estacionário de blocos de **barras de 1m completas** (OHLC de last relativo ao close anterior, mais a base mark − last), tiradas dos mesmos timestamps. Log-retornos close-a-close centrados em média zero (**drift zero no log-preço**).
- **Intrabar:** toques avaliados contra high/low de cada barra simulada; barra que toca as duas barreiras = pior caso, a mesma convenção do rótulo.
- **Mesmos estados do estimador:** W, preenchimento/rejeição, parciais, latência, slippage, disparo por mark e relógio único.
- Saídas por observação: `p_null_fill_i`, `p_null_TP_i | fill`, `p_null_SL_i | fill`, `p_null_TO_i | fill`, P&L nulo esperado.
- Blocos amostrados só de dados anteriores ao `decision_time`.
- Não multiplicar uma probabilidade de resolução em horizonte finito por uma probabilidade direcional de horizonte ilimitado.

### 5.4 Política `mtf_study_v1` (fixada antes de examinar o teste)

| Parâmetro | Valor declarado |
|---|---|
| Limiar econômico τ | +0,02% do nocional por operação, líquido |
| Intervalos | 90% bilaterais (o limite inferior equivale a 95% unilateral) |
| Bootstrap | estacionário, bloco médio de 1 dia, 5.000 reamostragens, semente fixa |
| Prior | β ~ Normal(0; 0,5) na escala logit |
| Dependência | efeito aleatório por dia; em pooling, dia compartilhado entre ativos + efeito por ativo |
| Embargo e purga | janela completa do evento (W + H) + 1h |
| Calibração | inclinação ∈ [0,8; 1,2]; \|intercepto logit\| ≤ 0,1; Brier Skill Score > 0 contra o nulo |
| Desenho de validação | **Desenvolvimento** = histórico (treino 0,75 / validação 0,25). **Teste final** = período **forward** com validação completa |
| Poder | 80%, com confiança unilateral de 95% |
| Desenho sequencial | Análises interinas no teste a cada 25% do N planejado; gasto de α tipo O'Brien-Fleming; **parada por futilidade** se o poder condicional for < 20%; sem parada por eficácia antes de 50% do N |
| Exclusão máxima por dados incompletos | 10% |

**Dimensionamento do teste forward** (aproximação normal para planejamento; σ = 0,35% por operação; τ = 0,02%). O poder real do bootstrap é verificado por simulação nesta fase.

| Edge verdadeiro hipotético | Δ sobre τ | N efetivo de decisões no teste |
|---|---|---|
| +0,05% | 0,03 p.p. | 842 |
| +0,10% | 0,08 p.p. | 119 |
| +0,15% | 0,13 p.p. | 45 |

Os números se referem ao teste, já descontadas exclusões, purga e embargo. O desenvolvimento é dimensionado à parte. **Efeito planejado: +0,10%**, a confirmar pelo operador na aprovação da Fase 0. Alterar esse valor exige nova versão de spec.

### 5.5 Configuração provisória (aprovada antes da contagem; não otimizada)

| Parâmetro | Valor |
|---|---|
| k (`zone.distance_atr` máximo) | 0,5 ATR(1H) |
| m (margem do stop) | 0,2 ATR(TF do gatilho) |
| Buffer da resistência | resistência 1H ≥ entrada × (1 + 0,3% + 0,1%) |
| Faixa de distância do stop | [máx(0,5 ATR do gatilho; 0,12%); 0,30%] |
| RR líquido mínimo (E0) | 0,6 (stop ≤ ~0,30% com ganho líquido de 0,225%) |
| W (validade da ordem) | 1 candle do TF do gatilho |
| H (encerramento) | 1h a partir do primeiro preenchimento (sensibilidade de 2h pré-registrada) |
| `allow_mixed_structure` | false |
| Spread máximo | 0,2% |
| Idade máxima dos candles | 1× TF + tolerância (1H ≤ 65 min; 4H ≤ 4h05; 1D ≤ 24h05) |

---

## 6. Fase 3 — Perfil candidato em shadow (regras)

> A Fase 2 (coleta) está na seção 8 e pode rodar em paralelo.

### 6.1 Dados (bloqueiam com motivo; fora da visão executiva, presentes na auditoria)

- Candles e ATR disponíveis por TF.
- Idade dentro do limite.
- Spread disponível.
- Validações explícitas (antes "asserts"): stop > 0, risco líquido > 0, plano calculado. Cada falha **bloqueia a decisão e registra o motivo**.

### 6.2 Regime: taxonomia

| Campo | Valores |
|---|---|
| direção | UP, DOWN, **NEUTRAL** (range válido, sem direção), UNAVAILABLE (informação insuficiente) |
| classificação | TREND, RANGE, MIXED (range em expansão, HH e LL) |
| suficiência de pivôs | SUFFICIENT, INSUFFICIENT |
| integridade | OK, FAIL (definida na Fase 0) |

**Combinações (1D e 4H, avaliadas separadamente):**

| Suficiência | Integridade | Direção | Classificação | Decisão |
|---|---|---|---|---|
| INSUFFICIENT | qualquer | qualquer | qualquer | Bloqueia (dados) |
| qualquer | FAIL | qualquer | qualquer | Bloqueia (integridade) |
| SUFFICIENT | OK | UNAVAILABLE | qualquer | Bloqueia |
| SUFFICIENT | OK | DOWN | qualquer | Bloqueia (regime) |
| SUFFICIENT | OK | UP ou NEUTRAL | TREND ou RANGE | **Permite** |
| SUFFICIENT | OK | UP ou NEUTRAL | MIXED | Só se `allow_mixed_structure = true`. O shadow registra as duas decisões |

Mais:
- spread máximo (`UNAVAILABLE` no histórico);
- tendência do BTC só para altcoins.

### 6.3 ARMADO

- `near_support` ativo: `zone.distance_atr ≤ k`.
- Espaço até a resistência 1H ≥ alvo + buffer. Sem espaço, não há trade.

### 6.4 GATILHO

`candle_trigger` (padrões ENGULF_BULL, PIN_BULL, MARUBOZU_BULL) no TF do gatilho, avaliado **só no candle fechado**. Um grupo, exibido uma vez.

### 6.5 Plano

- **Âncora do stop:** último fundo confirmado no TF da zona, abaixo da entrada e dentro da faixa da zona; havendo vários, o mais recente. Sem âncora, não há trade.
- **Stop** = âncora − m × ATR(gatilho).
- Fora da faixa de distância → `PLANO INVÁLIDO (geometria)`.
- RR líquido abaixo do mínimo no E0 → `PLANO INVÁLIDO (custo)`.
- **Alvo:** +0,3% fixo, separado da resistência (que só atua em 6.3).

### 6.6 Score (só no candidato e na sua apresentação)

O candidato avalia o gate de score sobre um **snapshot congelado no fechamento** do candle do gatilho. O gate operacional em produção **não é alterado**. A divergência entre o score congelado e o ao vivo é registrada para diagnóstico.

### 6.7 Uma posição por vez

Nenhuma nova decisão enquanto houver posição simulada aberta ou ordem pendente no mesmo ativo.

### 6.8 Destino dos 32 itens da tela atual

| Itens atuais | Destino |
|---|---|
| Candles/ATR disponíveis e idade (1D/4H/1H); spread disponível | Grupo "Dados" (6.1), com idade apertada para 1× TF |
| Veto de lateralidade 4H (≠ Lateral) | Substituído pela taxonomia 6.2 |
| Veto de baixa 1D | Mantido dentro de 6.2 |
| Direção 1D = Alta; direção 4H = Alta | Removidos (cobertos por 6.2) |
| Integridade 1D e 4H | Incorporadas a 6.2 |
| Tendência estrutural do BTC | Só para altcoins |
| Spread máximo | Ativado (0,2%) |
| `near_support`; condições para armar | ARMADO ativo (6.3) |
| Condições do gatilho; `candle_trigger` | Fundidos (6.4) |
| Critério de score do perfil | Snapshot congelado (6.6) |
| Stop positivo; risco líquido positivo; plano disponível | Validações explícitas (6.1), só na auditoria |
| Alvos estruturais ≥ 2 | Removido (alvo único) |
| Distância mínima do stop em ATR | Medida em ATR do gatilho (faixa 5.5) |
| Distância máxima do stop | Ativada (faixa 5.5) |
| RR bruto; retorno líquido positivo no alvo | Removidos; substituídos pelo RR líquido |
| Retorno/risco líquido mínimo | Ativado (5.5) |
| Fechamento supera o LH operacional | Removido (setup de rompimento) |
| Stop abaixo do fundo operacional | Ativado como âncora (6.5) |
| Stop abaixo do suporte 4H que armou | Removido (largo demais para alvo de 0,3%) |

---

## 7. Fase 4 — Estudo estatístico

### 7.1 Três populações (nunca misturadas)

| População | Definição | Uso |
|---|---|---|
| **P1 · Oportunidades de contexto** | Regime + ARMADO válidos no fechamento do candle do gatilho, com ou sem gatilho | Efeito do gatilho (presença × ausência). Sem gatilho: rótulo **contrafactual**; nunca vira operação do candidato |
| **P2 · Ordens hipotéticas** | P1 com gatilho e regra de entrada | Execução: preenchimento e seleção adversa contrafactual |
| **P3 · Decisões do candidato** | P2 aprovadas por todos os filtros (score congelado, plano, custo, spread), uma posição por vez | **Única população do veredito** |

### 7.2 Rótulos

- Desfechos até H: TP, SL, TIMEOUT, NO_FILL (E1), AMBIGUOUS.
- Barreiras em **log-preço** na simulação.
- O critério econômico usa **P&L líquido aritmético em % do nocional preenchido**, nunca a média de log-retornos.
- O rótulo usa o instrumento operado (perpétuo).

### 7.3 Modelo (v1, binário)

- **Probabilidade primária:** P(TP até H | preenchida), em P2/P3.
- **À parte:** P(preencher | decisão), com rejeições e não preenchidas no denominador.
- **Por oportunidade:** o produto das duas, com o nulo correspondente.

logit(p_i) = logit(p_null_TP_i | fill) + β·x_i + u_dia(i) [+ v_ativo(i) em pooling]

- x em P2/P3 = {terço de `zone_distance_atr`}, estratificado por terço de ATR. **`trigger_present` não entra**, porque é constante nessas populações.
- O efeito do gatilho é estimado em P1, numa análise separada.
- Dia ainda não observado: u = 0, integrando sobre a variância do efeito de dia; nenhum resultado do próprio dia.
- Timeouts e o P&L de timeout são reportados à parte.
- Multinomial só em versão futura, com offsets especificados.

### 7.4 Dependência

Reportar sempre:
- `n_observations`;
- `n_clusters` (dias, ou dia × ativo);
- **N efetivo do retorno** = n × [Var_iid(média) ÷ Var_bootstrap(média)], com as duas variâncias do **mesmo estimador**; Var_iid(média) = s² ÷ n.

Regras:
- O N efetivo do retorno não é apresentado como N efetivo da probabilidade. Para a probabilidade, usar o ESS da posterior, rotulado à parte.
- **Intervalos nomeados:** "credibilidade (bayesiano)" para probabilidades e β; "bootstrap" para o retorno.
- Dependência tratada no modelo (efeito de dia) e nos intervalos (bootstrap estacionário). Sem união encadeada de janelas.
- **Pooling:** o bootstrap reamostra os **mesmos blocos de calendário conjuntamente** para todos os ativos.

### 7.5 Separação

- **Desenvolvimento** (histórico, inclusive a fumaça): treino 0,75 / validação 0,25, com purga e embargo.
- **Teste final:** período forward após o congelamento, com análises interinas pré-registradas.
- Cortes, percentis e transformações só no treino. Seleção de candidatos e ajuste do calibrador só no desenvolvimento.
- Modelo e calibrador **congelados antes** do início do teste.
- Todos os candidatos testados são registrados.

### 7.6 Critério econômico

- Métrica: média do P&L líquido por decisão de P3 preenchida, com intervalo bootstrap de 90%, no teste, cenário E0.
- Inclui timeouts, custos, funding, slippage e ambiguidades no pior caso.
- Reportar também por oportunidade (P1), como contexto.
- O E1 é reportado como hipótese.

### 7.7 Veredito (mutuamente exclusivo, mesmo τ)

1. **Avaliabilidade.** Se falhar cobertura, contrato, calibração ou N mínimo → **`NOT_EVALUABLE`**, com o motivo. Não é evidência de ausência de edge.
2. **Se avaliável:**
   - **APPROVED:** limite inferior > τ;
   - **INSUFFICIENT SIGNAL:** limite superior < τ;
   - **INCONCLUSIVE:** o intervalo contém τ.
3. **Escopo do veredito:**
   - pesquisa histórica parcial recebe no máximo **`PROMISING (parcial)`**;
   - **APPROVED só com validação forward completa**;
   - em pooling, a aprovação agregada não se transfere para cada ativo.

---

## 8. Fase 2 — Coleta forward e replay (pode começar após a aprovação da Fase 1)

1. Snapshots append-only no Scalpyn, com chave `(exchange, market, contract, timeframe, candle_close_at, source, producer_version)`, mais `available_at_observed` e `absence_reason`.
2. Fontes:
   - livro e spread;
   - fluxo de capital do Scalpyn;
   - Fear & Greed;
   - **mdatahub**.
3. **Contrato do mdatahub (só dados; não calcula probabilidade):** endpoint que entrega snapshots **incondicionais**, de ativos aprovados ou não, para um universo fixo, por fechamento de 5m/15m/1H. Conteúdo: G0–G6 (fluxo comprador, desbalanceamento do livro, slippage, OI, funding, basis, long/short, liquidações), mais identidade do instrumento, timeframe, `captured_at`, `config_version` e versão do produtor.
4. **Replay determinístico:** o mesmo `run_id` reproduz as mesmas decisões.
5. Rótulo de cada conjunto de resultados:
   - **Pesquisa histórica parcial:** filtros sem histórico ficam `UNAVAILABLE`.
   - **Validação forward completa:** todos os filtros com dado observado.

---

## 9. Fase 5 — Catálogo de features e confluência

### 9.1 Catálogo

**Núcleo**
- `trigger_present`, `trigger_pattern` (só em P1).
- `zone_distance_atr`.
- Posição no range 1H.
- `zone_rejection`, `zone_touches`, `zone_age`.
- Taxonomia de regime.
- `ext_1d_ema50_atr`.

**Controle de volatilidade** (explica P(resolver), não a direção)
- ATR% do TF do gatilho.
- Percentil de `bb_width`.
- ATR 15m ÷ ATR 1H.
- Hora UTC e dia da semana.

**Candidatos** (um por família, entram um de cada vez, só no desenvolvimento)
- DI+ − DI− normalizado.
- `macd_histogram_pct` e `macd_histogram_slope`.
- RSI 14.
- Distância à EMA21 em ATR.
- `vwap_distance` em ATR.
- `volume.ratio`.
- Anatomia do candle do gatilho.
- Retorno das últimas 1h/4h em ATR.
- Distância a número redondo.
- EMA50 × EMA200 no 4H.

**Derivativos** (backfill possível, `available_at` reconstruído): variação de OI e funding.

**Contexto sem histórico** (só forward; entra no estimador ao atingir o N mínimo): fluxo, livro, Fear & Greed, mdatahub G5/G6.

**Excluídos:**
- **Score do perfil como feature.**
- Níveis em preço absoluto.
- OBV em nível.
- RSI 6/12/24, Stoch K/D, EMAs 5/9/10/30, ADX_ACCELERATION, PSAR.
- Indicadores 5M como estado.
- Candle 1D em formação.
- Saídas do sistema (probabilidade, plano, alvo).

### 9.2 Confluência 0–100 (leitura, não probabilidade)

- Cada feature direcional é mapeada para `s_i ∈ [−1, +1]` conforme uma hipótese de sinal declarada. Exemplos:
  - terço inferior do range +1, superior −1;
  - rejeição no suporte +1, na resistência −1;
  - regime UP +1, NEUTRAL 0, DOWN −1.
- Features de hipótese ambígua (ex.: extensão 1D) entram com peso 0.
- Pesos iguais por família.
- `confluencia = 50 + 50 × Σ(w·s) / Σ(w disponíveis)`.
- `cobertura = Σ(w disponíveis) / Σ(w total)`. Abaixo do mínimo: "Confluência indisponível".
- Controles de volatilidade não entram.
- O calibrador confluência → probabilidade é ajustado no desenvolvimento e congelado antes do teste, com calibração própria reportada. A aprovação do modelo com offset não valida o calibrador.
- Hipótese com sinal contrário ao observado é **reportada**, nunca invertida automaticamente.

---

## 10. Fase 6 — UI: visão executiva com detalhe sob demanda

**Objetivo:** em até 5 segundos e sem rolar a tela, responder:
1. Posso entrar?
2. O que bloqueia?
3. O que falta acontecer?
4. Quanto arrisco e quanto ganho?
5. Qual a chance, e ela é confiável?

Qualquer regra fica a no máximo 2 cliques.

### 10.1 Nível 1: dois estados independentes

**Sinal** (calculado e **congelado no fechamento**). Precedência:
1. `DADOS INDISPONÍVEIS`
2. `BLOQUEADO PELO REGIME`
3. `BLOQUEADO PELO SCORE` (com o critério e o valor congelado visíveis)
4. `AGUARDANDO ZONA`
5. `NA ZONA · AGUARDANDO GATILHO`
6. `PLANO INVÁLIDO (geometria | custo)`
7. `ELEGÍVEL`

No shadow, o último aparece como `ELEGÍVEL (SIMULADO) · sem autorização operacional`.

**Operação** (atualizado **imediatamente**):
- sem posição;
- ordem enviada, rejeitada, parcial ou preenchida;
- em posição, com proteção ativa ou **perdida**;
- dado vencido;
- falha de conexão.

Problemas operacionais **nunca** esperam o fechamento do candle.

Completam o nível 1:
- ativo, instrumento (perp) e preço;
- **uma frase "o que falta"** com o primeiro bloqueio, em linguagem de mercado (ex.: "Falta: preço recuar até a zona 47.256–47.305 (−0,7%)");
- contagem até o fechamento do candle do gatilho, com o selo "ao vivo · não gera sinal" no candle em formação.

### 10.2 Nível 2: cinco cartões clicáveis (funil)

| Cartão | Número principal | Apoio |
|---|---|---|
| Regime | Permite / Bloqueia | estrutura 1D e 4H |
| Zona 1H | distância ao suporte em ATR | na zona / longe / sem suporte |
| Gatilho | Presente / Aguarda | padrão ou "depende da zona" |
| Plano | alvo +0,30% | stop % · RR líquido |
| Chance | P(TP) com intervalo, ou "n/c" | nulo da observação · empate simplificado (rotulado) |

- Estado com **ícone + texto + cor**, nunca só cor.
- O cartão do **primeiro bloqueio vem selecionado**.
- O cartão Chance mostra a condição exata e o N efetivo, por exemplo: "P(TP até 1h | decisão do candidato, E0, BTC perp) = x% [credibilidade 90%] · N efetivo = n · calibrada/não calibrada".
- A confluência nunca é o número principal do cartão Chance.

### 10.3 Nível 3: detalhe (ao clicar)

- Linhas rótulo → observado → limite, em PT-BR de mercado, **sem IDs internos**.
- Rodapé: regra, `config_version`, fonte e `available_at`.
- Deep link por URL (`?detalhe=zona`).

### 10.4 Nível 4: auditoria (recolhido)

- Todas as regras, incluindo validações de dados.
- JSON de evidências, `spec_hash`, `run_id`, cobertura.
- Contexto sem histórico, histórico de avaliações e replay.

### 10.5 Gráfico

- **Modo executivo:** candles, faixas de suporte e resistência, linhas de entrada, stop e alvo.
- **Toggle "Analista":** EMAs, osciladores, pivôs, formações.

### 10.6 Padrões transversais

- Números sempre com unidade e referência (%, ATR, USDT), com arredondamento consistente.
- Horário relativo no nível 1 e absoluto no detalhe.
- Itens desativados **nunca** aparecem como pendentes.
- Atualização sem "piscar": só muda o que mudou; o estado do sinal só muda no fechamento.
- Responsivo: no mobile, os cartões viram lista e o detalhe abre abaixo do cartão.

### 10.7 Aceite da UI

- Com 5 telas reais (um caso por estado), "posso entrar, e se não, por quê?" é respondido **só pelo nível 1**.
- Falha operacional aparece imediatamente.
- Qualquer item a ≤ 2 cliques.
- Nenhum JSON, ID ou hash acima do nível 4.
- Mesmo dado, mesmo número em todos os níveis (fonte única por campo).

---

## 11. Sequência e autorizações

1. **Fase 0** (descoberta) → **parar**.
2. **Fase 0.5** (contrato mínimo + fumaça) → decisão do operador.
3. **Fase 1** (contratos 5.1–5.5) → aprovação.
4. **Fase 2** (coleta forward e replay; pode começar logo após a aprovação da Fase 1).
5. **Fase 3** (candidato em shadow).
6. **Fase 4** (estudo; teste forward com análises interinas).
7. **Fases 5 e 6** (confluência e UI).
8. **Fora do escopo:** execução, promoção, integração operacional, gate de score e dimensionamento em produção.

## 12. Testes obrigatórios

- Sem informação futura em features, pivôs, zonas, formações e score; rótulos nunca como feature; treino só com rótulos resolvidos e disponíveis até o corte.
- Entrada posterior ao `available_at` do gatilho; nenhum TP antes do preenchimento; uma posição por vez em P3.
- Parciais, rejeições post-only, cancelamentos (com a corrida), gaps e ambiguidades.
- Stop por mark e execução ao last; funding por evento.
- Separação spot/perp em chaves, caches e hashes.
- Mesmo `run_id` → mesmas decisões.
- Shadow sem acesso a ordens.
- Dado vencido e falha operacional refletidos imediatamente na UI.
- Cortes e calibrador ajustados sem acesso ao teste.
- Vereditos sem sobreposição; histórico parcial nunca APPROVED.
- Itens desativados fora da lista de pendentes.

## 13. Entregáveis

1. `RELATORIO_FASE0_MTF.md` (com parada), incluindo viabilidade e projeção de prazo.
2. `RELATORIO_FUMACA_MTF.md`.
3. Contratos de instrumento, execução, nulo, política `mtf_study_v1` e configuração provisória.
4. Coleta forward, contrato do mdatahub e replay determinístico.
5. Perfil candidato em shadow.
6. `RELATORIO_ESTUDO_MTF.md`:
   - P1, P2 e P3 separadas;
   - n, clusters e N efetivo;
   - P&L líquido (E0 e E1);
   - contrafactual simulado;
   - calibração do modelo e da confluência;
   - candidatos testados;
   - veredito e escopo.
7. UI conforme a seção 10.

## 14. Não fazer

- Executar qualquer fase além da Fase 0 sem aprovação.
- Otimizar pesos, k, m, faixas de stop, RR ou τ para maximizar acerto histórico.
- Usar o score do perfil como feature.
- Incluir fluxo, livro ou Fear & Greed no estimador histórico.
- Calcular probabilidade no mdatahub.
- Alterar execução, promover o perfil ou mexer no gate de score e no dimensionamento em produção.
- Aumentar alavancagem ou tamanho com base em resultado não aprovado.
