# Forecast snapshots

Twice-daily archive of the forecasts and observations the Hat Weather app
("Hat Island Conditions") reads, kept so that a year from now we can score how
accurate each forecast was at 1-, 3- and 5-day lead times.

Written by `scripts/snapshot_forecasts.py` from the GitHub Actions workflow
`.github/workflows/daily-forecast-snapshot.yml` (runs at 14:00 and 02:00 UTC,
i.e. 6 AM and 6 PM Pacific standard time, plus manual runs). Plain Python,
standard library only; no AI and no API keys.

## Layout

```
snapshots/
  index.jsonl                 one line per run
  2026-12/
    2026-12-28-2223Z.json.gz  one snapshot, named by UTC capture time
  2027-01/
    ...
```

Each `.json.gz` is compact JSON, gzip level 9:

| Field | Meaning |
|---|---|
| `schema_version` | `1` |
| `captured_at_utc` | when the run started, UTC |
| `captured_at_pacific` | same moment in America/Los_Angeles time |
| `summary` | `{"total": 13, "ok": N, "failed": [names]}` |
| `sources` | one entry per source: `ok`, `status` (HTTP code or null), `url`, `fetched_at_utc`, and `data` (or `error` when `ok` is false) |

Sources (keys match `SourceID` in the app):

| Key | What | Stored as |
|---|---|---|
| `openMeteoNBM` | Open-Meteo NBM island forecast, yesterday + 8 days | JSON |
| `crossingWind` | Open-Meteo NBM over-water wind mid-crossing | JSON |
| `convergenceWinds` | Open-Meteo NBM at West Point and Smith Island, 3 days | JSON list |
| `metNo` | MET Norway locationforecast (thick low/mid cloud) | JSON |
| `nwsHourly` | NWS hourly forecast, SEW 129,87 | JSON |
| `nwsGridpoint` | NWS raw gridpoint, SEW 129,87 | JSON |
| `nwsAlerts` | NWS active alerts at the island point | JSON |
| `nwsAlertsMarine` | NWS active alerts, marine zone PZZ135 | JSON |
| `nwsAlertsCounty` | NWS active alerts, Island County WAC029 | JSON |
| `forecastDiscussion` | Latest NWS Seattle Area Forecast Discussion (product) | JSON |
| `metar` | Paine Field (KPAE) airport reports, last 14 h | JSON list |
| `ndbcWestPoint` | NDBC WPOW1 buoy, 2 header lines + newest 48 rows | text |
| `ndbcPortTownsend` | NDBC PTWW1 buoy, 2 header lines + newest 48 rows | text |

A source that fails (after one retry on a network error, 429 or 5xx) is stored
as `{"ok": false, "error": "..."}`; the rest of the snapshot is still saved.
The run fails only if every source fails.

`index.jsonl` line: `{"captured_at_utc", "file", "bytes", "ok", "total", "failed"}`.

## Loading for a meta-analysis

```python
import gzip, json
from pathlib import Path

def load(path):
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        return json.load(fh)

# Every run, in order, from the index:
runs = [json.loads(line) for line in Path("snapshots/index.jsonl").read_text().splitlines() if line]
for run in runs:
    snap = load(run["file"])
    om = snap["sources"]["openMeteoNBM"]
    if om["ok"]:
        times = om["data"]["hourly"]["time"]          # UTC hours
        wind = om["data"]["hourly"]["wind_speed_10m"]  # mph
        # compare with later snapshots' observations (metar / ndbc*) to score lead time
```

All files together:

```python
import glob, gzip, json
snaps = [json.load(gzip.open(p, "rt")) for p in sorted(glob.glob("snapshots/*/*.json.gz"))]
```
