import { createClient } from "https://esm.sh/@supabase/supabase-js@2";

const GEMINI_MODELS = ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"] as const;

const sleep = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms));

const corsHeaders = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Headers": "authorization, x-client-info, apikey, content-type",
  "Access-Control-Allow-Methods": "POST, OPTIONS",
};

// Normaliza whitespace nas credenciais antes de montar URLs e cabeçalhos.
async function reserveAiSlot(supabase: any, intervalSeconds = 12.0): Promise<void> {
  const { data, error } = await supabase.rpc("reserve_gemini_slot", { p_interval_seconds: intervalSeconds });
  if (error) throw new Error("Não foi possível reservar o intervalo global da IA: " + error.message);
  const reservation = Array.isArray(data) ? data[0] : data;
  const reservedAt = Date.parse(String(reservation || ""));
  if (!Number.isFinite(reservedAt)) throw new Error("Horário inválido retornado pelo Supabase.");
  const waitMs = reservedAt - Date.now();
  if (waitMs > 0) await sleep(waitMs);
}

async function callAI(supabase: any, prompt: string, maxOutputTokens = 2200): Promise<string> {
  const accountId = Deno.env.get("CLOUDFLARE_ACCOUNT_ID")?.trim();
  const cloudflareToken = Deno.env.get("CLOUDFLARE_API_TOKEN")?.trim();
  const cloudflareModel = (Deno.env.get("CLOUDFLARE_AI_MODEL") || "@cf/google/gemma-4-26b-a4b-it").trim();
  const geminiKey = Deno.env.get("GEMINI_API_KEY");
  if (Boolean(accountId) !== Boolean(cloudflareToken)) throw new Error("Configure juntos CLOUDFLARE_ACCOUNT_ID e CLOUDFLARE_API_TOKEN.");
  if (!cloudflareToken && !geminiKey) throw new Error("Nenhum provedor de IA está configurado.");
  const failures: string[] = [];
  if (accountId && cloudflareToken) {
    let detail = "falha não especificada";
    for (let attempt = 1; attempt <= 2; attempt++) {
      await reserveAiSlot(supabase, 12.0);
      let response: Response;
      try {
        response = await fetch("https://api.cloudflare.com/client/v4/accounts/" + encodeURIComponent(accountId) + "/ai/v1/chat/completions", {
          method: "POST",
          headers: { "Authorization": "Bearer " + cloudflareToken, "Content-Type": "application/json" },
          body: JSON.stringify({
            model: cloudflareModel,
            messages: [{ role: "user", content: prompt }],
            max_completion_tokens: maxOutputTokens,
            temperature: 0.2,
            chat_template_kwargs: { enable_thinking: false },
          }),
        });
      } catch (error) {
        detail = "falha de rede: " + String(error);
        if (attempt < 2) { await sleep(12000); continue; }
        break;
      }
      if (!response.ok) {
        const message = (await response.text()).slice(0, 700);
        detail = "HTTP " + response.status + ": " + message;
        if (response.status === 429) {
          try { await reserveAiSlot(supabase, 60.0); } catch (cooldownError) { console.warn("Falha ao aplicar cooldown de IA:", cooldownError); }
          break;
        }
        if (response.status === 503) break;
        if ([500, 502, 504].includes(response.status) && attempt < 2) { await sleep(12000); continue; }
        break;
      }
      try {
        const payload = await response.json();
        const choices = payload.choices || [];
        const firstChoice = choices.length ? choices[0] : {};
        const message = firstChoice.message || {};
        const content = message.content;
        if (typeof content !== "string" || !content.trim()) throw new Error("resposta vazia");
        console.log("Cloudflare Workers AI respondeu com " + cloudflareModel + ".");
        return content.trim();
      } catch (error) { detail = "resposta inválida: " + String(error); break; }
    }
    failures.push("Cloudflare " + cloudflareModel + ": " + detail);
    console.warn("Workers AI falhou; acionando Gemini como contingência. " + detail);
  }
  if (geminiKey) {
    for (const model of GEMINI_MODELS) {
      let detail = "falha não especificada";
      for (let attempt = 1; attempt <= 2; attempt++) {
        await reserveAiSlot(supabase, 12.0);
        let response: Response;
        try {
          response = await fetch("https://generativelanguage.googleapis.com/v1beta/models/" + encodeURIComponent(model) + ":generateContent", {
            method: "POST",
            headers: { "x-goog-api-key": geminiKey, "Content-Type": "application/json" },
            body: JSON.stringify({ contents: [{ role: "user", parts: [{ text: prompt }] }], generationConfig: { maxOutputTokens } }),
          });
        } catch (error) {
          detail = "falha de rede: " + String(error);
          if (attempt < 2) { await sleep(12000); continue; }
          break;
        }
        if (!response.ok) {
          const message = (await response.text()).slice(0, 700);
          detail = "HTTP " + response.status + ": " + message;
          if (response.status === 429) {
            try { await reserveAiSlot(supabase, 60.0); } catch (cooldownError) { console.warn("Falha ao aplicar cooldown de IA:", cooldownError); }
            break;
          }
          if (response.status === 503) break;
          if ([500, 502, 504].includes(response.status) && attempt < 2) { await sleep(12000); continue; }
          break;
        }
        try {
          const payload = await response.json();
          const candidates = payload.candidates || [];
          const candidate = candidates.length ? candidates[0] : {};
          const parts = candidate.content && candidate.content.parts ? candidate.content.parts : [];
          const content = parts.filter((part: any) => typeof part.text === "string" && !part.thought).map((part: any) => part.text).join("\n").trim();
          if (!content) throw new Error("resposta vazia");
          console.log("Gemini respondeu com o modelo " + model + ".");
          return content;
        } catch (error) { detail = "resposta inválida: " + String(error); break; }
      }
      failures.push("Gemini " + model + ": " + detail);
      console.warn("Gemini " + model + " falhou: " + detail);
    }
  }
  throw new Error("Todos os provedores/modelos de IA configurados falharam. " + failures.join(" | "));
}
Deno.serve(async (req: Request) => {
  if (req.method === "OPTIONS") return new Response("ok", { headers: corsHeaders });
  if (req.method !== "POST") return json({ error: "Método não permitido." }, 405);

  const authHeader = req.headers.get("Authorization");
  if (!authHeader) return json({ error: "Autenticação obrigatória." }, 401);

  const supabaseUrl = Deno.env.get("SUPABASE_URL");
  let publishableKey = Deno.env.get("SUPABASE_PUBLISHABLE_KEY") || Deno.env.get("SUPABASE_ANON_KEY");
  // Projetos Supabase mais novos disponibilizam as chaves publicáveis em um mapa JSON.
  if (!publishableKey) {
    const publishableKeysJson = Deno.env.get("SUPABASE_PUBLISHABLE_KEYS");
    if (publishableKeysJson) {
      try {
        const publishableKeys = JSON.parse(publishableKeysJson);
        publishableKey = publishableKeys.default;
      } catch {
        return json({ error: "Não foi possível ler a chave publicável do Supabase no ambiente da função." }, 503);
      }
    }
  }
  if (!supabaseUrl || !publishableKey) {
    return json({ error: "A configuração de conexão/autenticação do Supabase está incompleta na Edge Function." }, 503);
  }
  const supabase = createClient(supabaseUrl, publishableKey, {
    global: { headers: { Authorization: authHeader } },
    auth: { persistSession: false, autoRefreshToken: false },
  });

  const { data: userData, error: userError } = await supabase.auth.getUser();
  if (userError || !userData.user) return json({ error: "Sessão inválida ou expirada." }, 401);

  let body: { question?: string };
  try { body = await req.json(); } catch { return json({ error: "Corpo da requisição inválido." }, 400); }
  const question = String(body.question || "").trim();
  if (question.length < 3 || question.length > 1500) return json({ error: "A pergunta deve ter entre 3 e 1.500 caracteres." }, 400);

  // Remove termos funcionais e combina os termos substantivos com OR: uma pergunta
  // em linguagem natural não deve exigir que todas as palavras apareçam no mesmo ato.
  const stopwords = new Set(["sobre", "quais", "qual", "como", "quando", "onde", "houve", "foram", "publicado", "publicada", "publicacoes", "publicacao", "atos", "diario", "oficial", "ultimas", "ultimos", "edicoes", "edicao", "dias", "meses", "anos", "para", "pelo", "pela", "entre", "mais", "menos", "esta", "esse", "essa", "isso", "com", "sem", "dos", "das", "que", "uma", "uns", "umas", "nas", "nos", "de", "da", "do", "em", "e", "ou", "a", "o"]);
  const searchTerms = question.normalize("NFD").replace(/[\u0300-\u036f]/g, "").toLowerCase().match(/[a-z0-9./-]+/g) || [];
  const searchExpression = [...new Set(searchTerms.filter((w) => w.length > 1 && !stopwords.has(w)))].slice(0, 8).join(" OR ") || question;
  const { data: sources, error: searchError } = await supabase.rpc("search_publications", {
    search_query: searchExpression,
    result_limit: 18,
  });
  if (searchError) return json({ error: `Falha na pesquisa do acervo: ${searchError.message}` }, 500);
  if (!sources?.length) {
    return json({ answer: "Não encontrei publicações que correspondam aos termos da pergunta no acervo processado. Experimente indicar um município, número de projeto, órgão, autor ou expressão mais específica.", sources: [] });
  }

  const sourceIds = sources.map((s: any) => s.id);
  const { data: userMatches } = await supabase
    .from("user_publication_matches")
    .select("publication_id,relevant,matched_themes,summary,justification")
    .in("publication_id", sourceIds);
  const matchByPublication = new Map((userMatches || []).map((m: any) => [m.publication_id, m]));

  const compactSources = sources.map((s: any, i: number) => {
    const userMatch = matchByPublication.get(s.id) as any;
    return {
      ref: i + 1,
      date: s.edition_id,
      title: s.title,
      kind: s.kind,
      page_start: s.page_start,
      page_end: s.page_end,
      summary: userMatch?.summary || "",
      themes: userMatch?.matched_themes || [],
      justification: userMatch?.justification || "",
      relevant_for_user: Boolean(userMatch?.relevant),
      excerpt: String(s.body_text || "").slice(0, 1700),
      source_url: s.source_url,
    };
  });

  // Recupera datas das edições pelo identificador, sempre dentro do conjunto visível ao usuário.
  const editionIds = [...new Set(sources.map((s: any) => s.edition_id))];
  const { data: editions } = await supabase.from("editions").select("id,edition_date,edition_label,edition_type").in("id", editionIds);
  const dates = new Map<string, any>((editions || []).map((e: any) => [e.id, e]));
  const groundedSources = compactSources.map((s: any) => {
    const edition = dates.get(s.date);
    return { ...s, edition_date: edition?.edition_date || "data não identificada", edition_label: edition?.edition_label || "", edition_type: edition?.edition_type || "regular" };
  });

  const prompt = `Você é o assistente de pesquisa documental do Radar Legislativo ALERJ. Responda à pergunta usando EXCLUSIVAMENTE as publicações fornecidas abaixo. Não use conhecimento externo para completar lacunas. Se as fontes não permitirem responder, diga isso claramente. Não invente datas, números, autores, resultados, relações ou conclusões. Distinga publicação de projeto apresentado, parecer, votação, sanção e promulgação. Sempre cite as fontes no corpo como [1], [2] etc., correspondendo exatamente ao campo ref. Ao final, não crie bibliografia separada; a interface mostrará as fontes abaixo.

PERGUNTA: ${question}

PUBLICAÇÕES ENCONTRADAS:
${JSON.stringify(groundedSources)}`;

  const answer = await callAI(supabase, prompt, 2200);
  return json({ answer, sources: groundedSources.map((s: any) => ({ ref: s.ref, title: s.title, kind: s.kind, editionDate: s.edition_date, editionType: s.edition_type, pageStart: s.page_start, pageEnd: s.page_end, sourceUrl: s.source_url, themes: s.themes })) });
});

function json(value: unknown, status = 200) {
  return new Response(JSON.stringify(value), { status, headers: { ...corsHeaders, "Content-Type": "application/json; charset=utf-8" } });
}
