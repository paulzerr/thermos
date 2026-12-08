# Maastricht outside-temperature backfill

1,094 measured temperatures from **1 December 2026 00:10 UTC through
8 December 2026 14:20 UTC**, at ten-minute intervals, without missing intervals.
Station: **Maastricht Airport**, WIGOS `0-20000-0-06380`, equivalent to the
Maastricht station in the current Buienradar feed.

Source: [KNMI Data Explorer](https://dataverkenner.knmi.nl/en/measurements/chartbuilder),
series `aws_tg_10min`: mean air temperature in the final minute of each
ten-minute interval. These are provisional, unvalidated station measurements.
[KNMI dataset documentation](https://dataplatform.knmi.nl/dataset/docs/10-minute-in-situ-meteorological-observations-1-0).
The source's observation timestamps are UTC. No model or forecast data is used.

- `request.json`: exact read-only public chart request, including date range.
- `response.rsc`: untouched response from that request.
- `observations.json`: normalized response with computer retrieval time.
- `verification.json`: archive checksums, database checks and matching hashes
  for all sensor tables before and after the import.

`python backfill_outside.py` imports the saved archive into the configured
database and redraws the plot, without contacting weather services or Bluetooth.
Existing original reports are retained and repeated imports are deduplicated.
Repeated values use the fastest sensor interval (currently 48 seconds), refer
to the original observation, and expire after ten minutes or at the next report.
Missing reports remain gaps. A missing temperature is skipped, never treated as
zero. The source response flags all observations as not yet quality checked.

The public website's request format may change with a site deployment; it is
archived for provenance and is not used as a recurring API dependency. Regular
sensor runs continue fetching the latest Buienradar report as before. This
backfill does not add a recurring historical download.

Before writing, the importer captures the complete existing SQLite database;
the exact executed SQL and import summary are retained in the local run folder.
The backfill updates the local SQLite database and seven-day PNG. The running
database is kept on disk and excluded from Git; source deployments never replace it.
Validation: 34 tests pass, SQLite integrity check passes, foreign keys pass,
and sensor history, live observations, downloads and raw packets match the
before snapshot exactly.
