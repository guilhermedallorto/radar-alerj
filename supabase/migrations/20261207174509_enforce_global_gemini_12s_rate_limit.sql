begin;

create table if not exists public.gemini_request_gate (
  gate_id smallint primary key check (gate_id = 1),
  next_allowed_at timestamptz not null default '-infinity'::timestamptz
);

insert into public.gemini_request_gate (gate_id, next_allowed_at)
values (1, '-infinity'::timestamptz)
on conflict (gate_id) do nothing;

alter table public.gemini_request_gate enable row level security;
revoke all on public.gemini_request_gate from public, anon, authenticated;

create or replace function public.reserve_gemini_slot(
  p_interval_seconds numeric default 12.0
)
returns timestamptz
language plpgsql
security definer
set search_path = pg_catalog, public, pg_temp
as $function$
declare
  v_next timestamptz;
  v_now timestamptz;
  v_interval_seconds double precision;
begin
  if p_interval_seconds is null
     or p_interval_seconds < 1
     or p_interval_seconds > 60 then
    raise exception 'Intervalo de reserva inválido.';
  end if;

  v_interval_seconds := greatest(p_interval_seconds, 12.0)::double precision;

  perform pg_advisory_xact_lock(2026111801);

  insert into public.gemini_request_gate (gate_id)
  values (1)
  on conflict (gate_id) do nothing;

  select next_allowed_at
    into v_next
    from public.gemini_request_gate
   where gate_id = 1
   for update;

  v_now := clock_timestamp();

  if v_next > v_now then
    perform pg_sleep(extract(epoch from (v_next - v_now)));
  end if;

  v_now := clock_timestamp();

  update public.gemini_request_gate
     set next_allowed_at = v_now + make_interval(secs => v_interval_seconds)
   where gate_id = 1;

  return v_now;
end;
$function$;

revoke all on function public.reserve_gemini_slot(numeric) from public, anon;
grant execute on function public.reserve_gemini_slot(numeric) to authenticated, service_role;

commit;
