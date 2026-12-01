import dotenv from "dotenv"
import path from "path"
import fs from "fs"

// Load env files in order of preference
const envFiles = [".env", "../.env", "../../.env"]
for (const envFile of envFiles) {
  const fullPath = path.resolve(process.cwd(), envFile)
  if (fs.existsSync(fullPath)) {
    dotenv.config({ path: fullPath })
  }
}

export interface AppConfig {
  port: number
  environment: "development" | "production" | "test"
  logLevel: string
  mongoUri: string
  mongoDbName: string
  redisUrl: string
  jwtPrivateKey?: string
  jwtPublicKey?: string
  jwtPrivateKeyPath?: string
  jwtPublicKeyPath?: string
  jwtSecret: string
  jwtAccessExpiry: string
  jwtRefreshExpiryDays: number
  internalSecret: string
  cookieName: string
  refreshCookieName: string
  corsOrigins: string[]
}

const DEFAULT_JWT_SECRET = "default_zenfit_jwt_secret_dev_key_32chars_min"
const DEFAULT_EXAMPLE_JWT_SECRET = "your-super-secret-jwt-key-here-minimum-32-characters"
const DEFAULT_INTERNAL_SECRET = "zenfit_internal_secret_key_change_in_prod"

export function validateProductionConfig(env: NodeJS.ProcessEnv): void {
  const mode = env.NODE_ENV || env.ENVIRONMENT || "development"
  if (mode !== "production") {
    return
  }

  const errors: string[] = []
  const mongoUri = (env.MONGODB_URI || "").trim()
  if (!mongoUri || mongoUri.includes("localhost") || mongoUri.includes("127.0.0.1")) {
    errors.push("MONGODB_URI must be non-empty and not localhost")
  }

  const redisUrl = (env.REDIS_URL || env.UPSTASH_REDIS_TCP_URL || "").trim()
  if (!redisUrl || redisUrl.includes("localhost") || redisUrl.includes("127.0.0.1")) {
    errors.push("REDIS_URL must be non-empty and not localhost")
  }

  const secret = (env.JWT_SECRET || "").trim()
  const privateKey = (env.JWT_PRIVATE_KEY || "").trim()
  const privateKeyPath = (env.JWT_PRIVATE_KEY_PATH || "").trim()
  const hasRsaKey = Boolean(privateKey || (privateKeyPath && fs.existsSync(privateKeyPath)))
  const hasStrongSecret =
    secret.length >= 32 && secret !== DEFAULT_JWT_SECRET && secret !== DEFAULT_EXAMPLE_JWT_SECRET

  if (!hasRsaKey && !hasStrongSecret) {
    errors.push("RSA private key or non-default JWT_SECRET (>= 32 chars) is required")
  }

  const internalSecret = (env.INTERNAL_SHARED_SECRET || "").trim()
  if (internalSecret.length < 16 || internalSecret === DEFAULT_INTERNAL_SECRET) {
    errors.push("INTERNAL_SHARED_SECRET must be >= 16 chars and non-default")
  }

  if (errors.length > 0) {
    throw new Error(`[FATAL] Production configuration invalid: ${errors.join("; ")}`)
  }
}

const nodeEnv = (process.env.NODE_ENV || process.env.ENVIRONMENT || "development") as "development" | "production" | "test"

validateProductionConfig(process.env)

export const config: AppConfig = {
  port: parseInt(process.env.PORT || process.env.AUTH_SERVICE_PORT || "3001", 10),
  environment: nodeEnv,
  logLevel: process.env.LOG_LEVEL || "info",
  mongoUri: process.env.MONGODB_URI || "mongodb://localhost:27017/zenfit",
  mongoDbName: process.env.MONGODB_DB_NAME || "zenfit",
  redisUrl: process.env.REDIS_URL || process.env.UPSTASH_REDIS_TCP_URL || "redis://localhost:6379",
  jwtPrivateKey: process.env.JWT_PRIVATE_KEY,
  jwtPublicKey: process.env.JWT_PUBLIC_KEY,
  jwtPrivateKeyPath: process.env.JWT_PRIVATE_KEY_PATH,
  jwtPublicKeyPath: process.env.JWT_PUBLIC_KEY_PATH,
  jwtSecret: process.env.JWT_SECRET || DEFAULT_JWT_SECRET,
  jwtAccessExpiry: process.env.JWT_ACCESS_EXPIRY || "15m",
  jwtRefreshExpiryDays: parseInt(process.env.JWT_REFRESH_EXPIRY_DAYS || "30", 10),
  internalSecret: process.env.INTERNAL_SHARED_SECRET || DEFAULT_INTERNAL_SECRET,
  cookieName: process.env.COOKIE_NAME || "zenfit_auth_token",
  refreshCookieName: process.env.REFRESH_COOKIE_NAME || "zenfit_refresh_token",
  corsOrigins: (process.env.CORS_ORIGINS || "http://localhost:3000,http://localhost:8080,http://127.0.0.1:3000,http://127.0.0.1:8080")
    .split(",")
    .map((o) => o.trim()),
}
