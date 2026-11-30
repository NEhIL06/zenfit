# ZenFit

ZenFit is a full-stack, multimodal fitness application with personalized plans, an AI trainer, document-grounded retrieval, voice and image features, milestones, and real-time job updates.

The repository contains a Next.js web application with its own `/api/*` handlers and a separate backend with versioned `/v1/*` APIs. The current dashboard uses the Next.js handlers, including synchronous plan generation. Setting `BACKEND_API_URL` in the web app forwards `/v1/*` and `/speech/*` requests to the backend. Clients that call the Go gateway directly can use selected legacy URL aliases. [Next.js rewrites](apps/web/next.config.ts) · [Gateway routing](services/api-gateway/internal/proxy/router.go)

For an exact request-by-request study guide, see [docs/REQUEST_TRACE_ROADMAP.md](docs/REQUEST_TRACE_ROADMAP.md). Architectural rationale and the full benchmark record live in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## What it does

- Creates accounts, signs users in, manages sessions, and stores fitness profiles.
- Generates personalized workout and nutrition plans.
- Provides an AI trainer that can use user-scoped documents and retrieval-augmented generation (RAG).
- Supports document ingestion into a vector store for grounded answers.
- Generates fitness images, motivational quotes, speech, and audio transcriptions.
- Records fitness milestones. The backend exposes a live event stream for plan jobs and milestones.
- Moves long-running plan generation off the request path via RabbitMQ, a Python worker, Redis Pub/Sub, and Server-Sent Events (SSE).

## Architecture at a glance

```text
Browser -> Next.js /api/* -> web handlers -> MongoDB, ChromaDB, AI providers
                     \---- optional /v1/* and /speech/* rewrites --\
API client -> Nginx (TLS deployment) -----------------------------+-> Go gateway
                                                                      |-- Auth & Core -> MongoDB, Redis
                                                                      |-- Speech -> audio providers
                                                                      |-- AI Engine -> ChromaDB, Redis, AI providers
                                                                      |       \-> RabbitMQ -> plan worker -> MongoDB
                                                                      \-- SSE hub <- Redis Pub/Sub <- worker / milestones
```

Nginx is the TLS ingress in the Compose deployment. The gateway also binds to loopback for local API development. MongoDB runs outside Compose. Redis Stack, RabbitMQ, and ChromaDB run on the Docker network.

## Repository map

| Path | Runtime | Responsibility |
| --- | --- | --- |
| `apps/web` | Next.js 16 / React / TypeScript | UI, legacy API handlers, client helpers, browser SSE hook, and E2E tests |
| `services/api-gateway` | Go | JWT boundary, header sanitation, tiered rate limits, reverse proxying, and embedded SSE hub |
| `services/auth-service` | Express / TypeScript | Account lifecycle, token rotation/revocation, profiles, plans, milestones, and JWKS |
| `services/ai-engine` | FastAPI / Python | AI chat/RAG, quote/image/document endpoints, plan admission, and plan worker |
| `services/speech-service` | Go | Stateless text-to-speech and transcription endpoints with provider fallback |
| `nginx` | Nginx | TLS/edge proxy, request limits, and streaming proxy configuration |
| `docs` | Markdown | Architecture decisions, benchmarks, and request-tracing roadmap |
| `docker-compose.yml` | Docker Compose | Production-like local service topology |

## Services and capabilities

| Service | Main endpoints / code | Owns and provides |
| --- | --- | --- |
| Web app | `apps/web/app`, `apps/web/app/api` | Dashboard, signup/login, and UI and handlers for plans, chat, media, and milestones |
| API gateway | `internal/proxy/router.go`, `internal/sse/hub.go` | Route classification, verified identity propagation, rate limits, reverse proxying, `GET /v1/events` SSE |
| Auth & Core | `src/routes/*.routes.ts` | `/v1/auth/*`, `/v1/users/*`, `/v1/milestones`; RS256/JWKS support, refresh-token storage, MongoDB records |
| AI Engine | `app/api/v1/*.py`, `app/services/*.py` | `/v1/chat`, `/v1/documents`, `/v1/quote`, `/v1/image/generate`, and asynchronous `/v1/plan/generate` |
| Plan worker | `app/workers/plan_worker.py` | Consumes `q.plans`, generates and persists plans, invalidates stale RAG cache, publishes job events, retries failures, and routes exhausted jobs to a DLQ |
| Speech | `internal/handler/speech_handler.go` | `/v1/voice/generate` and `/v1/transcribe`; no database, Redis, or queue dependency |

## Key request flows

### Authentication and user data

```text
Service API signup / login -> Auth & Core -> MongoDB user record
  -> RS256 access token + refresh token stored in Redis
  -> gateway can verify the access token on later requests with the matching public key
```

The web app's own signup and login routes issue an HS256 session cookie. The Auth & Core service also exposes refresh and revocation endpoints. [Auth service routes](services/auth-service/src/routes/auth.routes.ts) · [Web login route](apps/web/app/api/auth/login/route.ts)

### Asynchronous plan generation

```text
POST /v1/plan/generate
  -> FastAPI generate_plan_async
  -> Redis idempotency lock when the request supplies an Idempotency-Key
  -> RabbitMQ q.plans
  -> HTTP 202 { job_id, status: "queued" }

PlanWorker.on_message
  -> PlanWorker.process_job
  -> Gemini / Mistral plan generation -> MongoDB persistence
  -> Redis semantic-cache eviction
  -> Redis Pub/Sub job_completed or job_failed event
  -> gateway SSE hub -> subscribed clients
```

Follow the implementation in these files.

- `services/ai-engine/app/api/v1/plan.py:generate_plan_async`
- `services/ai-engine/app/services/queue_publisher.py:QueuePublisher.enqueue_plan_job`
- `services/ai-engine/app/workers/plan_worker.py:PlanWorker.start_consuming`, `on_message`, and `process_job`
- `services/api-gateway/internal/sse/hub.go:Hub.ServeHTTP`
- `apps/web/lib/sse-client.ts:useZenFitSSE`

The worker acknowledges a successful delivery after the processing pipeline returns. Redis event publication is best-effort. With RabbitMQ configured, failed jobs retry with exponential backoff and exhausted messages go to `q.plans.dlq`. `MAX_RETRIES` controls the total attempt limit and defaults to five. The API's in-memory queue fallback is process-local. Use a reachable RabbitMQ instance to hand work to the separate worker.

### AI trainer and RAG

```text
Chat request
  -> FastAPI chat_handler
  -> semantic cache / query translation
  -> Chroma retrieval + parent-child resolution
  -> reranking and confidence checks
  -> optional web-search fallback
  -> JSON response or SSE token stream
```

The service pipeline includes ChromaDB retrieval, FlashRank reranking, Redis semantic caching, and optional web search. The Next.js AI Trainer uses its own JSON chat endpoint and TypeScript retrieval pipeline. [FastAPI RAG pipeline](services/ai-engine/app/services/rag_service.py) · [Next.js chat handler](apps/web/app/api/ai-trainer/chat/route.ts)

### Live events

The plan worker and Auth & Core milestone handler publish per-user events through Redis Pub/Sub. The gateway delivers those events at `GET /v1/events`. The web project includes a reusable `useZenFitSSE` hook. The current dashboard uses its existing synchronous plan flow. [Gateway SSE hub](services/api-gateway/internal/sse/hub.go) · [Browser hook](apps/web/lib/sse-client.ts)

## Data ownership and infrastructure

| Dependency | Used for | Primary code |
| --- | --- | --- |
| MongoDB | Users, plans, milestones, and worker-generated plan persistence | `auth-service/src/db/mongo.ts`, `ai-engine/app/workers/plan_worker.py` |
| Redis Stack | Rate limits, refresh-token/revocation state, Pub/Sub events, caches, and vector-search cache | `api-gateway/internal/middleware/ratelimit.go`, `auth-service/src/db/redis.ts`, `ai-engine/app/services/redis_*.py` |
| RabbitMQ | Durable plan-job queue, retry delivery, and dead-letter routing | `ai-engine/app/services/queue_publisher.py`, `app/workers/plan_worker.py` |
| ChromaDB | User-scoped document vectors and RAG retrieval | `ai-engine/app/services/chroma_service.py`; legacy web path: `apps/web/lib/chroma.ts` |

The repository also has an Upstash REST cache/rate-limit integration in the legacy Next.js layer (`apps/web/lib/cache.ts`, `rate-limiter.ts`). The distributed services use Redis TCP instead.

## API surface

These are the backend service APIs. The Next.js handlers have their own response contracts under `apps/web/app/api`.

| Area | Endpoints |
| --- | --- |
| Health | `GET /health/live`, `GET /health/ready` |
| Events | `GET /v1/events` |
| Auth | `POST /v1/auth/register`, `POST /v1/auth/login`, `POST /v1/auth/logout`, `POST /v1/auth/refresh`, `GET /v1/auth/me`, `GET /.well-known/jwks.json` |
| Users | `GET /v1/users`, `GET/PATCH/PUT /v1/users/:id`, `GET/PUT /v1/users/:id/plan` |
| Milestones | `GET`, `POST /v1/milestones` |
| AI | `POST /v1/chat`, `POST /v1/documents`, `POST /v1/image/generate`, `POST /v1/quote/personalized`, `GET /v1/quote` |
| Plans | `POST /v1/plan/generate` returns HTTP 202. `GET /v1/plan/jobs/:job_id` currently returns a placeholder `PROCESSING` response. |
| Speech | `POST /v1/voice/generate`, `POST /v1/transcribe` |

Gateway path classification and legacy URL translation are defined in `services/api-gateway/internal/proxy/router.go:ClassifyRoute` and `Router.ServeHTTP`.

## Reliability and security features

- Gateway-level JWT validation with inbound identity-header sanitization.
- Auth-service key management and JWKS endpoint; gradual HS256 compatibility remains configured for migration scenarios.
- Per-route and gateway rate limiting, with Redis-backed and fallback behavior depending on service.
- Input schemas at service boundaries: Zod in TypeScript and Pydantic in Python.
- Plan idempotency lock to avoid duplicate AI jobs.
- Durable RabbitMQ queue, persistent messages, manual acknowledgments, exponential backoff, and dead-letter routing.
- Redis Pub/Sub + SSE for server-to-client completion and milestone notifications.
- Provider fallback chains for selected AI/media operations.
- Separate liveness and readiness health probes.

## Recorded benchmark snapshot

These historical measurements come from individual service benchmarks. Plan admission measures time to HTTP 202. Provider latency and end-to-end job completion require separate measurements. See the harnesses and recorded test environments in the [architecture notes](docs/ARCHITECTURE.md).

| Component / scenario | Recorded load and result |
| --- | --- |
| Go API gateway liveness | 50 workers: 3,819.2 req/s, P50 7.54 ms, 99.7% success |
| Gateway JWT verification and boundary sanitation | 50 workers: 1,806.8 req/s, P50 23.02 ms, 99.6% success |
| Go speech binary-stream endpoint | 100 workers: 2,918.9 req/s, P50 28.4 ms, 100% success |
| Speech WAV micro-benchmark | 120,962 ops/s; 8,267 ns/op with `sync.Pool` |
| AI Engine plan admission | 50 workers / 1,000 requests: 243.5 req/s, P50 38.08 ms, 100% success |
| AI Engine quote endpoint | 50 workers / 1,000 requests: 256.2 req/s, P50 30.26 ms, 100% success |
| Auth service user lookup | 50 workers / 2,000 requests: 2,201.8 req/s, P50 21.49 ms, 100% success |
| Auth service JWKS discovery | 50 workers / 2,000 requests: 4,006.8 req/s, P50 11.93 ms, 100% success |

## Run locally

Use **Node.js 20.19+ with npm** for the web app and **Docker with Compose v2 or later** for the containerized backend or local ChromaDB. Running the Python service or its tests on the host requires Python 3.11. Running the Go services on the host requires Go 1.26 to cover both modules.

### Run the web app

1. From the repository root, copy [apps/web/.env.example](apps/web/.env.example) to `apps/web/.env.local`. Set `MONGODB_URI` to a reachable MongoDB instance, set `JWT_SECRET` to a unique secret of at least 32 characters, and add credentials for the features you want to use. Leave `BACKEND_API_URL` blank when running only the web app.
2. For local document retrieval, start ChromaDB with `docker compose -f docker-compose.dev.yml up -d chroma` and keep `CHROMA_SERVER_URL=http://localhost:8002`. For Chroma Cloud, set `CHROMA_API_KEY`, `CHROMA_TENANT_ID`, and `CHROMA_DATABASE`.
3. Install dependencies and start Next.js from the repository root.

```sh
npm --prefix apps/web ci
npm --prefix apps/web run dev -- -p 3100
```

Open [http://localhost:3100](http://localhost:3100). The web health endpoint is [GET /api/health](http://localhost:3100/api/health). Port 3100 also avoids the port 3000 reservation on some Windows systems.

| Web feature | Configuration |
| --- | --- |
| Signup, login, profiles, milestones, and saved plans | `MONGODB_URI`, `MONGODB_DB_NAME` (defaults to `fitness`), and `JWT_SECRET` |
| Plan generation | `GEMINI_API_KEY` or `MISTRAL_API_KEY`. With both keys configured, the handler alternates providers on retry. |
| AI Trainer and quotes | `MISTRAL_API_KEY` for text generation. For document embeddings, set `HF_API_KEY` and configure ChromaDB. `COHERE_API_KEY` enables optional web-layer reranking. |
| Voice and images | `GEMINI_API_KEY` for voice and transcription. `POLLINATIONS_API_KEY` and `NANOBANANA_API_KEY` configure supported media providers and fallbacks. |
| Web caching and rate limits | `UPSTASH_REDIS_REST_URL` and `UPSTASH_REDIS_REST_TOKEN`. The Compose backend uses its own Redis TCP connection. |

### Run the backend with Docker Compose

Copy the [root .env.example](.env.example) to `.env` in the repository root. Set `MONGODB_URI` to a database reachable from the containers and set `JWT_SECRET`. The base Compose file runs the AI Engine in production mode, which requires `MISTRAL_API_KEY` and rejects MongoDB URIs containing `localhost`. Speech startup requires `GEMINI_API_KEY` or `POLLINATIONS_API_KEY`.

Run the gateway and worker from the repository root. Compose starts their service and infrastructure dependencies.

```sh
docker compose up -d --build --wait api-gateway ai-worker
docker compose ps
curl http://127.0.0.1:8080/health/live
curl http://127.0.0.1:8080/health/ready
curl http://127.0.0.1:8080/v1/quote
```

Use `curl.exe` in Windows PowerShell. For the host-run web app, set `BACKEND_API_URL=http://127.0.0.1:8080` in `apps/web/.env.local` when you want to forward the versioned routes. Set `NEXT_PUBLIC_API_URL` to the browser-reachable gateway origin if you use the SSE hook with a direct connection.

For authenticated service calls through the gateway with Auth & Core's RS256 tokens, configure the auth service with a persistent RSA key pair and supply its matching public key to the gateway. The service and gateway accept key material or file paths. Set these in the respective container environments or bind mounts when using Compose. [Auth configuration](services/auth-service/.env.example) · [Gateway configuration](services/api-gateway/.env.example)

To include Nginx TLS ingress, provide `nginx/ssl/fullchain.pem` and `nginx/ssl/privkey.pem`, configure the domain in `nginx/nginx.conf`, and run `docker compose up -d --build --wait`. [Nginx setup](nginx/README.md)

Inspect logs and stop the backend from the repository root.

```sh
docker compose logs --tail=100 api-gateway ai-engine ai-worker auth-service speech-service
docker compose down
```

### Run services on the host

Run `docker compose -f docker-compose.dev.yml up -d redis rabbitmq chroma` to start infrastructure on loopback. Use the service-specific `.env.example` files to configure provider keys, MongoDB, and upstream addresses. Run each command in its own terminal from the directory shown.

| Directory | Start command | Default port |
| --- | --- | --- |
| `services/auth-service` | `npm ci`, then `npm run dev` | 3001 |
| `services/ai-engine` | In a Python virtual environment, run `python -m pip install -r requirements.txt`, then `python -m uvicorn app.main:app --reload --port 8000` | 8000 ([Swagger UI](http://localhost:8000/docs)) |
| `services/ai-engine` | `python -m app.workers.plan_worker` using the same RabbitMQ, Redis, and MongoDB settings as the API | None |
| `services/api-gateway` | `go run ./cmd/server` | 8080 |
| `services/speech-service` | Set `PORT=8081` in the service `.env` if using the template, then run `go run ./cmd/server` | 8081 |

## Test and verification commands

Run the following from the indicated directories after installing dependencies.

| Directory | Command | Coverage |
| --- | --- | --- |
| `apps/web` | `npm test` | Route contracts, schemas, and provider retry behavior |
| `apps/web` | `npx playwright install chromium`, then `npm run test:e2e` | Browser and API checks. Local Playwright starts or reuses Next.js on port 3000. |
| `services/ai-engine` | `python -m pip install -r requirements-dev.txt`, then `python -m pytest tests` | FastAPI routes, retrieval, idempotency, and worker retry/dead-letter behavior |
| `services/auth-service` | `npm test` | Auth, users, and milestones |
| `services/api-gateway` | `go test ./...` | Routing, JWT middleware, rate limits, and SSE |
| `services/speech-service` | `go test ./...` | Audio handling, speech endpoints, and circuit breaker |

GitHub Actions defines web lint, type checks, dependency audit, tests, and builds, plus backend test or build jobs on Ubuntu. [CI workflow](.github/workflows/ci-cd.yml)

## Documentation

- [Request trace roadmap](docs/REQUEST_TRACE_ROADMAP.md) — file/function-level routes through the codebase, including worker and queue flows.
- [Architecture notes](docs/ARCHITECTURE.md) — decisions, service migration, detailed diagrams, resilience notes, and full benchmark data.
- Service-specific docs: [AI Engine](services/ai-engine/README.md), [API Gateway](services/api-gateway/README.md), [Auth & Core](services/auth-service/README.md), and [Speech](services/speech-service/README.md).
