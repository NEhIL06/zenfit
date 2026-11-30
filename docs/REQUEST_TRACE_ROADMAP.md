# ZenFit request-tracing roadmap

Start with **login → dashboard load → generate a plan**. That sequence shows three common request types: creating a session, reading saved data, and calling an external provider. Then trace the separate backend plan API to see how the same feature works with a queue and a worker.

Use this guide beside the source. For each request, record the **method and URL**, the **caller**, the **identity and input required**, the **code or dependency that does the work**, and **what the caller gets back**. For environment setup, ports, and provider credentials, see the [README quickstart](../README.md#run-locally).

## 1. Find the process receiving the request

| Where the request starts | Example | First server code to open |
| --- | --- | --- |
| Browser using the Next.js app, usually on port 3100 | `POST /api/generate-plan` | [Web request middleware](../apps/web/proxy.ts) → [Next.js plan handler](../apps/web/app/api/generate-plan/route.ts) |
| Browser or client using the Next.js proxy to the backend | `POST /v1/plan/generate` | [Next.js rewrites](../apps/web/next.config.ts) forward `/v1/*` and `/speech/*` when `BACKEND_API_URL` is set. The destination receives the request next. |
| API client calling the Go gateway, usually on port 8080 locally | `POST /v1/plan/generate` | [Gateway route registration](../services/api-gateway/cmd/server/main.go) → [Router.ClassifyRoute and ServeHTTP](../services/api-gateway/internal/proxy/router.go) → FastAPI |
| API client calling Nginx ingress | `GET /v1/events` | [Nginx locations](../nginx/nginx.conf) → Go gateway. The gateway itself serves the event stream. |
| Worker receiving an existing job | RabbitMQ delivery on `q.plans` | [PlanWorker.on_message](../services/ai-engine/app/workers/plan_worker.py#L150). Its input is a queue message. |

The current web app handles its own `/api/*` requests even when `BACKEND_API_URL` is set. Selected legacy `/api/*` URLs are also recognized when sent **directly to the gateway**, where response contracts can differ. Check the host and method in the browser Network tab before following a route.

For a gateway trace, start at `main()`. Follow `SanitizeHeaders`, request logging, and global rate limiting into the matching handler. Some route groups run optional JWT verification or an additional rate limit. Downstream handlers enforce their own requirements. Express mounts its route groups in `createApp()`. FastAPI mounts them in `create_application()` and uses Pydantic models for request parsing. [Go auth middleware](../services/api-gateway/internal/middleware/auth.go) · [Express entry point](../services/auth-service/src/app.ts) · [FastAPI entry point](../services/ai-engine/app/main.py) · [FastAPI v1 router](../services/ai-engine/app/api/v1/api.py)

## 2. Learn the web app through one browser session

Open the Network tab, sign in with a local test account, and click one action at a time. The **Initiator** points to the browser caller. A Next.js file named `app/api/users/route.ts` maps to `/api/users`. The exported function, such as `GET` or `POST`, determines which method it handles.

### Signup, login, profile, and logout

| Action | Follow the code | Requirements and result |
| --- | --- | --- |
| Submit signup | [`SignupForm.handleSubmit`](../apps/web/components/signup-form.tsx#L69) → `POST /api/users` → [`users/route.ts POST`](../apps/web/app/api/users/route.ts#L18) → `validateRequest(UserSignupSchema)` → `bcrypt.hash` → MongoDB `users` → `signJwtToken` | JSON contains `formData`. The route returns 201 and sets the session cookie. The form then sends a second request to `POST /api/generate-plan`. Inspect both responses if signup creates a user but the plan is missing. |
| Submit login | [`handleLogin`](../apps/web/app/login/page.tsx#L18) → `POST /api/auth/login` → [`login/route.ts POST`](../apps/web/app/api/auth/login/route.ts#L11) → MongoDB lookup → `bcrypt.compare` → `signJwtToken` | Sends email and password. A successful response sets the HTTP-only `zenfit_auth_token` cookie. Check the status and response headers before debugging dashboard state. |
| Open or reload the dashboard | [`initDashboard`](../apps/web/app/dashboard/page.tsx#L21) → [`getCurrentUser` and `getUserById`](../apps/web/lib/storage.ts#L73) → [`users/route.ts GET`](../apps/web/app/api/users/route.ts#L104) → `users` and `user_plans` | A cached `current_user_id` selects `GET /api/users?id=…`. Without it, bare `GET /api/users` recovers the profile from the session. The server verifies the caller and checks ownership. After loading the profile, the dashboard requests a personalized quote. |
| Read or update a profile by path | `GET /api/users/:id` or [`storage.updateUser`](../apps/web/lib/storage.ts#L155) → `PUT /api/users/:id` → [`users/[id]/route.ts`](../apps/web/app/api/users/%5Bid%5D/route.ts) | Requires a session with ownership of the requested profile. The update validates `UserProfileUpdateSchema`. The dashboard's usual read uses the query-string route above. |
| Log out | [`handleLogout`](../apps/web/app/dashboard/page.tsx#L43) → [`storage.logout`](../apps/web/lib/storage.ts#L327) → [`POST /api/auth/logout`](../apps/web/app/api/auth/logout/route.ts) | The helper clears the browser's saved user ID. The route clears the cookie. |

For web auth, read [`proxy()`](../apps/web/proxy.ts#L56) for origin checks and public route exceptions, then [`requireAuthUser`](../apps/web/lib/api-security.ts) and [`getAuthUserFromRequest`](../apps/web/lib/auth.ts) for handler-level verification. The browser's `current_user_id` is a lookup hint. The signed cookie or bearer token identifies the caller. Input and output types are in [the Zod schemas](../apps/web/lib/schemas/index.ts).

### Generate or regenerate a workout or meal plan

1. [`PlanTab`](../apps/web/components/plan-tab.tsx#L49) builds the request using `buildPlanPayload`. Follow `handleInitialGenerate`, `handleRegenerate`, or `handleRegenerateMealPlan` into [`generateFitnessPlan`](../apps/web/lib/gemini.ts#L125). Signup calls the same endpoint directly.
2. [`POST /api/generate-plan`](../apps/web/app/api/generate-plan/route.ts#L17) checks the session, parses `GeneratePlanRequestSchema`, and checks the rate limit. Look for profile fields such as age, weight, height, goal, experience, and workout location. Diet-only regeneration supplies `regenerationScope: "diet"`.
3. [`generatePlanWithRetry`](../apps/web/lib/plan-retry.ts) tries Gemini first when configured and alternates with Mistral when both are available. The helper caps attempts at five and backs off between failures.
4. The route upserts `user_plans` by user ID and attempts to clear stale web RAG cache entries. In the diet-only path, follow the lookup and merge of the existing plan. The route returns the plan JSON and `PlanTab` passes it through `onUserUpdate`. Reload the dashboard to trace the separate MongoDB read. [Persistence and response](../apps/web/app/api/generate-plan/route.ts#L175)

The browser waits for the provider result in this flow. The backend's HTTP 202 flow starts in [section 5](#5-trace-a-plan-through-rabbitmq-and-the-worker). If generation fails after signup, inspect the plan request and provider logs independently of the signup result.

### Read and write milestones

[`MilestonesTab.fetchMilestones` and `handlePostMilestone`](../apps/web/components/milestones-tab.tsx#L32) call [the storage helpers](../apps/web/lib/storage.ts#L185) → [`GET/POST /api/milestones`](../apps/web/app/api/milestones/route.ts) → MongoDB `milestones`. The GET reads the signed-in user's records, even though the helper is named `fetchPublicMilestones`. POST validates the content and uses the session's user ID for the insert. The component updates its list after the POST. Service-mode milestone events travel through the gateway event stream in [section 6](#6-follow-live-events-and-background-work).

## 3. Trace AI Trainer chat, documents, and media

### Ask the AI Trainer a question

1. [`sendMessage`](../apps/web/components/ai-trainer-tab.tsx#L93) builds the message and recent history. `shouldGenerateImage` can choose a direct image request. Other messages go to `POST /api/ai-trainer/chat` and the component expects JSON.
2. [`chat/route.ts POST`](../apps/web/app/api/ai-trainer/chat/route.ts#L96) validates the request and checks the session and rate limit. Follow its cache and classification branches. A general question can go straight to Mistral. A fitness question can enter `runSelfRAG`.
3. [`runSelfRAG`](../apps/web/lib/ai-trainer/self-rag.ts#L244) loads plan context from MongoDB and invokes the graph. Read the graph edges to see when `retrieve`, `gradeDocuments`, `rerankDocs`, `webSearch`, `generate`, and `checkHallucination` run. [Graph and edges](../apps/web/lib/ai-trainer/self-rag.ts#L183) · [Vector store](../apps/web/lib/ai-trainer/vector-store.ts)

**RAG** means retrieving relevant text to supply as context to a model. When debugging, confirm which branch ran and which sources were returned before assuming that Chroma or a web search was called.

### Add material for retrieval

| Request | Input | What to follow |
| --- | --- | --- |
| Web `POST /api/ai-trainer/documents` | Authenticated multipart request. Send a `file` with a `.txt` or `.md` extension, up to 5 MB, and `userSpecific=true`. | [Documents `POST`](../apps/web/app/api/ai-trainer/documents/route.ts) → `RecursiveCharacterTextSplitter` → [`embedText`](../apps/web/lib/gemini.ts#L159) → Chroma `fitness_user_<userId>` → chunk count. Check embedding credentials and Chroma connectivity. |
| Web `GET /api/ai-trainer/documents` | Authenticated request | [Documents `GET`](../apps/web/app/api/ai-trainer/documents/route.ts#L136) returns an empty list and an implementation message. Use the POST response to confirm ingestion. |
| Backend `POST /v1/documents` | JSON containing `documents: [{ "content": "…" }]`. The schema has optional metadata and collection-selection fields. | [`ingest_documents`](../services/ai-engine/app/api/v1/documents.py) → [`ChromaService.add_documents`](../services/ai-engine/app/services/chroma_service.py#L88) → collection name and ingested count. Use a local test collection. [Request schema](../services/ai-engine/app/schemas/documents.py) |

Use the canonical `/v1/documents` path for service ingestion. The gateway's generic legacy `/api/ai-trainer/*` mapping targets `/v1/chat`. The two upload contracts also use different body formats.

### Compare the service chat flow

[FastAPI `chat_handler`](../services/ai-engine/app/api/v1/chat.py) accepts a JSON message and optional history. JSON mode calls [`SelfRAGPipeline.run`](../services/ai-engine/app/services/rag_service.py#L167). On the fitness branch, follow semantic passage lookup in Redis, then hybrid candidate search and adaptive retrieval on a miss. Inspect [`execute_upfront_hybrid_search`](../services/ai-engine/app/services/query_translation_service.py), [the retrieval ladder](../services/ai-engine/app/services/adaptive_ladder.py), and [the reranker](../services/ai-engine/app/services/rerank_service.py) to see when Chroma, parent document resolution, FlashRank, and web search participate.

A client requesting `Accept: text/event-stream` enters [`stream_chat`](../services/ai-engine/app/services/rag_service.py#L317). It awaits the generated answer, splits that text into chunks, and emits SSE frames on the same POST response. Follow [`dispatch_sentence_tts`](../services/ai-engine/app/services/speech_client.py) for the optional background speech HTTP calls. The web AI Trainer uses the Next.js JSON path. Job and milestone notifications use a separate SSE endpoint.

### Follow individual media and text calls

| Feature | Next.js call chain | Backend call chain and response |
| --- | --- | --- |
| Exercise or meal image | [`PlanTab.handleGenerateImage`](../apps/web/components/plan-tab.tsx#L145), [gallery `fetchImage`](../apps/web/components/image-gallery-modal.tsx#L39), or AI Trainer → `POST /api/generate-image` with `name` and `type` → [image `POST`](../apps/web/app/api/generate-image/route.ts) → cache, provider selection, curated fallback | `POST /v1/image/generate` → [`generate_image`](../services/ai-engine/app/api/v1/image.py) → [`ImageService.generate_image`](../services/ai-engine/app/services/image_service.py) → cache, Pollinations probe, or curated URL. Check the reported provider. |
| Read a plan aloud | [`VoicePlayer.handlePlay`](../apps/web/components/voice-player.tsx#L33) → [`generateVoice`](../apps/web/lib/gemini-voice.ts) → [`POST /api/generate-voice`](../apps/web/app/api/generate-voice/route.ts) → Gemini TTS and `pcmToWav`, or Pollinations → Base64 JSON | `POST /v1/voice/generate` → [`HandleVoiceGenerate`](../services/speech-service/internal/handler/speech_handler.go#L33) → [`SpeechServiceImpl.GenerateVoice`](../services/speech-service/internal/service/speech_service.go#L44). Use `Accept: application/json` for Base64 JSON. The default response is binary audio. |
| Transcribe a recording | [`startRecording`](../apps/web/components/ai-trainer-tab.tsx#L200) → recorder stop callback → [`POST /api/transcribe`](../apps/web/app/api/transcribe/route.ts) → `MultimodalProcessor.transcribeAudio` | `POST /v1/transcribe` → [`HandleTranscribe`](../services/speech-service/internal/handler/speech_handler.go#L103) → `SpeechServiceImpl.Transcribe` → Gemini. Both routes accept multipart `file` and return text. Check the file format and 5 MB limit. |
| Daily quote | [`Home`](../apps/web/app/page.tsx) → `generateMotivationalQuote` → [`GET /api/generate-quote`](../apps/web/app/api/generate-quote/route.ts) → Mistral. The browser helper can return a fallback quote. | `GET /v1/quote` → [`get_daily_quote`](../services/ai-engine/app/api/v1/quote.py) → [`QuoteService`](../services/ai-engine/app/services/quote_service.py) → Redis cache or Mistral. |
| Personalized quote | Dashboard `initDashboard` → `generatePersonalizedQuote` → [`POST /api/personalized-quote`](../apps/web/app/api/personalized-quote/route.ts) → Mistral | `POST /v1/quote/personalized` → [`get_personalized_quote`](../services/ai-engine/app/api/v1/quote.py) → `QuoteService.get_personalized_quote`. Read [the request model](../services/ai-engine/app/schemas/quote.py) for the service body. |
| General text helper | [`generateText`](../apps/web/lib/gemini.ts#L42) → [`POST /api/generateText`](../apps/web/app/api/generateText/route.ts) in the browser, or `generateTextServer` on the server → Mistral | Follow `mistral_service.generate_chat_text` for the AI Engine's internal text generation. |

## 4. Trace Auth & Core through the gateway

Use [`createApp`](../services/auth-service/src/app.ts) to find the Express router. Express callbacks are inline, so search for the method and path shown here.

| Service request | Handler and dependencies | What to check |
| --- | --- | --- |
| `POST /v1/auth/register` (also `/signup`) | [`authRouter.post`](../services/auth-service/src/routes/auth.routes.ts#L33) → schema → `hashPassword` → MongoDB → `signAccessToken` and `storeRefreshToken` | Sends signup `formData`. The service issues an RS256 access token and an opaque refresh token. Use this route for service signup. |
| `POST /v1/auth/login` | [Login callback](../services/auth-service/src/routes/auth.routes.ts#L129) → `comparePassword` → signed access token and Redis-backed refresh session | Check token/cookie creation and the client transport. For gateway verification of RS256 tokens, configure the matching public key and check the gateway's accepted cookie or bearer-token inputs. |
| `POST /v1/auth/refresh`, `POST /v1/auth/logout` | [Refresh callback](../services/auth-service/src/routes/auth.routes.ts#L238) → `verifyRefreshToken` → revoke and replace token. [Logout callback](../services/auth-service/src/routes/auth.routes.ts#L215) → revoke session and clear cookies. | Refresh needs a refresh token and a user ID. Follow [the Redis helpers](../services/auth-service/src/db/redis.ts) for storage and revocation. |
| `GET /v1/auth/me`, `GET /.well-known/jwks.json` | [`/me` callback](../services/auth-service/src/routes/auth.routes.ts#L306) → `requireAuth` → MongoDB. [JWKS handler](../services/auth-service/src/app.ts#L41) → `getJwks`. | `/me` reads the caller's profile. JWKS publishes public key metadata. |
| `GET /v1/users`, `GET/PATCH/PUT /v1/users/:id`, `GET/PUT /v1/users/:id/plan` | [`usersRouter`](../services/auth-service/src/routes/users.routes.ts) → auth and ownership checks → `getDb` → `users` or `user_plans` | The plan subroute reads or saves the stored plan. Plan generation starts at the AI Engine. |
| `GET/POST /v1/milestones` | [`milestonesRouter`](../services/auth-service/src/routes/milestones.routes.ts) → `requireAuth` → MongoDB. POST calls `publishUserEvent` after insert. | A successful service POST emits a `milestone_unlocked` event. |

Compare the web and service signup paths by looking at both method and URL. The gateway translates `/api/users` to `/v1/users`. The service signup handler is mounted under `/v1/auth/register`. A legacy path alias can preserve the URL shape while the service's methods or response body differ. [Gateway path normalization](../services/api-gateway/internal/proxy/router.go#L134)

## 5. Trace a plan through RabbitMQ and the worker

The request and the work happen in separate processes. Carry the **same `job_id`** from the 202 response into the worker logs. The user ID connects the job to MongoDB and the event stream.

```text
POST /v1/plan/generate -> FastAPI validates and publishes -> HTTP 202 + job_id
                                     |
                                     v
                              RabbitMQ q.plans
                                     |
                                     v
                PlanWorker -> provider -> MongoDB user_plans
                           -> Redis cache invalidation
                           -> Redis event -> Go gateway -> SSE client
```

| Stage | Read this | Requirements and checkpoints |
| --- | --- | --- |
| 1. Admit the request | [`generate_plan_async`](../services/ai-engine/app/api/v1/plan.py#L30) and [`PlanGenerationRequest`](../services/ai-engine/app/schemas/plan.py#L49) | Use the documented profile fields and enum values. With an `Idempotency-Key`, `RedisService.acquire_idempotency_lock` guards duplicates for the user. The route returns 202 and a new `job_id`. |
| 2. Publish the job | [`QueuePublisher._setup_queues` and `enqueue_plan_job`](../services/ai-engine/app/services/queue_publisher.py#L53) | RabbitMQ carries `job_id`, `user_id`, `details`, and `retry_count`. Queue names and limits are in [AI Engine settings](../services/ai-engine/app/config.py). The process-local fallback queue can also produce a 202 response. A separate worker needs RabbitMQ to receive the job. |
| 3. Start and consume | [Compose `ai-worker`](../docker-compose.yml#L169) → [`run_worker`](../services/ai-engine/app/workers/plan_worker.py#L298) → `start_consuming` → `on_message` | The worker runs `python -m app.workers.plan_worker`. It declares the queues, applies the prefetch limit for unacknowledged messages, and uses manual acknowledgments. |
| 4. Process and save | [`process_job` and `execute_job_async`](../services/ai-engine/app/workers/plan_worker.py#L108) → [`MistralService.generate_plan`](../services/ai-engine/app/services/mistral_service.py#L150) → `save_plan_to_db` | Follow provider selection by attempt. With MongoDB reachable, the worker upserts `user_plans` by user ID and `job_lifecycle` by job ID. It then attempts Redis cache eviction and publishes `job_completed`. |
| 5. Acknowledge, retry, or dead-letter | [`PlanWorker.on_message`](../services/ai-engine/app/workers/plan_worker.py#L150) | On success it acknowledges the delivery after processing returns. On retry it sleeps, republishes an updated job, and acknowledges the previous delivery. The default is five total attempts, with 1, 2, 4, and 8 seconds between them. On exhaustion it records failure where possible, publishes `job_failed`, and rejects without requeue. The broker routes the delivery to `q.plans.dlq`. |

In this codebase, **RabbitMQ carries work** and **Redis Pub/Sub carries live notices**. A worker log that shows completion is separate from confirmation that a client received the event. The worker's event publisher is best-effort. [Redis event publisher](../services/ai-engine/app/services/redis_service.py#L126)

**How to learn this without calling a provider.** Read [`test_generate_plan_success_202` and `test_generate_plan_idempotency_conflict_409`](../services/ai-engine/tests/test_plan_api.py) for example request bodies and assertions. Then read [`test_worker_on_message_strict_ack_sequencing` and `test_worker_stops_after_five_attempts_with_exponential_backoff`](../services/ai-engine/tests/test_worker.py) for the worker behavior with test doubles.

`GET /v1/plan/jobs/:job_id` currently returns a placeholder `PROCESSING` value. For real completion, inspect the event, worker logs, or stored plan via `GET /v1/users/:id/plan` using the matching account. [Job-status handler](../services/ai-engine/app/api/v1/plan.py#L87)

## 6. Follow live events and background work

- **Application events.** The plan worker and Express milestone route publish to Redis channel `events:<userId>`. [`Hub.ServeHTTP`](../services/api-gateway/internal/sse/hub.go#L42) subscribes on `GET /v1/events`, sends a connection event and keepalives, and forwards live events. The gateway also registers a publish handler in [`main()`](../services/api-gateway/cmd/server/main.go#L93). The main producers write to Redis directly. Open a subscription before triggering a request when observing live delivery.
- **Browser integration.** [`useZenFitSSE`](../apps/web/lib/sse-client.ts#L48) wraps `EventSource` and defines callbacks for job completion, failure, and milestones. The current dashboard does not call the hook. Trace the hook and gateway together as an integration point.
- **Worker and queue files.** [`queue_publisher.py`](../services/ai-engine/app/services/queue_publisher.py) publishes. [`plan_worker.py`](../services/ai-engine/app/workers/plan_worker.py) consumes. [`worker.py`](../services/ai-engine/worker.py) is an alternate entry point. The implemented broker flow here is the plan queue and its dead-letter queue.
- **Other background activity.** [`SpeechClient.dispatch_sentence_tts`](../services/ai-engine/app/services/speech_client.py) schedules HTTP calls to the speech service from chat streaming. [`seedKnowledgeBase`](../apps/web/scripts/seed-knowledge-base.ts) is a manual knowledge-base seed command. Each has its own trigger.

## 7. Check dependencies and observe a full trace

Start with just the dependencies for the request you're tracing.

| Flow | What needs to be available |
| --- | --- |
| Web signup, login, profiles, and milestones | Next.js, a reachable MongoDB, and `JWT_SECRET`. Use the session created by signup or login for protected requests. |
| Web plan, chat, and media | The web session plus the provider credentials for the selected feature. Plan generation uses Gemini or Mistral. Chat text and quotes use Mistral. Transcription uses Gemini. Web cache and rate-limit configuration use the Upstash REST variables. |
| Document ingestion and retrieval | ChromaDB and an embedding path. Web uploads use `HF_API_KEY` through `embedText`. The service has its own [embedding implementation](../services/ai-engine/app/services/embedding_service.py). For retrieval, match the collection with the caller and the runtime that ingested the data. |
| Service plan completion | AI Engine, RabbitMQ, the separate worker, a configured plan provider, and MongoDB for persistent results. Redis backs the shared duplicate-request lock and event delivery. The gateway is needed when tracing SSE through `/v1/events`. |

| What you want to verify | Start with | What to look for |
| --- | --- | --- |
| Next.js is running | `GET /api/health` → [web health `GET`](../apps/web/app/api/health/route.ts) | A web response proves the Next.js process is answering. Check MongoDB separately if signup or dashboard loads fail. |
| The gateway and a domain service are reachable | `GET /health/live`, `GET /health/ready` at the gateway → [`Live` and `Ready`](../services/api-gateway/internal/health/handler.go). Then try `GET /v1/quote`. | Gateway readiness reports its Redis state. The quote request also exercises gateway-to-AI routing. |
| A domain service's dependencies | Call its own `/health/live` and `/health/ready` on its service port | [AI Engine](../services/ai-engine/app/api/health.py) reports Redis, RabbitMQ, and Chroma. [Auth & Core](../services/auth-service/src/routes/health.routes.ts) reports MongoDB and Redis. [Speech](../services/speech-service/internal/handler/health_handler.go) reports provider status. Read the response fields as well as the HTTP status. |
| A plan was accepted but seems stuck | API logs → RabbitMQ queue → worker logs → MongoDB → SSE | Start with the returned `job_id`. Confirm broker publishing, worker consumption, provider/persistence outcome, and whether the correct user had an open event subscription. |
| AI Trainer answers without expected sources | Check the route, then the collection and retrieval branch | Verify whether the browser used the web handler or the service. Check the ingestion response, collection name, embedding configuration, and chat sources before tracing reranking. |

When a request stops early, read the status **and the response body**. For the flows above, 401 usually points to the session, 403 can point to ownership or origin checks, 400 to request validation, 409 to a conflicting signup or duplicate plan key, and 429 to a local limit or an upstream provider quota.

When using Compose, read logs for the process that owns the step you are investigating. For example, run `docker compose logs --tail=100 api-gateway ai-engine ai-worker` from the repository root after starting the backend. For an exercise without running the stack, follow one test from input through assertions using [web route tests](../apps/web/__tests__/api-routes.test.ts), [web retry tests](../apps/web/__tests__/plan-retry.test.ts), [FastAPI chat tests](../services/ai-engine/tests/test_chat_api.py), [speech handler tests](../services/speech-service/internal/handler/speech_handler_test.go), or [web browser tests](../apps/web/e2e/user-flow.spec.ts).
