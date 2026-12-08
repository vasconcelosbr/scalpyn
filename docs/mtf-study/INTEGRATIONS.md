# Integrações do estudo spot com perfil atual

Esta continuação fecha as pendências locais de percentil, anatomia, inferência corrente e simulação de poder no desenho planejado. Preserva o M15 L3 atual, sem bloquear edição de configuração ou atualização de score. O estudo permanece observacional e sem autoridade operacional.

## Caminho de dados implementado

- O percentil de largura das bandas usa uma distribuição empírica ajustada exclusivamente no treino. Empates usam midrank. O artefato persiste valores, identidades e corte de disponibilidade. Validação e observação corrente usam esse mesmo transformador; não ajustam um percentil novo.
- A anatomia do candle é um vetor de corpo e pavios, com padronização ajustada apenas no treino e regularização conjunta. Componentes constantes são explicitamente desativados no diagnóstico. A família não é incorporada automaticamente ao modelo.
- O worker salva uma previsão separada da decisão imutável. Seleciona um artefato que já estava disponível no instante da decisão, verifica amostra/diagnósticos e calibração no desenvolvimento, compatibilidade de versão do perfil e custos e calcula o nulo da observação somente com candles anteriores.
- A leitura atual reconsulta o perfil. Previsão vencida ou incompatível com os inputs atuais é recusada. Isso invalida a estimativa antiga, não impede editar o perfil. Score não entra na matriz do modelo.
- A previsão disponível é condicional ao contexto/gatilho elegíveis e ao preenchimento hipotético. É identificada como calibrada no desenvolvimento, sem validação final prospectiva. O intervalo é da posterior; N efetivo de retorno e ESS da posterior continuam distintos.
- A simulação de poder planejado reamostra blocos de calendário, incluindo intervalos sem operações, no horizonte projetado para o N efetivo registrado. Confere o N efetivo alcançado pela variância reamostrada e reporta incerteza Monte Carlo do poder. Não chama o desenho observado de desenho planejado. A hipótese de persistência da dependência e a mutabilidade do perfil são explícitas.
- A interface mostra a probabilidade, intervalo, nulo e escopo quando disponíveis; ausências não viram zero. Em celular, o detalhe abre imediatamente abaixo do cartão selecionado. Falha de conexão e dado vencido retiram a probabilidade imediatamente na atualização correspondente.

## mdatahub: adaptador pronto, produtor externo ainda necessário

Configuração em contexto de pesquisa: `context_parameters.mdatahub_path` recebe apenas caminho sob `/api/` no host fixo `https://mdatahub.scalpyn.com`. O segredo dedicado `MDH_STUDY_API_KEY` fica no ambiente do worker, nunca no JSON da configuração ou no frontend. `mdatahub_auth_header` seleciona `X-Radar-API-Key` ou `x-api-key`. Não reutilizar credencial de exchange.

O endpoint deve entregar um snapshot BTC_USDT spot mesmo quando não existe sinal. O contrato aceito exige:

- `meta.selection = UNCONDITIONAL`, universo explícito contendo somente o instrumento solicitado e `has_more = false`.
- Instrumento idêntico ao contrato efetivo spot, timeframe, horário de captura, horário do candle fechado e versões de produtor/configuração.
- Grupos G0–G6 com estado explícito. Grupo disponível requer valor; grupo ausente ou não aplicável requer motivo. Dados de derivativos não são imputados no spot.
- Captura sem futuro e dentro da validade configurada; candle fechado até o corte da decisão.

O feed conhecido `/api/public/radar/v1/buy-pressure/minute-signals` é seletivo e não substitui esse contrato. O cliente macro existente `/api/v1/crypto/global` também não prova que fornece o snapshot exigido. Ausência de credencial, erro HTTP e contrato não atendido permanecem distinguíveis.

## Evidências externas para execução

O replay E1 existente recebe eventos observados, em ordem temporal, com disponibilidade, instrumento/decisão associados, cotações bid/ask, negócios, preenchimentos parciais, quantidades, preço e estado de proteção. Também requer tick, taxas maker/taker efetivas, slippage, latência e latência de cancelamento. A aplicação não cria essas evidências a partir de OHLC.

É necessário fornecer o export ou acesso de leitura ao produtor desses eventos e a evidência das taxas da conta. A origem de eventos enviados ao endpoint de replay permanece `CALLER_SUPPLIED_NOT_INDEPENDENTLY_VERIFIED`; preencher campos não certifica a fonte. Nenhuma ordem é enviada para produzir um caso de teste.

## O que depende de coleta futura

O worker já executa transformação, desenvolvimento, calibração, poder planejado e previsão quando suas condições são satisfeitas. A ausência de amostra elegível é um bloqueio de dados, não uma instrução para inventar resultados ou reutilizar fixtures.

Continuam dependentes de dados: treino e validação suficientes após purga/embargo, diagnósticos da posterior, calibração satisfatória, nulo não degenerado por observação, poder com dependência estimável e evidência prospectiva. O teste final de uma política fixa não é substituído pelo fluxo mutável; não há promoção automática nem bloqueio do perfil para forçar tal teste.

## Verificação

Testes de backend cobrem corte temporal, transformação sem vazamento, anatomia vetorial, inferência positiva e bloqueios por mudança de perfil/custos, fonte futura e previsão vencida, além da identidade do poder planejado. O teste PostgreSQL usa banco local descartável. Testes de interface cobrem os estados com fixtures explicitamente sintéticas, desktop/mobile, probabilidade, dado vencido e falha de conexão. Aceite sintético não comprova ocorrência de mercado; runtime e tela autenticada são conferidos separadamente após deploy.
