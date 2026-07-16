# Heroku Public Release

## Upload These Files

- `signal_backend_final.py`
- `requirements.txt`
- `Procfile`
- `.python-version`

The expected backend build is `justnoise-public-v1-20260711` with policy `justnoise-comment-policy-v1`.

Keep this MVP deployment at one Heroku web dyno. The configured Gunicorn process uses four threads, while one process keeps the lightweight account limiter consistent. Move the limiter to a shared service before adding more dynos.

## Heroku Config Vars

Set these under Heroku Settings -> Config Vars:

```text
OPENAI_API_KEY=<existing OpenAI API key>
SUPABASE_URL=https://zusnyjctxdnnxghpbhki.supabase.co
SUPABASE_ANON_KEY=<copy supabaseKey from SupabaseManager.swift>
AUTH_REQUIRED=true
ENFORCE_SECURE_TRANSPORT=true
ALLOW_TEXT_FALLBACK=false
```

The following release defaults are already in code and need no Heroku changes:

```text
LLM_MODEL=gpt-5-nano
TRANSCRIPTION_MODEL=gpt-4o-mini-transcribe
RATE_LIMIT_HOURLY=12
RATE_LIMIT_DAILY=30
DAILY_SIGNAL_LIMIT=3
OPENAI_TIMEOUT_SECONDS=12
TRANSCRIPTION_TIMEOUT_SECONDS=15
```

Before opening the beta publicly, confirm that the OpenAI project has an appropriate monthly spending alert or limit.

## Verify After Deploy

1. Open `https://swift-5e8ce9b2e6d0.herokuapp.com/health`.
2. Confirm HTTP `200` and these values:

```json
{
  "ok": true,
  "build": "justnoise-public-v1-20260711",
  "contract_version": 1,
  "engine_version": "justnoise-backend-v1",
  "policy_version": "justnoise-comment-policy-v1",
  "auth_required": true
}
```

3. Confirm an unauthenticated `POST /captures` returns HTTP `401`.
4. Record one real Capture while signed in to the iOS app.
5. Confirm the Capture remains visible immediately and analysis completes without a technical error.

Do not release publicly until all five checks pass.
