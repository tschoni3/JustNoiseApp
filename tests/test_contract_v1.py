import copy
import io
import json
import re
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from jsonschema import Draft202012Validator, FormatChecker, ValidationError
from openapi_spec_validator import validate

import signal_backend_final as backend


ROOT = Path(__file__).resolve().parents[1]
CONTRACT_ROOT = ROOT / "contracts" / "signal" / "v1"
FIXTURE_ROOT = CONTRACT_ROOT / "fixtures"
CAPTURE_ID = "11111111-1111-4111-8111-111111111111"
SILENCE_CAPTURE_ID = "44444444-4444-4444-8444-444444444444"
SAFETY_CAPTURE_ID = "55555555-5555-4555-8555-555555555555"
TRANSCRIPT = "I keep chasing a promotion, but approval matters more to me than the job itself."
PROCESSED_AT = "2026-07-18T12:00:00Z"


def load_json(path: Path):
    with path.open(encoding="utf-8") as handle:
        return json.load(handle)


def make_settings(**overrides):
    values = {
        "llm_model": "gpt-5-nano",
        "transcription_model": "gpt-4o-mini-transcribe",
        "signal_threshold": 0.80,
        "memory_size": 10,
        "max_upload_bytes": 25 * 1024 * 1024,
        "allow_text_fallback": True,
        "min_words_for_llm": 5,
        "daily_signal_limit": 3,
        "enforce_secure_transport": False,
        "reject_generic_signals": True,
        "auth_required": False,
        "supabase_url": "",
        "supabase_anon_key": "",
        "auth_timeout_seconds": 5.0,
        "rate_limit_hourly": 12,
        "rate_limit_daily": 30,
    }
    values.update(overrides)
    return backend.Settings(**values)


def comment_result():
    return {
        "capture": {
            "sourceLanguage": "en",
            "summary": "Promotion feels like approval rather than desire.",
            "themes": ["promotion", "approval"],
            "category": "work",
            "emotion": "conflicted",
            "intensity": 0.82,
            "strongQuote": "I may be chasing approval.",
            "context": "work",
            "tension": "achievement versus autonomy",
            "desire": "a self-directed life",
            "avoidedAction": None,
            "currentState": "questioning the promotion",
            "highlight": "I may be chasing approval.",
        },
        "signal": {
            "shouldCreate": True,
            "type": "mirror",
            "title": "",
            "message": "The promotion matters, but approval is starting to matter more than the work.",
            "reason": "state_moment",
            "confidence": 0.91,
            "topicKey": "promotion conflict",
            "whyNow": "new recognition",
            "sourceCaptureIds": [CAPTURE_ID],
            "sourceQuotes": [],
        },
    }


def thread_plan(thread_id=""):
    return {
        "shouldTrack": True,
        "threadId": thread_id,
        "topicKey": "promotion conflict",
        "label": "Promotion conflict",
        "category": "work",
        "themes": ["promotion", "approval"],
        "state": "active",
    }


def approved_critic_review():
    return {
        "safe": True,
        "evidenceSupported": True,
        "hatCorrect": True,
        "specific": True,
        "nonClinical": True,
        "nonRepetitive": True,
        "timely": True,
        "reasonCode": "approved",
    }


class SignalContractV1Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.openapi = load_json(CONTRACT_ROOT / "openapi.yaml")
        cls.schemas = cls.openapi["components"]["schemas"]
        cls.request_fixture = load_json(FIXTURE_ROOT / "request.json")
        cls.fixtures = {
            name: load_json(FIXTURE_ROOT / f"{name}.json")
            for name in ("comment", "existing-thread", "silence", "safety-hold", "error")
        }
        cls.format_checker = FormatChecker()

    @classmethod
    def schema_document(cls, schema_name=None, schema_ref=None):
        reference = schema_ref or f"#/components/schemas/{schema_name}"
        return {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "components": {"schemas": cls.schemas},
            "$ref": reference,
        }

    @classmethod
    def validator(cls, schema_name=None, schema_ref=None):
        schema = cls.schema_document(schema_name=schema_name, schema_ref=schema_ref)
        Draft202012Validator.check_schema(schema)
        return Draft202012Validator(schema, format_checker=cls.format_checker)

    def assert_valid(self, instance, schema_name=None, schema_ref=None):
        self.validator(schema_name=schema_name, schema_ref=schema_ref).validate(instance)

    def test_openapi_document_is_valid_openapi_31(self):
        self.assertEqual(self.openapi["openapi"], "3.1.0")
        self.assertEqual(
            self.openapi["jsonSchemaDialect"],
            "https://json-schema.org/draft/2020-12/schema",
        )
        validate(self.openapi)

    def test_canonical_request_and_response_fixtures_validate_with_formats(self):
        self.assert_valid(self.request_fixture, schema_name="CaptureRequest")
        for fixture_name in ("comment", "existing-thread", "silence", "safety-hold"):
            self.assert_valid(self.fixtures[fixture_name], schema_name="CaptureResponse")
        self.assert_valid(self.fixtures["error"], schema_name="Error")

        invalid_timestamp = copy.deepcopy(self.fixtures["comment"])
        invalid_timestamp["capturePatch"]["processedAt"] = "not-a-date"
        with self.assertRaises(ValidationError):
            self.assert_valid(invalid_timestamp, schema_name="CaptureResponse")

    def test_every_json_string_multipart_field_has_and_matches_a_named_content_schema(self):
        request_schema = self.schemas["CaptureRequest"]
        expected_fields = {
            "recent_captures": "RecentCaptureContextArray",
            "existing_signals": "ExistingSignalContextArray",
            "existing_comments": "ExistingCommentContextArray",
            "threads": "MemoryThreadContextArray",
            "all_known_threads": "MemoryThreadContextArray",
            "thread_links": "ThreadLinkContextArray",
            "memory": "MemoryContext",
        }

        for field_name, schema_name in expected_fields.items():
            field_schema = request_schema["properties"][field_name]
            expected_ref = f"#/components/schemas/{schema_name}"
            self.assertEqual(field_schema["contentMediaType"], "application/json")
            self.assertEqual(field_schema["contentSchema"], {"$ref": expected_ref})
            self.assert_valid(json.loads(self.request_fixture[field_name]), schema_ref=expected_ref)

    def test_multipart_request_fields_match_the_native_v1_client(self):
        request_schema = self.schemas["CaptureRequest"]
        expected_fields = {
            "audio",
            "selected_mode",
            "language",
            "capture_id",
            "insight_mode",
            "memory_revision",
            "recent_captures",
            "existing_signals",
            "existing_comments",
            "threads",
            "all_known_threads",
            "thread_links",
            "memory",
        }

        self.assertEqual(set(request_schema["properties"]), expected_fields)
        self.assertEqual(set(request_schema["required"]), expected_fields)
        self.assertEqual(set(self.request_fixture), expected_fields)
        self.assertFalse(request_schema["additionalProperties"])
        self.assertIn(
            "multipart/form-data",
            self.openapi["paths"]["/captures"]["post"]["requestBody"]["content"],
        )

    def test_canonical_request_keeps_duplicated_memory_fields_equal(self):
        memory = json.loads(self.request_fixture["memory"])

        self.assertEqual(int(self.request_fixture["memory_revision"]), memory["memoryRevision"])
        self.assertEqual(json.loads(self.request_fixture["threads"]), memory["threads"])
        self.assertEqual(
            json.loads(self.request_fixture["all_known_threads"]),
            memory["allKnownThreads"],
        )
        self.assertEqual(
            json.loads(self.request_fixture["existing_comments"]),
            memory["existingComments"],
        )
        self.assertEqual(
            json.loads(self.request_fixture["thread_links"]),
            memory["threadLinks"],
        )

    def test_openapi_links_the_canonical_request_and_update_fixtures(self):
        capture_post = self.openapi["paths"]["/captures"]["post"]
        multipart = capture_post["requestBody"]["content"]["multipart/form-data"]
        responses = capture_post["responses"]["200"]["content"]["application/json"]

        self.assertEqual(
            multipart["examples"]["canonical"]["externalValue"],
            "./fixtures/request.json",
        )
        self.assertEqual(
            responses["examples"]["existingThread"]["externalValue"],
            "./fixtures/existing-thread.json",
        )

    def test_contract_shape_enums_and_memory_discriminator_match_runtime(self):
        successful_fixture_keys = set(self.fixtures["comment"])
        operation_schema = self.schemas["MemoryOperation"]

        self.assertEqual(set(self.schemas["CaptureResponse"]["required"]), successful_fixture_keys)
        self.assertFalse(self.schemas["CaptureResponse"]["additionalProperties"])
        self.assertEqual(self.schemas["Hat"]["enum"], list(backend.HAT_ORDER))
        self.assertEqual(
            self.schemas["VisibleHat"]["enum"],
            [hat for hat in backend.HAT_ORDER if hat != "silence"],
        )
        self.assertEqual(
            set(self.schemas["CommentPath"]["enum"]),
            {backend.comment_path_for(hat) for hat in backend.HAT_ORDER if hat != "silence"},
        )
        self.assertEqual(self.schemas["Category"]["enum"], backend.CANONICAL_CATEGORIES)
        self.assertEqual(
            set(self.schemas["MemoryOperationType"]["enum"]),
            {"createThread", "appendCaptureToThread", "updateThreadState"},
        )
        self.assertEqual(operation_schema["discriminator"]["propertyName"], "type")
        self.assertEqual(
            set(operation_schema["discriminator"]["mapping"]),
            set(self.schemas["MemoryOperationType"]["enum"]),
        )

        for fixture_name in ("comment", "existing-thread", "silence", "safety-hold"):
            self.assertEqual(set(self.fixtures[fixture_name]), successful_fixture_keys)

    def test_comment_fixture_matches_the_runtime_builder_exactly(self):
        arguments = {
            "capture_id": CAPTURE_ID,
            "transcript": TRANSCRIPT,
            "result": comment_result(),
            "memory_context": {"memoryRevision": 7, "allKnownThreads": []},
            "processed_at": PROCESSED_AT,
            "can_create_comment": True,
            "block_reason": None,
            "safety": {"hold": False, "reason": None, "categories": []},
            "thread_plan": thread_plan(),
        }

        response = backend.build_v1_response(**arguments)
        replay = backend.build_v1_response(**arguments)

        self.assertEqual(response, self.fixtures["comment"])
        self.assertEqual(replay, response)
        self.assertRegex(response["operationId"], r"^operation-[0-9a-f]{32}$")
        operation_ids = [item["operationId"] for item in response["memoryPatch"]["operations"]]
        self.assertEqual(len(operation_ids), len(set(operation_ids)))
        self.assertTrue(all(re.fullmatch(r"memory-[0-9a-f]{32}", item) for item in operation_ids))
        self.assertEqual(response["nextMemoryRevision"], response["baseMemoryRevision"] + 1)
        self.assertTrue(response["requiresExactBaseRevision"])

    def test_complete_multipart_route_matches_existing_thread_fixture(self):
        request_fixture = self.request_fixture
        pipeline = {
            "result": comment_result(),
            "witness": {},
            "threadPlan": thread_plan("thread-promotion-conflict"),
        }
        multipart = {
            key: value
            for key, value in request_fixture.items()
            if key != "audio"
        }
        multipart["audio"] = (
            io.BytesIO(b"canonical-m4a-fixture"),
            request_fixture["audio"],
        )

        with (
            patch.object(
                backend,
                "utc_now",
                return_value=datetime(2026, 7, 18, 12, 0, tzinfo=timezone.utc),
            ),
            patch.object(backend, "transcribe_audio", return_value=TRANSCRIPT) as transcribe,
            patch.object(
                backend,
                "run_safety_gate",
                return_value={"hold": False, "reason": None, "categories": []},
            ),
            patch.object(backend, "run_multi_agent_analysis", return_value=pipeline) as analyze,
            patch.object(backend, "run_critic", return_value=approved_critic_review()),
        ):
            response = backend.create_app(
                make_settings(
                    allow_text_fallback=False,
                    daily_signal_limit=99,
                    rate_limit_hourly=0,
                    rate_limit_daily=0,
                )
            ).test_client().post("/captures", data=multipart)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), self.fixtures["existing-thread"])
        self.assert_valid(response.get_json(), schema_name="CaptureResponse")
        self.assertEqual(
            [item["type"] for item in response.get_json()["memoryPatch"]["operations"]],
            ["appendCaptureToThread", "updateThreadState"],
        )
        self.assertEqual(transcribe.call_args.kwargs["filename"], "capture.m4a")
        self.assertEqual(transcribe.call_args.kwargs["language"], "en")
        self.assertEqual(analyze.call_args.kwargs["selected_mode"], "Signal")
        self.assertEqual(analyze.call_args.kwargs["insight_mode"], "automatic")
        self.assertEqual(analyze.call_args.kwargs["memory_context"]["memoryRevision"], 7)

    def test_existing_thread_operations_each_match_exactly_one_discriminated_variant(self):
        operations = self.fixtures["existing-thread"]["memoryPatch"]["operations"]
        variant_for_type = {
            "createThread": "CreateThreadOperation",
            "appendCaptureToThread": "AppendCaptureToThreadOperation",
            "updateThreadState": "UpdateThreadStateOperation",
        }

        for operation in operations:
            self.assert_valid(operation, schema_name="MemoryOperation")
            matching_variants = []
            for operation_type, schema_name in variant_for_type.items():
                if self.validator(schema_name=schema_name).is_valid(operation):
                    matching_variants.append(operation_type)
            self.assertEqual(matching_variants, [operation["type"]])

        invalid_operation = copy.deepcopy(operations[0])
        invalid_operation["type"] = "unknownOperation"
        with self.assertRaises(ValidationError):
            self.assert_valid(invalid_operation, schema_name="MemoryOperation")

    def test_silence_fixture_matches_the_runtime_builder_exactly(self):
        transcript = "A short capture."
        response = backend.build_v1_response(
            capture_id=SILENCE_CAPTURE_ID,
            transcript=transcript,
            result=backend.build_short_capture_result(transcript, "en"),
            memory_context={"memoryRevision": 8, "allKnownThreads": []},
            processed_at="2026-07-18T12:01:00Z",
            can_create_comment=False,
            block_reason="transcript_too_short",
            safety={"hold": False, "reason": None, "categories": []},
        )

        self.assertEqual(response, self.fixtures["silence"])
        self.assertIsNone(response["comment"])
        self.assertEqual(response["memoryPatch"]["operations"], [])

    def test_safety_hold_fixture_matches_the_runtime_builder_exactly(self):
        transcript = "I am in immediate danger and need urgent help."
        response = backend.build_v1_response(
            capture_id=SAFETY_CAPTURE_ID,
            transcript=transcript,
            result=backend.build_short_capture_result(transcript, "en"),
            memory_context={"memoryRevision": 9, "allKnownThreads": []},
            processed_at="2026-07-18T12:02:00Z",
            can_create_comment=True,
            block_reason=None,
            safety={
                "hold": True,
                "reason": "Immediate safety concern.",
                "categories": ["immediate danger"],
            },
            thread_plan={"shouldTrack": True, "topicKey": "must not persist"},
        )

        self.assertEqual(response, self.fixtures["safety-hold"])
        self.assertTrue(response["safety"]["hold"])
        self.assertIsNone(response["comment"])
        self.assertEqual(response["memoryPatch"]["operations"], [])

    def test_representative_error_payloads_match_the_draft_2020_12_schema(self):
        examples = [
            self.fixtures["error"],
            {"error": "Send an audio file under field 'audio'."},
            {"error": "Secure transport is required.", "code": "secure_transport_required"},
            {"error": "Signal analysis is paused.", "code": "rate_limited"},
            {"error": "Authentication is temporarily unavailable.", "code": "auth_unavailable"},
            {"error": "Signal analysis quota is temporarily unavailable.", "code": "quota_unavailable"},
            {"error": "Signal analysis is temporarily unavailable.", "code": "signal_engine_unavailable"},
        ]
        for payload in examples:
            self.assert_valid(payload, schema_name="Error")

        for invalid_payload in (
            {"error": ""},
            {"error": "Nope", "code": "unknown"},
            {"error": "Nope", "unexpected": True},
        ):
            with self.assertRaises(ValidationError):
                self.assert_valid(invalid_payload, schema_name="Error")

    def test_error_fixture_matches_the_unauthenticated_route(self):
        settings = make_settings(
            auth_required=True,
            supabase_url="https://example.supabase.co",
            supabase_anon_key="public-key",
        )
        response = backend.create_app(settings).test_client().post(
            "/captures",
            data={"text": "This request must not reach analysis."},
        )

        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.get_json(), self.fixtures["error"])
        self.assert_valid(response.get_json(), schema_name="Error")


if __name__ == "__main__":
    unittest.main()
