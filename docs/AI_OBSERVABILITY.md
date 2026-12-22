# Observabilidade de IA — Radar ALERJ

A tabela `public.ai_processing_logs` registra metadados técnicos de cada tentativa feita pelo Worker e pelas Edge Functions. Ela não armazena prompts, textos de publicações, respostas completas ou credenciais.

## Indicadores por provedor e modelo (últimos 7 dias)

```sql
select
  provider,
  model,
  operation,
  count(*) filter (where status = 'success') as successful_calls,
  count(*) filter (where status = 'error') as failed_calls,
  count(*) filter (where status = 'skipped') as skipped_calls,
  round(
    100.0 * count(*) filter (where status = 'success')
    / nullif(count(*) filter (where status in ('success', 'error')), 0),
    1
  ) as success_rate_pct,
  round(avg(duration_ms)) as avg_duration_ms,
  percentile_cont(0.5) within group (order by duration_ms)
    filter (where duration_ms is not null) as median_duration_ms
from public.ai_processing_logs
where created_at >= now() - interval '7 days'
group by provider, model, operation
order by provider, model, operation;
```

## Principais erros

```sql
select
  provider,
  model,
  http_status,
  left(error_message, 240) as error,
  count(*) as occurrences,
  max(created_at) as last_seen
from public.ai_processing_logs
where status = 'error'
  and created_at >= now() - interval '7 days'
group by provider, model, http_status, left(error_message, 240)
order by occurrences desc, last_seen desc
limit 30;
```

## Histórico recente

```sql
select
  created_at,
  provider,
  model,
  operation,
  status,
  attempt,
  http_status,
  duration_ms,
  error_message
from public.ai_processing_logs
order by created_at desc
limit 100;
```

## Estado da fila temática

```sql
select
  status,
  count(*) as tasks,
  count(*) filter (
    where updated_at >= now() - interval '30 minutes'
  ) as updated_last_30m
from public.user_edition_analyses
group by status
order by status;
```

## Limites e interpretação

- O limitador global continua sendo `reserve_gemini_slot`, compartilhado pelos processos; cada chamada real precisa reservar uma vaga.
- Circuit breakers são locais ao processo/isolate e temporários. Eles reduzem chamadas repetidas durante a vida do processo, mas não substituem o limitador global.
- A fila reprocessa estados `error` após 15 minutos e estados `processing` abandonados após 20 minutos.
- `skipped` significa que o provedor foi temporariamente ignorado por um disjuntor aberto ou pela cota diária da Cloudflare.
- Falhas de escrita da telemetria não interrompem a coleta nem a análise.

A tabela mantém RLS ativada. Usuários autenticados podem inserir somente registros associados ao próprio `auth.uid()`; leitura global e administração ficam reservadas ao serviço.
