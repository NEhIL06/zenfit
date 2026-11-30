import { describe, expect, it, vi } from "vitest"
import { generatePlanWithRetry, PLAN_MAX_ATTEMPTS, PlanProviderError } from "@/lib/plan-retry"

describe("plan generation retries", () => {
  it("alternates providers, waits exponentially, and stops after five calls", async () => {
    const calls: string[] = []
    const waits: number[] = []
    const providers = ["gemini", "mistral"].map((name) => ({
      name,
      generate: vi.fn(async () => {
        calls.push(name)
        throw Object.assign(new Error("provider unavailable"), { status: 429 })
      }),
    }))

    await expect(generatePlanWithRetry(providers, async (ms) => { waits.push(ms) }))
      .rejects.toMatchObject({ name: PlanProviderError.name, status: 429 })

    expect(PLAN_MAX_ATTEMPTS).toBe(5)
    expect(calls).toEqual(["gemini", "mistral", "gemini", "mistral", "gemini"])
    expect(waits).toEqual([1000, 2000, 4000, 8000])
  })

  it("returns immediately when a provider succeeds", async () => {
    const gemini = vi.fn().mockRejectedValue(new Error("unavailable"))
    const mistral = vi.fn().mockResolvedValue({ workout_plan: [] })
    const sleep = vi.fn().mockResolvedValue(undefined)

    await expect(generatePlanWithRetry([
      { name: "gemini", generate: gemini },
      { name: "mistral", generate: mistral },
    ], sleep)).resolves.toEqual({ workout_plan: [] })

    expect(gemini).toHaveBeenCalledOnce()
    expect(mistral).toHaveBeenCalledOnce()
    expect(sleep).toHaveBeenCalledOnce()
  })
})
