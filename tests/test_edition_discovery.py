import os
import unittest
from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("SUPABASE_URL", "https://example.supabase.co")
os.environ.setdefault("SUPABASE_SECRET_KEY", "test-only-placeholder")
os.environ.setdefault("GEMINI_API_KEY", "test-only-placeholder")

from worker.ai_resilience import AI_CIRCUITS
from worker.ingest import CHUNK_LIMIT, GEMINI_INTERVAL_SECONDS, GEMINI_MODELS, MAX_PUBLICATION_TEXT_CHARACTERS, MAX_USER_BATCH_CHARACTERS, MAX_USER_BATCH_PUBLICATIONS, AIResponseFormatError, GeminiResponseFormatError, _parse_ai_json_output, analyze_edition_for_users, build_publication_batches, classify_chunk, classify_user_publication_batch, discover_editions, find_part_ii_link, find_part_ii_links, extra_scan_dates, gemini_json, gemini_slot_wait_seconds, is_weekday, publication_key, split_text_for_retry, split_text_into_blocks, update_run_progress, user_theme_signature


class EditionDiscoveryTests(unittest.TestCase):
    def setUp(self):
        AI_CIRCUITS.clear()
        self.base_url = "https://www.ioerj.com.br/portal/modules/conteudoonline/do_seleciona_edicao.php?data=example"
        self.html = """
        <!doctype html>
        <html><body>
          <a href="mostra_edicao.php?session=EXEC">Parte I (Poder Executivo)</a>
          <a href="mostra_edicao.php?session=LEG">Parte II (Poder Legislativo)</a>
          <a href="mostra_edicao.php?session=EXTRA">Parte II (Poder Legislativo) EDIÇÃO EXTRA</a>
          <a href="mostra_edicao.php?session=EXTRA2">Parte II (Poder Legislativo) EDIÇÃO EXTRA</a>
        </body></html>
        """

    def tearDown(self):
        AI_CIRCUITS.clear()

    def test_is_weekday_rejects_saturday_and_sunday(self):
        self.assertTrue(is_weekday(date(2026, 11, 27)))  # sexta
        self.assertFalse(is_weekday(date(2026, 11, 28)))  # sábado
        self.assertFalse(is_weekday(date(2026, 11, 29)))  # domingo

    def test_extra_scan_dates_never_include_weekends(self):
        # Segunda-feira: consulta sexta-feira (último dia útil) e segunda-feira.
        self.assertEqual(
            extra_scan_dates(date(2026, 11, 30)),
            [date(2026, 11, 27), date(2026, 11, 30)],
        )
        # Terça-feira: consulta segunda e terça.
        self.assertEqual(
            extra_scan_dates(date(2026, 12, 1)),
            [date(2026, 11, 30), date(2026, 12, 1)],
        )
        # Se chamado em fim de semana, não retorna datas para pesquisa.
        self.assertEqual(extra_scan_dates(date(2026, 11, 28)), [])
        self.assertEqual(extra_scan_dates(date(2026, 11, 29)), [])

    def test_regular_link_is_not_confused_with_extra_or_executive(self):
        result = find_part_ii_link(self.html, self.base_url, "regular")
        self.assertTrue(result.endswith("session=LEG"))

    def test_extra_link_is_selected_separately(self):
        result = find_part_ii_link(self.html, self.base_url, "extra")
        self.assertTrue(result.endswith("session=EXTRA"))

    def test_all_extra_links_are_returned_without_collapsing_same_day_editions(self):
        results = find_part_ii_links(self.html, self.base_url, "extra")
        self.assertEqual(len(results), 2)
        self.assertTrue(results[0].endswith("session=EXTRA"))
        self.assertTrue(results[1].endswith("session=EXTRA2"))

    def test_absent_extra_returns_none_in_optional_mode(self):
        html_without_extra = self.html.replace(
            '<a href="mostra_edicao.php?session=EXTRA">Parte II (Poder Legislativo) EDIÇÃO EXTRA</a>',
            "",
        ).replace(
            '<a href="mostra_edicao.php?session=EXTRA2">Parte II (Poder Legislativo) EDIÇÃO EXTRA</a>',
            "",
        )
        result = find_part_ii_link(html_without_extra, self.base_url, "extra", required=False)
        self.assertIsNone(result)

    def test_regular_target_date_uses_exact_calendar_date(self):
        target = date(2026, 11, 24)
        page = SimpleNamespace(
            text="<html><body><h1>Diário Oficial</h1></body></html>",
            url="https://www.ioerj.com.br/portal/modules/conteudoonline/do_seleciona_edicao.php?data=MjAyNjExMjQ=",
        )

        with patch("worker.ingest.discover_calendar_selection", return_value=(target, "selection-url")) as calendar, \
             patch("worker.ingest.http_get", return_value=page), \
             patch("worker.ingest.extract_date", return_value=target), \
             patch("worker.ingest.find_part_ii_links", return_value=["https://ioerj.test/legislativo.pdf"]):
            editions = discover_editions("regular", target_date=target)

        calendar.assert_called_once_with(target)
        self.assertEqual(len(editions), 1)
        self.assertEqual(editions[0]["edition_date"], "2026-11-24")
        self.assertEqual(editions[0]["edition_type"], "regular")

    def test_user_theme_signature_is_independent_of_input_order(self):
        themes = [
            {"id": "b", "name": "Saúde", "description": "", "keywords": [], "include_criteria": "", "exclude_criteria": "", "priority": 2, "active": True, "updated_at": "2026-11-16T10:00:00+00:00"},
            {"id": "a", "name": "Educação", "description": "", "keywords": [], "include_criteria": "", "exclude_criteria": "", "priority": 1, "active": True, "updated_at": "2026-11-16T10:00:00+00:00"},
        ]
        publications = [
            {"id": "p2", "page_start": 2, "updated_at": "2026-11-16T10:00:00+00:00"},
            {"id": "p1", "page_start": 1, "updated_at": "2026-11-16T10:00:00+00:00"},
        ]
        first = user_theme_signature(themes, publications)
        second = user_theme_signature(list(reversed(themes)), list(reversed(publications)))
        self.assertEqual(first, second)

    def test_user_theme_signature_changes_when_active_theme_changes(self):
        themes = [{"id": "a", "name": "Educação", "active": True, "priority": 1, "updated_at": "2026-11-16T10:00:00+00:00"}]
        publications = [{"id": "p1", "page_start": 1, "updated_at": "2026-11-16T10:00:00+00:00"}]
        original = user_theme_signature(themes, publications)
        changed = user_theme_signature([{**themes[0], "name": "Educação pública"}], publications)
        self.assertNotEqual(original, changed)

    def test_extra_analysis_is_stored_separately_for_each_user(self):
        themes = [
            {"id": "u1-theme", "user_id": "user-1", "name": "Saúde", "description": "", "keywords": ["SUS"], "include_criteria": "", "exclude_criteria": "", "priority": 1, "active": True, "updated_at": "2026-11-16T10:00:00+00:00"},
            {"id": "u2-theme", "user_id": "user-2", "name": "Educação", "description": "", "keywords": ["escola"], "include_criteria": "", "exclude_criteria": "", "priority": 1, "active": True, "updated_at": "2026-11-16T10:00:00+00:00"},
        ]
        publications = [
            {"id": "pub-1", "edition_id": "edition-1", "page_start": 1, "page_end": 1, "kind": "Ato", "title": "Ato 1", "body_text": "Texto da publicação", "organization": "ALERJ", "updated_at": "2026-11-16T10:00:00+00:00"},
        ]
        writes = []

        def fake_get_all(table, params, page_size=1000):
            return themes if table == "themes" else publications

        def fake_gemini(prompt, *args, **kwargs):
            if "PUBLICAÇÕES DO LOTE:" in prompt:
                return {"items": [{"publication_id": "pub-1", "relevant": True, "matched_themes": ["Saúde", "Educação"], "confidence": 0.9, "justification": "Relação objetiva", "summary": "Resumo do ato"}]}
            return {"summary": "Síntese personalizada"}

        def fake_post(table, rows, on_conflict=None):
            writes.append((table, rows))
            return [{"id": "analysis-1"}]

        with patch("worker.ingest.db_get_all", side_effect=fake_get_all), \
             patch("worker.ingest.db_get", return_value=[]), \
             patch("worker.ingest.db_post", side_effect=fake_post), \
             patch("worker.ingest.db_patch", return_value=None), \
             patch("worker.ingest.gemini_json", side_effect=fake_gemini), \
             patch("worker.ingest.time.sleep", return_value=None):
            result = analyze_edition_for_users("edition-1", "2026-11-16", "EDIÇÃO EXTRA")

        self.assertEqual(result, {"users": 2, "processed": 2, "failed": 0})
        match_writes = [rows for table, rows in writes if table == "user_publication_matches"]
        self.assertEqual(len(match_writes), 2)
        self.assertEqual({rows[0]["user_id"] for rows in match_writes}, {"user-1", "user-2"})

    def test_regular_and_extra_publication_keys_are_separate(self):
        item = {"title": "Ato de exemplo", "text": "Texto da publicação"}
        regular = publication_key("2026-10-29", item, "regular")
        extra = publication_key("2026-10-29", item, "extra", "extra-a")
        second_extra = publication_key("2026-10-29", item, "extra", "extra-b")
        self.assertNotEqual(regular, extra)
        self.assertNotEqual(extra, second_extra)


    def test_split_text_for_retry_preserves_all_characters(self):
        original = ("Primeiro parágrafo com conteúdo.\\n\\nSegundo parágrafo com conteúdo.\\n" * 150)
        parts = split_text_for_retry(original)
        self.assertIsNotNone(parts)
        self.assertEqual(parts[0] + parts[1], original)
        self.assertTrue(parts[0])
        self.assertTrue(parts[1])

    def test_classification_recovers_when_gemini_truncates_json(self):
        source = ("Parágrafo de conteúdo oficial com dados e dispositivos legais.\\n\\n" * 150)
        calls = []

        def fake_gemini(prompt, max_output_tokens=8000, **kwargs):
            calls.append((len(prompt), max_output_tokens))
            if len(prompt) > 10000:
                raise GeminiResponseFormatError(
                    "O Gemini retornou resposta JSON truncada "
                    "(finishReason=MAX_TOKENS; tokens_de_saida=24000): {"
                )
            return {
                "items": [{
                    "page_start": None,
                    "page_end": None,
                    "type": "Ato",
                    "title": "Trecho",
                    "text": "Texto preservado",
                }]
            }

        with patch("worker.ingest.gemini_json", side_effect=fake_gemini):
            result = classify_chunk(
                {"start_page": 3, "end_page": 3, "text": source},
                "2026-11-25",
            )

        self.assertEqual(len(calls), 3)
        self.assertTrue(all(tokens == 16000 for _, tokens in calls))
        self.assertEqual(len(result), 2)
        self.assertEqual({item["page_start"] for item in result}, {3})
        self.assertEqual({item["page_end"] for item in result}, {3})
        self.assertTrue(all(item["relevant"] is False for item in result))



    def test_global_gemini_pacing_and_initial_chunk_size_are_conservative(self):
        self.assertEqual(GEMINI_INTERVAL_SECONDS, 12.0)
        self.assertEqual(CHUNK_LIMIT, 8000)
        self.assertEqual(MAX_USER_BATCH_PUBLICATIONS, 8)
        self.assertEqual(MAX_PUBLICATION_TEXT_CHARACTERS, 1600)

    def test_gemini_slot_is_waited_for_outside_the_database_using_returned_timestamp(self):
        now = datetime(2026, 12, 15, 12, 0, 0, tzinfo=timezone.utc)
        self.assertAlmostEqual(
            gemini_slot_wait_seconds("2026-12-15T12:00:12+00:00", now),
            12.0,
        )
        self.assertEqual(
            gemini_slot_wait_seconds("2026-12-15T11:59:59Z", now),
            0.0,
        )
        self.assertAlmostEqual(
            gemini_slot_wait_seconds(["2026-12-15T12:00:05Z"], now),
            5.0,
        )

    def test_pdf_text_blocks_preserve_all_characters_and_obey_limit(self):
        source = ("\n\nParágrafo de ato oficial com texto integral. " * 600)
        blocks = split_text_into_blocks(source)
        self.assertEqual("".join(blocks), source)
        self.assertTrue(blocks)
        self.assertTrue(all(0 < len(block) <= CHUNK_LIMIT for block in blocks))

    def test_publication_batches_split_large_editions_by_count_and_characters(self):
        publications = [
            {
                "id": f"pub-{index}",
                "kind": "Ato",
                "title": f"Ato administrativo {index}",
                "body_text": f"Conteúdo do ato {index}. " + ("x" * 2400),
            }
            for index in range(25)
        ]
        batches = build_publication_batches(publications, [])
        flattened = [item["id"] for batch in batches for item in batch]
        self.assertEqual(flattened, [item["id"] for item in publications])
        self.assertTrue(all(1 <= len(batch) <= MAX_USER_BATCH_PUBLICATIONS for batch in batches))
        self.assertGreater(len(batches), 1)

    def test_http_503_does_not_trigger_recursive_content_splitting(self):
        calls = []
        def unavailable(prompt, *args, **kwargs):
            calls.append(prompt)
            raise RuntimeError("Nenhum modelo disponível: HTTP 503 (alta demanda).")

        with patch("worker.ingest.gemini_json", side_effect=unavailable):
            with self.assertRaisesRegex(RuntimeError, "HTTP 503"):
                classify_chunk(
                    {"start_page": 1, "end_page": 1, "text": "Texto de um ato oficial."},
                    "2026-12-07",
                )
        self.assertEqual(len(calls), 1)

    def test_user_classification_splits_batch_when_model_omits_publication(self):
        calls = []
        publications = [
            {"id": "pub-1", "kind": "Ato", "title": "Ato 1", "body_text": "Texto 1"},
            {"id": "pub-2", "kind": "Ato", "title": "Ato 2", "body_text": "Texto 2"},
        ]

        def fake_gemini(prompt, *args, **kwargs):
            calls.append(prompt)
            item = lambda pub_id: {
                "publication_id": pub_id,
                "relevant": False,
                "matched_themes": [],
                "confidence": 0,
                "justification": "",
                "summary": "",
            }
            if '"publication_id": "pub-1"' in prompt and '"publication_id": "pub-2"' in prompt:
                return {"items": [item("pub-1")]}
            if '"publication_id": "pub-1"' in prompt:
                return {"items": [item("pub-1")]}
            if '"publication_id": "pub-2"' in prompt:
                return {"items": [item("pub-2")]}
            self.fail("A chamada não continha os identificadores esperados.")

        with patch("worker.ingest.gemini_json", side_effect=fake_gemini):
            classified = classify_user_publication_batch(publications, [])

        self.assertEqual(set(classified), {"pub-1", "pub-2"})
        self.assertEqual(len(calls), 3)


    def test_run_progress_updates_message_without_finishing_or_changing_status(self):
        with patch("worker.ingest.db_patch") as patch_db:
            update_run_progress(
                "run-123",
                "Segmentando lote 5/171.",
                "2026-12-16",
                "regular",
                "regular",
            )

        patch_db.assert_called_once_with(
            "ingestion_runs",
            {"id": "eq.run-123", "status": "eq.running"},
            {
                "message": "Segmentando lote 5/171.",
                "edition_date": "2026-12-16",
                "edition_type": "regular",
                "edition_key": "regular",
            },
        )

    def test_run_progress_is_noop_without_run_id(self):
        with patch("worker.ingest.db_patch") as patch_db:
            update_run_progress(
                None,
                "Segmentando lote 1/171.",
                "2026-12-16",
                "regular",
                "regular",
            )
        patch_db.assert_not_called()

    def test_parser_merges_concatenated_json_objects_without_losing_items(self):
        output = '{"items":[{"page":1}]}{"items":[{"page":2}]}'
        self.assertEqual(
            _parse_ai_json_output(output),
            {"items": [{"page": 1}, {"page": 2}]},
        )

    def test_parser_rejects_unstructured_trailing_content(self):
        with self.assertRaises(ValueError):
            _parse_ai_json_output('{"items":[]} texto fora do JSON')

    def test_format_failure_triggers_chunk_recovery_when_other_providers_are_unavailable(self):
        calls = []

        class FakeResponse:
            def __init__(self, status_code, payload=None, text=""):
                self.status_code = status_code
                self.ok = 200 <= status_code < 300
                self.payload = payload or {}
                self.text = text
                self.headers = {}

            def json(self):
                return self.payload

        malformed = {
            "candidates": [{
                "content": {"parts": [{"text": '{"items":[]} conteúdo inválido'}]},
                "finishReason": "STOP",
            }],
            "usageMetadata": {"candidatesTokenCount": 20},
        }
        valid = {
            "candidates": [{
                "content": {"parts": [{"text": '{"items":[]}'}]},
                "finishReason": "STOP",
            }],
            "usageMetadata": {"candidatesTokenCount": 10},
        }

        def fake_post(url, **kwargs):
            calls.append(url)
            if "api.cloudflare.com" in url:
                return FakeResponse(
                    429,
                    text='{"errors":[{"message":"you have used up your daily free allocation"}]}',
                )
            if "gemini-3.5-flash-lite" in url:
                return FakeResponse(503, text='{"error":{"message":"temporary overload"}}')
            secondary_calls = sum("gemini-3.1-flash-lite" in item for item in calls)
            if secondary_calls == 1:
                return FakeResponse(200, payload=malformed)
            return FakeResponse(200, payload=valid)

        with patch("worker.ingest.CLOUDFLARE_ACCOUNT_ID", "test-account"):
            with patch("worker.ingest.CLOUDFLARE_API_TOKEN", "test-token"):
                with patch("worker.ingest.CLOUDFLARE_QUOTA_EXHAUSTED", False):
                    with patch("worker.ingest.reserve_gemini_slot", return_value=None) as reserve:
                        with patch("worker.ingest.requests.post", side_effect=fake_post):
                            with patch("worker.ingest.time.sleep", return_value=None):
                                with self.assertRaises(AIResponseFormatError):
                                    gemini_json("primeiro prompt")
                            quota_flag = __import__(
                                "worker.ingest",
                                fromlist=["CLOUDFLARE_QUOTA_EXHAUSTED"],
                            ).CLOUDFLARE_QUOTA_EXHAUSTED
                            self.assertTrue(quota_flag)
                            self.assertEqual(gemini_json("segundo prompt"), {"items": []})

        cloudflare_calls = [url for url in calls if "api.cloudflare.com" in url]
        self.assertEqual(len(cloudflare_calls), 1)
        cooldowns = [
            call.kwargs.get("interval_seconds")
            for call in reserve.call_args_list
            if call.kwargs.get("interval_seconds") == 60.0
        ]
        self.assertEqual(cooldowns, [60.0])

    def test_gemini_falls_back_only_to_the_configured_secondary_model(self):
        self.assertEqual(
            GEMINI_MODELS,
            ("gemini-3.5-flash-lite", "gemini-3.1-flash-lite"),
        )

        calls = []

        class FakeResponse:
            def __init__(self, status_code, payload=None, text=""):
                self.status_code = status_code
                self.ok = 200 <= status_code < 300
                self.payload = payload or {}
                self.text = text
                self.headers = {}

            def json(self):
                return self.payload

        def fake_post(url, **kwargs):
            calls.append(url)
            if "gemini-3.5-flash-lite" in url:
                return FakeResponse(
                    503,
                    text='{"error":{"message":"temporary overload"}}',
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

        with patch("worker.ingest.reserve_gemini_slot", return_value=None), \
             patch("worker.ingest.requests.post", side_effect=fake_post), \
             patch("worker.ingest.time.sleep", return_value=None):
            result = gemini_json("prompt de teste")

        self.assertEqual(result, {"items": []})
        self.assertEqual(
            calls,
            [
                "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.5-flash-lite:generateContent",
                "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.5-flash-lite:generateContent",
                "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.1-flash-lite:generateContent",
            ],
        )
        self.assertTrue(
            all(
                ("gemini-3.5-flash-lite" in url) or ("gemini-3.1-flash-lite" in url)
                for url in calls
            )
        )


if __name__ == "__main__":
    unittest.main()
