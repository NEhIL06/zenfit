import { describe, it, expect, beforeAll } from 'vitest'
import http from 'node:http'
import https from 'node:https'
import fs from 'node:fs'
import path from 'node:path'

/**
 * Live Microservices Integration & Security Regression Suite
 *
 * Routes every request through the Nginx edge proxy:
 *   Test Client -> Nginx (443 HTTPS or 80 HTTP dev) -> Go API Gateway -> Downstream Services:
 *     - Auth & Core Service (/v1/auth/*, /v1/users/*, /v1/milestones, /.well-known/jwks.json)
 *     - AI Engine Service   (/v1/plan/*, /v1/quote, /v1/image/*, /v1/chat)
 *     - Speech Service      (/v1/voice/*, /speech/v1/voice/*)
 *
 * Override target proxy via NGINX_PROXY_URL (e.g. https://localhost or http://localhost).
 * Note: API Gateway enforces Tier-3 auth (10 req/min) and Tier-2 AI (10 req/min) limits.
 */

const SSL_CERT_PATH = path.resolve(__dirname, '../../../nginx/ssl/fullchain.pem')
const httpsAgent = fs.existsSync(SSL_CERT_PATH)
  ? new https.Agent({ ca: fs.readFileSync(SSL_CERT_PATH) })
  : new https.Agent({ rejectUnauthorized: false })

interface HttpResponse {
  status: number
  headers: http.IncomingHttpHeaders
  rawBody: Buffer
  text: string
  json: <T = any>() => T
}

let nginxBaseUrl = ''

function sendRequest(
  baseUrl: string,
  reqPath: string,
  options: {
    method?: string
    headers?: Record<string, string>
    body?: unknown
    timeoutMs?: number
  } = {}
): Promise<HttpResponse> {
  const target = new URL(reqPath, baseUrl)
  const isHttps = target.protocol === 'https:'
  const transport = isHttps ? https : http

  const headers: Record<string, string> = { ...(options.headers ?? {}) }
  let payload: string | Buffer | undefined

  if (options.body !== undefined) {
    if (typeof options.body === 'string' || Buffer.isBuffer(options.body)) {
      payload = options.body
    } else {
      payload = JSON.stringify(options.body)
      if (!headers['Content-Type'] && !headers['content-type']) {
        headers['Content-Type'] = 'application/json'
      }
    }
    headers['Content-Length'] = Buffer.byteLength(payload).toString()
  }

  return new Promise((resolve, reject) => {
    const req = transport.request(
      target,
      {
        method: options.method ?? 'GET',
        headers,
        agent: isHttps ? httpsAgent : undefined,
        timeout: options.timeoutMs ?? 25_000,
      },
      (res) => {
        const chunks: Buffer[] = []
        res.on('data', (chunk) => chunks.push(Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk)))
        res.on('end', () => {
          const rawBody = Buffer.concat(chunks)
          const text = rawBody.toString('utf8')
          resolve({
            status: res.statusCode ?? 0,
            headers: res.headers,
            rawBody,
            text,
            json: <T = any>() => JSON.parse(text) as T,
          })
        })
      }
    )

    req.on('timeout', () => {
      req.destroy(new Error(`Request timed out: ${options.method ?? 'GET'} ${target.toString()}`))
    })
    req.on('error', reject)

    if (payload !== undefined) {
      req.write(payload)
    }
    req.end()
  })
}

async function nginxRequest(
  reqPath: string,
  options?: {
    method?: string
    headers?: Record<string, string>
    body?: unknown
    timeoutMs?: number
  }
): Promise<HttpResponse> {
  if (!nginxBaseUrl) {
    throw new Error('Nginx base URL was not initialized in beforeAll')
  }
  return sendRequest(nginxBaseUrl, reqPath, options)
}

function extractCookiePair(headers: http.IncomingHttpHeaders, cookieName: string): string | null {
  const setCookie = headers['set-cookie']
  if (!setCookie) return null
  const list = Array.isArray(setCookie) ? setCookie : [setCookie]
  for (const entry of list) {
    const firstPart = entry.split(';')[0]?.trim()
    if (firstPart?.startsWith(`${cookieName}=`)) {
      return firstPart
    }
  }
  return null
}

async function resolveNginxBaseUrl(): Promise<string> {
  const explicit = process.env.NGINX_PROXY_URL?.trim()
  if (explicit) {
    const clean = explicit.replace(/\/+$/, '')
    const res = await sendRequest(clean, '/healthz', { timeoutMs: 5_000 })
    if (res.status !== 200) {
      throw new Error(`NGINX_PROXY_URL (${clean}/healthz) returned HTTP ${res.status}`)
    }
    return clean
  }

  const candidates = ['https://localhost', 'http://localhost']
  const errors: string[] = []

  for (const candidate of candidates) {
    try {
      const res = await sendRequest(candidate, '/healthz', { timeoutMs: 3_000 })
      if (res.status === 200) {
        return candidate
      }
      errors.push(`${candidate}/healthz -> HTTP ${res.status}`)
    } catch (err) {
      const e = err as { message?: string; code?: string; errors?: Array<{ message?: string; code?: string }> }
      const detail =
        e.message ||
        e.code ||
        (Array.isArray(e.errors) ? e.errors.map((sub) => sub.code || sub.message).filter(Boolean).join(', ') : '') ||
        String(err)
      errors.push(`${candidate}/healthz -> ${detail}`)
    }
  }

  throw new Error(
    `Nginx proxy is unreachable (${errors.join('; ')}). Start the Docker stack (e.g. start-local.ps1 or docker compose up -d) or set NGINX_PROXY_URL.`
  )
}

// Shared live user sessions created once in beforeAll to stay within Tier-3 auth rate limits (10 req/min)
const runId = `${Date.now()}_${Math.random().toString(36).slice(2, 8)}`
const primaryEmail = `zenfit_primary_${runId}@example.com`
const primaryPassword = 'TestPassword123!'
const secondaryEmail = `zenfit_secondary_${runId}@example.com`
const secondaryPassword = 'TestPassword456!'

let primaryUserId = ''
let primaryCookie = ''
let secondaryUserId = ''
let secondaryCookie = ''

beforeAll(async () => {
  nginxBaseUrl = await resolveNginxBaseUrl()

  const reg1 = await nginxRequest('/v1/auth/register', {
    method: 'POST',
    body: {
      formData: {
        fullName: 'Primary Integration User',
        email: primaryEmail,
        password: primaryPassword,
        age: '25',
        fitnessGoal: 'Weight Loss',
      },
    },
  })
  if (reg1.status !== 201) {
    throw new Error(`Primary user registration failed (${reg1.status}): ${reg1.text}`)
  }
  primaryUserId = reg1.json<{ userId: string }>().userId
  primaryCookie = extractCookiePair(reg1.headers, 'zenfit_auth_token') ?? ''
  if (!primaryUserId || !primaryCookie) {
    throw new Error('Primary user registration did not return userId and zenfit_auth_token cookie')
  }

  const reg2 = await nginxRequest('/v1/auth/register', {
    method: 'POST',
    body: {
      formData: {
        fullName: 'Secondary Integration User',
        email: secondaryEmail,
        password: secondaryPassword,
        age: '29',
        fitnessGoal: 'Muscle Gain',
      },
    },
  })
  if (reg2.status !== 201) {
    throw new Error(`Secondary user registration failed (${reg2.status}): ${reg2.text}`)
  }
  secondaryUserId = reg2.json<{ userId: string }>().userId
  secondaryCookie = extractCookiePair(reg2.headers, 'zenfit_auth_token') ?? ''
  if (!secondaryUserId || !secondaryCookie) {
    throw new Error('Secondary user registration did not return userId and zenfit_auth_token cookie')
  }
}, 30_000)

// ─────────────────────────────────────────────────────────────────────────────
// 1. Nginx Edge Proxy & Go API Gateway Health / JWKS Flow
// ─────────────────────────────────────────────────────────────────────────────
describe('Nginx Edge Proxy -> API Gateway -> Auth Service Discovery', () => {
  it('GET /healthz returns 200 with Nginx security headers', async () => {
    const res = await nginxRequest('/healthz')
    expect(res.status).toBe(200)
    expect(res.text.toLowerCase()).toContain('healthy')
    expect(res.headers['x-frame-options']).toBe('SAMEORIGIN')
    expect(res.headers['x-content-type-options']).toBe('nosniff')
  })

  it('GET /health/live proxies through Nginx to Go API Gateway', async () => {
    const res = await nginxRequest('/health/live')
    expect(res.status).toBe(200)
    expect(res.headers['x-request-id']).toBeTruthy()
    const data = res.json<{ status: string; service: string }>()
    expect(data.status).toBe('ok')
    expect(data.service).toBe('zenfit-api-gateway')
  })

  it('GET /health/ready confirms Gateway + Redis readiness through Nginx', async () => {
    const res = await nginxRequest('/health/ready')
    expect(res.status).toBe(200)
    expect(res.headers['x-request-id']).toBeTruthy()
  })

  it('GET /.well-known/jwks.json flows Nginx -> Gateway -> Auth Service', async () => {
    const res = await nginxRequest('/.well-known/jwks.json')
    expect(res.status).toBe(200)
    expect(res.headers['x-request-id']).toBeTruthy()
    const data = res.json<{ keys: Array<{ kty: string; alg: string; use: string }> }>()
    expect(Array.isArray(data.keys)).toBe(true)
    expect(data.keys.length).toBeGreaterThan(0)
    expect(data.keys[0].alg).toBe('RS256')
  })
})

// ─────────────────────────────────────────────────────────────────────────────
// 2. Auth Service (/v1/auth/*) via Nginx -> API Gateway
// ─────────────────────────────────────────────────────────────────────────────
describe('Auth Service (/v1/auth/*) — Live Flow via Nginx', () => {
  it('POST /v1/auth/register returns 409 Conflict when email already exists', async () => {
    const res = await nginxRequest('/v1/auth/register', {
      method: 'POST',
      body: {
        formData: {
          fullName: 'Duplicate User',
          email: primaryEmail,
          password: primaryPassword,
        },
      },
    })
    expect(res.status).toBe(409)
    const data = res.json<{ error: string; message: string; code: string }>()
    expect(data.code).toBe('USER_EXISTS')
    expect(data.message).toMatch(/already exists/i)
  })

  it('POST /v1/auth/register returns 400 for invalid email format', async () => {
    const res = await nginxRequest('/v1/auth/register', {
      method: 'POST',
      body: {
        formData: {
          fullName: 'Bad Email',
          email: 'not-valid-email',
          password: 'password123',
        },
      },
    })
    expect(res.status).toBe(400)
    expect(res.json<{ code: string }>().code).toBe('VALIDATION_ERROR')
  })

  it('POST /v1/auth/register returns 400 when password is shorter than 6 characters', async () => {
    const res = await nginxRequest('/v1/auth/register', {
      method: 'POST',
      body: {
        formData: {
          fullName: 'Short Pass',
          email: `short_${runId}@example.com`,
          password: 'abc',
        },
      },
    })
    expect(res.status).toBe(400)
    expect(res.json<{ code: string }>().code).toBe('VALIDATION_ERROR')
  })

  it('POST /v1/auth/login sets httpOnly cookie and omits token from JSON body (CRITICAL-01)', async () => {
    const res = await nginxRequest('/v1/auth/login', {
      method: 'POST',
      body: { email: primaryEmail, password: primaryPassword },
    })
    expect(res.status).toBe(200)
    const data = res.json<{ token?: string; user: { id: string; email: string } }>()
    expect(data.token).toBeUndefined()
    expect(data.user.email).toBe(primaryEmail)

    const setCookies = res.headers['set-cookie'] ?? []
    const cookieList = Array.isArray(setCookies) ? setCookies : [setCookies]
    const authCookie = cookieList.find((c) => c.startsWith('zenfit_auth_token='))
    expect(authCookie).toBeDefined()
    expect(authCookie).toMatch(/HttpOnly/i)
  })

  it('POST /v1/auth/login returns 401 for wrong password', async () => {
    const res = await nginxRequest('/v1/auth/login', {
      method: 'POST',
      body: { email: primaryEmail, password: 'WrongPassword999!' },
    })
    expect(res.status).toBe(401)
    expect(res.json<{ code: string }>().code).toBe('INVALID_CREDENTIALS')
  })
})

// ─────────────────────────────────────────────────────────────────────────────
// 3. Users & Milestones (/v1/users/*, /v1/milestones) via Nginx -> Gateway -> Auth
// ─────────────────────────────────────────────────────────────────────────────
describe('Users & Milestones (/v1/users/*, /v1/milestones) — Live Flow & Security Boundaries', () => {
  it('GET /v1/users/:id returns 200 with user profile and strips password', async () => {
    const res = await nginxRequest(`/v1/users/${primaryUserId}`, {
      headers: { Cookie: primaryCookie },
    })
    expect(res.status).toBe(200)
    const data = res.json<{ password?: string; formData?: { password?: string; email?: string } }>()
    expect(data.password).toBeUndefined()
    expect(data.formData?.password).toBeUndefined()
    expect(data.formData?.email).toBe(primaryEmail)
  })

  it('GET /v1/users/:id returns 400 for malformed ObjectId', async () => {
    const res = await nginxRequest('/v1/users/not-a-valid-id', {
      headers: { Cookie: primaryCookie },
    })
    expect(res.status).toBe(400)
    expect(res.json<{ error: string }>().error).toMatch(/invalid user id/i)
  })

  it('GET /v1/users/:id returns 401 for unauthenticated requests (CRITICAL-03)', async () => {
    const res = await nginxRequest(`/v1/users/${primaryUserId}`)
    expect(res.status).toBe(401)
  })

  it('GET /v1/users/:id strips spoofed X-User-Id header at Gateway and returns 401', async () => {
    const res = await nginxRequest(`/v1/users/${primaryUserId}`, {
      headers: { 'X-User-Id': primaryUserId },
    })
    expect(res.status).toBe(401)
  })

  it('GET /v1/users/:id returns 403 when accessing another user profile (CRITICAL-03)', async () => {
    const res = await nginxRequest(`/v1/users/${primaryUserId}`, {
      headers: { Cookie: secondaryCookie },
    })
    expect(res.status).toBe(403)
    expect(res.json<{ error: string }>().error).toMatch(/forbidden/i)
  })

  it('PUT /v1/users/:id updates profile when authenticated owner matches', async () => {
    const res = await nginxRequest(`/v1/users/${primaryUserId}`, {
      method: 'PUT',
      headers: { Cookie: primaryCookie },
      body: { formData: { fitnessGoal: 'Muscle Gain' } },
    })
    expect(res.status).toBe(200)
    const data = res.json<{ formData?: { fitnessGoal?: string; password?: string } }>()
    expect(data.formData?.fitnessGoal).toBe('Muscle Gain')
    expect(data.formData?.password).toBeUndefined()
  })

  it('PUT /v1/users/:id returns 403 when authenticated as a different user', async () => {
    const res = await nginxRequest(`/v1/users/${primaryUserId}`, {
      method: 'PUT',
      headers: { Cookie: secondaryCookie },
      body: { formData: { fitnessGoal: 'Hacking another profile' } },
    })
    expect(res.status).toBe(403)
    expect(res.json<{ error: string }>().error).toMatch(/forbidden/i)
  })

  it('PUT /v1/users/:id returns 400 for malformed ObjectId', async () => {
    const res = await nginxRequest('/v1/users/bad-id', {
      method: 'PUT',
      headers: { Cookie: primaryCookie },
      body: { formData: { fitnessGoal: 'Muscle Gain' } },
    })
    expect(res.status).toBe(400)
  })

  it('PUT /v1/users/:id returns 401 when unauthenticated (CRITICAL-04 regression)', async () => {
    const res = await nginxRequest(`/v1/users/${primaryUserId}`, {
      method: 'PUT',
      body: { formData: { fitnessGoal: 'Muscle Gain' } },
    })
    expect(res.status).toBe(401)
  })

  it('PUT /v1/users/:id returns 400 when unknown/disallowed field is sent (HIGH-05 strict schema)', async () => {
    const res = await nginxRequest(`/v1/users/${primaryUserId}`, {
      method: 'PUT',
      headers: { Cookie: primaryCookie },
      body: { formData: { password: 'newplaintextpassword' } },
    })
    expect(res.status).toBe(400)
  })

  it('POST & GET /v1/milestones persists to MongoDB and retrieves for authenticated user', async () => {
    const content = `Completed 100kg squat milestone (${runId})`
    const createRes = await nginxRequest('/v1/milestones', {
      method: 'POST',
      headers: { Cookie: primaryCookie },
      body: { content, userName: 'Primary Integration User' },
    })
    expect(createRes.status).toBe(201)
    const created = createRes.json<{ id: string; content: string }>()
    expect(created.id).toBeTruthy()
    expect(created.content).toBe(content)

    const listRes = await nginxRequest('/v1/milestones', {
      headers: { Cookie: primaryCookie },
    })
    expect(listRes.status).toBe(200)
    const milestones = listRes.json<Array<{ id: string; content: string }>>()
    expect(milestones.some((m) => m.id === created.id && m.content === content)).toBe(true)
  })
})

// ─────────────────────────────────────────────────────────────────────────────
// 4. AI Engine (/v1/plan/*, /v1/quote, /v1/image/*, /v1/chat) via Nginx -> Gateway -> AI Engine
//    (Kept to 9 total requests to respect Gateway Tier-2 AI rate limit of 10 req/min)
// ─────────────────────────────────────────────────────────────────────────────
describe('AI Engine (/v1/*) — Live Flow via Nginx -> API Gateway', () => {
  const idempotencyKey = `idemp_${runId}`

  it('POST /v1/plan/generate enqueues async plan job (202 Accepted) via RabbitMQ', async () => {
    const res = await nginxRequest('/v1/plan/generate', {
      method: 'POST',
      headers: {
        Cookie: primaryCookie,
        'Idempotency-Key': idempotencyKey,
      },
      body: {
        age: '25',
        gender: 'Male',
        weight: '75',
        height: '180',
        fitnessGoal: 'Muscle Gain',
        experienceLevel: 'Intermediate',
        workoutLocation: 'Gym',
        userId: primaryUserId,
      },
    })
    expect(res.status).toBe(202)
    expect(res.headers['x-ratelimit-limit-ai']).toBeTruthy()
    const data = res.json<{ job_id: string; status: string }>()
    expect(data.job_id).toMatch(/^job_/)
    expect(data.status).toBe('queued')
  }, 20_000)

  it('POST /v1/plan/generate returns 409 Conflict for duplicate Idempotency-Key', async () => {
    const res = await nginxRequest('/v1/plan/generate', {
      method: 'POST',
      headers: {
        Cookie: primaryCookie,
        'Idempotency-Key': idempotencyKey,
      },
      body: {
        age: '25',
        gender: 'Male',
        weight: '75',
        height: '180',
        fitnessGoal: 'Muscle Gain',
        experienceLevel: 'Intermediate',
        workoutLocation: 'Gym',
        userId: primaryUserId,
      },
    })
    expect(res.status).toBe(409)
    expect(res.json<{ code: string }>().code).toBe('IDEMPOTENCY_CONFLICT')
  })

  it('POST /v1/plan/generate returns 400 when required fields are missing', async () => {
    const res = await nginxRequest('/v1/plan/generate', {
      method: 'POST',
      headers: { Cookie: primaryCookie },
      body: { age: '25' },
    })
    expect(res.status).toBe(400)
  })

  it('GET /v1/quote returns a motivational quote string', async () => {
    const res = await nginxRequest('/v1/quote')
    expect(res.status).toBe(200)
    const data = res.json<{ quote: string; author?: string }>()
    expect(typeof data.quote).toBe('string')
    expect(data.quote.length).toBeGreaterThan(0)
  }, 20_000)

  it('POST /v1/image/generate returns imageData and provider for exercise request', async () => {
    const res = await nginxRequest('/v1/image/generate', {
      method: 'POST',
      body: { name: 'Barbell Squat', type: 'exercise' },
    })
    expect(res.status).toBe(200)
    const data = res.json<{ imageData: string; provider: string }>()
    expect(typeof data.imageData).toBe('string')
    expect(data.imageData.length).toBeGreaterThan(0)
    expect(data.provider).toBeTruthy()
  }, 20_000)

  it('POST /v1/image/generate returns 400 for invalid `type` enum value', async () => {
    const res = await nginxRequest('/v1/image/generate', {
      method: 'POST',
      body: { name: 'Squat', type: 'video' },
    })
    expect(res.status).toBe(400)
  })

  it('POST /v1/chat routes greeting query to general fast path', async () => {
    const res = await nginxRequest('/v1/chat', {
      method: 'POST',
      headers: { Cookie: primaryCookie },
      body: { message: 'hi', userId: primaryUserId },
    })
    expect(res.status).toBe(200)
    const data = res.json<{ response: string; classification?: string; retrieval_route?: string }>()
    expect(typeof data.response).toBe('string')
    expect(data.response.length).toBeGreaterThan(0)
    expect(data.classification).toBe('general')
    expect(data.retrieval_route).toBe('general_direct')
  }, 25_000)

  it('POST /v1/chat routes fitness query through Self-RAG and returns sources', async () => {
    const res = await nginxRequest('/v1/chat', {
      method: 'POST',
      headers: { Cookie: primaryCookie },
      body: { message: 'how do I improve my squat?', userId: primaryUserId },
    })
    expect(res.status).toBe(200)
    const data = res.json<{ response: string; classification?: string; sources?: unknown[] }>()
    expect(typeof data.response).toBe('string')
    expect(data.response.length).toBeGreaterThan(0)
    expect(data.classification).toBe('fitness')
    expect(Array.isArray(data.sources)).toBe(true)
  }, 30_000)

  it('POST /v1/chat returns 400 when message is empty string', async () => {
    const res = await nginxRequest('/v1/chat', {
      method: 'POST',
      headers: { Cookie: primaryCookie },
      body: { message: '', userId: primaryUserId },
    })
    expect(res.status).toBe(400)
  })
})

// ─────────────────────────────────────────────────────────────────────────────
// 5. Speech Service (/v1/voice/* & /speech/*) via Nginx -> Gateway -> Speech Service
// ─────────────────────────────────────────────────────────────────────────────
describe('Speech Service (/v1/voice/generate) — Live Flow via Nginx', () => {
  it('POST /v1/voice/generate returns JSON base64 WAV when Accept: application/json is sent', async () => {
    const res = await nginxRequest('/v1/voice/generate', {
      method: 'POST',
      headers: {
        Accept: 'application/json',
        'X-Benchmark-Mock': 'true',
      },
      body: { text: 'Great job finishing your workout!' },
    })
    expect(res.status).toBe(200)
    expect(res.headers['x-request-id']).toBeTruthy()
    const data = res.json<{ audioData: string; format: string }>()
    expect(typeof data.audioData).toBe('string')
    expect(data.audioData.length).toBeGreaterThan(0)
    expect(data.format).toBe('wav')
  })

  it('POST /speech/v1/voice/generate rewrites /speech/* at Nginx and streams raw WAV bytes', async () => {
    const res = await nginxRequest('/speech/v1/voice/generate', {
      method: 'POST',
      headers: {
        'X-Benchmark-Mock': 'true',
      },
      body: { text: 'Focus on controlled eccentric reps.' },
    })
    expect(res.status).toBe(200)
    expect(res.headers['content-type']).toContain('audio/wav')
    expect(res.rawBody.subarray(0, 4).toString('ascii')).toBe('RIFF')
  })

  it('POST /v1/voice/generate returns 400 when text is empty', async () => {
    const res = await nginxRequest('/v1/voice/generate', {
      method: 'POST',
      body: { text: '' },
    })
    expect(res.status).toBe(400)
  })
})
