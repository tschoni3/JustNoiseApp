import unittest
from unittest.mock import Mock, patch

import signal_backend_final as backend


CURRENT_CAPTURE_ID = "11111111-1111-4111-8111-111111111111"
PRIOR_CAPTURE_ID_1 = "22222222-2222-4222-8222-222222222222"
PRIOR_CAPTURE_ID_2 = "33333333-3333-4333-8333-333333333333"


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


def state_moment_candidate():
    return {
        "shouldCreate": True,
        "type": "mirror",
        "title": "",
        "message": "The promotion matters, but the approval behind it is starting to feel like a trap.",
        "reason": "state_moment",
        "confidence": 0.91,
        "topicKey": "promotion conflict",
        "whyNow": "new recognition",
        "sourceCaptureIds": [CURRENT_CAPTURE_ID],
        "sourceQuotes": [],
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


class SignalBackendReleaseTests(unittest.TestCase):
    def test_operation_ids_are_stable_and_input_sensitive(self):
        first = backend.deterministic_operation_id(CURRENT_CAPTURE_ID, 4, "same transcript")
        replay = backend.deterministic_operation_id(CURRENT_CAPTURE_ID, 4, "same transcript")
        changed = backend.deterministic_operation_id(CURRENT_CAPTURE_ID, 4, "changed transcript")

        self.assertEqual(first, replay)
        self.assertNotEqual(first, changed)

    def test_local_signal_without_id_gets_a_deterministic_context_id(self):
        signal = {
            "type": "mirror",
            "text": "The promotion is starting to feel more like approval than desire.",
            "topicKey": "promotion conflict",
            "category": "work",
            "createdAt": "2026-07-11T00:00:00Z",
        }

        first = backend.normalize_local_signal(signal)
        replay = backend.normalize_local_signal(signal)

        self.assertIsNotNone(first)
        self.assertEqual(first["id"], replay["id"])
        self.assertTrue(first["id"].startswith("signal-context-"))

    def test_state_moment_uses_current_capture_without_history(self):
        accepted = backend.validate_signal_candidate(
            settings=make_settings(),
            current_capture_id=CURRENT_CAPTURE_ID,
            candidate=state_moment_candidate(),
            previous_captures=[],
            memory_context={"threads": []},
        )

        self.assertEqual(accepted, (True, None))

    def test_canonical_hat_policy_drives_schema_and_paths(self):
        schema_hats = backend.THREAD_STATE_SCHEMA["properties"]["comment"]["properties"]["type"]["enum"]

        self.assertEqual(schema_hats, list(backend.HAT_ORDER))
        self.assertEqual(set(schema_hats), set(backend.HAT_POLICY))
        self.assertEqual(backend.comment_path_for("mirror"), "state_moment")
        self.assertEqual(backend.comment_path_for("pattern"), "narrative_change")
        self.assertEqual(backend.HAT_POLICY["pattern"]["minimumPriorCaptures"], 2)

    def test_narrative_hats_require_repeated_thread_before_agent_selection(self):
        state_only = set(backend.eligible_comment_hats({"recentCaptures": [], "threads": []}))
        unrelated_history = set(
            backend.eligible_comment_hats(
                {
                    "recentCaptures": [
                        {"captureId": PRIOR_CAPTURE_ID_1},
                        {"captureId": PRIOR_CAPTURE_ID_2},
                    ],
                    "threads": [],
                }
            )
        )
        narrative_ready = set(
            backend.eligible_comment_hats(
                {
                    "recentCaptures": [
                        {"captureId": PRIOR_CAPTURE_ID_1},
                        {"captureId": PRIOR_CAPTURE_ID_2},
                    ],
                    "threads": [
                        {
                            "topicKey": "work approval",
                            "captureIds": [PRIOR_CAPTURE_ID_1, PRIOR_CAPTURE_ID_2],
                            "occurrenceCount": 2,
                        }
                    ],
                }
            )
        )

        self.assertEqual(state_only, {*backend.STATE_MOMENT_HATS, "silence"})
        self.assertEqual(unrelated_history, state_only)
        self.assertTrue(backend.NARRATIVE_CHANGE_HATS <= narrative_ready)

    def test_thread_agent_receives_only_eligible_hats_and_canonical_policy(self):
        agent_result = {
            "thread": {
                "shouldTrack": False,
                "threadId": "",
                "topicKey": "",
                "label": "",
                "category": "uncategorized",
                "themes": [],
                "state": "",
            },
            "comment": {
                "shouldCreate": False,
                "type": "silence",
                "reason": "silence",
                "confidence": 0.0,
                "topicKey": "",
                "whyNow": "",
                "sourceCaptureIds": [],
                "sourceQuotes": [],
            },
        }
        eligible_hats = ["mirror", "anchor", "question", "silence"]

        with patch.object(backend, "run_structured_agent", return_value=agent_result) as run_agent:
            backend.run_thread_state_agent(
                settings=make_settings(),
                witness={},
                current_capture_id=CURRENT_CAPTURE_ID,
                memory_context={},
                selected_mode="Signal",
                insight_mode="automatic",
                eligible_hats=eligible_hats,
            )

        kwargs = run_agent.call_args.kwargs
        schema_hats = kwargs["schema"]["properties"]["comment"]["properties"]["type"]["enum"]
        self.assertEqual(schema_hats, eligible_hats)
        self.assertEqual(kwargs["payload"]["decisionPolicy"]["eligibleHats"], eligible_hats)
        self.assertEqual(
            [item["hat"] for item in kwargs["payload"]["decisionPolicy"]["hats"]],
            eligible_hats,
        )

    def test_policy_rejects_a_reason_that_does_not_match_the_hat(self):
        candidate = state_moment_candidate()
        candidate["reason"] = "current_question"

        rejected = backend.validate_signal_candidate(
            make_settings(), CURRENT_CAPTURE_ID, candidate, [], {"threads": []}
        )

        self.assertEqual(rejected, (False, "candidate_state_moment_reason_mismatch"))

    def test_writer_output_must_remain_one_sentence(self):
        candidate = state_moment_candidate()
        candidate["message"] = "The promotion matters to you. Approval is starting to matter more than the work."

        rejected = backend.validate_signal_candidate(
            make_settings(), CURRENT_CAPTURE_ID, candidate, [], {"threads": []}
        )

        self.assertEqual(rejected, (False, "candidate_message_too_long"))

    def test_narrative_change_requires_two_prior_captures(self):
        candidate = {
            "shouldCreate": True,
            "type": "pattern",
            "title": "",
            "message": "The same pressure to prove yourself keeps returning whenever success gets close.",
            "reason": "recurring_pattern",
            "confidence": 0.91,
            "topicKey": "work approval",
            "sourceCaptureIds": [PRIOR_CAPTURE_ID_1, PRIOR_CAPTURE_ID_2],
            "sourceQuotes": [
                {"captureId": PRIOR_CAPTURE_ID_1, "quote": "I need them to see I can do it."},
                {"captureId": PRIOR_CAPTURE_ID_2, "quote": "I am chasing the title again."},
            ],
        }
        history = [{"captureId": PRIOR_CAPTURE_ID_1}, {"captureId": PRIOR_CAPTURE_ID_2}]
        memory = {
            "threads": [
                {
                    "topicKey": "work approval",
                    "captureIds": [PRIOR_CAPTURE_ID_1, PRIOR_CAPTURE_ID_2],
                    "occurrenceCount": 2,
                }
            ]
        }

        accepted = backend.validate_signal_candidate(
            make_settings(), CURRENT_CAPTURE_ID, candidate, history, memory
        )
        rejected = backend.validate_signal_candidate(
            make_settings(), CURRENT_CAPTURE_ID, candidate, history[:1], memory
        )
        mismatched_quotes = {
            **candidate,
            "sourceQuotes": [
                {"captureId": PRIOR_CAPTURE_ID_1, "quote": "I need them to see I can do it."},
                {"captureId": CURRENT_CAPTURE_ID, "quote": "This quote is not from prior evidence."},
            ],
        }
        rejected_quotes = backend.validate_signal_candidate(
            make_settings(), CURRENT_CAPTURE_ID, mismatched_quotes, history, memory
        )

        self.assertEqual(accepted, (True, None))
        self.assertEqual(rejected, (False, "needs_two_prior_captures"))
        self.assertEqual(rejected_quotes, (False, "needs_two_prior_quotes"))

    def test_pipeline_blocks_unsupported_narrative_before_writer(self):
        witness = {
            "sourceLanguage": "en",
            "summary": "Approval pressure is returning.",
            "themes": ["approval"],
            "category": "work",
            "emotion": "tense",
            "intensity": 0.8,
            "strongQuote": "I am chasing approval again.",
            "context": "work",
            "tension": "approval versus autonomy",
            "desire": "autonomy",
            "avoidedAction": "deciding what I want",
            "currentState": "uncertain",
            "highlight": "I am chasing approval again.",
        }
        thread_state = {
            "thread": {
                "shouldTrack": True,
                "threadId": "thread-work-approval",
                "topicKey": "work approval",
                "label": "Work approval",
                "category": "work",
                "themes": ["approval"],
                "state": "active",
            },
            "comment": {
                "shouldCreate": True,
                "type": "pattern",
                "reason": "recurring_pattern",
                "confidence": 0.91,
                "topicKey": "work approval",
                "whyNow": "the pressure returned",
                "sourceCaptureIds": [PRIOR_CAPTURE_ID_1],
                "sourceQuotes": [
                    {"captureId": PRIOR_CAPTURE_ID_1, "quote": "I need them to approve."}
                ],
            },
        }
        memory = {
            "recentCaptures": [
                {"captureId": PRIOR_CAPTURE_ID_1},
                {"captureId": PRIOR_CAPTURE_ID_2},
            ],
            "threads": [
                {
                    "topicKey": "work approval",
                    "captureIds": [PRIOR_CAPTURE_ID_1, PRIOR_CAPTURE_ID_2],
                    "occurrenceCount": 2,
                }
            ],
        }

        with (
            patch.object(backend, "run_witness", return_value=witness),
            patch.object(backend, "run_thread_state_agent", return_value=thread_state),
            patch.object(backend, "run_writer") as writer,
        ):
            result = backend.run_multi_agent_analysis(
                settings=make_settings(),
                transcript="Approval pressure is returning, but I still do not know what I want.",
                language="en",
                current_capture_id=CURRENT_CAPTURE_ID,
                memory_context=memory,
                selected_mode="Signal",
                insight_mode="automatic",
            )

        writer.assert_not_called()
        self.assertFalse(result["result"]["signal"]["shouldCreate"])
        self.assertEqual(result["result"]["signal"]["type"], "silence")

    def test_writer_receives_a_bounded_structured_brief(self):
        writer_output = {
            "title": "",
            "message": "The promotion matters, but approval is starting to matter more than the work.",
        }

        with patch.object(backend, "run_structured_agent", return_value=writer_output) as run_agent:
            backend.run_writer(
                settings=make_settings(),
                witness={
                    "summary": "Promotion feels like approval.",
                    "tension": "achievement versus autonomy",
                    "desire": "autonomy",
                },
                comment_plan=state_moment_candidate(),
                language="en",
            )

        payload = run_agent.call_args.kwargs["payload"]
        self.assertEqual(set(payload), {"languageHint", "writingBrief"})
        self.assertEqual(payload["writingBrief"]["hat"], "mirror")
        self.assertEqual(payload["writingBrief"]["output"]["sentenceCount"], 1)
        self.assertIn("tension", payload["writingBrief"]["currentEvidence"])

    def test_critic_approval_is_computed_from_every_check(self):
        approved = approved_critic_review()
        unsupported = {**approved, "evidenceSupported": False, "reasonCode": "unsupported_evidence"}
        inconsistent = {**approved, "reasonCode": "generic"}

        self.assertIsNone(backend.critic_rejection_reason(approved))
        self.assertEqual(backend.critic_rejection_reason(unsupported), "unsupported_evidence")
        self.assertEqual(backend.critic_rejection_reason(inconsistent), "critic_reason_mismatch")

    def test_thread_updates_retain_prior_evidence(self):
        existing_thread = {
            "id": "thread-work-approval",
            "label": "Work approval",
            "topicKey": "work approval",
            "category": "work",
            "themes": ["work"],
            "occurrenceCount": 2,
            "intensity": 0.6,
            "captureIds": [PRIOR_CAPTURE_ID_1, PRIOR_CAPTURE_ID_2],
            "evidenceQuotes": [
                {"captureId": PRIOR_CAPTURE_ID_1, "quote": "First quote"},
                {"captureId": PRIOR_CAPTURE_ID_2, "quote": "Second quote"},
            ],
        }
        result = {
            "capture": {
                "summary": "Current quote",
                "strongQuote": "Current quote",
                "themes": ["work"],
                "category": "work",
                "intensity": 0.8,
            },
            "signal": {"title": "", "type": "silence"},
        }
        thread_plan = {
            "shouldTrack": True,
            "threadId": existing_thread["id"],
            "topicKey": "work approval",
            "label": "Work approval",
            "category": "work",
            "themes": ["work"],
            "state": "active",
        }

        patch_payload, _ = backend.build_v1_memory_patch(
            CURRENT_CAPTURE_ID,
            result,
            {"memoryRevision": 0, "allKnownThreads": [existing_thread]},
            "2026-07-10T00:00:00Z",
            False,
            thread_plan,
            "Current quote",
        )
        quotes = patch_payload["operations"][1]["threadPatch"]["evidenceQuotes"]

        self.assertEqual(
            [quote["captureId"] for quote in quotes],
            [PRIOR_CAPTURE_ID_1, PRIOR_CAPTURE_ID_2, CURRENT_CAPTURE_ID],
        )

    def test_capture_route_requires_a_valid_supabase_session(self):
        settings = make_settings(
            auth_required=True,
            supabase_url="https://example.supabase.co",
            supabase_anon_key="public-key",
        )
        client = backend.create_app(settings).test_client()

        response = client.post("/captures", data={"text": "This request must not reach analysis."})

        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.get_json()["code"], "unauthenticated")

    def test_authenticated_capture_returns_a_swift_v1_comment(self):
        settings = make_settings(
            auth_required=True,
            supabase_url="https://example.supabase.co",
            supabase_anon_key="public-key",
        )
        auth_response = Mock(status_code=200)
        auth_response.json.return_value = {"id": "user-12345678"}

        def pipeline(**kwargs):
            return {
                "result": {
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
                    "signal": state_moment_candidate(),
                },
                "witness": {},
                "threadPlan": {
                    "shouldTrack": True,
                    "threadId": "",
                    "topicKey": "promotion conflict",
                    "label": "Promotion conflict",
                    "category": "work",
                    "themes": ["promotion", "approval"],
                    "state": "active",
                },
            }

        with (
            patch.object(backend.requests, "get", return_value=auth_response) as auth_get,
            patch.object(
                backend,
                "run_safety_gate",
                return_value={
                    "isSafe": True,
                    "blocked": False,
                    "hold": False,
                    "reason": None,
                    "categories": [],
                },
            ),
            patch.object(backend, "run_multi_agent_analysis", side_effect=pipeline),
            patch.object(backend, "run_critic", return_value=approved_critic_review()),
        ):
            response = backend.create_app(settings).test_client().post(
                "/captures",
                headers={"Authorization": "Bearer valid-token"},
                data={
                    "text": "I keep chasing a promotion, but I want approval more than the job itself.",
                    "capture_id": CURRENT_CAPTURE_ID,
                    "language": "en",
                    "memory_revision": "0",
                },
            )

        payload = response.get_json()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            set(payload),
            {
                "contractVersion",
                "engineVersion",
                "operationId",
                "baseMemoryRevision",
                "nextMemoryRevision",
                "requiresExactBaseRevision",
                "capturePatch",
                "memoryPatch",
                "commentDecision",
                "safety",
                "comment",
                "serverStorage",
            },
        )
        self.assertEqual(payload["contractVersion"], 1)
        self.assertEqual(payload["engineVersion"], backend.ENGINE_VERSION)
        self.assertEqual(payload["comment"]["hat"], "mirror")
        self.assertEqual(payload["comment"]["path"], "state_moment")
        self.assertTrue(all(item.get("operationId") for item in payload["memoryPatch"]["operations"]))
        auth_get.assert_called_once_with(
            "https://example.supabase.co/auth/v1/user",
            headers={
                "apikey": "public-key",
                "Authorization": "Bearer valid-token",
            },
            timeout=5.0,
        )

    def test_rate_limiter_enforces_hourly_and_daily_windows(self):
        limiter = backend.UserRateLimiter(hourly_limit=2, daily_limit=3)

        self.assertEqual(limiter.allow("user", now=0), (True, 0))
        self.assertEqual(limiter.allow("user", now=1), (True, 0))
        self.assertFalse(limiter.allow("user", now=2)[0])
        self.assertEqual(limiter.allow("user", now=3601), (True, 0))
        self.assertFalse(limiter.allow("user", now=3602)[0])

    def test_health_exposes_build_and_disables_caching(self):
        client = backend.create_app(make_settings()).test_client()
        response = client.get("/health")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["build"], backend.BACKEND_BUILD_ID)
        self.assertEqual(response.get_json()["policy_version"], backend.POLICY_VERSION)
        self.assertEqual(response.headers["Cache-Control"], "no-store")

    def test_health_fails_when_required_auth_is_not_configured(self):
        client = backend.create_app(make_settings(auth_required=True)).test_client()
        response = client.get("/health")

        self.assertEqual(response.status_code, 503)
        self.assertFalse(response.get_json()["ok"])

    def test_route_rate_limit_stops_work_before_analysis(self):
        settings = make_settings(rate_limit_hourly=1, rate_limit_daily=2)
        client = backend.create_app(settings).test_client()

        with patch.object(
            backend,
            "run_safety_gate",
            return_value={
                "isSafe": True,
                "blocked": False,
                "hold": False,
                "reason": None,
                "categories": [],
            },
        ) as safety_gate:
            first = client.post(
                "/captures",
                data={"text": "A short capture", "capture_id": CURRENT_CAPTURE_ID},
            )
            second = client.post(
                "/captures",
                data={"text": "Another short capture", "capture_id": PRIOR_CAPTURE_ID_1},
            )

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 429)
        self.assertEqual(second.get_json()["code"], "rate_limited")
        self.assertIsNotNone(second.headers.get("Retry-After"))
        self.assertEqual(safety_gate.call_count, 1)

    def test_structured_agents_disable_provider_storage(self):
        response = Mock(output_text='{"approved": true}')
        client = Mock()
        client.responses.create.return_value = response

        with patch.object(backend, "get_openai_client", return_value=client):
            parsed = backend.run_structured_agent(
                settings=make_settings(),
                name="privacy_test",
                instructions="Return approval.",
                payload={},
                schema={
                    "type": "object",
                    "properties": {"approved": {"type": "boolean"}},
                    "required": ["approved"],
                    "additionalProperties": False,
                },
                max_output_tokens=20,
            )

        self.assertEqual(parsed, {"approved": True})
        self.assertIs(client.responses.create.call_args.kwargs["store"], False)
        self.assertEqual(client.responses.create.call_args.kwargs["reasoning"], {"effort": "minimal"})


if __name__ == "__main__":
    unittest.main()
