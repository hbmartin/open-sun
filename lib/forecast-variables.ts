/** Wire field names shared by document diagnostics, without schema construction. */
export const FORECAST_HOURLY_VARIABLES = [
  "temp_f",
  "humidity_pct",
  "dew_point_f",
  "wind_speed_mph",
  "wind_gust_mph",
  "pressure_sea_inhg",
  "precip_in",
  "pop",
] as const

export const FORECAST_DAILY_VARIABLES = [
  "temp_max_f",
  "temp_min_f",
  "pop",
  "precip_sum_in",
] as const
