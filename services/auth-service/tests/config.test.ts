import { describe, it, expect } from "vitest"
import { validateProductionConfig } from "../src/config/index.js"

describe("Auth Service Production Config Validation", () => {
  it("allows development defaults when NODE_ENV is not production", () => {
    expect(() => validateProductionConfig({ NODE_ENV: "development" })).not.toThrow()
  })

  it("fails closed in production when required secrets or non-localhost URLs are missing", () => {
    expect(() =>
      validateProductionConfig({
        NODE_ENV: "production",
        MONGODB_URI: "mongodb://localhost:27017/zenfit",
        REDIS_URL: "redis://localhost:6379",
        JWT_SECRET: "default_zenfit_jwt_secret_dev_key_32chars_min",
        INTERNAL_SHARED_SECRET: "zenfit_internal_secret_key_change_in_prod",
      })
    ).toThrow(/MONGODB_URI.*REDIS_URL.*JWT_SECRET.*INTERNAL_SHARED_SECRET/)
  })

  it("passes in production with valid secrets and non-localhost URLs", () => {
    expect(() =>
      validateProductionConfig({
        NODE_ENV: "production",
        MONGODB_URI: "mongodb+srv://prod.cluster.mongodb.net/zenfit",
        REDIS_URL: "redis://redis:6379",
        JWT_SECRET: "prod_strong_jwt_secret_key_more_than_32_chars",
        INTERNAL_SHARED_SECRET: "prod_internal_secret_min_16_chars",
      })
    ).not.toThrow()
  })
})
