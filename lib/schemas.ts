import { z } from "zod"
import { OffsetDateTimeSchema } from "@/lib/timestamp-schema"

export const CurrentWeatherApiResponseSchema = z.object({
  data: z.object({
    inTemp: z.number().nullable(),
    inHumi: z.number().nullable(),
    AbsPress: z.number().nullable(),
    RelPress: z.number().nullable(),
    outTemp: z.number(),
    outHumi: z.number(),
    windir: z.number(),
    avgwind: z.number(),
    gustspeed: z.number(),
    dailygust: z.number(),
    solarrad: z.number(),
    // Raw UV; receiver firmware 4.6.2 stopped reporting it. The page shows uvi.
    uv: z.number().nullable(),
    uvi: z.number(),
    pm25: z.number().nullable(),
    rainofhourly: z.number(),
    eventrain: z.number(),
    rain_total_in: z.number().nonnegative().nullable().optional(),
  }),
  metadata: z
    .object({
      // oxlint-disable-next-line unicorn/prefer-top-level-await, unicorn/no-useless-undefined -- Zod's synchronous catch requires an explicit fallback.
      observed_at: OffsetDateTimeSchema.optional().catch(undefined),
    })
    .optional(),
})

export const HourlyApiResponseSchema = z.object({
  data: z.record(
    z.string(),
    z.array(
      z
        .object({
          date: z.string(),
          hour: z.string(),
          min_outTemp: z.number(),
          avg_outTemp: z.number(),
          max_outTemp: z.number(),
          min_outHumi: z.number(),
          avg_outHumi: z.number(),
          max_outHumi: z.number(),
          max_gustspeed: z.number(),
          min_avgwind: z.number(),
          max_avgwind: z.number(),
          avg_avgwind: z.number(),
          avg_rainofhourly: z.number(),
          rain_total_in: z.number().nonnegative().nullable().optional(),
          avg_uvi: z.number(),
          avg_solarrad: z.number(),
          min_uvi: z.number(),
          max_uvi: z.number(),
          min_solarrad: z.number(),
          max_solarrad: z.number(),
        })
        .nullable(),
    ),
  ),
})

export const DailyApiResponseSchema = z.object({
  data: z.array(
    z.object({
      date: z.string(),
      min_outTemp: z.number(),
      avg_outTemp: z.number(),
      max_outTemp: z.number(),
      min_outHumi: z.number(),
      avg_outHumi: z.number(),
      max_outHumi: z.number(),
      max_gustspeed: z.number(),
      min_avgwind: z.number(),
      max_avgwind: z.number(),
      avg_avgwind: z.number(),
      avg_rainofhourly: z.number(),
      rain_total_in: z.number().nonnegative().nullable().optional(),
      avg_uvi: z.number(),
      avg_solarrad: z.number(),
      min_uvi: z.number(),
      max_uvi: z.number(),
      min_solarrad: z.number(),
      max_solarrad: z.number(),
    }),
  ),
})
