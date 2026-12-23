import os
import unittest
from unittest.mock import patch

os.environ.setdefault("SUPABASE_URL", "https://example.supabase.co")
os.environ.setdefault("SUPABASE_SECRET_KEY", "test-only-placeholder")
os.environ.setdefault("GEMINI_API_KEY", "test-only-placeholder")

from worker.ai_resilience import AI_CIRCUITS, CircuitBreakerRegistry, jittered_backoff
from worker.ingest import AIProvidersUnavailableError, AI_TELEMETRY_DISABLED, _log_ai_attempt, ai_json, classify_chunk, supabase_headers


class FakeResponse:
    def __init__(self, status_code, payload=None, text=""):
        self.status_code = status_code
        self.ok = 200 <= status_code < 300
        self.payload = payload or {}
        self.text = text
        self.headers = {}

    def json(self):
        return self.payload


class AiResilienceTests(unittest.TestCase):
    # Regression coverage for temporary provider outages and telemetry transport.
    def setUp(self):
        AI_CIRCUITS.clear()

    def tearDown(self):
        AI_CIRCUITS.clear()

    def test_circuit_breaker_expires_and_can_be_reset(self):
        now = [100.0]
        breaker = CircuitBreakerRegistry(clock=lambda: now[0])

        breaker.trip("cloudflare:test", 30)
        self.assertTrue(breaker.is_open("cloudflare:test"))
        self.assertEqual(breaker.remaining("cloudflare:test"), 30)

        now[0] += 31
        self.assertFalse(breaker.is_open("cloudflare:test"))
        self.assertEqual(breaker.remaining("cloudflare:test"), 0)

        breaker.trip("gemini:test", 60)
        breaker.reset("gemini:test")
        self.assertFalse(breaker.is_open("gemini:test"))

    def test_backoff_is_exponential_bounded_and_honors_retry_after(self):
        with patch("worker.ai_resilience.random.uniform", return_value=1.0):
            self.assertEqual(
                jittered_backoff(3, base_seconds=10, max_seconds=90),
                40,
            )
            self.assertEqual(
                jittered_backoff(
                    1,
                    base_seconds=10,
                    max_seconds=60,
                    retry_after_seconds=120,
                ),
                60,
            )

    def test_cloudflare_circuit_prevents_repeated_calls_and_uses_gemini(self):
        calls = []

        def fake_post(url, **kwargs):
            calls.append(url)
            if "api.cloudflare.com" in url:
                return FakeResponse(503, text="temporarily unavailable")
            return FakeResponse(
                200,
                payload={
                    "candidates": [{
                        "content": {"parts": [{"text": '{"items":[]}'}]},
                        "finishReason": "STOP",
                    }],
                    "usageMetadata": {"candidatesTokenCount": 12},
                },
            )

        with patch("worker.ingest.CLOUDFLARE_ACCOUNT_ID", "test-account"), \
             patch("worker.ingest.CLOUDFLARE_API_TOKEN", "test-token"), \
             patch("worker.ingest.CLOUDFLARE_QUOTA_EXHAUSTED", False), \
             patch("worker.ingest.reserve_gemini_slot", return_value=None), \
             patch("worker.ingest.requests.post", side_effect=fake_post), \
             patch("worker.ingest.time.sleep", return_value=None):
            first = ai_json("primeira chamada")
            second = ai_json("segunda chamada")

        self.assertEqual(first, {"items": []})
        self.assertEqual(second, {"items": []})
        self.assertEqual(
            len([url for url in calls if "api.cloudflare.com" in url]),
            2,
        )
        self.assertEqual(
            len([url for url in calls if "generativelanguage.googleapis.com" in url]),
            2,
        )
        self.assertGreater(
            AI_CIRCUITS.remaining("cloudflare:@cf/google/gemma-4-26b-a4b-it"),
            0,
        )


    def test_gemini_503_is_retried_before_advancing_to_next_model(self):
        calls = []

        def fake_post(url, **kwargs):
            calls.append(url)
            if "api.cloudflare.com" in url:
                return FakeResponse(429, text="daily free allocation exceeded")
            if "gemini-3.5-flash-lite" in url and calls.count(url) == 1:
                return FakeResponse(
                    503,
                    text='{"error":{"code":503,"status":"UNAVAILABLE"}}',
                )
            return FakeResponse(
                200,
                payload={
                    "candidates": [{
                        "content": {"parts": [{"text": '{"items":[]}'}]},
                        "finishReason": "STOP",
                    }],
                    "usageMetadata": {"candidatesTokenCount": 12},
                },
            )

        with patch("worker.ingest.CLOUDFLARE_ACCOUNT_ID", "test-account"), \
             patch("worker.ingest.CLOUDFLARE_API_TOKEN", "test-token"), \
             patch("worker.ingest.CLOUDFLARE_QUOTA_EXHAUSTED", False), \
             patch("worker.ingest.GEMINI_MODELS", ("gemini-3.5-flash-lite", "gemini-3.1-flash-lite")), \
             patch("worker.ingest.reserve_gemini_slot", return_value=None), \
             patch("worker.ingest.requests.post", side_effect=fake_post), \
             patch("worker.ingest.time.sleep", return_value=None):
            result = ai_json("testar recuperação de HTTP 503")

        self.assertEqual(result, {"items": []})
        self.assertEqual(
            len([url for url in calls if "gemini-3.5-flash-lite" in url]),
            2,
        )
        self.assertFalse(any("gemini-3.1-flash-lite" in url for url in calls))

    def test_supabase_secret_key_is_trimmed_and_never_sent_as_bearer(self):
        with patch("worker.ingest.SUPABASE_KEY", "  sb_secret_test-key\n"):
            headers = supabase_headers()

        self.assertEqual(headers["apikey"], "sb_secret_test-key")
        self.assertNotIn("Authorization", headers)

    def test_telemetry_auth_failure_disables_repeated_attempts(self):
        class UnauthorizedResponse:
            status_code = 401
            ok = False
            text = '{"message":"Forbidden use of secret API key in browser"}'

        with patch("worker.ingest.AI_TELEMETRY_DISABLED", False), \
             patch("worker.ingest.SUPABASE_URL", "https://project.supabase.co"), \
             patch("worker.ingest.requests.post", return_value=UnauthorizedResponse()) as post, \
             patch("worker.ingest.session.post") as browser_post, \
             patch("worker.ingest.SUPABASE_KEY", "sb_secret_test-key"):
            _log_ai_attempt("gemini", "test-model", operation="test", status="error", attempt=1)
            _log_ai_attempt("gemini", "test-model", operation="test", status="error", attempt=2)

        self.assertEqual(post.call_count, 1)
        browser_post.assert_not_called()


    def test_extraction_chunk_retries_after_all_providers_are_temporarily_unavailable(self):
        with patch("worker.ingest.gemini_json", side_effect=[
            AIProvidersUnavailableError("todos os modelos indisponíveis"),
            {"items": []},
        ]) as model_call, \
             patch("worker.ingest.time.sleep") as sleep:
            result = classify_chunk(
                {"start_page": 1, "end_page": 1, "text": "Texto da publicação"},
                "2026-12-23",
            )

        self.assertEqual(result, [])
        self.assertEqual(model_call.call_count, 2)
        sleep.assert_called_once_with(95)

    def test_global_limiter_failure_never_bypasses_the_shared_gate(self):
        with patch("worker.ingest.CLOUDFLARE_ACCOUNT_ID", "test-account"), \
             patch("worker.ingest.CLOUDFLARE_API_TOKEN", "test-token"), \
             patch("worker.ingest.CLOUDFLARE_QUOTA_EXHAUSTED", False), \
             patch("worker.ingest.reserve_gemini_slot", side_effect=RuntimeError("RPC indisponível")), \
             patch("worker.ingest.requests.post") as provider_call:
            with self.assertRaisesRegex(RuntimeError, "RPC indisponível"):
                ai_json("não deve enviar sem reservar")

        provider_call.assert_not_called()


if __name__ == "__main__":
    unittest.main()
