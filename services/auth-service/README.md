# ZenFit Auth & Core Microservice

TypeScript/Express microservice handling authentication, user profiles, milestones, and plan state ownership for the ZenFit backend.

---

## Architectural Highlights

- **Primary Owner of MongoDB Core Collections**: Owns `users`, `user_plans` (reads/updates), and `milestones` collections.
- **Asymmetric RS256 JWTs**: Signs short-lived access tokens (15m) using an RSA private key.
- **JWKS Endpoint**: Exposes RFC 7517 compliant JWKS at `/.well-known/jwks.json` and `/v1/auth/jwks` for public-key discovery by the Go API Gateway.
- **Token Rotation & Session Revocation**: Opaque refresh tokens stored in Redis with rotating replacement; logout writes user/token revocation state to Redis (`denylist:user:{id}`).
- **Gateway Header Ingestion**: Accepts verified claims (`X-User-Id`, `X-User-Role`, `X-User-Email`) forwarded by the Go API Gateway after `X-Internal-Secret` verification.
- **In-Memory Test Adapters**: Built-in fallback database and Redis adapters for offline unit testing.

---

## API Surface

| Method | Path | Description | Auth Required |
|---|---|---|:---:|
| `GET` | `/health/live` | Process liveness probe | No |
| `GET` | `/health/ready` | Datastore readiness probe | No |
| `GET` | `/.well-known/jwks.json` | Public key discovery set | No |
| `POST` | `/v1/auth/register` | User signup & RS256 cookie issuance | No |
| `POST` | `/v1/auth/login` | User login & RS256 cookie issuance | No |
| `POST` | `/v1/auth/logout` | Session revocation in Redis denylist | Yes |
| `POST` | `/v1/auth/refresh` | Refresh token rotation | Yes |
| `GET` | `/v1/auth/me` | Authenticated user profile | Yes |
| `GET` | `/v1/users/:id` | Profile lookup with ownership guard | Yes |
| `PATCH` | `/v1/users/:id` | Strict profile update with enum validation | Yes |
| `GET` | `/v1/users/:id/plan` | Plan retrieval from `user_plans` | Yes |
| `PUT` | `/v1/users/:id/plan` | Plan persistence | Yes |
| `GET` | `/v1/milestones` | Indexed milestones feed | Yes |
| `POST` | `/v1/milestones` | Record user achievement milestone | Yes |

---

## Commands

```bash
# Run in dev mode (hot reload)
npm run dev

# Compile TypeScript
npm run build

# Run Vitest test suite
npm test

# Run local load test harness (requires running service)
npm run bench
```
