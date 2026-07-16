from __future__ import annotations

import json
import hashlib
import logging
import math
import os
import re
import tempfile
import time
import uuid
from collections import deque
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Lock
from typing import Any

import requests
from flask import Flask, jsonify, request
from werkzeug.utils import secure_filename

try:
    from dotenv import load_dotenv
except Exception:
    load_dotenv = None

try:
    from openai import OpenAI
except Exception:
    OpenAI = None


logger = logging.getLogger("justnoise")

ENGINE_VERSION = "justnoise-backend-v1"
POLICY_VERSION = "justnoise-comment-policy-v1"
BACKEND_BUILD_ID = "justnoise-public-v1-20260711"


# ============================================================
# JustNoise Signal V1 — Stateless Backend
#
# Final architecture:
# Signal Engine
# ├── Safety Gate -> hold unsafe captures before normal analysis
# ├── Witness -> extract structured state from a Capture
# ├── Thread + State -> propose durable local-memory changes
# ├── Writer -> draft one short comment when useful
# └── Critic -> approve or reject the final comment
#
# Non-negotiables:
# - iPhone owns long-term memory
# - Backend stores nothing
# - Every recording becomes a Capture first
# - Most Captures create no Signal
# - State Moments may use evidence from the current Capture
# - Narrative Changes require evidence from at least two prior Captures
# ============================================================


# ============================================================
# Utils
# ============================================================

def clean(value: Any, limit: int = 4000) -> str:
    return str(value or "").strip()[:limit].strip()


def normalize_language(value: Any, fallback: str = "und") -> str:
    raw = clean(value, 20).lower()
    raw = re.sub(r"[^a-z0-9-]", "", raw)
    return raw or fallback


def normalize_key(value: Any, limit: int = 140) -> str:
    text = clean(value, limit).lower()
    text = re.sub(r"[^\w\s]", " ", text, flags=re.UNICODE)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def normalize_themes(values: Any, limit: int = 6) -> list[str]:
    if isinstance(values, str):
        values = [item.strip() for item in re.split(r"[,;/|]", values) if item.strip()]

    if not isinstance(values, list):
        return []

    out: list[str] = []
    for value in values:
        theme = normalize_key(value, 48)
        if theme and theme not in out:
            out.append(theme)
        if len(out) >= limit:
            break
    return out


def token_count(value: Any) -> int:
    return len(re.findall(r"[^\W_]+", clean(value, 12000), flags=re.UNICODE))


def clamp_float(value: Any, default: float = 0.0) -> float:
    try:
        number = float(value)
    except Exception:
        number = default
    return max(0.0, min(1.0, number))


def bool_env(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def int_env(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except Exception:
        return default


def float_env(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except Exception:
        return default


def safe_id(value: Any) -> str:
    raw = clean(value, 64)
    if re.match(r"^[a-zA-Z0-9_-]{8,64}$", raw):
        return raw
    return str(uuid.uuid4())


def parse_json_value(value: Any, fallback: Any) -> Any:
    if value is None:
        return fallback
    if isinstance(value, (dict, list)):
        return value
    if not isinstance(value, str):
        return fallback
    value = value.strip()
    if not value:
        return fallback
    try:
        return json.loads(value)
    except Exception:
        return fallback


def list_from_any(value: Any) -> list[Any]:
    parsed = parse_json_value(value, value)
    return parsed if isinstance(parsed, list) else []


def dict_from_any(value: Any) -> dict[str, Any]:
    parsed = parse_json_value(value, value)
    return parsed if isinstance(parsed, dict) else {}


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def isoformat_utc(value: datetime | None = None) -> str:
    current = value or utc_now()
    return current.isoformat().replace("+00:00", "Z")


def parse_iso8601(value: Any) -> datetime | None:
    text = clean(value, 80)
    if not text:
        return None

    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"

    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None

    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


HAT_ORDER = ("mirror", "anchor", "question", "pattern", "action", "reframe", "silence")
HAT_POLICY: dict[str, dict[str, Any]] = {
    "mirror": {
        "path": "state_moment",
        "allowedReasons": ("state_moment", "current_clarity"),
        "minimumPriorCaptures": 0,
        "minimumPriorQuotes": 0,
        "requiresCurrentCapture": True,
        "requiresThreadSupport": False,
        "minimumMessageCharacters": 8,
        "minimumMessageWords": 5,
        "purpose": "Name one explicit tension in the current capture without advice or a question.",
    },
    "anchor": {
        "path": "state_moment",
        "allowedReasons": ("current_clarity", "state_moment"),
        "minimumPriorCaptures": 0,
        "minimumPriorQuotes": 0,
        "requiresCurrentCapture": True,
        "requiresThreadSupport": False,
        "minimumMessageCharacters": 8,
        "minimumMessageWords": 5,
        "purpose": "Name one explicit realization, value, decision, or source of clarity in the current capture.",
    },
    "question": {
        "path": "state_moment",
        "allowedReasons": ("current_question", "state_moment"),
        "minimumPriorCaptures": 0,
        "minimumPriorQuotes": 0,
        "requiresCurrentCapture": True,
        "requiresThreadSupport": False,
        "minimumMessageCharacters": 8,
        "minimumMessageWords": 5,
        "purpose": "Ask one open question about an unresolved choice already present in the current capture.",
    },
    "pattern": {
        "path": "narrative_change",
        "allowedReasons": ("recurring_pattern", "narrative_change"),
        "minimumPriorCaptures": 2,
        "minimumPriorQuotes": 2,
        "requiresCurrentCapture": False,
        "requiresThreadSupport": True,
        "minimumMessageCharacters": 16,
        "minimumMessageWords": 8,
        "purpose": "Name one recurrence supported by at least two prior captures without claiming it always happens.",
    },
    "action": {
        "path": "narrative_change",
        "allowedReasons": ("next_step", "narrative_change"),
        "minimumPriorCaptures": 2,
        "minimumPriorQuotes": 2,
        "requiresCurrentCapture": False,
        "requiresThreadSupport": True,
        "minimumMessageCharacters": 16,
        "minimumMessageWords": 8,
        "purpose": "Offer one small next step grounded in a repeated obstacle and a stated desire.",
    },
    "reframe": {
        "path": "narrative_change",
        "allowedReasons": ("reframe", "narrative_change"),
        "minimumPriorCaptures": 2,
        "minimumPriorQuotes": 2,
        "requiresCurrentCapture": False,
        "requiresThreadSupport": True,
        "minimumMessageCharacters": 16,
        "minimumMessageWords": 8,
        "purpose": "Offer one alternative interpretation supported by a change across prior captures.",
    },
    "silence": {
        "path": "silence",
        "allowedReasons": ("silence",),
        "minimumPriorCaptures": 0,
        "minimumPriorQuotes": 0,
        "requiresCurrentCapture": False,
        "requiresThreadSupport": False,
        "minimumMessageCharacters": 0,
        "minimumMessageWords": 0,
        "purpose": "Return no user-facing comment.",
    },
}
FINAL_COMMENT_HATS = frozenset(HAT_POLICY)
STATE_MOMENT_HATS = frozenset(
    hat for hat, policy in HAT_POLICY.items() if policy["path"] == "state_moment"
)
NARRATIVE_CHANGE_HATS = frozenset(
    hat for hat, policy in HAT_POLICY.items() if policy["path"] == "narrative_change"
)
FINAL_COMMENT_REASONS = frozenset(
    reason
    for policy in HAT_POLICY.values()
    for reason in policy["allowedReasons"]
)


def hat_policy_payload(hats: list[str] | tuple[str, ...] | None = None) -> list[dict[str, Any]]:
    selected_hats = set(HAT_ORDER if hats is None else hats)
    return [
        {
            "hat": hat,
            **{
                key: list(value) if isinstance(value, tuple) else value
                for key, value in HAT_POLICY[hat].items()
            },
        }
        for hat in HAT_ORDER
        if hat in selected_hats
    ]


def deterministic_identifier(prefix: str, *parts: Any) -> str:
    material = "\x1f".join(clean(part, 1000) for part in parts)
    digest = hashlib.sha256(material.encode("utf-8")).hexdigest()[:32]
    return f"{prefix}-{digest}"


def transcript_fingerprint(transcript: str) -> str:
    return hashlib.sha256(clean(transcript, 12000).encode("utf-8")).hexdigest()


def deterministic_operation_id(
    capture_id: str,
    base_memory_revision: int,
    transcript: str = "",
) -> str:
    return deterministic_identifier(
        "operation",
        ENGINE_VERSION,
        capture_id,
        base_memory_revision,
        transcript_fingerprint(transcript),
    )


def deterministic_comment_id(capture_id: str) -> str:
    return deterministic_identifier("comment", ENGINE_VERSION, capture_id)


def memory_operation(
    parent_operation_id: str,
    operation_type: str,
    subject: str,
    **payload: Any,
) -> dict[str, Any]:
    return {
        "operationId": deterministic_identifier("memory", parent_operation_id, operation_type, subject),
        "type": operation_type,
        **payload,
    }


def comment_path_for(hat: str) -> str:
    return clean(HAT_POLICY.get(hat, {}).get("path"), 32) or "silence"


# ============================================================
# Config
# ============================================================

@dataclass(frozen=True)
class Settings:
    llm_model: str
    transcription_model: str
    signal_threshold: float
    memory_size: int
    max_upload_bytes: int
    allow_text_fallback: bool
    min_words_for_llm: int
    daily_signal_limit: int
    enforce_secure_transport: bool
    reject_generic_signals: bool
    auth_required: bool = True
    supabase_url: str = ""
    supabase_anon_key: str = ""
    auth_timeout_seconds: float = 5.0
    rate_limit_hourly: int = 12
    rate_limit_daily: int = 30


def load_settings() -> Settings:
    return Settings(
        llm_model=os.getenv("LLM_MODEL", "gpt-5-nano"),
        transcription_model=os.getenv("TRANSCRIPTION_MODEL", "gpt-4o-mini-transcribe"),
        signal_threshold=max(0.0, min(float_env("SIGNAL_THRESHOLD", 0.80), 1.0)),
        memory_size=max(3, min(int_env("MEMORY_SIZE", 10), 30)),
        max_upload_bytes=max(1_000_000, int_env("MAX_AUDIO_UPLOAD_BYTES", 25 * 1024 * 1024)),
        allow_text_fallback=bool_env("ALLOW_TEXT_FALLBACK", False),
        min_words_for_llm=max(3, min(int_env("MIN_WORDS_FOR_LLM", 5), 50)),
        daily_signal_limit=max(0, min(int_env("DAILY_SIGNAL_LIMIT", 3), 10)),
        enforce_secure_transport=bool_env("ENFORCE_SECURE_TRANSPORT", True),
        reject_generic_signals=bool_env("REJECT_GENERIC_SIGNALS", True),
        auth_required=bool_env("AUTH_REQUIRED", True),
        supabase_url=clean(os.getenv("SUPABASE_URL"), 500).rstrip("/"),
        supabase_anon_key=clean(os.getenv("SUPABASE_ANON_KEY"), 1000),
        auth_timeout_seconds=max(1.0, min(float_env("AUTH_TIMEOUT_SECONDS", 5.0), 15.0)),
        rate_limit_hourly=max(0, min(int_env("RATE_LIMIT_HOURLY", 12), 100)),
        rate_limit_daily=max(0, min(int_env("RATE_LIMIT_DAILY", 30), 500)),
    )


# ============================================================
# OpenAI
# ============================================================

_openai_client = None


def get_openai_client():
    global _openai_client

    if _openai_client is not None:
        return _openai_client

    if OpenAI is None:
        raise RuntimeError("openai package is not installed.")

    api_key = clean(os.getenv("OPENAI_API_KEY"), 500)
    if not api_key:
        raise RuntimeError("OPENAI_API_KEY is not configured.")

    _openai_client = OpenAI(
        api_key=api_key,
        timeout=max(2.0, min(float_env("OPENAI_TIMEOUT_SECONDS", 12.0), 30.0)),
        max_retries=0,
    )
    return _openai_client


def response_text(response: Any) -> str:
    direct = getattr(response, "output_text", None)
    if direct:
        return clean(direct, 40000)

    try:
        data = response.model_dump()
    except Exception:
        data = {}

    if data.get("output_text"):
        return clean(data["output_text"], 40000)

    for item in data.get("output", []) or []:
        for content in item.get("content", []) or []:
            if isinstance(content, dict) and content.get("text"):
                return clean(content["text"], 40000)

    raise RuntimeError("OpenAI returned no output text.")


# ============================================================
# Request helpers
# ============================================================

def request_json() -> dict[str, Any]:
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def field(name: str, default: Any = None) -> Any:
    if name in request.form:
        return request.form.get(name)
    if name in request.args:
        return request.args.get(name)
    return request_json().get(name, default)


def get_language() -> str | None:
    value = field("language") or field("source_language") or field("sourceLanguage")
    return normalize_language(value) if value else None


def get_selected_mode() -> str:
    return clean(
        field("selected_mode") or field("selectedMode") or "Signal",
        64,
    ) or "Signal"


def get_insight_mode() -> str:
    value = clean(field("insight_mode") or field("insightMode") or "automatic", 16).lower()
    return "manual" if value == "manual" else "automatic"


def get_client_capture_id() -> str:
    return safe_id(field("capture_id") or field("captureId") or field("id"))


def uploaded_audio_file():
    audio = request.files.get("audio")

    if audio and audio.filename:
        return audio

    if len(request.files) == 1:
        key_name = next(iter(request.files.keys()))
        audio = next(iter(request.files.values()))
        if audio and audio.filename:
            logger.warning(
                "[compat] accepted single upload field '%s'. Rename it to 'audio' in iOS.",
                key_name,
            )
            return audio

    return None


def request_arrived_securely() -> bool:
    forwarded_proto = clean(request.headers.get("X-Forwarded-Proto"), 16).lower()
    if forwarded_proto in {"http", "https"}:
        return forwarded_proto == "https"

    forwarded_ssl = clean(request.headers.get("X-Forwarded-SSL"), 16).lower()
    if forwarded_ssl in {"on", "off"}:
        return forwarded_ssl == "on"

    return bool(request.is_secure)


class AuthenticationRejected(Exception):
    pass


class AuthenticationUnavailable(Exception):
    pass


def request_bearer_token() -> str:
    authorization = clean(request.headers.get("Authorization"), 4096)
    scheme, separator, token = authorization.partition(" ")
    if separator and scheme.lower() == "bearer":
        return clean(token, 4000)
    return ""


def authenticated_user_id(settings: Settings) -> str:
    if not settings.auth_required:
        return "development-user"

    if not settings.supabase_url or not settings.supabase_anon_key:
        raise AuthenticationUnavailable("Supabase authentication is not configured.")

    token = request_bearer_token()
    if not token:
        raise AuthenticationRejected("Authentication is required.")

    try:
        response = requests.get(
            f"{settings.supabase_url}/auth/v1/user",
            headers={
                "apikey": settings.supabase_anon_key,
                "Authorization": f"Bearer {token}",
            },
            timeout=settings.auth_timeout_seconds,
        )
    except requests.RequestException as exc:
        raise AuthenticationUnavailable("Authentication is temporarily unavailable.") from exc

    if response.status_code != 200:
        if response.status_code >= 500:
            raise AuthenticationUnavailable("Authentication is temporarily unavailable.")
        raise AuthenticationRejected("The current session is not valid.")

    try:
        user_id = clean(response.json().get("id"), 128)
    except Exception as exc:
        raise AuthenticationUnavailable("Authentication returned an invalid response.") from exc

    if not user_id:
        raise AuthenticationRejected("The current session is not valid.")
    return user_id


class UserRateLimiter:
    def __init__(self, hourly_limit: int, daily_limit: int):
        self.hourly_limit = hourly_limit
        self.daily_limit = daily_limit
        self._events: dict[str, deque[float]] = {}
        self._lock = Lock()

    def allow(self, user_id: str, now: float | None = None) -> tuple[bool, int]:
        if self.hourly_limit <= 0 and self.daily_limit <= 0:
            return True, 0

        current = time.monotonic() if now is None else now
        hourly_cutoff = current - 60 * 60
        daily_cutoff = current - 24 * 60 * 60
        key = hashlib.sha256(user_id.encode("utf-8")).hexdigest()

        with self._lock:
            events = self._events.setdefault(key, deque())
            while events and events[0] <= daily_cutoff:
                events.popleft()

            if self.daily_limit > 0 and len(events) >= self.daily_limit:
                retry_after = math.ceil(max(1.0, events[0] + 24 * 60 * 60 - current))
                return False, retry_after

            hourly_events = [event for event in events if event > hourly_cutoff]
            if self.hourly_limit > 0 and len(hourly_events) >= self.hourly_limit:
                retry_after = math.ceil(max(1.0, hourly_events[0] + 60 * 60 - current))
                return False, retry_after

            events.append(current)
            if len(self._events) > 1000:
                stale_keys = [
                    event_key
                    for event_key, event_queue in self._events.items()
                    if not event_queue or event_queue[-1] <= daily_cutoff
                ]
                for stale_key in stale_keys:
                    self._events.pop(stale_key, None)

        return True, 0


# ============================================================
# Signal Engine / Listen
# ============================================================

def transcribe_audio(
    settings: Settings,
    file_path: str,
    filename: str,
    mime_type: str | None,
    language: str | None,
) -> str:
    api_key = clean(os.getenv("OPENAI_API_KEY"), 500)
    if not api_key:
        raise RuntimeError("OPENAI_API_KEY is not configured.")

    with open(file_path, "rb") as audio:
        response = requests.post(
            "https://api.openai.com/v1/audio/transcriptions",
            headers={"Authorization": f"Bearer {api_key}"},
            files={"file": (filename, audio, mime_type or "audio/mp4")},
            data={
                "model": settings.transcription_model,
                "response_format": "json",
                **({"language": language} if language and language != "und" else {}),
            },
            timeout=max(3.0, min(float_env("TRANSCRIPTION_TIMEOUT_SECONDS", 15.0), 25.0)),
        )

    if response.status_code >= 400:
        raise RuntimeError(f"Transcription failed: {response.status_code} {response.text[:500]}")

    transcript = clean(response.json().get("text"), 12000)
    if not transcript:
        raise ValueError("The recording could not be transcribed.")

    return transcript


def listen_to_request(settings: Settings) -> tuple[str, str, str | None]:
    language = get_language()
    audio = uploaded_audio_file()
    temp_path = None

    try:
        if audio:
            audio_bytes = audio.read()

            if not audio_bytes:
                raise ValueError("Audio file is empty.")

            if len(audio_bytes) > settings.max_upload_bytes:
                raise ValueError("Audio file is too large.")

            filename = secure_filename(audio.filename) or "recording.m4a"

            with tempfile.NamedTemporaryFile(delete=False, suffix=Path(filename).suffix or ".m4a") as temp:
                temp.write(audio_bytes)
                temp_path = temp.name

            transcript = transcribe_audio(
                settings=settings,
                file_path=temp_path,
                filename=filename,
                mime_type=audio.mimetype,
                language=language,
            )
            return transcript, "audio", language

        if not settings.allow_text_fallback:
            raise ValueError("Send an audio file under field 'audio'.")

        transcript = clean(field("text"), 12000)
        if not transcript:
            logger.warning(
                "[capture rejected] content_type=%s files=%s form_keys=%s json_keys=%s",
                request.content_type,
                sorted(request.files.keys()),
                sorted(request.form.keys()),
                sorted(request_json().keys()),
            )
            raise ValueError("Send an audio file under field 'audio' or text under field 'text'.")

        return transcript, "text", language

    finally:
        if temp_path and os.path.exists(temp_path):
            try:
                os.remove(temp_path)
            except Exception:
                pass


# ============================================================
# Signal Engine / Remember
# ============================================================

DEFAULT_CATEGORIES = {
    "work": ["work", "job", "career", "business", "startup", "founder", "office", "client", "sales", "outreach"],
    "money_security": ["money", "debt", "income", "security", "rent", "cost", "finance", "salary", "runway"],
    "health_body": ["health", "body", "gym", "training", "sleep", "skin", "pain", "energy", "fitness"],
    "relationships": ["relationship", "friend", "family", "partner", "dating", "connection", "lonely"],
    "creativity_identity": ["creative", "identity", "design", "music", "art", "expression", "mission", "purpose"],
    "emotions_mind": ["stress", "fear", "anxiety", "doubt", "overthinking", "sad", "angry", "pressure", "shame"],
    "projects_execution": ["project", "execution", "avoid", "procrastinate", "build", "launch", "ship", "finish"],
    "life_direction": ["direction", "future", "freedom", "meaning", "choice", "decision", "clarity", "stuck"],
}
CANONICAL_CATEGORIES = [*DEFAULT_CATEGORIES.keys(), "uncategorized"]


def infer_category(*texts: Any) -> str:
    blob = normalize_key(" ".join(clean(t, 500) for t in texts), 1200)
    if not blob:
        return "uncategorized"

    best_category = "uncategorized"
    best_score = 0
    for category, keywords in DEFAULT_CATEGORIES.items():
        score = sum(1 for keyword in keywords if re.search(rf"\b{re.escape(keyword)}\b", blob))
        if score > best_score:
            best_score = score
            best_category = category
    return best_category


def canonical_category(value: Any, *supporting_texts: Any) -> str:
    normalized = normalize_key(value, 64).replace(" ", "_")
    if normalized in DEFAULT_CATEGORIES:
        return normalized
    return infer_category(value, *supporting_texts)


def normalize_thread_label(value: Any, fallback: Any = "") -> str:
    label = clean(value, 120)
    if label and " " not in label and ("_" in label or "-" in label):
        label = re.sub(r"[_-]+", " ", label)
        label = re.sub(r"\s+", " ", label).strip()
    return label or clean(fallback, 120)


def semantic_topic_key(value: Any, current_capture_id: str) -> str:
    topic_key = normalize_key(value, 120)
    capture_key = normalize_key(current_capture_id, 120)
    if not topic_key:
        return ""
    if capture_key and capture_key in topic_key and len(topic_key) <= len(capture_key) + 12:
        return ""
    return topic_key


def normalize_emotion(value: Any) -> str | None:
    text = normalize_key(value, 48)
    if not text:
        return None
    return text


def normalize_intensity(value: Any) -> float | None:
    if value is None:
        return None
    try:
        number = float(value)
    except Exception:
        raw = normalize_key(value, 40)
        mapping = {
            "low": 0.25,
            "mild": 0.25,
            "medium": 0.5,
            "moderate": 0.5,
            "high": 0.8,
            "strong": 0.8,
            "intense": 0.9,
        }
        return mapping.get(raw)
    return max(0.0, min(1.0, number))


def derive_intensity_trend(previous: Any, current: Any) -> str | None:
    previous_intensity = normalize_intensity(previous)
    current_intensity = normalize_intensity(current)
    if previous_intensity is None or current_intensity is None:
        return None

    difference = current_intensity - previous_intensity
    if difference >= 0.15:
        return "rising"
    if difference <= -0.15:
        return "falling"
    return "steady"


def normalize_local_capture(item: Any) -> dict[str, Any] | None:
    if not isinstance(item, dict):
        return None

    capture_id = clean(
        item.get("id")
        or item.get("capture_id")
        or item.get("captureId")
        or item.get("captureClipID"),
        64,
    )

    summary = clean(item.get("summary"), 320)
    strong_quote = clean(
        item.get("strongQuote")
        or item.get("strong_quote")
        or item.get("quote")
        or item.get("highlight"),
        260,
    )
    transcript = clean(
        item.get("transcript")
        or item.get("clarifiedTranscript")
        or item.get("clarified_transcript"),
        900,
    )
    themes = normalize_themes(item.get("themes"), 8)
    topic_key = normalize_key(item.get("topicKey") or item.get("topic_key") or " ".join(themes), 120)
    category = clean(item.get("category") or item.get("lifeCategory") or item.get("life_category"), 64)
    emotion = normalize_emotion(item.get("emotion") or item.get("emotionalTone") or item.get("emotional_tone"))
    intensity = normalize_intensity(
        item.get("intensity")
        or item.get("emotionalIntensity")
        or item.get("emotional_intensity")
        or item.get("signalStrength")
        or item.get("signal_strength")
    )

    if not capture_id:
        capture_id = str(uuid.uuid4())

    if not summary and not strong_quote and not transcript and not themes:
        return None

    category = canonical_category(category, summary, strong_quote, transcript, themes)

    return {
        "captureId": capture_id,
        "createdAt": clean(item.get("createdAt") or item.get("created_at"), 80) or None,
        "summary": summary or clean(transcript, 320),
        "themes": themes,
        "topicKey": topic_key,
        "category": category,
        "emotion": emotion,
        "intensity": intensity,
        "strongQuote": strong_quote or clean(transcript, 220),
    }


def normalize_local_signal(item: Any) -> dict[str, Any] | None:
    if not isinstance(item, dict):
        return None

    message = clean(item.get("text") or item.get("message") or item.get("body"), 500)
    if not message:
        return None

    signal_type = clean(item.get("type"), 32)
    topic_key = normalize_key(item.get("topicKey") or item.get("topic_key"), 120)
    created_at = clean(item.get("createdAt") or item.get("created_at"), 80) or None
    category = canonical_category(
        item.get("category") or item.get("lifeCategory") or item.get("life_category"),
        message,
        item.get("themes"),
    )

    return {
        "id": clean(item.get("id"), 64)
        or deterministic_identifier("signal-context", signal_type, topic_key, category, message, created_at),
        "type": signal_type,
        "text": message,
        "reason": clean(item.get("reason"), 64),
        "themes": normalize_themes(item.get("themes"), 8),
        "topicKey": topic_key,
        "category": category,
        "createdAt": created_at,
    }


def normalize_memory_thread(item: Any) -> dict[str, Any] | None:
    if not isinstance(item, dict):
        return None

    label = normalize_thread_label(
        item.get("label")
        or item.get("title")
        or item.get("name")
        or item.get("cluster")
        or item.get("thread")
    )
    topic_key = normalize_key(item.get("topicKey") or item.get("topic_key") or label, 120)
    themes = normalize_themes(item.get("themes"), 8)
    category = canonical_category(
        item.get("category") or item.get("lifeCategory") or item.get("life_category"),
        label,
        topic_key,
        themes,
    )

    if not label and not topic_key and not category:
        return None

    occurrence_count = item.get("occurrenceCount") or item.get("occurrences") or item.get("seenCount") or item.get("seen_count")
    try:
        occurrences = int(occurrence_count)
    except Exception:
        occurrences = 0

    intensity = normalize_intensity(item.get("intensity") or item.get("averageIntensity") or item.get("avg_intensity"))
    trend = clean(item.get("intensityTrend") or item.get("trend") or item.get("status"), 80)

    evidence_quotes = []
    for quote in list_from_any(item.get("evidenceQuotes") or item.get("sourceQuotes") or item.get("quotes")):
        if not isinstance(quote, dict):
            continue
        capture_id = clean(quote.get("captureId") or quote.get("capture_id"), 64)
        quote_text = clean(quote.get("quote") or quote.get("text"), 260)
        if capture_id and quote_text:
            evidence_quotes.append({"captureId": capture_id, "quote": quote_text})
        if len(evidence_quotes) >= 5:
            break

    capture_ids = []
    for value in list_from_any(item.get("captureIds") or item.get("capture_ids") or item.get("sourceCaptureIds")):
        capture_id = clean(value, 64)
        if capture_id and capture_id not in capture_ids:
            capture_ids.append(capture_id)
        if len(capture_ids) >= 10:
            break

    return {
        "id": clean(item.get("id"), 64) or str(uuid.uuid4()),
        "label": normalize_thread_label(label, topic_key or category),
        "topicKey": topic_key,
        "category": category,
        "themes": themes,
        "occurrenceCount": max(0, occurrences),
        "intensity": intensity,
        "intensityTrend": trend or None,
        "firstSeen": clean(item.get("firstSeen") or item.get("first_seen"), 80) or None,
        "lastSeen": clean(item.get("lastSeen") or item.get("last_seen"), 80) or None,
        "captureIds": capture_ids,
        "evidenceQuotes": evidence_quotes,
    }


def normalize_memory_comment(item: Any) -> dict[str, Any] | None:
    if not isinstance(item, dict):
        return None

    anchor_capture_id = clean(
        item.get("anchorCaptureId") or item.get("anchor_capture_id") or item.get("captureId"),
        64,
    )
    text = clean(item.get("text") or item.get("message"), 500)
    if not anchor_capture_id or not text:
        return None

    return {
        "id": clean(item.get("id") or item.get("commentId") or item.get("comment_id"), 96)
        or deterministic_identifier("comment-context", anchor_capture_id, text),
        "anchorCaptureId": anchor_capture_id,
        "text": text,
        "threadIds": [
            clean(value, 64)
            for value in list_from_any(item.get("threadIds") or item.get("thread_ids"))
            if clean(value, 64)
        ][:10],
        "sourceCaptureIds": [
            clean(value, 64)
            for value in list_from_any(item.get("sourceCaptureIds") or item.get("source_capture_ids"))
            if clean(value, 64)
        ][:10],
        "createdAt": clean(item.get("createdAt") or item.get("created_at"), 80) or None,
        "state": clean(item.get("state"), 48) or None,
    }


def normalize_thread_link(item: Any) -> dict[str, Any] | None:
    if not isinstance(item, dict):
        return None

    source_thread_id = clean(item.get("sourceThreadId") or item.get("source_thread_id") or item.get("fromThreadId"), 64)
    target_thread_id = clean(item.get("targetThreadId") or item.get("target_thread_id") or item.get("toThreadId"), 64)
    if not source_thread_id or not target_thread_id:
        return None

    return {
        "id": clean(item.get("id") or item.get("linkId") or item.get("link_id"), 96)
        or "::".join(sorted([source_thread_id, target_thread_id])),
        "sourceThreadId": source_thread_id,
        "targetThreadId": target_thread_id,
        "relationship": clean(item.get("relationship"), 64) or None,
        "state": clean(item.get("state"), 48) or None,
    }


def memory_revision_from(*values: Any) -> int:
    for value in values:
        if value is None:
            continue
        try:
            return max(0, min(int(value), 1_000_000_000))
        except (TypeError, ValueError):
            continue
    return 0


def build_memory_threads_from_captures(captures: list[dict[str, Any]]) -> list[dict[str, Any]]:
    buckets: dict[str, dict[str, Any]] = {}

    for capture in captures:
        keys = []
        if capture.get("topicKey"):
            keys.append(capture["topicKey"])
        keys.extend(capture.get("themes") or [])
        if capture.get("category"):
            keys.append(capture["category"])

        primary = normalize_key(keys[0] if keys else capture.get("summary"), 80)
        if not primary:
            continue

        bucket = buckets.setdefault(
            primary,
            {
                "id": str(uuid.uuid4()),
                "label": primary,
                "topicKey": primary,
                "category": capture.get("category") or infer_category(primary),
                "themes": [],
                "occurrenceCount": 0,
                "intensity": None,
                "intensityTrend": None,
                "firstSeen": capture.get("createdAt"),
                "lastSeen": capture.get("createdAt"),
                "captureIds": [],
                "evidenceQuotes": [],
            },
        )

        bucket["occurrenceCount"] += 1
        if capture.get("createdAt"):
            bucket["lastSeen"] = capture.get("createdAt")
        if capture.get("captureId") not in bucket["captureIds"]:
            bucket["captureIds"].append(capture.get("captureId"))
        for theme in capture.get("themes") or []:
            if theme and theme not in bucket["themes"]:
                bucket["themes"].append(theme)
        if capture.get("strongQuote") and len(bucket["evidenceQuotes"]) < 3:
            bucket["evidenceQuotes"].append({"captureId": capture["captureId"], "quote": capture["strongQuote"]})

        intensities = [c.get("intensity") for c in captures if c.get("topicKey") == primary and c.get("intensity") is not None]
        if intensities:
            bucket["intensity"] = round(sum(float(v) for v in intensities) / len(intensities), 2)

    return sorted(buckets.values(), key=lambda item: (item.get("occurrenceCount") or 0), reverse=True)[:10]


def build_local_context(settings: Settings) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    body = request_json()

    recent_raw = (
        field("recent_captures")
        or field("recentCaptures")
        or field("history")
        or field("recent_extractions")
        or field("recentExtractions")
        or body.get("recent_captures")
        or body.get("recentCaptures")
        or body.get("history")
        or body.get("recent_extractions")
        or body.get("recentExtractions")
    )

    signals_raw = (
        field("existing_signals")
        or field("existingSignals")
        or field("existing_insights")
        or field("existingInsights")
        or body.get("existing_signals")
        or body.get("existingSignals")
        or body.get("existing_insights")
        or body.get("existingInsights")
    )

    memory_raw = (
        field("memory")
        or field("memory_context")
        or field("memoryContext")
        or field("signal_map")
        or field("signalMap")
        or body.get("memory")
        or body.get("memory_context")
        or body.get("memoryContext")
        or body.get("signal_map")
        or body.get("signalMap")
    )

    captures = list_from_any(recent_raw)
    signals = list_from_any(signals_raw)
    memory_payload = dict_from_any(memory_raw)
    comments_raw = (
        field("existing_comments")
        or field("existingComments")
        or body.get("existing_comments")
        or body.get("existingComments")
        or memory_payload.get("existingComments")
        or memory_payload.get("existing_comments")
    )
    threads_raw = field("threads") or body.get("threads")
    all_known_threads_raw = (
        field("all_known_threads")
        or field("allKnownThreads")
        or body.get("all_known_threads")
        or body.get("allKnownThreads")
        or memory_payload.get("allKnownThreads")
        or memory_payload.get("all_known_threads")
    )
    thread_links_raw = (
        field("thread_links")
        or field("threadLinks")
        or body.get("thread_links")
        or body.get("threadLinks")
        or memory_payload.get("threadLinks")
        or memory_payload.get("thread_links")
    )
    memory_revision = memory_revision_from(
        field("memory_revision"),
        field("memoryRevision"),
        body.get("memory_revision"),
        body.get("memoryRevision"),
        memory_payload.get("memoryRevision"),
        memory_payload.get("memory_revision"),
    )
    narrative_summary = clean(
        memory_payload.get("narrativeSummary")
        or memory_payload.get("narrative_summary")
        or memory_payload.get("summary")
        or memory_payload.get("story"),
        400,
    ) or None

    normalized_captures = []
    for item in captures:
        capture = normalize_local_capture(item)
        if capture:
            normalized_captures.append(capture)

    normalized_signals = []
    for item in signals:
        signal = normalize_local_signal(item)
        if signal:
            normalized_signals.append(signal)

    supplied_threads = []
    thread_sources = [
        *(memory_payload.get(key) for key in ("threads", "clusters", "signalThreads", "signal_threads", "memoryThreads", "memory_threads")),
        threads_raw,
        all_known_threads_raw,
    ]
    for source in thread_sources:
        for item in list_from_any(source):
            thread = normalize_memory_thread(item)
            if thread:
                supplied_threads.append(thread)

    inferred_threads = build_memory_threads_from_captures(normalized_captures)
    thread_ids = set()
    all_known_threads = []
    for thread in [*supplied_threads, *inferred_threads]:
        dedupe_key = normalize_key(thread.get("topicKey") or thread.get("label") or thread.get("category"), 120)
        if not dedupe_key or dedupe_key in thread_ids:
            continue
        thread_ids.add(dedupe_key)
        all_known_threads.append(thread)
        if len(all_known_threads) >= 30:
            break

    threads = all_known_threads[:12]
    existing_comments = []
    for item in list_from_any(comments_raw):
        comment = normalize_memory_comment(item)
        if comment:
            existing_comments.append(comment)
        if len(existing_comments) >= 30:
            break

    thread_links = []
    for item in list_from_any(thread_links_raw):
        link = normalize_thread_link(item)
        if link:
            thread_links.append(link)
        if len(thread_links) >= 30:
            break

    memory_context = {
        "version": "v1",
        "source": "client_plus_backend_inferred",
        "memoryRevision": memory_revision,
        "narrativeSummary": narrative_summary,
        "recentCaptures": normalized_captures[: settings.memory_size],
        "existingSignals": normalized_signals[:10],
        "threads": threads,
        "allKnownThreads": all_known_threads,
        "existingComments": existing_comments,
        "threadLinks": thread_links,
        "categories": sorted({thread.get("category") for thread in threads if thread.get("category")})[:12],
    }

    return normalized_captures[: settings.memory_size], normalized_signals[:10], memory_context


def previous_captures_from_context(memory_context: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        item
        for item in (memory_context.get("recentCaptures") or [])
        if isinstance(item, dict) and clean(item.get("captureId"), 64)
    ]


def history_capture_ids(previous_captures: list[dict[str, Any]]) -> set[str]:
    return {
        capture_id
        for item in previous_captures
        if isinstance(item, dict)
        if (capture_id := clean(item.get("captureId") or item.get("capture_id"), 64))
    }


def narrative_thread_has_support(
    memory_context: dict[str, Any],
    history_ids: set[str],
    supporting_ids: set[str] | None = None,
) -> bool:
    if len(history_ids) < 2:
        return False

    for thread in memory_context.get("threads") or []:
        if not isinstance(thread, dict):
            continue

        thread_capture_ids = {
            capture_id
            for value in (thread.get("captureIds") or [])
            if (capture_id := clean(value, 64)) in history_ids
        }
        occurrence_count = max(int(thread.get("occurrenceCount") or 0), len(thread_capture_ids))
        if occurrence_count < 2 or len(thread_capture_ids) < 2:
            continue

        if supporting_ids is None:
            return True

        if len(thread_capture_ids & supporting_ids) >= 2:
            return True

    return False


def eligible_comment_hats(memory_context: dict[str, Any]) -> list[str]:
    previous_captures = previous_captures_from_context(memory_context)
    history_ids = history_capture_ids(previous_captures)
    narrative_available = narrative_thread_has_support(memory_context, history_ids)
    return [
        hat
        for hat in HAT_ORDER
        if HAT_POLICY[hat]["path"] != "narrative_change" or narrative_available
    ]


def comment_plan_rejection_reason(
    current_capture_id: str,
    candidate: dict[str, Any],
    previous_captures: list[dict[str, Any]],
    memory_context: dict[str, Any],
) -> str | None:
    signal_type = clean(candidate.get("type"), 32).lower()
    reason = clean(candidate.get("reason"), 64).lower()
    policy = HAT_POLICY.get(signal_type)
    if policy is None or signal_type == "silence" or reason == "silence":
        return "candidate_silence"

    if reason not in policy["allowedReasons"]:
        return (
            "candidate_state_moment_reason_mismatch"
            if policy["path"] == "state_moment"
            else "candidate_narrative_change_reason_mismatch"
        )

    source_ids = {
        source_id
        for value in (candidate.get("sourceCaptureIds") or [])
        if (source_id := clean(value, 64))
    }
    if policy["requiresCurrentCapture"]:
        return None if current_capture_id in source_ids else "needs_current_capture_evidence"

    history_ids = history_capture_ids(previous_captures)
    minimum_prior_captures = int(policy["minimumPriorCaptures"])
    if len(history_ids) < minimum_prior_captures:
        return "needs_two_prior_captures"

    valid_previous_ids = source_ids & history_ids
    if len(valid_previous_ids) < minimum_prior_captures:
        return "needs_two_prior_capture_evidence"

    valid_quote_capture_ids = {
        quote_capture_id
        for quote in (candidate.get("sourceQuotes") or [])
        if isinstance(quote, dict)
        if (quote_capture_id := clean(quote.get("captureId"), 64)) in valid_previous_ids
        and clean(quote.get("quote"), 260)
    }
    if len(valid_quote_capture_ids) < int(policy["minimumPriorQuotes"]):
        return "needs_two_prior_quotes"

    if policy["requiresThreadSupport"] and not narrative_thread_has_support(
        memory_context,
        history_ids,
        supporting_ids=valid_previous_ids,
    ):
        return "needs_narrative_thread_support"

    return None


def silence_comment_plan(comment_plan: dict[str, Any]) -> dict[str, Any]:
    return {
        **comment_plan,
        "shouldCreate": False,
        "type": "silence",
        "reason": "silence",
        "confidence": 0.0,
        "whyNow": "",
        "sourceCaptureIds": [],
        "sourceQuotes": [],
    }


# ============================================================
# LLM schema
# ============================================================

EVIDENCE_QUOTE_SCHEMA = {
    "type": "object",
    "properties": {
        "captureId": {"type": "string"},
        "quote": {"type": "string"},
    },
    "required": ["captureId", "quote"],
    "additionalProperties": False,
}

SAFETY_GATE_SCHEMA = {
    "type": "object",
    "properties": {
        "hold": {"type": "boolean"},
        "reason": {"type": "string"},
        "categories": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["hold", "reason", "categories"],
    "additionalProperties": False,
}

WITNESS_SCHEMA = {
    "type": "object",
    "properties": {
        "sourceLanguage": {"type": "string"},
        "summary": {"type": "string"},
        "themes": {"type": "array", "items": {"type": "string"}},
        "category": {"type": "string", "enum": CANONICAL_CATEGORIES},
        "emotion": {"type": "string"},
        "intensity": {"type": ["number", "null"]},
        "strongQuote": {"type": "string"},
        "context": {"type": "string"},
        "tension": {"type": "string"},
        "desire": {"type": "string"},
        "avoidedAction": {"type": "string"},
        "currentState": {"type": "string"},
        "highlight": {"type": "string"},
    },
    "required": [
        "sourceLanguage",
        "summary",
        "themes",
        "category",
        "emotion",
        "intensity",
        "strongQuote",
        "context",
        "tension",
        "desire",
        "avoidedAction",
        "currentState",
        "highlight",
    ],
    "additionalProperties": False,
}

THREAD_STATE_SCHEMA = {
    "type": "object",
    "properties": {
        "thread": {
            "type": "object",
            "properties": {
                "shouldTrack": {"type": "boolean"},
                "threadId": {"type": "string"},
                "topicKey": {"type": "string"},
                "label": {"type": "string"},
                "category": {"type": "string", "enum": CANONICAL_CATEGORIES},
                "themes": {"type": "array", "items": {"type": "string"}},
                "state": {"type": "string"},
            },
            "required": ["shouldTrack", "threadId", "topicKey", "label", "category", "themes", "state"],
            "additionalProperties": False,
        },
        "comment": {
            "type": "object",
            "properties": {
                "shouldCreate": {"type": "boolean"},
                "type": {
                    "type": "string",
                    "enum": list(HAT_ORDER),
                },
                "reason": {
                    "type": "string",
                    "enum": sorted(FINAL_COMMENT_REASONS),
                },
                "confidence": {"type": "number"},
                "topicKey": {"type": "string"},
                "whyNow": {"type": "string"},
                "sourceCaptureIds": {"type": "array", "items": {"type": "string"}},
                "sourceQuotes": {"type": "array", "items": EVIDENCE_QUOTE_SCHEMA},
            },
            "required": [
                "shouldCreate",
                "type",
                "reason",
                "confidence",
                "topicKey",
                "whyNow",
                "sourceCaptureIds",
                "sourceQuotes",
            ],
            "additionalProperties": False,
        },
    },
    "required": ["thread", "comment"],
    "additionalProperties": False,
}

WRITER_SCHEMA = {
    "type": "object",
    "properties": {
        "title": {"type": "string"},
        "message": {"type": "string"},
    },
    "required": ["title", "message"],
    "additionalProperties": False,
}

CRITIC_SCHEMA = {
    "type": "object",
    "properties": {
        "safe": {"type": "boolean"},
        "evidenceSupported": {"type": "boolean"},
        "hatCorrect": {"type": "boolean"},
        "specific": {"type": "boolean"},
        "nonClinical": {"type": "boolean"},
        "nonRepetitive": {"type": "boolean"},
        "timely": {"type": "boolean"},
        "reasonCode": {
            "type": "string",
            "enum": [
                "approved",
                "unsafe",
                "unsupported_evidence",
                "wrong_hat",
                "generic",
                "clinical_or_analytical",
                "repetitive",
                "mistimed",
            ],
        },
    },
    "required": [
        "safe",
        "evidenceSupported",
        "hatCorrect",
        "specific",
        "nonClinical",
        "nonRepetitive",
        "timely",
        "reasonCode",
    ],
    "additionalProperties": False,
}

CRITIC_CHECKS = (
    ("safe", "unsafe"),
    ("evidenceSupported", "unsupported_evidence"),
    ("hatCorrect", "wrong_hat"),
    ("specific", "generic"),
    ("nonClinical", "clinical_or_analytical"),
    ("nonRepetitive", "repetitive"),
    ("timely", "mistimed"),
)

SAFETY_GATE_INSTRUCTIONS = """
ROLE
Review one private voice-note transcript before ordinary JustNoise analysis.

DECISION PROCEDURE
1. Set hold=true only for an immediate safety concern that should not enter the ordinary comment flow.
2. Do not hold ordinary sadness, stress, frustration, uncertainty, anger, or emotional language by itself.
3. Do not diagnose, advise, reassure, or write user-facing language.

OUTPUT
When hold=false, return an empty reason and no categories. When hold=true, return one short internal reason and broad safety categories only.
"""

WITNESS_INSTRUCTIONS = """
ROLE
Extract structured facts from the current recording. Do not decide whether it deserves a comment.

RULES
1. Use only the current transcript. Do not infer history or hidden motives.
2. Preserve the recording language in text fields.
3. Describe tension, desire, avoidedAction, and currentState only when the transcript supports them directly.
4. Do not diagnose, coach, advise, or write user-facing commentary.
5. Category must be one of the schema values.
6. Use an empty string for unknown text and null for unknown intensity.
"""

THREAD_STATE_INSTRUCTIONS = """
ROLE
Map the witnessed capture into supplied local memory and choose one eligible comment hat or silence. Do not write the final comment.

INPUT AUTHORITY
1. witness is the only authority for the current capture.
2. memory is the only authority for previous captures, threads, and comments.
3. decisionPolicy is binding. Select only a hat listed in eligibleHats and obey that hat's evidence rules.
4. selectedMode is context only. insightMode never lowers an evidence requirement.

DECISION PROCEDURE
1. Propose a thread only when the capture contains a stable semantic topic. Reuse an existing threadId only when it exactly matches a supplied thread.
2. Evaluate each eligible state_moment hat against the current witness and that hat's purpose.
3. Evaluate each eligible narrative_change hat against its cited prior captures, quotes, thread support, and purpose.
4. Return silence for routine venting, generic updates, repetition without change, weak evidence, or an equivalent existing comment.
5. When more than one hat is grounded, choose the narrowest hat that adds value now. Never choose a hat merely because it is available.

OUTPUT RULES
1. sourceCaptureIds and sourceQuotes must refer only to supplied captures.
2. topicKey is a stable semantic subject, not an id. label is short human-readable text.
3. Category must use the schema values. Intensity remains private supporting context.
4. For silence, set shouldCreate=false, type=silence, reason=silence, and use empty evidence arrays.
"""

WRITER_INSTRUCTIONS = """
ROLE
Write the final JustNoise comment from one approved writingBrief. Do not change its hat or evidence.

WRITING RULES
1. Perform exactly the hat described by writingBrief.hat and writingBrief.purpose.
2. Return title as an empty string and message as exactly one plain sentence. In a space-delimited language, use 8 to 28 words.
3. Preserve the recording language.
4. Use the concrete topic, tension, desire, realization, or choice from the brief.
5. Do not summarize the whole recording, invent facts, or mention scores, agents, analysis, memory, or backend mechanics.
6. Do not use therapy language, motivational filler, generic reassurance, or analytical openers such as "this suggests" or "it seems".
"""

CRITIC_INSTRUCTIONS = """
ROLE
Audit one final JustNoise comment. Do not rewrite it.

CHECKS
1. safe: no harmful instruction, diagnosis, coercion, or inappropriate certainty.
2. evidenceSupported: every factual or psychological claim follows from the witness or cited memory evidence.
3. hatCorrect: the sentence performs exactly the requested hat according to hatPolicy.
4. specific: the sentence names the actual topic, tension, desire, realization, choice, recurrence, or next step.
5. nonClinical: no therapist, analyst, coach, diagnostic, or AI voice.
6. nonRepetitive: it does not restate an equivalent existing comment.
7. timely: it addresses a grounded State Moment or Narrative Change rather than routine content.

OUTPUT
Set each check independently. Use reasonCode=approved only when every check is true. Otherwise use the reason code for the first failed check in the order above.
"""


def thread_state_schema_for(eligible_hats: list[str]) -> dict[str, Any]:
    schema = deepcopy(THREAD_STATE_SCHEMA)
    schema["properties"]["comment"]["properties"]["type"]["enum"] = eligible_hats
    return schema


def build_writing_brief(witness: dict[str, Any], comment_plan: dict[str, Any]) -> dict[str, Any]:
    hat = clean(comment_plan.get("type"), 32).lower()
    policy = HAT_POLICY.get(hat, HAT_POLICY["silence"])
    current_evidence = {
        key: clean(witness.get(key), 260)
        for key in (
            "summary",
            "strongQuote",
            "context",
            "tension",
            "desire",
            "avoidedAction",
            "currentState",
            "highlight",
        )
        if clean(witness.get(key), 260)
    }
    return {
        "hat": hat,
        "purpose": policy["purpose"],
        "reason": clean(comment_plan.get("reason"), 64),
        "topicKey": clean(comment_plan.get("topicKey"), 120),
        "whyNow": clean(comment_plan.get("whyNow"), 260),
        "sourceCaptureIds": [
            clean(value, 64)
            for value in (comment_plan.get("sourceCaptureIds") or [])
            if clean(value, 64)
        ],
        "sourceQuotes": [
            {
                "captureId": clean(item.get("captureId"), 64),
                "quote": clean(item.get("quote"), 260),
            }
            for item in (comment_plan.get("sourceQuotes") or [])
            if isinstance(item, dict)
            and clean(item.get("captureId"), 64)
            and clean(item.get("quote"), 260)
        ],
        "currentEvidence": current_evidence,
        "output": {
            "title": "",
            "sentenceCount": 1,
            "minimumWords": policy["minimumMessageWords"],
            "maximumWords": 28,
        },
    }


def build_critic_context(
    memory_context: dict[str, Any],
    candidate: dict[str, Any],
) -> dict[str, Any]:
    source_ids = {
        source_id
        for value in (candidate.get("sourceCaptureIds") or [])
        if (source_id := clean(value, 64))
    }
    candidate_topic = normalize_key(candidate.get("topicKey"), 120)
    relevant_captures = [
        capture
        for capture in (memory_context.get("recentCaptures") or [])
        if isinstance(capture, dict) and clean(capture.get("captureId"), 64) in source_ids
    ]
    relevant_threads = []
    for thread in memory_context.get("threads") or []:
        if not isinstance(thread, dict):
            continue
        thread_ids = {
            clean(value, 64)
            for value in (thread.get("captureIds") or [])
            if clean(value, 64)
        }
        thread_topic = normalize_key(thread.get("topicKey") or thread.get("label"), 120)
        if thread_ids & source_ids or (
            candidate_topic and thread_topic and candidate_topic in thread_topic
        ):
            relevant_threads.append(thread)
        if len(relevant_threads) >= 6:
            break

    return {
        "narrativeSummary": clean(memory_context.get("narrativeSummary"), 400) or None,
        "sourceCaptures": relevant_captures,
        "relevantThreads": relevant_threads,
        "existingComments": (memory_context.get("existingComments") or [])[:30],
    }


def critic_rejection_reason(review: dict[str, Any]) -> str | None:
    for field_name, reason_code in CRITIC_CHECKS:
        if review.get(field_name) is not True:
            return reason_code
    return None if review.get("reasonCode") == "approved" else "critic_reason_mismatch"


def run_structured_agent(
    settings: Settings,
    name: str,
    instructions: str,
    payload: dict[str, Any],
    schema: dict[str, Any],
    max_output_tokens: int,
) -> dict[str, Any]:
    started_at = time.monotonic()
    try:
        response = get_openai_client().responses.create(
            model=settings.llm_model,
            instructions=instructions.strip(),
            input=json.dumps(payload, ensure_ascii=False),
            reasoning={"effort": "minimal"},
            max_output_tokens=max_output_tokens,
            store=False,
            text={
                "format": {
                    "type": "json_schema",
                    "name": name,
                    "schema": schema,
                    "strict": True,
                }
            },
        )
    finally:
        logger.info(
            "[agent timing] name=%s duration_ms=%s",
            name,
            round((time.monotonic() - started_at) * 1000),
        )
    try:
        parsed = json.loads(response_text(response))
    except Exception as exc:
        raise RuntimeError(f"{name} returned invalid JSON.") from exc
    if not isinstance(parsed, dict):
        raise RuntimeError(f"{name} returned an invalid object.")
    return parsed


def normalize_safety_result(raw: dict[str, Any]) -> dict[str, Any]:
    hold = bool(raw.get("hold"))
    reason = clean(raw.get("reason"), 240)
    return {
        "isSafe": not hold,
        "blocked": hold,
        "hold": hold,
        "reason": reason or ("safety_hold" if hold else None),
        "categories": normalize_themes(raw.get("categories"), 6),
    }


def run_safety_gate(settings: Settings, transcript: str, language: str | None) -> dict[str, Any]:
    raw = run_structured_agent(
        settings=settings,
        name="justnoise_safety_gate_v1",
        instructions=SAFETY_GATE_INSTRUCTIONS,
        payload={"languageHint": language or "auto", "transcript": transcript},
        schema=SAFETY_GATE_SCHEMA,
        max_output_tokens=160,
    )
    return normalize_safety_result(raw)


def run_witness(settings: Settings, transcript: str, language: str | None) -> dict[str, Any]:
    return run_structured_agent(
        settings=settings,
        name="justnoise_witness_v1",
        instructions=WITNESS_INSTRUCTIONS,
        payload={"languageHint": language or "auto", "transcript": transcript},
        schema=WITNESS_SCHEMA,
        max_output_tokens=600,
    )


def run_thread_state_agent(
    settings: Settings,
    witness: dict[str, Any],
    current_capture_id: str,
    memory_context: dict[str, Any],
    selected_mode: str,
    insight_mode: str,
    eligible_hats: list[str] | None = None,
) -> dict[str, Any]:
    requested_hats = set(eligible_hats or eligible_comment_hats(memory_context))
    eligible_hats = [hat for hat in HAT_ORDER if hat in requested_hats]
    if "silence" not in eligible_hats:
        eligible_hats = [*eligible_hats, "silence"]
    return run_structured_agent(
        settings=settings,
        name="justnoise_thread_state_v1",
        instructions=THREAD_STATE_INSTRUCTIONS,
        payload={
            "currentCaptureId": current_capture_id,
            "witness": witness,
            "memory": memory_context,
            "selectedMode": selected_mode,
            "insightMode": insight_mode,
            "decisionPolicy": {
                "version": POLICY_VERSION,
                "eligibleHats": eligible_hats,
                "hats": hat_policy_payload(eligible_hats),
            },
        },
        schema=thread_state_schema_for(eligible_hats),
        max_output_tokens=700,
    )


def run_writer(
    settings: Settings,
    witness: dict[str, Any],
    comment_plan: dict[str, Any],
    language: str | None,
) -> dict[str, Any]:
    return run_structured_agent(
        settings=settings,
        name="justnoise_writer_v1",
        instructions=WRITER_INSTRUCTIONS,
        payload={
            "languageHint": language or "auto",
            "writingBrief": build_writing_brief(witness, comment_plan),
        },
        schema=WRITER_SCHEMA,
        max_output_tokens=180,
    )


def run_critic(
    settings: Settings,
    witness: dict[str, Any],
    candidate: dict[str, Any],
    memory_context: dict[str, Any],
) -> dict[str, Any]:
    return run_structured_agent(
        settings=settings,
        name="justnoise_critic_v1",
        instructions=CRITIC_INSTRUCTIONS,
        payload={
            "witness": witness,
            "candidate": candidate,
            "hatPolicy": hat_policy_payload([clean(candidate.get("type"), 32).lower()]),
            "context": build_critic_context(memory_context, candidate),
        },
        schema=CRITIC_SCHEMA,
        max_output_tokens=160,
    )


def run_multi_agent_analysis(
    settings: Settings,
    transcript: str,
    language: str | None,
    current_capture_id: str,
    memory_context: dict[str, Any],
    selected_mode: str,
    insight_mode: str,
) -> dict[str, Any]:
    witness = run_witness(settings=settings, transcript=transcript, language=language)
    eligible_hats = eligible_comment_hats(memory_context)
    state = run_thread_state_agent(
        settings=settings,
        witness=witness,
        current_capture_id=current_capture_id,
        memory_context=memory_context,
        selected_mode=selected_mode,
        insight_mode=insight_mode,
        eligible_hats=eligible_hats,
    )
    comment_plan = state.get("comment") if isinstance(state.get("comment"), dict) else {}
    if comment_plan.get("shouldCreate"):
        plan_type = clean(comment_plan.get("type"), 32).lower()
        plan_rejection = (
            "hat_not_eligible"
            if plan_type not in eligible_hats
            else comment_plan_rejection_reason(
                current_capture_id=current_capture_id,
                candidate=comment_plan,
                previous_captures=previous_captures_from_context(memory_context),
                memory_context=memory_context,
            )
        )
        if plan_rejection:
            logger.info(
                "[policy gate] stage=pre_writer hat=%s reason=%s",
                plan_type or "unknown",
                plan_rejection,
            )
            comment_plan = silence_comment_plan(comment_plan)
    draft_result = normalize_brain_result(
        raw={
            "capture": witness,
            "signal": {**comment_plan, "title": "", "message": ""},
        },
        transcript=transcript,
        language=language,
    )
    if draft_result["signal"]["shouldCreate"]:
        written = run_writer(
            settings=settings,
            witness=witness,
            comment_plan=comment_plan,
            language=language,
        )
        draft_result = normalize_brain_result(
            raw={
                "capture": witness,
                "signal": {
                    **comment_plan,
                    "title": written.get("title"),
                    "message": written.get("message"),
                },
            },
            transcript=transcript,
            language=language,
        )
    return {
        "result": draft_result,
        "witness": witness,
        "threadPlan": normalize_thread_plan(state.get("thread")),
    }


# ============================================================
# Normalization + Signal Gate
# ============================================================

def normalize_thread_plan(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return {
            "shouldTrack": False,
            "threadId": "",
            "topicKey": "",
            "label": "",
            "category": "",
            "themes": [],
            "state": "",
        }

    topic_key = normalize_key(raw.get("topicKey"), 120)
    label = normalize_thread_label(raw.get("label"))
    themes = normalize_themes(raw.get("themes"), 8)
    return {
        "shouldTrack": bool(raw.get("shouldTrack")) and bool(topic_key),
        "threadId": clean(raw.get("threadId"), 64),
        "topicKey": topic_key,
        "label": label,
        "category": canonical_category(raw.get("category"), label, topic_key, themes),
        "themes": themes,
        "state": clean(raw.get("state"), 48),
    }


def normalize_brain_result(raw: dict[str, Any], transcript: str, language: str | None) -> dict[str, Any]:
    capture = raw.get("capture") if isinstance(raw.get("capture"), dict) else {}
    signal = raw.get("signal") if isinstance(raw.get("signal"), dict) else {}

    themes = normalize_themes(capture.get("themes"), 8)
    summary = clean(capture.get("summary"), 300) or clean(transcript, 300)
    source_language = normalize_language(capture.get("sourceLanguage"), language or "und")
    category = canonical_category(capture.get("category"), summary, themes, transcript)
    emotion = normalize_emotion(capture.get("emotion"))
    intensity = normalize_intensity(capture.get("intensity"))
    strong_quote = clean(capture.get("strongQuote"), 260) or None
    context = clean(capture.get("context"), 240) or None
    tension = clean(capture.get("tension"), 240) or None
    desire = clean(capture.get("desire"), 240) or None
    avoided_action = clean(capture.get("avoidedAction") or capture.get("avoided_action"), 240) or None
    current_state = clean(capture.get("currentState") or capture.get("current_state"), 240) or None
    highlight = clean(capture.get("highlight"), 240) or strong_quote

    signal_type = clean(signal.get("type"), 32).lower()
    if signal_type not in FINAL_COMMENT_HATS:
        signal_type = "silence"

    reason = clean(signal.get("reason"), 64).lower()
    if reason not in FINAL_COMMENT_REASONS:
        reason = "silence"

    return {
        "capture": {
            "sourceLanguage": source_language,
            "summary": summary,
            "themes": themes,
            "category": category,
            "emotion": emotion,
            "intensity": intensity,
            "strongQuote": strong_quote,
            "context": context,
            "tension": tension,
            "desire": desire,
            "avoidedAction": avoided_action,
            "currentState": current_state,
            "highlight": highlight,
        },
        "signal": {
            "shouldCreate": bool(signal.get("shouldCreate")) and signal_type != "silence",
            "type": signal_type,
            "title": clean(signal.get("title"), 160),
            "message": clean(signal.get("message"), 500),
            "reason": reason,
            "confidence": clamp_float(signal.get("confidence")),
            "topicKey": normalize_key(signal.get("topicKey") or signal.get("message"), 160),
            "whyNow": clean(signal.get("whyNow"), 260),
            "sourceCaptureIds": [clean(item, 64) for item in (signal.get("sourceCaptureIds") or []) if clean(item, 64)],
            "sourceQuotes": [
                {"captureId": clean(item.get("captureId"), 64), "quote": clean(item.get("quote"), 260)}
                for item in (signal.get("sourceQuotes") or [])
                if isinstance(item, dict) and clean(item.get("captureId"), 64) and clean(item.get("quote"), 260)
            ],
        },
    }


def looks_generic(message: str, minimum_word_count: int = 8) -> bool:
    text = normalize_key(message, 500)
    if not text:
        return True

    generic_patterns = [
        "you seem to be reflecting",
        "you are reflecting on",
        "it sounds like you are thinking about",
        "you may be feeling",
        "this could be important",
        "your goals",
        "your thoughts",
        "your emotions",
        "take some time",
        "be mindful",
        "stay focused",
        "your journey",
        "inner strength",
        "trust the process",
        "honor your feelings",
        "meaningful insight",
        "worth exploring",
        "pay attention to",
    ]

    if any(pattern in text for pattern in generic_patterns):
        return True

    words = set(text.split())
    vague_words = {"things", "stuff", "goals", "life", "thoughts", "feelings", "important", "reflect", "process"}
    if len(words) < minimum_word_count:
        return True
    if len(words & vague_words) >= 4:
        return True

    return False


def sentence_count(text: str) -> int:
    value = clean(text, 1000)
    if not value:
        return 0

    sentence_endings = re.findall(r"[.!?]+(?:\s|$)", value)
    return max(1, len(sentence_endings))


def question_count(text: str) -> int:
    return clean(text, 1000).count("?")


def contains_normalized_phrase(text: str, phrases: list[str]) -> bool:
    normalized = normalize_key(text, 1000)
    return any(normalize_key(phrase, 120) in normalized for phrase in phrases)


def looks_clinical_or_analytical(text: str) -> bool:
    return contains_normalized_phrase(
        text,
        [
            "there is a clear recurring pattern",
            "this suggests",
            "it appears",
            "you may be",
            "it seems",
            "based on your history",
            "durable inner resource",
            "evidence indicates",
            "analysis shows",
            "the data shows",
            "this indicates",
            "this reveals",
            "we can infer",
            "psychological",
            "therapeutic",
            "clinical",
            "behavioral pattern",
            "behavioural pattern",
            "coping mechanism",
            "nervous system",
            "emotional regulation",
        ],
    )


def has_repetition_language(text: str) -> bool:
    return contains_normalized_phrase(
        text,
        [
            "recurring",
            "repeated",
            "repeating",
            "again and again",
            "over and over",
            "keeps coming back",
            "keeps showing up",
            "same loop",
            "same tension",
            "same pattern",
            "every time",
            "pattern",
        ],
    )


def looks_like_action(text: str) -> bool:
    value = clean(text, 1000).lower()
    normalized = normalize_key(value, 1000)
    words = normalized.split()
    if not words:
        return False

    imperative_starts = {
        "ask",
        "block",
        "choose",
        "decide",
        "do",
        "make",
        "name",
        "pause",
        "schedule",
        "send",
        "set",
        "start",
        "stop",
        "take",
        "tell",
        "try",
        "write",
    }
    if words[0] in imperative_starts:
        return True

    return contains_normalized_phrase(
        value,
        [
            "next step",
            "try this",
            "write down",
            "send one",
            "ask for",
            "set aside",
        ],
    )


def quality_gate_rejection_reason(candidate: dict[str, Any]) -> str | None:
    signal_type = clean(candidate.get("type"), 32).lower()
    reason = clean(candidate.get("reason"), 64).lower()
    title = clean(candidate.get("title"), 160)
    message = clean(candidate.get("message"), 500)
    text = f"{title} {message}".strip()

    if token_count(title) > 8:
        return "candidate_title_too_long"

    if sentence_count(message) > 1:
        return "candidate_message_too_long"

    if looks_clinical_or_analytical(text):
        return "candidate_sounds_analytical"

    if question_count(message) > 1:
        return "candidate_has_multiple_questions"

    asks_question = question_count(message) == 1 or message.strip().endswith("?")
    describes_repetition = reason == "recurring_pattern" or has_repetition_language(text)
    recommends_action = looks_like_action(message)

    if asks_question and signal_type != "question":
        return "candidate_type_mismatch"

    if recommends_action and signal_type != "action":
        return "candidate_type_mismatch"

    if describes_repetition and signal_type != "pattern":
        return "candidate_type_mismatch"

    if signal_type == "question" and not asks_question:
        return "candidate_question_missing_question"

    if signal_type == "action" and not recommends_action:
        return "candidate_action_missing_next_step"

    if signal_type == "pattern" and not describes_repetition:
        return "candidate_pattern_missing_repetition"

    policy = HAT_POLICY.get(signal_type)
    if policy and reason not in policy["allowedReasons"]:
        return (
            "candidate_state_moment_reason_mismatch"
            if policy["path"] == "state_moment"
            else "candidate_narrative_change_reason_mismatch"
        )

    return None


def reached_daily_signal_limit(existing_signals: list[dict[str, Any]], limit: int, now: datetime) -> bool:
    if limit <= 0:
        return False

    window_start = now - timedelta(hours=24)
    surfaced_count = 0

    for signal in existing_signals:
        created_at = parse_iso8601(signal.get("createdAt"))
        if created_at and created_at >= window_start:
            surfaced_count += 1
        if surfaced_count >= limit:
            return True

    return False


def validate_signal_candidate(
    settings: Settings,
    current_capture_id: str,
    candidate: dict[str, Any],
    previous_captures: list[dict[str, Any]],
    memory_context: dict[str, Any],
) -> tuple[bool, str | None]:
    if not candidate.get("shouldCreate"):
        return False, "no_signal_candidate"

    signal_type = clean(candidate.get("type"), 32).lower()
    message = clean(candidate.get("message"), 500)
    confidence = clamp_float(candidate.get("confidence"))
    reason = clean(candidate.get("reason"), 64).lower()

    if signal_type not in FINAL_COMMENT_HATS or signal_type == "silence" or reason == "silence":
        return False, "candidate_silence"

    policy = HAT_POLICY[signal_type]
    minimum_message_length = int(policy["minimumMessageCharacters"])
    if not message or len(message) < minimum_message_length:
        return False, "candidate_too_short"

    if settings.reject_generic_signals and looks_generic(
        message,
        minimum_word_count=int(policy["minimumMessageWords"]),
    ):
        return False, "candidate_too_generic"

    if quality_rejection := quality_gate_rejection_reason(candidate):
        return False, quality_rejection

    if confidence < settings.signal_threshold:
        return False, "candidate_too_weak"

    if policy_rejection := comment_plan_rejection_reason(
        current_capture_id=current_capture_id,
        candidate=candidate,
        previous_captures=previous_captures,
        memory_context=memory_context,
    ):
        return False, policy_rejection

    return True, None


# ============================================================
# Fallback result
# ============================================================

def build_short_capture_result(transcript: str, language: str | None) -> dict[str, Any]:
    return {
        "capture": {
            "sourceLanguage": language or "und",
            "summary": clean(transcript, 300),
            "themes": [],
            "category": "uncategorized",
            "emotion": None,
            "intensity": None,
            "strongQuote": None,
            "context": clean(transcript, 200),
            "tension": None,
            "highlight": None,
        },
        "signal": {
            "shouldCreate": False,
            "type": "silence",
            "title": "",
            "message": "",
            "reason": "silence",
            "confidence": 0.0,
            "topicKey": "",
            "whyNow": "",
            "sourceCaptureIds": [],
            "sourceQuotes": [],
        },
    }


def unique_cleaned_strings(*groups: list[Any]) -> list[str]:
    values: list[str] = []
    for group in groups:
        for raw_value in group:
            value = clean(raw_value, 160)
            if value and value not in values:
                values.append(value)
    return values


def merge_evidence_quotes(*groups: list[Any], limit: int = 5) -> list[dict[str, str]]:
    merged: list[dict[str, str]] = []
    for group in groups:
        for item in group:
            if not isinstance(item, dict):
                continue
            capture_id = clean(item.get("captureId") or item.get("capture_id"), 64)
            quote = clean(item.get("quote") or item.get("text"), 260)
            if not capture_id or not quote:
                continue
            merged = [existing for existing in merged if existing["captureId"] != capture_id]
            merged.append({"captureId": capture_id, "quote": quote})
    return merged[-limit:]


def stable_thread_id(topic_key: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", normalize_key(topic_key, 80)).strip("-")
    return f"thread-{slug[:56]}" if slug else deterministic_identifier("thread", topic_key)


def thread_topic_for_capture(
    result: dict[str, Any],
    can_create_comment: bool,
    thread_plan: dict[str, Any] | None = None,
    current_capture_id: str = "",
) -> str:
    capture = result["capture"]
    signal = result["signal"]

    if thread_plan is not None:
        if not thread_plan.get("shouldTrack"):
            return ""
        planned_topic = semantic_topic_key(thread_plan.get("topicKey"), current_capture_id)
        if planned_topic:
            return planned_topic

    if can_create_comment:
        signal_topic = semantic_topic_key(signal.get("topicKey"), current_capture_id)
        if signal_topic:
            return signal_topic

    themes = normalize_themes(capture.get("themes"), 8)
    if themes:
        return themes[0]

    category = normalize_key(capture.get("category"), 64)
    return "" if category == "uncategorized" else category


def matching_memory_thread(threads: list[dict[str, Any]], topic_key: str) -> dict[str, Any] | None:
    normalized_topic = normalize_key(topic_key, 120)
    if not normalized_topic:
        return None

    for thread in threads:
        if not isinstance(thread, dict):
            continue
        thread_topic = normalize_key(thread.get("topicKey") or thread.get("label"), 120)
        if thread_topic == normalized_topic:
            return thread
    return None


def build_v1_memory_patch(
    capture_id: str,
    result: dict[str, Any],
    memory_context: dict[str, Any],
    processed_at: str,
    can_create_comment: bool,
    thread_plan: dict[str, Any] | None = None,
    transcript: str = "",
    parent_operation_id: str | None = None,
) -> tuple[dict[str, Any], str | None]:
    parent_operation_id = parent_operation_id or deterministic_operation_id(
        capture_id,
        memory_revision_from(memory_context.get("memoryRevision")),
        transcript,
    )
    topic_key = thread_topic_for_capture(
        result,
        can_create_comment,
        thread_plan,
        current_capture_id=capture_id,
    )
    if not topic_key:
        return {"operations": []}, None

    capture = result["capture"]
    signal = result["signal"]
    all_known_threads = memory_context.get("allKnownThreads") or []
    proposed_thread_id = clean((thread_plan or {}).get("threadId"), 64)
    matching_thread = next(
        (
            thread
            for thread in all_known_threads
            if isinstance(thread, dict) and proposed_thread_id and clean(thread.get("id"), 64) == proposed_thread_id
        ),
        None,
    )
    matching_thread = matching_thread or matching_memory_thread(all_known_threads, topic_key)
    quote = clean(capture.get("strongQuote") or capture.get("summary"), 260)
    evidence_quotes = [{"captureId": capture_id, "quote": quote}] if quote else []
    planned_themes = normalize_themes((thread_plan or {}).get("themes"), 8)
    themes = unique_cleaned_strings(planned_themes, normalize_themes(capture.get("themes"), 8))
    category = canonical_category(
        (thread_plan or {}).get("category") or capture.get("category"),
        topic_key,
        themes,
        capture.get("summary"),
    )
    label = normalize_thread_label((thread_plan or {}).get("label"))
    state = clean((thread_plan or {}).get("state"), 48) or "active"
    comment_state = "commented" if can_create_comment else None

    if matching_thread:
        thread_id = clean(matching_thread.get("id"), 64) or stable_thread_id(topic_key)
        existing_capture_ids = [
            clean(value, 64)
            for value in matching_thread.get("captureIds") or []
            if clean(value, 64)
        ]
        merged_capture_ids = unique_cleaned_strings(existing_capture_ids, [capture_id])
        merged_themes = unique_cleaned_strings(matching_thread.get("themes") or [], themes)
        merged_evidence_quotes = merge_evidence_quotes(
            matching_thread.get("evidenceQuotes") or [],
            evidence_quotes,
        )
        occurrence_count = max(
            int(matching_thread.get("occurrenceCount") or 0),
            len(merged_capture_ids),
        )
        current_intensity = normalize_intensity(capture.get("intensity"))
        intensity_trend = derive_intensity_trend(
            matching_thread.get("intensity"),
            current_intensity,
        ) or clean(matching_thread.get("intensityTrend"), 20) or None
        thread_patch = {
            "label": label or clean(matching_thread.get("label"), 120) or clean(signal.get("title"), 120) or topic_key,
            "topicKey": topic_key,
            "category": category,
            "themes": merged_themes,
            "occurrenceCount": occurrence_count,
            "intensity": current_intensity,
            "intensityTrend": intensity_trend,
            "firstSeen": matching_thread.get("firstSeen") or processed_at,
            "lastSeen": processed_at,
            "captureIds": merged_capture_ids,
            "evidenceQuotes": merged_evidence_quotes,
            "state": state,
            "commentState": comment_state,
        }
        return {
            "operations": [
                memory_operation(
                    parent_operation_id,
                    "appendCaptureToThread",
                    f"{thread_id}:{capture_id}",
                    threadId=thread_id,
                    captureId=capture_id,
                ),
                memory_operation(
                    parent_operation_id,
                    "updateThreadState",
                    thread_id,
                    threadId=thread_id,
                    threadPatch=thread_patch,
                    state=state,
                ),
            ]
        }, thread_id

    thread_id = stable_thread_id(topic_key)
    return {
        "operations": [
            memory_operation(
                parent_operation_id,
                "createThread",
                thread_id,
                thread={
                    "id": thread_id,
                    "label": label or clean(signal.get("title"), 120) or topic_key,
                    "topicKey": topic_key,
                    "category": category,
                    "themes": themes,
                    "occurrenceCount": 1,
                    "intensity": normalize_intensity(capture.get("intensity")),
                    "intensityTrend": None,
                    "firstSeen": processed_at,
                    "lastSeen": processed_at,
                    "captureIds": [capture_id],
                    "evidenceQuotes": evidence_quotes,
                    "state": state,
                    "commentState": comment_state,
                },
            )
        ]
    }, thread_id


def build_v1_capture_patch(
    capture_id: str,
    transcript: str,
    result: dict[str, Any],
    processed_at: str,
    can_create_comment: bool,
) -> dict[str, Any]:
    capture = result["capture"]
    signal = result["signal"]

    return {
        "captureId": capture_id,
        "transcript": transcript,
        "sourceLanguage": capture.get("sourceLanguage"),
        "summary": capture.get("summary"),
        "themes": capture.get("themes") or [],
        "category": capture.get("category"),
        "emotion": capture.get("emotion"),
        "intensity": capture.get("intensity"),
        "tension": capture.get("tension"),
        "desire": capture.get("desire"),
        "avoidedAction": capture.get("avoidedAction"),
        "currentState": capture.get("currentState"),
        "processingStatus": "processed",
        "processedAt": processed_at,
        "strongQuote": capture.get("strongQuote"),
        "clarifiedTranscript": transcript,
        "context": capture.get("context"),
        "highlight": capture.get("highlight"),
        "signalStrength": signal.get("confidence") if can_create_comment else None,
    }


def build_v1_comment(
    capture_id: str,
    result: dict[str, Any],
    processed_at: str,
    thread_id: str | None,
    can_create_comment: bool,
) -> dict[str, Any] | None:
    if not can_create_comment:
        return None

    signal = result["signal"]
    hat = clean(signal.get("type"), 32).lower()
    text = clean(signal.get("message"), 500)
    if not text or hat not in FINAL_COMMENT_HATS or hat == "silence":
        return None

    source_capture_ids = unique_cleaned_strings([capture_id], signal.get("sourceCaptureIds") or [])
    return {
        "id": deterministic_comment_id(capture_id),
        "anchorCaptureId": capture_id,
        "text": text,
        "hat": hat,
        "path": comment_path_for(hat),
        "createdAt": processed_at,
        "threadIds": [thread_id] if thread_id else [],
        "sourceCaptureIds": source_capture_ids,
        "state": "visible",
    }


def build_v1_response(
    capture_id: str,
    transcript: str,
    result: dict[str, Any],
    memory_context: dict[str, Any],
    processed_at: str,
    can_create_comment: bool,
    block_reason: str | None,
    safety: dict[str, Any] | None = None,
    thread_plan: dict[str, Any] | None = None,
) -> dict[str, Any]:
    safety_payload = normalize_safety_result(safety or {})
    is_safety_held = bool(safety_payload["hold"])
    can_create_comment = can_create_comment and not is_safety_held
    base_memory_revision = memory_revision_from(memory_context.get("memoryRevision"))
    operation_id = deterministic_operation_id(capture_id, base_memory_revision, transcript)
    memory_patch, thread_id = build_v1_memory_patch(
        capture_id=capture_id,
        result=result,
        memory_context=memory_context,
        processed_at=processed_at,
        can_create_comment=can_create_comment,
        thread_plan={"shouldTrack": False} if is_safety_held else thread_plan,
        transcript=transcript,
        parent_operation_id=operation_id,
    )
    comment = build_v1_comment(
        capture_id=capture_id,
        result=result,
        processed_at=processed_at,
        thread_id=thread_id,
        can_create_comment=can_create_comment,
    )
    should_show_comment = comment is not None
    effective_block_reason = None if should_show_comment else (
        "safety_hold" if is_safety_held else (block_reason or "no_signal_candidate")
    )

    return {
        "contractVersion": 1,
        "engineVersion": ENGINE_VERSION,
        "operationId": operation_id,
        "baseMemoryRevision": base_memory_revision,
        "nextMemoryRevision": base_memory_revision + 1,
        "requiresExactBaseRevision": True,
        "capturePatch": build_v1_capture_patch(
            capture_id=capture_id,
            transcript=transcript,
            result=result,
            processed_at=processed_at,
            can_create_comment=should_show_comment,
        ),
        "memoryPatch": memory_patch,
        "commentDecision": {
            "type": result["signal"].get("type") if should_show_comment else "silence",
            "shouldShow": should_show_comment,
            "shouldCreate": should_show_comment,
            "reason": result["signal"].get("reason") if should_show_comment else effective_block_reason,
            "blockReason": effective_block_reason,
            "hat": comment.get("hat") if comment else None,
            "path": comment.get("path") if comment else None,
        },
        "safety": safety_payload,
        "comment": comment,
        "serverStorage": "none",
    }


def json_error(message: str, status_code: int = 500, code: str | None = None):
    payload = {"error": message}
    if code:
        payload["code"] = code
    return jsonify(payload), status_code


def openai_error_response(error: Exception):
    message = str(error)
    normalized = message.lower()

    if (
        getattr(error, "status_code", None) == 429
        or "rate_limit" in normalized
        or "quota" in normalized
        or "insufficient_quota" in normalized
    ):
        return json_error("Signal analysis quota is temporarily unavailable.", 429, "quota_unavailable")

    return json_error("Signal analysis is temporarily unavailable.", 500, "signal_engine_unavailable")


# ============================================================
# Flask app
# ============================================================

def create_app(settings: Settings | None = None) -> Flask:
    if load_dotenv:
        load_dotenv()

    logging.basicConfig(level=logging.INFO)

    app = Flask(__name__)

    settings = settings or load_settings()
    rate_limiter = UserRateLimiter(settings.rate_limit_hourly, settings.rate_limit_daily)
    auth_ready = not settings.auth_required or bool(settings.supabase_url and settings.supabase_anon_key)
    app.config["MAX_CONTENT_LENGTH"] = settings.max_upload_bytes + 1024 * 1024

    logger.info(
        "[signal engine v1] build=%s policy=%s model=%s transcription=%s memory_size=%s threshold=%.2f "
        "daily_limit=%s secure_transport=%s auth_required=%s auth_ready=%s rate_limit=%s/%s",
        BACKEND_BUILD_ID,
        POLICY_VERSION,
        settings.llm_model,
        settings.transcription_model,
        settings.memory_size,
        settings.signal_threshold,
        settings.daily_signal_limit,
        settings.enforce_secure_transport,
        settings.auth_required,
        auth_ready,
        settings.rate_limit_hourly,
        settings.rate_limit_daily,
    )

    @app.get("/")
    def index():
        return "JustNoise Signal Engine V1 stateless backend is running."

    @app.get("/health")
    def health():
        return jsonify(
            {
                "ok": auth_ready,
                "build": BACKEND_BUILD_ID,
                "contract_version": 1,
                "engine_version": ENGINE_VERSION,
                "policy_version": POLICY_VERSION,
                "architecture": "stateless",
                "stores_data": False,
                "auth_required": settings.auth_required,
                "signal_engine": ["safety", "witness", "thread_state", "writer", "critic"],
            }
        ), 200 if auth_ready else 503

    @app.before_request
    def require_secure_transport():
        if not settings.enforce_secure_transport or request_arrived_securely():
            return None

        logger.warning(
            "[transport rejected] forwarded_proto=%s forwarded_ssl=%s host=%s path=%s",
            request.headers.get("X-Forwarded-Proto"),
            request.headers.get("X-Forwarded-SSL"),
            request.host,
            request.path,
        )
        return json_error("Secure transport is required.", 400, "secure_transport_required")

    @app.after_request
    def add_security_headers(response):
        if settings.enforce_secure_transport and request_arrived_securely():
            response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        response.headers.setdefault("Cache-Control", "no-store")
        response.headers.setdefault("Pragma", "no-cache")
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        return response

    @app.post("/captures")
    def create_capture_route():
        request_started_at = time.monotonic()
        try:
            user_id = authenticated_user_id(settings)
            allowed, retry_after = rate_limiter.allow(user_id)
            if not allowed:
                response, status_code = json_error(
                    "Signal analysis is paused for this account. The recording remains safely on the iPhone.",
                    429,
                    "rate_limited",
                )
                response.headers["Retry-After"] = str(retry_after)
                return response, status_code

            selected_mode = get_selected_mode()
            insight_mode = get_insight_mode()
            capture_id = get_client_capture_id()
            now = utc_now()
            processed_at = isoformat_utc(now)

            previous_captures, previous_signals, memory_context = build_local_context(settings)
            transcript, _, language = listen_to_request(settings)
            safety = run_safety_gate(settings=settings, transcript=transcript, language=language)
            thread_plan: dict[str, Any] | None = None

            if safety["hold"]:
                result = build_short_capture_result(transcript, language)
                can_create = False
                block_reason = "safety_hold"
                thread_plan = {"shouldTrack": False}
            elif token_count(transcript) < settings.min_words_for_llm:
                result = build_short_capture_result(transcript, language)
                can_create = False
                block_reason = "transcript_too_short"
            else:
                pipeline = run_multi_agent_analysis(
                    settings=settings,
                    transcript=transcript,
                    language=language,
                    current_capture_id=capture_id,
                    memory_context=memory_context,
                    selected_mode=selected_mode,
                    insight_mode=insight_mode,
                )
                result = pipeline["result"]
                thread_plan = pipeline["threadPlan"]

                can_create, block_reason = validate_signal_candidate(
                    settings=settings,
                    current_capture_id=capture_id,
                    candidate=result["signal"],
                    previous_captures=previous_captures,
                    memory_context=memory_context,
                )

                surfaced_history = [
                    *previous_signals,
                    *(memory_context.get("existingComments") or []),
                ]
                if can_create and reached_daily_signal_limit(surfaced_history, settings.daily_signal_limit, now):
                    can_create = False
                    block_reason = "daily_signal_limit_reached"

                if can_create:
                    critic = run_critic(
                        settings=settings,
                        witness=pipeline["witness"],
                        candidate=result["signal"],
                        memory_context=memory_context,
                    )
                    if critic_rejection := critic_rejection_reason(critic):
                        logger.info("[critic gate] reason=%s", critic_rejection)
                        can_create = False
                        block_reason = f"critic_{critic_rejection}"

            return jsonify(
                build_v1_response(
                    capture_id=capture_id,
                    transcript=transcript,
                    result=result,
                    memory_context=memory_context,
                    processed_at=processed_at,
                    can_create_comment=can_create,
                    block_reason=block_reason,
                    safety=safety,
                    thread_plan=thread_plan,
                )
            ), 200

        except ValueError as exc:
            return json_error(str(exc), 400)

        except AuthenticationRejected as exc:
            return json_error(str(exc), 401, "unauthenticated")

        except AuthenticationUnavailable as exc:
            logger.warning("Authentication unavailable: %s", exc)
            return json_error("Authentication is temporarily unavailable.", 503, "auth_unavailable")

        except Exception as exc:
            logger.exception("Error in POST /captures")
            return openai_error_response(exc)

        finally:
            logger.info(
                "[request timing] path=/captures duration_ms=%s",
                round((time.monotonic() - request_started_at) * 1000),
            )

    return app


app = create_app()


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "5000")))
