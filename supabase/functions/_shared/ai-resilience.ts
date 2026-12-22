type AiAttempt = {
  provider: "cloudflare" | "gemini";
  model: string;
  operation: string;
  status: "success" | "error" | "skipped";
  attempt: number;
  duration_ms?: number;
  http_status?: number | null;
  error_message?: string | null;
};

const circuitUntil = new Map<string, number>();

export function circuitRemaining(key: string): number {
  const remaining = (circuitUntil.get(key) || 0) - Date.now();
  if (remaining <= 0) {
    circuitUntil.delete(key);
    return 0;
  }
  return remaining;
}

export function openCircuit(key: string, durationMs: number): void {
  if (durationMs > 0) {
    circuitUntil.set(key, Math.max(circuitUntil.get(key) || 0, Date.now() + durationMs));
  }
}

export function resetCircuit(key: string): void {
  circuitUntil.delete(key);
}

export function jitteredBackoffMs(
  attempt: number,
  baseMs = 12_000,
  maxMs = 90_000,
  retryAfterMs?: number,
): number {
  const base = retryAfterMs !== undefined && Number.isFinite(retryAfterMs)
    ? Math.min(maxMs, Math.max(baseMs, retryAfterMs))
    : Math.min(maxMs, baseMs * (2 ** Math.max(0, attempt - 1)));
  return Math.round(Math.min(maxMs, base * (0.8 + Math.random() * 0.4)));
}

export async function reserveAiSlot(supabase: any, intervalSeconds = 12.0): Promise<void> {
  let reservation: unknown = null;
  let lastError = "";
  for (let attempt = 1; attempt <= 3; attempt++) {
    const { data, error } = await supabase.rpc("reserve_gemini_slot", {
      p_interval_seconds: intervalSeconds,
    });
    if (!error) {
      reservation = Array.isArray(data) ? data[0] : data;
      break;
    }
    lastError = error.message || String(error);
    if (attempt < 3 && /timeout|57014|deadlock|lock|temporar|503|502|500/i.test(lastError)) {
      await new Promise((resolve) => setTimeout(
        resolve,
        jitteredBackoffMs(attempt, 1_500, 8_000),
      ));
      continue;
    }
    throw new Error(
      "Não foi possível reservar o intervalo global da IA após " + attempt + " tentativa(s): " + lastError,
    );
  }

  const reservedAt = Date.parse(String(reservation || ""));
  if (!Number.isFinite(reservedAt)) {
    throw new Error("Horário inválido retornado pelo Supabase. " + lastError);
  }
  const waitMs = reservedAt - Date.now();
  if (waitMs > 0) await new Promise((resolve) => setTimeout(resolve, waitMs));
}

export async function logAiAttempt(
  supabase: any,
  userId: string | null,
  attempt: AiAttempt,
): Promise<void> {
  if (!supabase || !userId) return;
  const { error } = await supabase.from("ai_processing_logs").insert({
    user_id: userId,
    ...attempt,
    context: { runtime: "supabase_edge_function" },
  });
  if (error) {
    // A falha do registro nunca pode impedir uma análise ou resposta ao usuário.
    console.warn("Não foi possível registrar telemetria de IA:", error.message);
  }
}
