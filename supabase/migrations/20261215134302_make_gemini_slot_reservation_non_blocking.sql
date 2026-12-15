-- Reserva de horário não bloqueante: o cliente espera fora da chamada RPC.
create or replace function public.reserve_gemini_slot(
  p_interval_seconds numeric default 12.0
)
returns timestamptz
language plpgsql
security definer
set search_path = pg_catalog, public, pg_temp
as $function$
declare
  v_interval_seconds double precision;
  v_reserved_at timestamptz;
begin
  if p_interval_seconds is null
     or p_interval_seconds < 1
     or p_interval_seconds > 60 then
    raise exception 'Intervalo de reserva inválido.';
  end if;

  v_interval_seconds := greatest(p_interval_seconds, 12.0)::double precision;

  insert into public.gemini_request_gate (gate_id)
  values (1)
  on conflict (gate_id) do nothing;

  update public.gemini_request_gate
     set next_allowed_at =
       greatest(next_allowed_at, clock_timestamp())
       + make_interval(secs => v_interval_seconds)
   where gate_id = 1
   returning next_allowed_at - make_interval(secs => v_interval_seconds)
        into v_reserved_at;

  return v_reserved_at;
end;
$function$;

revoke all on function public.reserve_gemini_slot(numeric) from public, anon;
grant execute on function public.reserve_gemini_slot(numeric) to authenticated, service_role;
