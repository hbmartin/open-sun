import { describe, expect, it, vi } from "vitest"
import { parsedForecastDocument } from "@/lib/__fixtures__/forecast"
import { observationHealthMessage } from "@/lib/forecast-health"
import { mapForecastDocument, withForecastFreshness } from "@/lib/forecast-mappers"

vi.mock("zod", () => {
  throw new Error("Client forecast helpers must not construct Zod schemas")
})

describe("client forecast dependency boundary", () => {
  it("maps data and updates provenance without loading the schema runtime", () => {
    const mapped = mapForecastDocument(parsedForecastDocument(), new Date("2026-08-05T16:00:00Z"))
    expect(mapped.info.health.status).toBe("ok")
    expect(observationHealthMessage(mapped.info.health)).toContain("39 seconds old")
    expect(withForecastFreshness(mapped, new Date("2026-08-06T00:00:00Z")).freshness).toBe("stale")
  })
})
