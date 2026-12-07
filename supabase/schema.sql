-- Radar Legislativo ALERJ — Supabase schema v3 (temas por usuário e edições extras)
-- Execute no SQL Editor de um projeto Supabase novo.

create extension if not exists pgcrypto;

create table if not exists public.editions (
  id uuid primary key default gen_random_uuid(),
  edition_date date not null,
  edition_type text not null default 'regular' check (edition_type in ('regular','extra')),
  edition_key text not null default 'regular',
  edition_label text,
  source_page_url text not null,
  source_pdf_url text,
  pdf_sha256 text,
  status text not null default 'found' check (status in ('found','processed','error','no_pdf')),
  collected_at timestamptz,
  processed_at timestamptz,
  publication_count integer not null default 0,
  relevant_count integer not null default 0,
  daily_summary text,
  error text,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);

create table if not exists public.themes (
  id uuid primary key default gen_random_uuid(),
  user_id uuid not null references auth.users(id) on delete cascade,
  active boolean not null default true,
  name text not null,
  description text not null default '',
  keywords text[] not null default '{}',
  include_criteria text not null default '',
  exclude_criteria text not null default '',
  priority integer not null default 3 check (priority between 1 and 5),
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now(),
  constraint themes_user_name_key unique (user_id, name)
);

create table if not exists public.publications (
  id uuid primary key default gen_random_uuid(),
  edition_id uuid not null references public.editions(id) on delete cascade,
  external_key text not null unique,
  page_start integer,
  page_end integer,
  kind text not null default 'Não identificado',
  title text not null default 'Publicação sem título',
  body_text text not null,
  organization text,
  people jsonb not null default '[]'::jsonb,
  municipalities jsonb not null default '[]'::jsonb,
  amounts jsonb not null default '[]'::jsonb,
  ai_relevant boolean not null default false,
  matched_themes jsonb not null default '[]'::jsonb,
  confidence numeric(4,3),
  justification text,
  summary text,
  source_url text not null,
  manual_relevance boolean,
  manual_note text,
  reviewed_by uuid references auth.users(id) on delete set null,
  reviewed_at timestamptz,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now(),
  search_vector tsvector generated always as (
    to_tsvector('portuguese', coalesce(title,'') || ' ' || coalesce(kind,'') || ' ' ||
      coalesce(organization,'') || ' ' || coalesce(body_text,''))
  ) stored
);

create index if not exists editions_date_idx on public.editions (edition_date desc);
create index if not exists publications_edition_idx on public.publications (edition_id);
create index if not exists publications_relevance_idx on public.publications (ai_relevant, manual_relevance);
create index if not exists publications_search_idx on public.publications using gin (search_vector);
create index if not exists publications_created_idx on public.publications (created_at desc);
create index if not exists themes_user_active_priority_idx on public.themes (user_id, active, priority);
create unique index if not exists editions_date_key_idx on public.editions (edition_date, edition_key);

create table if not exists public.ingestion_runs (
  id uuid primary key default gen_random_uuid(),
  started_at timestamptz not null default now(),
  finished_at timestamptz,
  status text not null check (status in ('running','success','warning','error')),
  edition_date date,
  edition_type text not null default 'regular' check (edition_type in ('regular','extra')),
  edition_key text,
  message text,
  publications_found integer not null default 0,
  publications_relevant integer not null default 0
);

create table if not exists public.user_edition_analyses (
  id uuid primary key default gen_random_uuid(),
  user_id uuid not null references auth.users(id) on delete cascade,
  edition_id uuid not null references public.editions(id) on delete cascade,
  theme_signature text not null,
  status text not null default 'processing' check (status in ('processing','processed','error')),
  publication_count integer not null default 0,
  relevant_count integer not null default 0,
  summary text,
  error text,
  started_at timestamptz not null default now(),
  finished_at timestamptz,
  updated_at timestamptz not null default now(),
  constraint user_edition_analyses_user_edition_key unique (user_id, edition_id)
);

create table if not exists public.user_publication_matches (
  id uuid primary key default gen_random_uuid(),
  user_id uuid not null references auth.users(id) on delete cascade,
  edition_id uuid not null references public.editions(id) on delete cascade,
  publication_id uuid not null references public.publications(id) on delete cascade,
  theme_signature text not null,
  relevant boolean not null default false,
  matched_themes jsonb not null default '[]'::jsonb,
  confidence numeric(4,3),
  justification text,
  summary text,
  manual_relevance boolean,
  manual_note text,
  reviewed_at timestamptz,
  updated_at timestamptz not null default now(),
  constraint user_publication_matches_user_publication_key unique (user_id, publication_id)
);

create index if not exists user_edition_analyses_user_idx on public.user_edition_analyses (user_id, updated_at desc);
create index if not exists user_publication_matches_user_edition_idx on public.user_publication_matches (user_id, edition_id);
create index if not exists user_publication_matches_publication_idx on public.user_publication_matches (publication_id);

-- Atualização automática do updated_at.
create or replace function public.set_updated_at()
returns trigger language plpgsql as $$
begin
  new.updated_at = now();
  return new;
end;
$$;

drop trigger if exists editions_set_updated_at on public.editions;
create trigger editions_set_updated_at before update on public.editions
for each row execute function public.set_updated_at();

drop trigger if exists themes_set_updated_at on public.themes;
create trigger themes_set_updated_at before update on public.themes
for each row execute function public.set_updated_at();

drop trigger if exists user_edition_analyses_set_updated_at on public.user_edition_analyses;
create trigger user_edition_analyses_set_updated_at before update on public.user_edition_analyses
for each row execute function public.set_updated_at();

drop trigger if exists user_publication_matches_set_updated_at on public.user_publication_matches;
create trigger user_publication_matches_set_updated_at before update on public.user_publication_matches
for each row execute function public.set_updated_at();

drop trigger if exists publications_set_updated_at on public.publications;
create trigger publications_set_updated_at before update on public.publications
for each row execute function public.set_updated_at();

-- Pesquisa textual em português. A RLS da tabela continua sendo respeitada.
create or replace function public.search_publications(search_query text, result_limit integer default 30)
returns setof public.publications
language sql stable security invoker set search_path = public
as $$
  select p.*
  from public.publications p
  where p.search_vector @@ websearch_to_tsquery('portuguese', coalesce(search_query,''))
  order by ts_rank(p.search_vector, websearch_to_tsquery('portuguese', coalesce(search_query,''))) desc,
           p.created_at desc
  limit least(greatest(coalesce(result_limit,30),1),50);
$$;

-- Acesso privado: nenhum visitante anônimo pode consultar as tabelas.
alter table public.editions enable row level security;
alter table public.themes enable row level security;
alter table public.publications enable row level security;
alter table public.ingestion_runs enable row level security;
alter table public.user_edition_analyses enable row level security;
alter table public.user_publication_matches enable row level security;

revoke all on public.editions, public.themes, public.publications, public.ingestion_runs,
  public.user_edition_analyses, public.user_publication_matches from anon;
revoke all on public.editions, public.themes, public.publications, public.ingestion_runs,
  public.user_edition_analyses, public.user_publication_matches from authenticated;

grant select on public.editions, public.ingestion_runs to authenticated;
grant select, insert, update, delete on public.themes to authenticated;
grant select, insert, update, delete on public.user_edition_analyses, public.user_publication_matches to authenticated;
grant select on public.publications to authenticated;
grant all on public.editions, public.themes, public.publications, public.ingestion_runs,
  public.user_edition_analyses, public.user_publication_matches to service_role;
grant execute on function public.search_publications(text, integer) to authenticated;

-- Qualquer conta criada manualmente pelo administrador pode acessar os dados.
-- Não habilite cadastro público no Supabase Auth.
drop policy if exists editions_read_authenticated on public.editions;
create policy editions_read_authenticated on public.editions for select to authenticated
using ((select auth.uid()) is not null);

drop policy if exists runs_read_authenticated on public.ingestion_runs;
create policy runs_read_authenticated on public.ingestion_runs for select to authenticated
using ((select auth.uid()) is not null);

drop policy if exists themes_all_authenticated on public.themes;
drop policy if exists themes_owner_only on public.themes;
create policy themes_owner_only on public.themes for all to authenticated
using (user_id = (select auth.uid()))
with check (user_id = (select auth.uid()));

drop policy if exists user_edition_analyses_owner_only on public.user_edition_analyses;
create policy user_edition_analyses_owner_only on public.user_edition_analyses for all to authenticated
using (user_id = (select auth.uid()))
with check (user_id = (select auth.uid()));

drop policy if exists user_publication_matches_owner_only on public.user_publication_matches;
create policy user_publication_matches_owner_only on public.user_publication_matches for all to authenticated
using (user_id = (select auth.uid()))
with check (user_id = (select auth.uid()));

drop policy if exists publications_read_authenticated on public.publications;
create policy publications_read_authenticated on public.publications for select to authenticated
using ((select auth.uid()) is not null);


comment on table public.editions is 'Metadados de edições regulares e extras da Parte II. Não armazena arquivos PDF.';
comment on column public.editions.edition_type is 'regular = caderno diário normal; extra = caderno identificado pela IOERJ como EDIÇÃO EXTRA.';
comment on column public.editions.edition_key is 'Identificador estável do caderno dentro da data; permite múltiplas edições extras no mesmo dia.';
comment on column public.editions.source_pdf_url is 'URL oficial do PDF na IOERJ; o arquivo não é copiado para o Radar.';
comment on table public.publications is 'Atos individualizados; body_text guarda texto extraído, não o PDF original.';

comment on table public.user_edition_analyses is 'Resumo e estado da análise temática específica de cada usuário e edição.';
comment on table public.user_publication_matches is 'Classificação e revisão privada por usuário e publicação.';


-- Limitador global de chamadas à API Gemini.
-- O intervalo mínimo é imposto no banco, independentemente do chamador.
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
  p_interval_seconds numeric default 8.0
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

  -- Não permite que um cliente reduza o intervalo global abaixo de 8 segundos.
  v_interval_seconds := greatest(p_interval_seconds, 8.0)::double precision;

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

