# Ajuste gradual das etapas MTF

Em Gráfico MTF → Configuração → Avançado, cada botão desativa em lote as
exigências estratégicas de sua etapa. A ação altera apenas o rascunho até
Validar e revisar → Confirmar e salvar. Desfazer restaura o rascunho anterior
à última desativação, inclusive após mudar de aba.

ARMADO inclui sua árvore E/OU, vetos personalizados, direção do ativo/Bitcoin,
lateralidade, spread máximo, alinhamento e integridade. GATILHO inclui sua
árvore, rompimento do LH, geometria/distância do stop e mínimos de retorno/risco.
O catálogo `stage_filters` do backend é a fonte da relação exibida na interface.
Instâncias dos indicadores, parâmetros numéricos, grupos e IDs são preservados.
Cada condição reativada volta a restringir sua etapa; não há chave geral que
ignore condições reativadas. Os novos interruptores de mínimos do stop e RR
preservam seus limiares ao desativar.

O modo é explicitamente habilitado por `progressive_filters.enabled` e permite
árvores totalmente desativadas somente com a autorização `armed_allow_empty`
ou `trigger_allow_empty` correspondente. Configurações existentes continuam
sem o modo; seus hashes e decisões não mudam na publicação.

O universo do Consolidado permanece nos aprovados do perfil M5, com seu score
canônico. Falta de dados atuais continua pendente. Sem plano válido, um Armado
permanece Armado com “Aguardando plano” e não origina simulação. Um gatilho sem
filtros tem rótulo explícito e não inventa um padrão de candle. Condições de
GATILHO pendentes não apagam um ARMADO válido no modo gradual.

O feed consolidado inclui ARMADO e GATILHO, sempre com o estado real. Nova
simulação Shadow no modo gradual exige plano válido e publicação vigente.
Seu snapshot congela a configuração da observação, estados ativos e parâmetros.
Histórico e posições abertas não são recalculados; ordens reais continuam sem
autorização. As políticas próprias de entrada/saída e capacidade do Shadow
continuam vigentes.

Salvar uma alteração efetiva do modo agenda atualização do Consolidado por
usuário, ativo, corte e hash, na mesma transação da configuração. Repetição não
insere outro trabalho; um hash superado é descartado. O publicador existente
recupera entregas pendentes. Salvar sem alterações não agenda processamento.

Validação: testes de motor, esquema, integração PostgreSQL, projeção consolidada,
congelamento Shadow, deduplicação e interface local em desktop/celular. A
validação em produção deve usar rascunhos e preservar a configuração ativa.
