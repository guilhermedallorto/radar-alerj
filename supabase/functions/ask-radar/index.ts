import { createClient } from "https://esm.sh/@supabase/supabase-js@2";
import { circuitRemaining, jitteredBackoffMs, logAiAttempt, openCircuit, resetCircuit, reserveAiSlot } from "../_shared/ai-resilience.ts";

const GEMINI_MODELS = ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"] as const;

const sleep = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms));

const corsHeaders = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Headers": "authorization, x-client-info, apikey, content-type",
  "Access-Control-Allow-Methods": "POST, OPTIONS",
};

// Normaliza whitespace nas credenciais antes de montar URLs e cabeçalhos.
async function callAI(
  supabase: any,
  prompt: string,
  maxOutputTokens = 2200,
  userId: string | null = null,
): Promise<string> {
  const accountId = Deno.env.get("CLOUDFLARE_ACCOUNT_ID")?.trim();
  const cloudflareToken = Deno.env.get("CLOUDFLARE_API_TOKEN")?.trim();
  const cloudflareModel = (Deno.env.get("CLOUDFLARE_AI_MODEL") || "@cf/google/gemma-4-26b-a4b-it").trim();
  const geminiKey = Deno.env.get("GEMINI_API_KEY")?.trim();
  if (Boolean(accountId) !== Boolean(cloudflareToken)) {
    throw new Error("Configure juntos CLOUDFLARE_ACCOUNT_ID e CLOUDFLARE_API_TOKEN.");
  }
  if (!cloudflareToken && !geminiKey) throw new Error("Nenhum provedor de IA está configurado.");

  const failures: string[] = [];
  const retryableStatuses = new Set([500, 502, 504]);

  if (accountId && cloudflareToken) {
    const circuitKey = "cloudflare:" + cloudflareModel;
    const remaining = circuitRemaining(circuitKey);
    if (remaining > 0) {
      const reason = "Disjuntor aberto por mais " + Math.ceil(remaining / 1000) + "s.";
      failures.push("Cloudflare " + cloudflareModel + ": " + reason);
      await logAiAttempt(supabase, userId, {
        provider: "cloudflare", model: cloudflareModel, operation: "ask_radar",
        status: "skipped", attempt: 0, error_message: reason,
      });
    } else {
      let detail = "falha não especificada";
      for (let attempt = 1; attempt <= 2; attempt++) {
        await reserveAiSlot(supabase, 12.0);
        const startedAt = Date.now();
        let response: Response;
        try {
          response = await fetch(
            "https://api.cloudflare.com/client/v4/accounts/" + encodeURIComponent(accountId) + "/ai/v1/chat/completions",
            {
              method: "POST",
              headers: {
                "Authorization": "Bearer " + cloudflareToken,
                "Content-Type": "application/json",
              },
              body: JSON.stringify({
                model: cloudflareModel,
                messages: [{ role: "user", content: prompt }],
                max_completion_tokens: maxOutputTokens,
                temperature: 0.2,
                chat_template_kwargs: { enable_thinking: false },
              }),
            },
          );
        } catch (error) {
          detail = "falha de rede: " + String(error);
          await logAiAttempt(supabase, userId, {
            provider: "cloudflare", model: cloudflareModel, operation: "ask_radar",
            status: "error", attempt, duration_ms: Date.now() - startedAt,
            error_message: detail,
          });
          if (attempt < 2) {
            await sleep(jitteredBackoffMs(attempt));
            continue;
          }
          openCircuit(circuitKey, 90_000);
          break;
        }

        if (!response.ok) {
          const message = (await response.text()).slice(0, 700);
          detail = "HTTP " + response.status + ": " + message;
          await logAiAttempt(supabase, userId, {
            provider: "cloudflare", model: cloudflareModel, operation: "ask_radar",
            status: "error", attempt, duration_ms: Date.now() - startedAt,
            http_status: response.status, error_message: message,
          });
          if (response.status === 429) {
            openCircuit(circuitKey, /daily|allocation|quota/i.test(message) ? 3_600_000 : 60_000);
            try {
              await reserveAiSlot(supabase, 60.0);
            } catch (cooldownError) {
              console.warn("Falha ao aplicar cooldown global após HTTP 429:", cooldownError);
            }
            break;
          }
          if (response.status === 503) {
            openCircuit(circuitKey, 90_000);
            break;
          }
          if (retryableStatuses.has(response.status) && attempt < 2) {
            const retryAfter = Number(response.headers.get("Retry-After")) * 1000;
            await sleep(jitteredBackoffMs(
              attempt, 12_000, 90_000,
              Number.isFinite(retryAfter) && retryAfter > 0 ? retryAfter : undefined,
            ));
            continue;
          }
          if (retryableStatuses.has(response.status)) openCircuit(circuitKey, 90_000);
          break;
        }

        try {
          const payload = await response.json();
          const choices = payload.choices || [];
          const firstChoice = choices.length ? choices[0] : {};
          const message = firstChoice.message || {};
          const content = message.content;
          if (typeof content !== "string" || !content.trim()) throw new Error("resposta vazia");
          resetCircuit(circuitKey);
          await logAiAttempt(supabase, userId, {
            provider: "cloudflare", model: cloudflareModel, operation: "ask_radar",
            status: "success", attempt, duration_ms: Date.now() - startedAt,
            http_status: response.status,
          });
          console.log("Cloudflare Workers AI respondeu com " + cloudflareModel + ".");
          return content.trim();
        } catch (error) {
          detail = "resposta inválida: " + String(error);
          await logAiAttempt(supabase, userId, {
            provider: "cloudflare", model: cloudflareModel, operation: "ask_radar",
            status: "error", attempt, duration_ms: Date.now() - startedAt,
            http_status: response.status, error_message: detail,
          });
          break;
        }
      }
      failures.push("Cloudflare " + cloudflareModel + ": " + detail);
      console.warn("Workers AI falhou; acionando Gemini como contingência. " + detail);
    }
  }

  if (geminiKey) {
    for (const model of GEMINI_MODELS) {
      const circuitKey = "gemini:" + model;
      const remaining = circuitRemaining(circuitKey);
      if (remaining > 0) {
        const reason = "Disjuntor aberto por mais " + Math.ceil(remaining / 1000) + "s.";
        failures.push("Gemini " + model + ": " + reason);
        await logAiAttempt(supabase, userId, {
          provider: "gemini", model, operation: "ask_radar",
          status: "skipped", attempt: 0, error_message: reason,
        });
        continue;
      }

      let detail = "falha não especificada";
      for (let attempt = 1; attempt <= 2; attempt++) {
        await reserveAiSlot(supabase, 12.0);
        const startedAt = Date.now();
        let response: Response;
        try {
          response = await fetch(
            "https://generativelanguage.googleapis.com/v1beta/models/" + encodeURIComponent(model) + ":generateContent",
            {
              method: "POST",
              headers: { "x-goog-api-key": geminiKey, "Content-Type": "application/json" },
              body: JSON.stringify({
                contents: [{ role: "user", parts: [{ text: prompt }] }],
                generationConfig: { maxOutputTokens },
              }),
            },
          );
        } catch (error) {
          detail = "falha de rede: " + String(error);
          await logAiAttempt(supabase, userId, {
            provider: "gemini", model, operation: "ask_radar",
            status: "error", attempt, duration_ms: Date.now() - startedAt,
            error_message: detail,
          });
          if (attempt < 2) {
            await sleep(jitteredBackoffMs(attempt));
            continue;
          }
          openCircuit(circuitKey, 90_000);
          break;
        }

        if (!response.ok) {
          const message = (await response.text()).slice(0, 700);
          detail = "HTTP " + response.status + ": " + message;
          await logAiAttempt(supabase, userId, {
            provider: "gemini", model, operation: "ask_radar",
            status: "error", attempt, duration_ms: Date.now() - startedAt,
            http_status: response.status, error_message: message,
          });
          if (response.status === 429) {
            openCircuit(circuitKey, 60_000);
            try {
              await reserveAiSlot(supabase, 60.0);
            } catch (cooldownError) {
              console.warn("Falha ao aplicar cooldown de IA:", cooldownError);
            }
            break;
          }
          if (response.status === 503) {
            openCircuit(circuitKey, 90_000);
            break;
          }
          if (retryableStatuses.has(response.status) && attempt < 2) {
            const retryAfter = Number(response.headers.get("Retry-After")) * 1000;
            await sleep(jitteredBackoffMs(
              attempt, 12_000, 90_000,
              Number.isFinite(retryAfter) && retryAfter > 0 ? retryAfter : undefined,
            ));
            continue;
          }
          if (retryableStatuses.has(response.status)) openCircuit(circuitKey, 90_000);
          break;
        }

        try {
          const payload = await response.json();
          const candidates = payload.candidates || [];
          const candidate = candidates.length ? candidates[0] : {};
          const parts = candidate.content && candidate.content.parts ? candidate.content.parts : [];
          const content = parts
            .filter((part: any) => typeof part.text === "string" && !part.thought)
            .map((part: any) => part.text)
            .join("\n").trim();
          if (!content) throw new Error("resposta vazia");
          resetCircuit(circuitKey);
          await logAiAttempt(supabase, userId, {
            provider: "gemini", model, operation: "ask_radar",
            status: "success", attempt, duration_ms: Date.now() - startedAt,
            http_status: response.status,
          });
          console.log("Gemini respondeu com " + model + ".");
          return content;
        } catch (error) {
          detail = "resposta inválida: " + String(error);
          await logAiAttempt(supabase, userId, {
            provider: "gemini", model, operation: "ask_radar",
            status: "error", attempt, duration_ms: Date.now() - startedAt,
            http_status: response.status, error_message: detail,
          });
          break;
        }
      }
      failures.push("Gemini " + model + ": " + detail);
      console.warn("Gemini " + model + " falhou: " + detail);
    }
  }

  throw new Error("Todos os provedores/modelos de IA configurados falharam. " + failures.join(" | "));
}

function json(value: unknown, status = 200) {
  return new Response(JSON.stringify(value), { status, headers: { ...corsHeaders, "Content-Type": "application/json; charset=utf-8" } });
}
