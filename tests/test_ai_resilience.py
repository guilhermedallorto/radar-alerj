import os
import unittest
from unittest.mock import patch

os.environ.setdefault("SUPABASE_URL", "https://example.supabase.co")
os.environ.setdefault("SUPABASE_SECRET_KEY", "test-only-placeholder")
os.environ.setdefault("GEMINI_API_KEY", "test-only-placeholder")

from worker.ai_resilience import AI_CIRCUITS, CircuitBreakerRegistry, jittered_backoff
from worker.ingest import ai_json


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
            1,
        )
        self.assertEqual(
            len([url for url in calls if "generativelanguage.googleapis.com" in url]),
            2,
        )
        self.assertGreater(
            AI_CIRCUITS.remaining("cloudflare:@cf/google/gemma-4-26b-a4b-it"),
            0,
        )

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
