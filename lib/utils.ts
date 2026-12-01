import type { TimesData } from "./suncalc"
import { type ClassValue, clsx } from "clsx"
import { twMerge } from "tailwind-merge"
import { PUBLIC_LOCATION } from "@/lib/public-location"
import { getTimes } from "@/lib/suncalc"

export const STATION_TIME_ZONE = "America/Los_Angeles"

const calendarDateFormatter = new Intl.DateTimeFormat("en-US", {
  timeZone: "UTC",
})

// en-CA yields ISO ordering (2026-08-05), which is what the forecast's
// date_local uses and what sorts correctly as a string.
const stationDayFormatter = new Intl.DateTimeFormat("en-CA", {
  timeZone: STATION_TIME_ZONE,
  year: "numeric",
  month: "2-digit",
  day: "2-digit",
})

// hourCycle h23 rather than hour12:false: the latter renders midnight as "24"
// under some ICU builds, which would bucket it into the wrong day.
const stationHourFormatter = new Intl.DateTimeFormat("en-US", {
  timeZone: STATION_TIME_ZONE,
  hour: "2-digit",
  hourCycle: "h23",
})

const stationTimeFormatter = new Intl.DateTimeFormat("en-US", {
  hour: "numeric",
  minute: "2-digit",
  hour12: true,
  timeZone: STATION_TIME_ZONE,
})

// timeZoneName "short" prints PST or PDT as the date itself falls, so the line
// names the offset without anything here tracking the switch.
const stationDateTimeFormatter = new Intl.DateTimeFormat("en-US", {
  timeZone: STATION_TIME_ZONE,
  month: "short",
  day: "numeric",
  year: "numeric",
  hour: "numeric",
  minute: "2-digit",
  hour12: true,
  timeZoneName: "short",
})

const stationDateFormatter = new Intl.DateTimeFormat("en-US", {
  timeZone: STATION_TIME_ZONE,
  month: "short",
  day: "numeric",
  year: "numeric",
})

export function cn(...inputs: ClassValue[]) {
  return twMerge(clsx(inputs))
}

export function formatHour(hour: string) {
  const hourNumber = Number.parseInt(hour, 10)
  if (hourNumber === 0) return "12 AM"
  if (hourNumber === 12) return "12 PM"
  if (hourNumber > 12) return `${hourNumber - 12} PM`
  return `${hourNumber} AM`
}

export function formatDate(dateString: string): string {
  const date = new Date(dateString)
  return date.toLocaleDateString("en-US", {
    weekday: "long",
    year: "numeric",
    month: "long",
    day: "numeric",
    timeZone: "UTC",
  })
}

export function formatCalendarDate(dateString: string): string {
  const calendarDate = dateString.slice(0, 10)
  return calendarDateFormatter.format(new Date(`${calendarDate}T00:00:00Z`))
}

export function formatStationTime(date: Date): string {
  return stationTimeFormatter.format(date)
}

/** "Aug 5, 2026, 8:36 AM PDT" -- an absolute stamp in the station's zone. */
export function formatStationDateTime(date: Date): string {
  return stationDateTimeFormatter.format(date)
}

export function formatStationDate(date: Date): string {
  return stationDateFormatter.format(date)
}

export function getRangePosition(value: number, minimum: number, maximum: number): number {
  if (maximum <= minimum) {
    return 50
  }

  const position = ((value - minimum) / (maximum - minimum)) * 100
  return Math.min(100, Math.max(0, position))
}

export function getStationDate(date: Date): string {
  return stationDayFormatter.format(date)
}

export function getStationHour(date: Date): string {
  return stationHourFormatter.format(date)
}

/** "34m ago" / "5h ago" / "2d ago", for provenance lines. */
export function describeAge(ageHours: number): string {
  if (ageHours < 1) {
    return `${Math.max(1, Math.round(ageHours * 60))}m ago`
  }
  if (ageHours < 24) {
    return `${Math.round(ageHours)}h ago`
  }
  return `${Math.round(ageHours / 24)}d ago`
}

/** Truncate the number's decimal representation to microseconds, then split exactly. */
function describeExactDuration(seconds: number): string {
  const [coefficient, exponent = "0"] = seconds.toString().split("e")
  const [whole, fraction = ""] = coefficient.split(".")
  const digits = BigInt(whole + fraction)
  const power = Number(exponent) - fraction.length + 6
  let remaining = power >= 0 ? digits * 10n ** BigInt(power) : digits / 10n ** BigInt(-power)
  const parts: string[] = []
  for (const [divisor, unit] of [
    [86_400_000_000n, "day"],
    [3_600_000_000n, "hour"],
    [60_000_000n, "minute"],
  ] as const) {
    const count = remaining / divisor
    if (count > 0n) parts.push(`${count} ${unit}${count === 1n ? "" : "s"}`)
    remaining %= divisor
  }
  if (remaining > 0n) {
    const fractionalSeconds = (remaining % 1_000_000n)
      .toString()
      .padStart(6, "0")
      .replace(/0+$/u, "")
    const value = `${remaining / 1_000_000n}${fractionalSeconds ? `.${fractionalSeconds}` : ""}`
    parts.push(`${value} second${remaining === 1_000_000n ? "" : "s"}`)
  }
  return parts.length > 0 ? parts.join(" ") : "0 seconds"
}

/** An elapsed duration, without an "ago" suffix or rounding across a health cutoff. */
export function describeDuration(seconds: number, { exact = false } = {}): string {
  if (!Number.isFinite(seconds) || seconds < 0) seconds = 0
  if (exact) return describeExactDuration(seconds)
  if (seconds > 0 && seconds < 1) return "less than 1 second"
  let remaining = Math.floor(seconds)
  const parts: string[] = []
  for (const [divisor, unit] of [
    [86_400, "day"],
    [3600, "hour"],
    [60, "minute"],
  ] as const) {
    const count = Math.floor(remaining / divisor)
    if (count > 0) parts.push(`${count} ${unit}${count === 1 ? "" : "s"}`)
    remaining -= count * divisor
  }
  if (remaining > 0) parts.push(`${remaining} second${remaining === 1 ? "" : "s"}`)
  return parts.length > 0 ? parts.join(" ") : "0 seconds"
}

export function formatMetricValue(value: number, precision: number): string {
  // toFixed(0) renders small negatives as "-0"; rounding sidesteps that.
  if (precision === 0) {
    return String(Math.round(value))
  }
  return value.toFixed(precision)
}

export function getSunTimes(date: Date): TimesData {
  return getTimes(date, PUBLIC_LOCATION.latitude, PUBLIC_LOCATION.longitude)
}

/**
 * Sun times for a station-local calendar date such as "2026-08-05".
 *
 * new Date("2026-08-05") is UTC midnight, which is still the afternoon of the
 * 4th at the station, so getTimes would pick the previous day's solar noon.
 * Anchoring at midday UTC keeps the nearest solar noon on the intended date for
 * any offset within +/-12 hours.
 */
export function getStationSunTimes(dateString: string): TimesData {
  return getSunTimes(new Date(`${dateString}T12:00:00Z`))
}
