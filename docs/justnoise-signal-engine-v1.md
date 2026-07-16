# JustNoise Signal Engine V1

## Objective

Help the user understand themselves over time by listening to their thoughts, remembering what matters, and revealing only rare, evidence-backed Signals.

The product is not an AI assistant.

The product is a trusted listener.

## Architecture

```text
                         iPhone
Capture Store -> Topic Threads -> Context Selector
                              |
                 audio + local context + auth token
                              |
                              v
                    Stateless Backend
Auth Gate -> Rate Limit -> Transcription -> Safety Gate
   -> Witness -> Thread + State -> Writer -> Critic
                              |
                              v
        capturePatch + memoryPatch + comment or silence
                              |
                              v
                   Atomic local application
```

## Responsibilities

### Capture Store

Stores every recording as local structured data.

A Capture represents one moment in time.

It never changes after creation.

Capture Store is the only source of truth on device.

### Topic Thread Engine

Groups related Captures into ongoing topics.

Each Topic Thread tracks:

- occurrence count
- intensity
- trend
- evidence
- status

Topic Threads are derived from Captures and can be rebuilt from the Capture Store.

### Narrative Builder

Builds a concise understanding of the user's current story from the Topic Threads.

It is derived state, not stored as an independent source of truth.

Examples:

- What keeps coming back?
- What is becoming stronger?
- What is unresolved?
- What has recently changed?

### Context Selector

Selects only the most relevant information for the current Capture.

Instead of sending the user's entire history, it sends:

- current Capture
- top related Topic Threads
- evidence quotes
- narrative summary
- recent Signals

This keeps requests small, fast, and focused.

### Stateless Backend

The backend never stores user memory.

Its responsibilities are:

- verify the existing Supabase user session
- enforce lightweight per-user abuse limits
- transcribe
- run the five-agent Signal pipeline
- validate deterministic V1 output
- return patches for local application

The backend contract for V1 is a single endpoint:

```text
POST /captures
```

Normal responses return:

- `capturePatch`
- `memoryPatch.operations`
- `commentDecision`
- optional `comment`
- `safety`

Silence is a valid `200` response with no comment.

### Authentication

Supabase is used only to verify that a request belongs to a signed-in JustNoise user.

The Capture request sends the existing access token to Heroku. Heroku validates it with Supabase before transcription or model work begins.

- Supabase receives no recording, transcript, thread, intensity, or comment.
- No Capture memory is written to Supabase.
- Authentication failure never removes the local recording.

### Multi-Agent Signal Engine

The backend pipeline is:

1. Safety Gate holds immediate safety concerns before ordinary analysis.
2. Witness extracts grounded structured state from the current recording.
3. A deterministic policy gate supplies only hats whose objective evidence requirements can be met.
4. Thread + State proposes local-memory operations and chooses one eligible hat or silence.
5. Writer receives a bounded evidence brief and writes one short comment when requested.
6. Critic audits independent safety, evidence, hat, specificity, language, repetition, and timing checks.
7. Python approves the comment only when every Critic check passes.

These remain five LLM agents. The policy gate and final approval gate are ordinary testable Python functions, not additional agents or services.

State Moments (`mirror`, `anchor`, `question`) may use the current Capture alone.

Narrative Changes (`pattern`, `action`, `reframe`) require evidence from at least two prior Captures.

Every visible comment must pass deterministic evidence and quality gates, then receive final Critic approval.

The canonical hat policy is the shared source for model instructions, structured-output enums, and deterministic validation. Objective rules therefore cannot drift between prompt prose and Python code.

### Local Patch Application

The iPhone accepts only contract version `1` from engine `justnoise-backend-v1`.

Operation IDs are deterministic. The iPhone applies a response only at the exact expected memory revision and records applied operation IDs to prevent duplicate threads or comments.

## Reliability Rule

If backend analysis fails, the Capture still stays saved locally and enters a retry path.

The iPhone remains the source of truth even when the network or model is unavailable.

## Implementation Map

- Capture Store: `CaptureClip.swift`, `SignalStore.swift`
- Topic Thread Engine: `SignalTopicThreadEngine.swift`
- Narrative Builder: `SignalNarrativeBuilder.swift`
- Context Selector: `SignalContextBuilder.swift`
- Stateless Backend and Signal Gate: `signal_backend_final.py`

## Design Principles

- Local-first memory
- Stateless backend
- Explainable Signals
- Evidence over speculation
- Quality over quantity
- Trust over frequency
- Simple components with one responsibility

## Future Roadmap

### V1

- Capture Store
- Topic Threads
- Narrative Builder
- Context Selector
- Stateless Backend
- Signal Gate

### V2

Add semantic retrieval only if Topic Threads can no longer surface the most relevant context.

### V3

Consider hybrid retrieval using Topic Threads plus semantic search if real-world usage demonstrates that the additional complexity produces measurably better Signals.

## Final Engineering Decision

Build this architecture as the V1 baseline.

It is simple enough to ship, reliable enough to trust, efficient enough to run on every request, and scalable enough to evolve over time without rewriting the core system.

Most importantly, it stays faithful to the product vision: JustNoise is not trying to answer every thought. It is trying to understand the person's story and reveal only the moments that truly matter.
