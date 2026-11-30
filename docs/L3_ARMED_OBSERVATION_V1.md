# Consolidado: Watchlist, Aprovados e contrato externo de observação

## Endereços preservados

```http
GET https://api.scalpyn.com/api/watchlists/l3-consolidated/assets
Authorization: Bearer <token>
```

O mesmo caminho continua disponível diretamente em
`https://scalpyn-api-production.up.railway.app/api/watchlists/l3-consolidated/assets`.
Não é necessário parâmetro novo. Autenticação e isolamento por usuário permanecem.

## Mudança de significado no mesmo endereço

O contrato externo atual é `L3_MTF_SIGNAL_OBSERVATION_V3`: inclui `ARMED` e
`TRIGGERED`, preservando o estado real de cada ativo. `WAIT`, `NO_TRADE` e leituras
inválidas ficam fora. Os campos existentes do envelope e dos itens são preservados.

O endpoint usa avaliações atuais do perfil de referência dos ativos aprovados no M5.
Não exige admissão Shadow, não usa seu limite e não acrescenta uma matriz de score.
GET não coleta nem altera dados. A lista é observacional e não autoriza ordens.

O envelope preserva `id`, `name`, `level`, `virtual`, `read_only`, `items`, `total`
e `as_of`. A semântica passa a `MTF_ARMED_OR_TRIGGERED_PROFILE_REFERENCE`, com
`observation_contract: L3_MTF_SIGNAL_OBSERVATION_V3`. Envelope e itens explicitam
`executable: false` e `execution_authority: false`.

Cada item mantém identidade do ativo e do perfil, contribuição, preço e score
do perfil; `profile_status` é `approved` e `status` é `ARMED` ou `TRIGGERED`. O objeto `mtf`
identifica a observação, perfil, estado, horário observado, fechamento do candle,
`valid_until`, qualidade e motivos de indisponibilidade. Score/preço do perfil
não são apresentados como score/preço de execução da avaliação MTF.

**Incompatibilidade intencional:** o retorno não possui a declaração antiga de
autorização executável nem emite `authorization_id`, `authorization_status`,
`expires_at` ou `shadow_id`. Consumidores devem usar esse endpoint apenas para
observação. Não basta a presença de um ativo, nem `status: ARMED`, para ordenar.
`mtf.valid_until` é validade da leitura, nunca validade de autorização de compra.
Os bloqueios de ordens permanecem ativos. Código externo não é alterado por
esta publicação; consumidores externos devem reconhecer o novo contrato e
recusar execução. Não ativar integrações de ordens para testar a consulta.

## Fonte e atualidade

A projeção lê em lote a captura mais recente do histórico completo do
`l3-consolidated`, por usuário e ativo, antes de filtrar o estado. Ela verifica
perfil de referência, hashes atuais do perfil, configuração MTF e indicadores,
versão do motor, qualidade e horários. A validade reutiliza o multiplicador de
obsolescência configurado no MTF e a duração do candle. Não se busca um Armado
mais antigo quando a captura mais recente mudou de estado ou de perfil.

Avaliação ausente, vencida, com dados pendentes ou configuração incompatível
não entra em Aprovados nem no endpoint. O ativo continua na Watchlist.
Capturas antigas e resultados futuros do histórico não são reescritos.

## Interface e compatibilidade interna

- Watchlist: lista completa anteriormente exibida em Aprovados; aba inicial.
- Aprovados: o endpoint externo usa exatamente o mesmo subconjunto de Armados e Gatilhos validado.
- Aguardando dados: conteúdo e classificação anteriores, preservados.

`/api/watchlists/l3-consolidated/profile-status` preserva `items`, `total`,
`awaiting_data_items` e `awaiting_data_count`; acrescenta `mtf` aos itens da
Watchlist, `armed_items`/`armed_count`, `triggered_items`/`triggered_count` e `signal_items`/`signal_count`. Comparações entre consultas sucessivas
devem considerar `as_of`, observação de origem e sua validade: o mercado muda.

O enriquecimento ocorre fora do carregador básico usado pela captura de histórico.
O observador MTF continua usando `load_l3_internal_candidates`, com o contrato
interno anterior, sem consumir a lista externa filtrada. Autorização e admissão
Shadow respeitam os contratos próprios. ARMADO e GATILHO, inclusive no modo
gradual, alcançam a captura normal sem depender de plano MTF, `simulation_ready`
ou contrato de publicação exclusivo de GATILHO. `simulation_ready` permanece
como metadado de compatibilidade do plano MTF, nunca como autorização Shadow.
A captura exige sua própria cotação, indicadores e plano de saída válidos. Configuração integral do MTF
é copiada da observação original, com verificação do hash, para o snapshot da
simulação. Configuração ausente ou incompatível impede a captura. Posições já
abertas e histórico não são alterados.

## Verificação

Testes de regressão em `backend/tests/test_l3_armed_observation.py` cobrem
atualidade, configuração, perfil de referência, universo sem limite Shadow,
isolamento, transições, seleção dos estados Armado/Gatilho na API e preservação do universo aprovado. Publicação desta alteração de API exige validação autenticada
dos endereços, bloqueios de
ordens preservados e registro no ledger de produção.
