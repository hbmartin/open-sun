import { describe, expect, it } from "vitest"
import {
  cn,
  describeDuration,
  formatCalendarDate,
  formatDate,
  formatHour,
  formatStationTime,
  getRangePosition,
  getSunTimes,
} from "@/lib/utils"

describe("describeDuration", () => {
  it.each([-5, -Infinity, Infinity, Number.NaN])("normalizes invalid duration %s", (seconds) => {
    expect(describeDuration(seconds)).toBe("0 seconds")
    expect(describeDuration(seconds, { exact: true })).toBe("0 seconds")
  })
  it.each([
    [0, "0 seconds"],
    [0.000001, "less than 1 second"],
    [1, "1 second"],
    [39, "39 seconds"],
    [59.999999, "59 seconds"],
    [60, "1 minute"],
    [1799.999999, "29 minutes 59 seconds"],
    [1800, "30 minutes"],
    [3599.999999, "59 minutes 59 seconds"],
    [3600, "1 hour"],
    [5400, "1 hour 30 minutes"],
    [86399, "23 hours 59 minutes 59 seconds"],
    [86400, "1 day"],
    [172800, "2 days"],
    [172740, "1 day 23 hours 59 minutes"],
  ])("formats %s seconds as %s without rounding into the next unit", (seconds, expected) => {
    expect(describeDuration(seconds)).toBe(expected)
  })
  it.each([
    [0, "0 seconds"],
    [0.000001, "0.000001 seconds"],
    [1, "1 second"],
    [59.999999, "59.999999 seconds"],
    [1.000001, "1.000001 seconds"],
    [0.0000009, "0 seconds"],
    [59.9999999, "59.999999 seconds"],
    [1799.9999996, "29 minutes 59.999999 seconds"],
    [60.000001, "1 minute 0.000001 seconds"],
    [5400.125, "1 hour 30 minutes 0.125 seconds"],
    [86400.000001, "1 day 0.000001 seconds"],
  ])("describes the exact %s-second cutoff as %s", (seconds, expected) => {
    expect(describeDuration(seconds, { exact: true })).toBe(expected)
  })
})

describe("cn", () => {
  it("joins class names and drops falsy values", () => {
    expect(cn("a", false, undefined, "b")).toBe("a b")
  })

  it("lets later tailwind classes win over earlier conflicting ones", () => {
    expect(cn("p-2", "p-4")).toBe("p-4")
  })
})

describe("formatHour", () => {
  it("formats midnight as 12 AM", () => {
    expect(formatHour("0")).toBe("12 AM")
    expect(formatHour("00")).toBe("12 AM")
  })

  it("formats noon as 12 PM", () => {
    expect(formatHour("12")).toBe("12 PM")
  })

  it("formats morning hours as AM", () => {
    expect(formatHour("1")).toBe("1 AM")
    expect(formatHour("11")).toBe("11 AM")
  })

  it("formats afternoon and evening hours as PM", () => {
    expect(formatHour("13")).toBe("1 PM")
    expect(formatHour("23")).toBe("11 PM")
  })

  it("handles zero-padded hour strings", () => {
    expect(formatHour("09")).toBe("9 AM")
  })
})

describe("formatDate", () => {
  it("formats an ISO date as a long en-US date", () => {
    expect(formatDate("2024-01-15")).toBe("Monday, January 15, 2024")
  })

  it("formats the last day of the year", () => {
    expect(formatDate("2025-12-31")).toBe("Wednesday, December 31, 2025")
  })

  it("formats a datetime string with a time component", () => {
    expect(formatDate("2025-01-15T00:00:00")).toBe("Wednesday, January 15, 2025")
  })
})

describe("formatCalendarDate", () => {
  it("preserves a date-only value in every runtime timezone", () => {
    expect(formatCalendarDate("2026-07-12")).toBe("7/12/2026")
  })
})

describe("formatStationTime", () => {
  it("formats timestamps in the weather station timezone", () => {
    expect(formatStationTime(new Date("2026-07-12T19:30:00Z"))).toBe("12:30 PM")
  })
})

describe("getRangePosition", () => {
  it("centers values when the range is constant", () => {
    expect(getRangePosition(72, 72, 72)).toBe(50)
  })

  it("calculates and clamps percentages", () => {
    expect(getRangePosition(15, 10, 20)).toBe(50)
    expect(getRangePosition(5, 10, 20)).toBe(0)
    expect(getRangePosition(25, 10, 20)).toBe(100)
  })
})

describe("getSunTimes", () => {
  it("returns sun times for Lake Arrowhead Village", () => {
    const sunTimes = getSunTimes(new Date(Date.UTC(2026, 5, 21)))

    expect(sunTimes.sunrise).toBeInstanceOf(Date)
    expect(sunTimes.sunset).toBeInstanceOf(Date)
    expect(sunTimes.sunrise.getTime()).toBeLessThan(sunTimes.sunset.getTime())
    expect(sunTimes.solarNoon.getTime()).toBeGreaterThan(sunTimes.sunrise.getTime())
    expect(sunTimes.solarNoon.getTime()).toBeLessThan(sunTimes.sunset.getTime())
  })
})
