#!/usr/bin/env python3
"""Hat Weather forecast snapshot logger.

Fetches the 13 live sources the Hat Weather app uses (see SourceID.swift in
seanholt111/HatIslandConditions) and stores one gzipped JSON snapshot per run:

    snapshots/YYYY-MM/YYYY-MM-DD-HHMMZ.json.gz
    snapshots/index.jsonl   (one line per run)

Python 3 standard library only. No AI, no API keys.

Usage:
    python3 scripts/snapshot_forecasts.py              # write into <repo>/snapshots
    python3 scripts/snapshot_forecasts.py --dry-run    # write into a temp dir, print summary
    python3 scripts/snapshot_forecasts.py --out DIR    # write into DIR/snapshots

Exit code: 0 if at least one source succeeded, 1 only if every source failed.
"""

import argparse
import datetime as dt
import gzip
import json
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from zoneinfo import ZoneInfo

SCHEMA_VERSION = 1
USER_AGENT = "HatWeatherArchive/1.0 (GitHubActions; Hat Island forecast archive)"
TIMEOUT_S = 30
RETRY_PAUSE_S = 2
NDBC_DATA_LINES = 48
PACIFIC = ZoneInfo("America/Los_Angeles")

LAT, LON = "48.012", "-122.322"

OPEN_METEO_NBM_URL = (
    "https://api.open-meteo.com/v1/forecast?latitude=48.012&longitude=-122.322"
    "&elevation=0&models=ncep_nbm_conus&hourly=cloud_cover,precipitation_probability,"
    "precipitation,temperature_2m,wind_speed_10m,wind_direction_10m,wind_gusts_10m"
    "&wind_speed_unit=mph&temperature_unit=fahrenheit&precipitation_unit=inch"
    "&timezone=GMT&past_days=1&forecast_days=8"
)
CROSSING_WIND_URL = (
    "https://api.open-meteo.com/v1/forecast?latitude=47.997&longitude=-122.275"
    "&elevation=0&cell_selection=sea&models=ncep_nbm_conus"
    "&hourly=wind_speed_10m,wind_direction_10m,wind_gusts_10m"
    "&wind_speed_unit=mph&timezone=GMT&past_days=1&forecast_days=8"
)
CONVERGENCE_WINDS_URL = (
    "https://api.open-meteo.com/v1/forecast?latitude=47.662,48.318"
    "&longitude=-122.436,-122.843&models=ncep_nbm_conus"
    "&hourly=wind_speed_10m,wind_direction_10m"
    "&wind_speed_unit=mph&timezone=GMT&forecast_days=3"
)

JSON_ACCEPT = "application/json"
NWS_ACCEPT = "application/geo+json"


def iso_utc(t):
    return t.astimezone(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


class FetchError(Exception):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


def _once(url, accept):
    req = urllib.request.Request(url, headers={
        "User-Agent": USER_AGENT,
        "Accept": accept,
        "Accept-Encoding": "gzip",
    })
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_S) as resp:
            body = resp.read()
            if (resp.headers.get("Content-Encoding") or "").lower() == "gzip":
                body = gzip.decompress(body)
            return resp.status, body
    except urllib.error.HTTPError as e:
        raise FetchError(f"HTTP {e.code} {e.reason}", status=e.code) from e
    except urllib.error.URLError as e:
        raise FetchError(f"network error: {e.reason}") from e
    except (TimeoutError, OSError) as e:
        raise FetchError(f"network error: {e}") from e


def _retryable(err):
    if err.status is None:
        return True  # network / timeout
    return err.status >= 500 or err.status == 429


def fetch(url, accept):
    """GET url; retry once after a short pause on network errors, 429 or 5xx.
    Returns (status, body_bytes). Raises FetchError."""
    try:
        return _once(url, accept)
    except FetchError as first:
        if not _retryable(first):
            raise
        time.sleep(RETRY_PAUSE_S)
        try:
            return _once(url, accept)
        except FetchError as second:
            raise FetchError(f"{second} (after retry; first: {first})", status=second.status) from second


def parse_json(body):
    return json.loads(body.decode("utf-8"))


def trim_ndbc(text):
    """Keep the 2 header lines plus the newest NDBC_DATA_LINES data lines.
    NDBC realtime2 files list newest observations first."""
    lines = text.splitlines()
    headers = [ln for ln in lines if ln.startswith("#")][:2]
    data = [ln for ln in lines if ln.strip() and not ln.startswith("#")]
    return "\n".join(headers + data[:NDBC_DATA_LINES]) + "\n"


# --- per-source fetchers: return (status, url_recorded, data) or raise FetchError ---

def fetch_json(url, accept=JSON_ACCEPT):
    status, body = fetch(url, accept)
    try:
        return status, url, parse_json(body)
    except (ValueError, UnicodeDecodeError) as e:
        raise FetchError(f"response is not valid JSON: {e}", status=status) from e


def fetch_ndbc(url):
    status, body = fetch(url, "text/plain")
    text = body.decode("utf-8", errors="replace")
    if not text.lstrip().startswith("#"):
        raise FetchError("unexpected NDBC response (no header lines)", status=status)
    return status, url, trim_ndbc(text)


def fetch_discussion():
    list_url = "https://api.weather.gov/products/types/AFD/locations/SEW"
    status, body = fetch(list_url, "application/ld+json")
    try:
        listing = parse_json(body)
        product_url = listing["@graph"][0]["@id"]
    except (ValueError, KeyError, IndexError, TypeError, UnicodeDecodeError) as e:
        raise FetchError(f"discussion list did not name a product: {e}", status=status) from e
    status, _, product = fetch_json(product_url, NWS_ACCEPT)
    return status, product_url, product


SOURCES = [
    ("openMeteoNBM", lambda: fetch_json(OPEN_METEO_NBM_URL)),
    ("crossingWind", lambda: fetch_json(CROSSING_WIND_URL)),
    ("convergenceWinds", lambda: fetch_json(CONVERGENCE_WINDS_URL)),
    ("metNo", lambda: fetch_json(
        f"https://api.met.no/weatherapi/locationforecast/2.0/complete?lat={LAT}&lon={LON}")),
    ("nwsHourly", lambda: fetch_json(
        "https://api.weather.gov/gridpoints/SEW/129,87/forecast/hourly", NWS_ACCEPT)),
    ("nwsGridpoint", lambda: fetch_json(
        "https://api.weather.gov/gridpoints/SEW/129,87", NWS_ACCEPT)),
    ("nwsAlerts", lambda: fetch_json(
        f"https://api.weather.gov/alerts/active?point={LAT},{LON}", NWS_ACCEPT)),
    ("nwsAlertsMarine", lambda: fetch_json(
        "https://api.weather.gov/alerts/active?zone=PZZ135", NWS_ACCEPT)),
    ("nwsAlertsCounty", lambda: fetch_json(
        "https://api.weather.gov/alerts/active?zone=WAC029", NWS_ACCEPT)),
    ("forecastDiscussion", fetch_discussion),
    ("metar", lambda: fetch_json(
        "https://aviationweather.gov/api/data/metar?ids=KPAE&format=json&hours=14")),
    ("ndbcWestPoint", lambda: fetch_ndbc("https://www.ndbc.noaa.gov/data/realtime2/WPOW1.txt")),
    ("ndbcPortTownsend", lambda: fetch_ndbc("https://www.ndbc.noaa.gov/data/realtime2/PTWW1.txt")),
]

SOURCE_URLS = {
    "openMeteoNBM": OPEN_METEO_NBM_URL,
    "crossingWind": CROSSING_WIND_URL,
    "convergenceWinds": CONVERGENCE_WINDS_URL,
    "metNo": f"https://api.met.no/weatherapi/locationforecast/2.0/complete?lat={LAT}&lon={LON}",
    "nwsHourly": "https://api.weather.gov/gridpoints/SEW/129,87/forecast/hourly",
    "nwsGridpoint": "https://api.weather.gov/gridpoints/SEW/129,87",
    "nwsAlerts": f"https://api.weather.gov/alerts/active?point={LAT},{LON}",
    "nwsAlertsMarine": "https://api.weather.gov/alerts/active?zone=PZZ135",
    "nwsAlertsCounty": "https://api.weather.gov/alerts/active?zone=WAC029",
    "forecastDiscussion": "https://api.weather.gov/products/types/AFD/locations/SEW",
    "metar": "https://aviationweather.gov/api/data/metar?ids=KPAE&format=json&hours=14",
    "ndbcWestPoint": "https://www.ndbc.noaa.gov/data/realtime2/WPOW1.txt",
    "ndbcPortTownsend": "https://www.ndbc.noaa.gov/data/realtime2/PTWW1.txt",
}


def capture_all():
    results = {}
    for name, fn in SOURCES:
        fetched_at = iso_utc(dt.datetime.now(dt.timezone.utc))
        try:
            status, url, data = fn()
            results[name] = {"ok": True, "status": status, "url": url,
                             "fetched_at_utc": fetched_at, "data": data}
            print(f"  ok    {name} (HTTP {status})")
        except FetchError as e:
            results[name] = {"ok": False, "status": e.status, "url": SOURCE_URLS[name],
                             "fetched_at_utc": fetched_at, "error": str(e)}
            print(f"  FAIL  {name}: {e}")
        except Exception as e:  # never let one source abort the snapshot
            results[name] = {"ok": False, "status": None, "url": SOURCE_URLS[name],
                             "fetched_at_utc": fetched_at,
                             "error": f"{type(e).__name__}: {e}"}
            print(f"  FAIL  {name}: {type(e).__name__}: {e}")
    return results


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dry-run", action="store_true",
                    help="write to a temporary directory instead of the repository")
    ap.add_argument("--out", help="repository root to write snapshots/ into (default: this repo)")
    args = ap.parse_args()

    if args.dry_run:
        root = Path(tempfile.mkdtemp(prefix="hat-snapshot-dryrun-"))
    elif args.out:
        root = Path(args.out)
    else:
        root = Path(__file__).resolve().parent.parent

    started = dt.datetime.now(dt.timezone.utc)
    print(f"Snapshot started {iso_utc(started)}")
    sources = capture_all()

    total = len(SOURCES)
    failed = [n for n, r in sources.items() if not r["ok"]]
    ok = total - len(failed)

    snapshot = {
        "schema_version": SCHEMA_VERSION,
        "captured_at_utc": iso_utc(started),
        "captured_at_pacific": started.astimezone(PACIFIC).replace(microsecond=0).isoformat(),
        "summary": {"total": total, "ok": ok, "failed": failed},
        "sources": sources,
    }

    u = started.astimezone(dt.timezone.utc)
    rel = Path("snapshots") / u.strftime("%Y-%m") / (u.strftime("%Y-%m-%d-%H%MZ") + ".json.gz")
    out_path = root / rel
    out_path.parent.mkdir(parents=True, exist_ok=True)

    raw = json.dumps(snapshot, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    # mtime=0 so identical content gives identical bytes.
    with open(out_path, "wb") as fh:
        with gzip.GzipFile(filename="", mode="wb", fileobj=fh, compresslevel=9, mtime=0) as gz:
            gz.write(raw)
    size = out_path.stat().st_size

    index_line = {"captured_at_utc": snapshot["captured_at_utc"], "file": rel.as_posix(),
                  "bytes": size, "ok": ok, "total": total, "failed": failed}
    with open(root / "snapshots" / "index.jsonl", "a", encoding="utf-8") as fh:
        fh.write(json.dumps(index_line, separators=(",", ":")) + "\n")

    print(f"Wrote {out_path} ({size} bytes compressed, {len(raw)} bytes JSON)")
    print(f"Sources ok: {ok}/{total}" + (f"; failed: {', '.join(failed)}" if failed else ""))
    if args.dry_run:
        print(f"Dry run: output left in {root} (repository untouched)")

    # GitHub Actions outputs, if running there.
    import os
    gh_out = os.environ.get("GITHUB_OUTPUT")
    if gh_out:
        with open(gh_out, "a", encoding="utf-8") as fh:
            fh.write(f"ok={ok}\ntotal={total}\ncaptured_at_utc={snapshot['captured_at_utc']}\n")
            fh.write(f"file={rel.as_posix()}\n")

    return 0 if ok > 0 else 1


if __name__ == "__main__":
    sys.exit(main())
