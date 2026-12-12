// @vitest-environment jsdom

import type { ForecastFetchResult } from "@/lib/types"
import { renderToStaticMarkup } from "react-dom/server"
import { describe, expect, it } from "vitest"
import ForecastWeather from "@/components/ForecastWeather"
import { makeDailyRow, makeHourlyRow, parsedForecastDocument } from "@/lib/__fixtures__/forecast"
import { mapForecastDocument } from "@/lib/forecast-mappers"
import { ForecastMetric } from "@/lib/types"

const NOW = new Date("2026-08-05T16:00:00Z")

function render(forecast: ForecastFetchResult, metric = ForecastMetric.TEMP) {
  return renderToStaticMarkup(<ForecastWeather metric={metric} forecast={forecast} />)
}

function ok(overrides: Record<string, unknown> = {}): ForecastFetchResult {
  return {
    kind: "ok",
    forecast: mapForecastDocument(parsedForecastDocument(overrides), NOW),
  }
}

function provenance(markup: string) {
  const container = document.createElement("div")
  container.innerHTML = markup
  const paragraph = container.querySelector("p")
  expect(paragraph?.textContent).toContain("Last updated:")
  if (!paragraph) throw new Error("missing provenance line")
  return paragraph
}

describe("ForecastWeather", () => {
  it("renders the day list with temperature bounds", () => {
    const markup = render(ok())
    expect(markup).toContain("Next 10 Days")
    expect(markup).toContain("TDY")
    expect(markup).toContain("70")
    expect(markup).toContain("96")
  })

  it("explains itself when the publisher is unreachable", () => {
    const markup = render({ kind: "unavailable", reason: "HTTP 404" })
    expect(markup).toContain("Forecast unavailable.")
    expect(markup).toContain("HTTP 404")
  })

  it("stamps when the forecast was last updated, in the station's zone", () => {
    const markup = render(ok())
    // The fixture is issued at 15:36Z, which is a morning at the station.
    expect(markup).toContain("Last updated: Aug 5, 2026, 8:36 AM PDT")
    expect(markup).not.toContain("sources")
  })

  it("names the reason when the document is degraded", () => {
    const markup = render(ok({ status: "degraded", status_reason: "no live evidence" }))
    expect(markup).toContain("degraded: no live evidence")
    expect(provenance(markup).classList.contains("text-amber-600")).toBe(true)
  })

  it("warns when the publisher has gone quiet", () => {
    const markup = render(
      ok({ issued_at: "2026-08-04T10:00:00+00:00", observation_at: "2026-08-04T09:59:00Z" }),
    )
    expect(markup).toContain("publisher may be down")
  })

  it.each([null, "2026-08-05T12:36:00Z"])(
    "keeps forecast status neutral with a missing or stale observation: %s",
    (observation_at) => {
      const markup = render(ok({ observation_at }))
      expect(provenance(markup).textContent).not.toContain("station observation")
      expect(provenance(markup).classList.contains("text-amber-600")).toBe(false)
    },
  )

  it.each(["temp_f", "humidity_pct", "wind_speed_mph", "precip_in", "pop"])(
    "warns about missing hourly %s with a fresh observation on every metric tab",
    (variable) => {
      const forecast = ok({
        hourly: [makeHourlyRow({ values: { ...makeHourlyRow().values, [variable]: null } })],
      })
      for (const metric of Object.values(ForecastMetric)) {
        const line = provenance(render(forecast, metric))
        expect(line.textContent).toContain("Some displayed forecast values are unavailable")
        expect(line.textContent).not.toContain("station observation")
        expect(line.classList.contains("text-amber-600")).toBe(true)
      }
    },
  )

  it.each(["temp_max_f", "temp_min_f", "pop", "precip_sum_in"])(
    "warns about missing daily %s with a fresh observation",
    (variable) => {
      const line = provenance(
        render(
          ok({ daily: [makeDailyRow({ values: { ...makeDailyRow().values, [variable]: null } })] }),
        ),
      )
      expect(line.textContent).toContain("Some displayed forecast values are unavailable")
      expect(line.classList.contains("text-amber-600")).toBe(true)
    },
  )

  it.each([
    ["pop", ForecastMetric.POP],
    ["precip_sum_in", ForecastMetric.PRECIP],
  ] as const)(
    "keeps quantile-backed %s but warns about missing point inputs",
    (variable, selected) => {
      const forecast = ok({
        daily: [
          makeDailyRow({
            values: { ...makeDailyRow().values, [variable]: null },
            quantiles: { [variable]: { "0.2": 0.1, "0.8": 0.3 } },
          }),
        ],
      })
      for (const metric of Object.values(ForecastMetric)) {
        expect(provenance(render(forecast, metric)).textContent).toContain(
          "Some displayed forecast values",
        )
      }
      expect(render(forecast, selected)).not.toContain("No value")
      if (forecast.kind !== "ok") throw new Error("expected fixture forecast")
      expect(forecast.forecast.info.health.outputs.daily.missingByVariable).toEqual({
        [variable]: 1,
      })
      expect(forecast.forecast.displayedOutputHealth.daily).toEqual({
        rows: 1,
        expectedValues: 7,
        availableValues: 6,
        missingByVariable: { [variable === "pop" ? "pop_point" : "precip_point"]: 1 },
      })
      if (variable === "pop") expect(render(forecast, selected)).toContain("—")
    },
  )

  it("does not warn for humidity and wind beyond the hourly horizon", () => {
    const forecast = ok({
      daily: [makeDailyRow(), makeDailyRow({ date_local: "2026-08-06", lead_days: 1 })],
    })
    if (forecast.kind !== "ok") throw new Error("expected fixture forecast")
    expect(forecast.forecast.info.health.outputs.status).toBe("complete")
    expect(forecast.forecast.displayedOutputHealth.daily).toEqual({
      rows: 2,
      expectedValues: 12,
      availableValues: 12,
      missingByVariable: {},
    })
    for (const metric of Object.values(ForecastMetric)) {
      expect(provenance(render(forecast, metric)).textContent).not.toContain(
        "Some displayed forecast values are unavailable",
      )
    }
    expect(render(forecast, ForecastMetric.HUMIDITY)).toContain("No value")
    expect(render(forecast, ForecastMetric.WIND)).toContain("No value")
  })

  it.each([
    [5, 6, 7],
    [7, 5, 6],
  ])("warns on every tab for an empty interior hourly date: %j", (...dates) => {
    const forecast = ok({
      daily: dates.map((day) =>
        makeDailyRow({ date_local: `2026-08-0${day}`, lead_days: day - 5 }),
      ),
      hourly: [5, 7].map((day) => makeHourlyRow({ valid_time: `2026-08-0${day}T15:00:00+00:00` })),
    })
    if (forecast.kind !== "ok") throw new Error("expected fixture forecast")
    expect(forecast.forecast.displayedOutputHealth.daily).toEqual({
      rows: 3,
      expectedValues: 21,
      availableValues: 19,
      missingByVariable: { humidity: 1, wind: 1 },
    })
    // Raw health continues counting emitted fields rather than absent dates.
    expect(forecast.forecast.info.health.outputs.status).toBe("complete")
    for (const metric of Object.values(ForecastMetric)) {
      const line = provenance(render(forecast, metric))
      expect(line.textContent).toContain("Some displayed forecast values are unavailable")
      expect(line.classList.contains("text-amber-600")).toBe(true)
    }
    expect(render(forecast, ForecastMetric.HUMIDITY)).toContain("No value")
    expect(render(forecast, ForecastMetric.WIND)).toContain("No value")
  })

  it("exempts dates before and after the supplied hourly range", () => {
    const forecast = ok({
      daily: [5, 6, 7].map((day) =>
        makeDailyRow({ date_local: `2026-08-0${day}`, lead_days: day - 5 }),
      ),
      hourly: [makeHourlyRow({ valid_time: "2026-08-06T15:00:00+00:00" })],
    })
    if (forecast.kind !== "ok") throw new Error("expected fixture forecast")
    expect(forecast.forecast.displayedOutputHealth.daily).toEqual({
      rows: 3,
      expectedValues: 17,
      availableValues: 17,
      missingByVariable: {},
    })
    for (const metric of Object.values(ForecastMetric)) {
      expect(provenance(render(forecast, metric)).textContent).not.toContain("unavailable")
    }
  })

  it("treats zero points and zero-width daily ranges as available", () => {
    const forecast = ok({
      hourly: [
        makeHourlyRow({
          values: { temp_f: 0, humidity_pct: 0, wind_speed_mph: 0, pop: 0, precip_in: 0 },
        }),
      ],
      daily: [
        makeDailyRow({
          values: { temp_max_f: 0, temp_min_f: 0, pop: 0, precip_sum_in: 0 },
          quantiles: {},
        }),
      ],
    })
    for (const metric of Object.values(ForecastMetric)) {
      const markup = render(forecast, metric)
      expect(provenance(markup).textContent).not.toContain("Some displayed forecast values")
      expect(markup).not.toContain("No value")
    }
  })

  it("keeps a complete 96-hour/10-day forecast neutral on every tab", () => {
    const forecast = ok({
      hourly: Array.from({ length: 96 }, (_, hour) =>
        makeHourlyRow({ valid_time: new Date(Date.UTC(2026, 7, 5, 15 + hour)).toISOString() }),
      ),
      daily: Array.from({ length: 10 }, (_, day) =>
        makeDailyRow({
          date_local: new Date(Date.UTC(2026, 7, 5 + day)).toISOString().slice(0, 10),
          lead_days: day,
        }),
      ),
    })
    if (forecast.kind !== "ok") throw new Error("expected fixture forecast")
    expect(forecast.forecast.displayedOutputHealth.daily).toEqual({
      rows: 10,
      expectedValues: 60,
      availableValues: 60,
      missingByVariable: {},
    })
    for (const metric of Object.values(ForecastMetric)) {
      const line = provenance(render(forecast, metric))
      expect(line.classList.contains("text-amber-600")).toBe(false)
      expect(line.textContent).not.toContain("unavailable")
    }
  })

  it.each(["humidity_pct", "wind_speed_mph"])(
    "warns globally for missing covered %s",
    (variable) => {
      const forecast = ok({
        hourly: [makeHourlyRow({ values: { ...makeHourlyRow().values, [variable]: null } })],
      })
      for (const metric of Object.values(ForecastMetric)) {
        const line = provenance(render(forecast, metric))
        expect(line.classList.contains("text-amber-600")).toBe(true)
        expect(line.textContent).toContain("Some displayed forecast values are unavailable")
      }
    },
  )

  it("renders duplicate daily dates once with unique hourly detail IDs", () => {
    const forecast = ok({ daily: [makeDailyRow(), makeDailyRow()] })
    const container = document.createElement("div")
    container.innerHTML = render(forecast)
    expect(container.querySelectorAll('[aria-controls="forecast-hourly-2026-08-05"]')).toHaveLength(
      1,
    )
    expect(container.querySelectorAll('[id="forecast-hourly-2026-08-05"]')).toHaveLength(1)
  })

  it.each(["dew_point_f", "wind_gust_mph", "pressure_sea_inhg"])(
    "keeps Forecast neutral when only hidden %s is absent",
    (variable) => {
      const values = Object.fromEntries(
        Object.entries(makeHourlyRow().values).filter(([key]) => key !== variable),
      )
      const forecast = ok({ hourly: [makeHourlyRow({ values })] })
      expect(forecast.kind === "ok" && forecast.forecast.info.health.outputs.status).toBe("partial")
      const line = provenance(render(forecast))
      expect(line.textContent).not.toContain("unavailable")
      expect(line.classList.contains("text-amber-600")).toBe(false)
    },
  )

  it("keeps discarded and replaced rows out of Forecast warnings", () => {
    const forecast = ok({
      hourly: [
        makeHourlyRow({ values: {} }),
        makeHourlyRow(),
        makeHourlyRow({ valid_time: "2026-09-01T15:00:00Z", values: {} }),
      ],
    })
    expect(forecast.kind === "ok" && forecast.forecast.info.health.outputs.status).toBe("partial")
    const line = provenance(render(forecast))
    expect(line.textContent).not.toContain("unavailable")
    expect(line.classList.contains("text-amber-600")).toBe(false)
  })

  it.each([{ hourly: [] }, { daily: [] }, { hourly: [makeHourlyRow({ values: {} })] }])(
    "warns about an empty or wholly unavailable product: %o",
    (overrides) => {
      const line = provenance(render(ok(overrides)))
      expect(line.textContent).toContain("Some displayed forecast values are unavailable")
      expect(line.classList.contains("text-amber-600")).toBe(true)
    },
  )

  it("treats zero rain and wind as available", () => {
    const forecast = ok({
      hourly: [makeHourlyRow({ values: { ...makeHourlyRow().values, wind_speed_mph: 0 } })],
    })
    const line = provenance(render(forecast))
    expect(line.textContent).not.toContain("unavailable")
    expect(line.classList.contains("text-amber-600")).toBe(false)
  })

  it("reports both degradation and publisher expiry", () => {
    const line = provenance(
      render(
        ok({
          status: "degraded",
          status_reason: "no live evidence",
          issued_at: "2026-08-04T10:00:00Z",
          observation_at: "2026-08-04T09:59:00Z",
        }),
      ),
    )
    expect(line.textContent).toContain("degraded: no live evidence")
    expect(line.textContent).toContain("publisher may be down")
    expect(line.classList.contains("text-amber-600")).toBe(true)
  })

  it("marks an unevidenced day in the accessible label", () => {
    const document = parsedForecastDocument()
    document.daily[0].release_ids = {}
    const markup = renderToStaticMarkup(
      <ForecastWeather
        metric={ForecastMetric.TEMP}
        forecast={{ kind: "ok", forecast: mapForecastDocument(document, NOW) }}
      />,
    )
    expect(markup).toContain("unvalidated")
  })

  it("keeps uncertainty bands out of the daily rows", () => {
    // A row is only as wide as it is tall, so nested bands collapsed into a
    // gray disc behind the high label. They belong to the Next 24 Hours chart,
    // which has the horizontal room to nest them legibly.
    expect(render(ok())).not.toContain("range-bar-band")
  })

  it("collapses a zero-width range to a single value", () => {
    // Probability with no quantiles gives low === high.
    expect(render(ok(), ForecastMetric.POP)).toContain("0%")
  })

  it("renders a day beyond the hourly horizon inert and grayed", () => {
    const markup = render(
      ok({
        daily: [makeDailyRow(), makeDailyRow({ date_local: "2026-08-12", lead_days: 7 })],
      }),
    )
    // One expandable day, one inert one: a single button, a single hourly panel.
    expect(markup.match(/<button/gu)).toHaveLength(1)
    expect(markup.match(/forecast-hourly-/gu)).toHaveLength(2)
    expect(markup).toContain("text-gray-400 dark:text-gray-600")
  })
})
