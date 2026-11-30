# Identidade de DI Trend no perfil

`di_trend` compara DI+ > DI-. Embora booleano, herda o timeframe e o período
ADX das dependências. O editor usa a configuração editável `indicators.adx.period`,
permite revisar período/timeframe e preserva o operador, o valor booleano e a
lógica E/OU. Ausência da configuração do período impede salvar uma nova condição.
Importação e API rejeitam DI Trend sem período positivo inteiro ou timeframe.
Um período incompatível continua sendo recusado pelo contrato de execução.

Em Block Rules, `is_true` bloqueia DI+ > DI-; `is_false` bloqueia quando a
comparação é falsa, incluindo igualdade. A correção não inverte esse sentido.
`PERIOD_MISMATCH` aparece como configuração incompatível, sem sugerir ausência
de dados de mercado. Observações históricas e operações existentes são preservadas.

A correção de uma regra salva deve usar a API governada com versão/hash esperados,
copiar somente o período do ADX configurado e verificar nova avaliação persistida.
