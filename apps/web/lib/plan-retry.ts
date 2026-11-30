import { logger } from "@/lib/logger"

export const PLAN_MAX_ATTEMPTS = 5

type PlanProvider<T> = {
  name: string
  generate: () => Promise<T>
}

export class PlanProviderError extends Error {
  status?: number

  constructor(status?: number) {
    super(`Plan generation failed after ${PLAN_MAX_ATTEMPTS} attempts`)
    this.name = "PlanProviderError"
    this.status = status
  }
}

const wait = (ms: number) => new Promise<void>((resolve) => setTimeout(resolve, ms))

/** Five total provider calls, with 1s, 2s, 4s, and 8s waits between them. */
export async function generatePlanWithRetry<T>(
  providers: PlanProvider<T>[],
  sleep: (ms: number) => Promise<void> = wait,
): Promise<T> {
  if (providers.length === 0) {
    throw new Error("No plan generation API key is configured")
  }

  let lastStatus: number | undefined
  for (let attempt = 1; attempt <= PLAN_MAX_ATTEMPTS; attempt++) {
    const provider = providers[(attempt - 1) % providers.length]
    try {
      return await provider.generate()
    } catch (error) {
      const status = (error as { status?: unknown })?.status
      lastStatus = typeof status === "number" ? status : undefined
      logger.warn({ provider: provider.name, attempt, maxAttempts: PLAN_MAX_ATTEMPTS }, "[Plan API] Provider call failed")
      if (attempt < PLAN_MAX_ATTEMPTS) {
        await sleep(1000 * 2 ** (attempt - 1))
      }
    }
  }

  throw new PlanProviderError(lastStatus)
}
