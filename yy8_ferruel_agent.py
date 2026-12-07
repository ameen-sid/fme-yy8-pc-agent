"""LAN PC agent for YY8 Line Ferruel Crimping CSV + OK/NG inspection images.

Watches <yy8_dir>/Furukawa/*.csv, filters records >= min_date (default 2026-12-01),
auto-calculates Shift (A/B/C) from TIME, matches Check-1 (_000_) and Check-2 (_001_)
images from Results _OK / Results_NG nested folders, and pushes batches over HTTP
using byte-offset tailing so 10,000+ row CSVs sync with minimal latency.
Uses only Python standard library modules.
"""

from __future__ import annotations

import argparse
import base64
import csv
import io
import json
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any

AGENT_STATE_VERSION = 2

RE_IMAGE_NAME = re.compile(
    r"^(OK|NG)_\d+_(\d{3})_(OK|NG)_([A-Za-z]{3}\d{6})_(\d{6})\.(?:jpe?g|png)$",
    re.IGNORECASE,
)


def load_config(config_path: Path) -> dict[str, Any]:
    with config_path.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def load_state(state_path: Path) -> dict[str, Any]:
    empty = {"version": AGENT_STATE_VERSION, "offsets": {}, "uploaded_images": []}
    if not state_path.exists():
        return empty
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or data.get("version") != AGENT_STATE_VERSION:
            return empty
        data.setdefault("offsets", {})
        data.setdefault("uploaded_images", [])
        return data
    except (OSError, ValueError):
        return empty


def save_state(state_path: Path, state: dict[str, Any]) -> None:
    # Keep uploaded_images bounded to last 50,000 entries
    if len(state.get("uploaded_images", [])) > 50000:
        state["uploaded_images"] = state["uploaded_images"][-50000:]
    state_path.write_text(json.dumps(state, indent=2), encoding="utf-8")


def parse_ddmmyyyy_to_iso(raw_date: str) -> str:
    s = raw_date.strip()
    m_ymd = re.match(r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})$", s)
    if m_ymd:
        return f"{m_ymd.group(1)}-{int(m_ymd.group(2)):02d}-{int(m_ymd.group(3)):02d}"
    m_dmy = re.match(r"^(\d{1,2})[-/](\d{1,2})[-/](\d{4})$", s)
    if m_dmy:
        return f"{m_dmy.group(3)}-{int(m_dmy.group(2)):02d}-{int(m_dmy.group(1)):02d}"
    return ""


def iso_to_folder_date(iso_date: str) -> str:
    """Convert YYYY-MM-DD -> MmmDDYYYY (e.g. 2026-12-07 -> Dec072026)."""
    try:
        dt = datetime.strptime(iso_date, "%Y-%m-%d")
        return dt.strftime("%b%d%Y")
    except ValueError:
        return ""


def compute_shift_from_time(time_str: str) -> str:
    parts = time_str.strip().split(":")
    try:
        hh = int(parts[0])
        mm = int(parts[1]) if len(parts) > 1 else 0
    except (ValueError, IndexError):
        return ""
    mins = hh * 60 + mm
    if 360 <= mins < 870:
        return "A"
    if 870 <= mins < 1380:
        return "B"
    return "C"


def time_to_seconds(time_str: str) -> int | None:
    parts = time_str.strip().split(":")
    try:
        hh = int(parts[0])
        mm = int(parts[1])
        ss = int(parts[2]) if len(parts) > 2 else 0
        return hh * 3600 + mm * 60 + ss
    except (ValueError, IndexError):
        return None


class ImageIndexCache:
    """Indexes OK/NG images per date folder with mtime invalidation."""

    def __init__(self, yy8_dir: Path) -> None:
        self.yy8_dir = yy8_dir
        self._cache: dict[tuple[str, str], tuple[int, list[dict[str, Any]]]] = {}

    def _find_result_dirs(self) -> dict[str, Path]:
        candidates = [self.yy8_dir, self.yy8_dir.parent]
        ok_dir = self.yy8_dir / "Results _OK"
        ng_dir = self.yy8_dir / "Results_NG"
        for base in candidates:
            for name in ("Results _OK", "Results_OK"):
                p = base / name
                if p.exists():
                    ok_dir = p
                    break
            else:
                continue
            break
        for base in candidates:
            p = base / "Results_NG"
            if p.exists():
                ng_dir = p
                break
        return {"OK": ok_dir, "NG": ng_dir}

    def _dir_sig(self, folder: Path) -> int:
        if not folder.exists():
            return -1
        latest = folder.stat().st_mtime_ns
        try:
            for sub in folder.rglob("*"):
                if sub.is_dir():
                    m = sub.stat().st_mtime_ns
                    if m > latest:
                        latest = m
        except OSError:
            pass
        return latest

    def _get_folder_entries(self, status: str, folder_date: str) -> list[dict[str, Any]]:
        dirs = self._find_result_dirs()
        root = dirs.get(status)
        if not root or not root.exists():
            return []
        date_dir = root / folder_date
        if not date_dir.exists():
            return []

        sig = self._dir_sig(date_dir)
        key = (status, folder_date)
        if key in self._cache and self._cache[key][0] == sig:
            return self._cache[key][1]

        entries: list[dict[str, Any]] = []
        for p in date_dir.rglob("*"):
            if not p.is_file():
                continue
            m = RE_IMAGE_NAME.match(p.name)
            if not m:
                continue
            cam = m.group(2)  # "000" or "001"
            hhmmss = m.group(5)
            sec = int(hhmmss[0:2]) * 3600 + int(hhmmss[2:4]) * 60 + int(hhmmss[4:6])
            entries.append({"cam": cam, "sec": sec, "path": p})

        entries.sort(key=lambda e: e["sec"])
        self._cache[key] = (sig, entries)
        return entries

    def find_match(self, status: str, folder_date: str, cam: str, target_sec: int | None) -> Path | None:
        if status not in ("OK", "NG") or not folder_date or target_sec is None:
            return None
        entries = self._get_folder_entries(status, folder_date)
        best_path: Path | None = None
        best_diff = 999999
        # Allow +-240s (4 min) to handle PLC vs camera PC clock offset
        max_window = 300 if status == "NG" else 240
        for e in entries:
            if e["cam"] != cam:
                continue
            abs_diff = abs(e["sec"] - target_sec)
            if abs_diff <= max_window and abs_diff < best_diff:
                best_diff = abs_diff
                best_path = e["path"]
        return best_path


def format_numeric_str(val: str) -> str:
    s = val.strip()
    if not s:
        return ""
    try:
        num = float(s)
    except ValueError:
        return s
    if num.is_integer():
        return str(int(num))
    formatted = f"{num:.4f}".rstrip("0").rstrip(".")
    if "." in formatted and len(formatted.split(".")[1]) == 1:
        formatted += "0"
    return formatted


def parse_csv_row(values: list[str], headers: list[str]) -> dict[str, str] | None:
    if not values or all(not v.strip() for v in values):
        return None
    row_map: dict[str, str] = {}
    row_lower: dict[str, str] = {}
    for idx, h in enumerate(headers):
        key = h.strip()
        val = values[idx].strip() if idx < len(values) else ""
        row_map[key] = val
        row_lower[key.lower()] = val

    def get_col(*names: str) -> str:
        for n in names:
            if n in row_map and row_map[n]:
                return row_map[n]
            nl = n.lower()
            if nl in row_lower and row_lower[nl]:
                return row_lower[nl]
        return ""

    raw_date = get_col("DATE", "Date")
    iso_date = parse_ddmmyyyy_to_iso(raw_date)
    if not iso_date:
        return None
    rec_time = get_col("TIME", "Time")
    if not rec_time:
        return None

    return {
        "recordDate": iso_date,
        "displayDate": raw_date,
        "recordTime": rec_time,
        "shift": compute_shift_from_time(rec_time),
        "partNumber": get_col("Part Number"),
        "lotNo": get_col("Lot No.", "Lot No"),
        "circuitNo": get_col("Circuit No.", "Circuit No"),
        "wireType": get_col("Wire Type"),
        "innerFerruel": get_col("Inner Ferruel", "Inner Ferrule"),
        "outerFerruel": get_col("Outer Ferruel", "Outer Ferrule"),
        "innerPresence": get_col("Inner Ferruel Presence", "Inner Ferrule Presence"),
        "outerPresence": get_col("Outer Ferruel Presence", "Outer Ferrule Presence"),
        "crimpHeightMin": format_numeric_str(get_col("Crimp Height Min.")),
        "crimpHeightMax": format_numeric_str(get_col("Crimp Height Max.")),
        "crimpHeightObserved": format_numeric_str(get_col("Crimp Height Observed")),
        "pullForceMin": format_numeric_str(get_col("Pull Force Min.")),
        "pullForceMax": format_numeric_str(get_col("Pull Force Max.")),
        "pullForceObserve": format_numeric_str(get_col("Pull Force Observe", "Pull Force Observed")),
        "visualCheck1": get_col("Crimping VIisual Check-1", "Crimping Visual Check-1"),
        "visualCheck2": get_col("Crimping VIisual Check-2", "Crimping Visual Check-2"),
        "remark": get_col("REMARK", "Remark"),
        "imageLabel": get_col("image", "Image"),
    }


def post_batch(server_url: str, records: list[dict[str, Any]], timeout: float) -> dict[str, Any] | None:
    body = json.dumps({"records": records}).encode("utf-8")
    req = urllib.request.Request(
        server_url,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if 200 <= resp.status < 300:
                return json.loads(resp.read().decode("utf-8", errors="replace"))
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        print(f"[WARN] Failed to send YY8 batch to {server_url}: {exc}", file=sys.stderr)
    return None


def attach_images_to_record(
    rec: dict[str, Any],
    img_cache: ImageIndexCache,
    uploaded_set: set[str],
) -> tuple[dict[str, Any], int]:
    """Attach Check-1 (_000_) and Check-2 (_001_) images if found; return (record, approx_bytes)."""
    folder_date = iso_to_folder_date(rec["recordDate"])
    target_sec = time_to_seconds(rec["recordTime"])
    approx_bytes = 512

    out = dict(rec)
    out["dateFolder"] = folder_date

    for cam, check_key, field_prefix in (
        ("000", "visualCheck1", "check1Image"),
        ("001", "visualCheck2", "check2Image"),
    ):
        status = out.get(check_key, "").upper()
        if status not in ("OK", "NG"):
            continue
        match_path = img_cache.find_match(status, folder_date, cam, target_sec)
        if not match_path:
            continue
        rel_key = f"{folder_date}/{match_path.name}"
        if rel_key in uploaded_set:
            out[f"{field_prefix}Path"] = rel_key
        else:
            try:
                raw_bytes = match_path.read_bytes()
                b64 = base64.b64encode(raw_bytes).decode("ascii")
                out[field_prefix] = {"filename": match_path.name, "dataBase64": b64}
                approx_bytes += len(b64)
            except OSError:
                pass
    return out, approx_bytes


def discover_csv_files(yy8_dir: Path) -> list[Path]:
    """Find CSV files under <yy8_dir>/Furukawa or anywhere under <yy8_dir>."""
    if not yy8_dir.exists():
        return []
    furukawa_dir = yy8_dir / "Furukawa"
    csv_files = sorted(furukawa_dir.glob("*.csv")) if furukawa_dir.exists() else []
    if not csv_files:
        csv_files = sorted(yy8_dir.rglob("*.csv"))
    return csv_files


def sync_once(
    cfg: dict[str, Any],
    state: dict[str, Any],
    img_cache: ImageIndexCache,
    dry_run: bool = False,
    warn_state: dict[str, bool] | None = None,
) -> tuple[int, int]:
    yy8_dir = Path(cfg["yy8_dir"])
    furukawa_dir = yy8_dir / "Furukawa"
    if not yy8_dir.exists():
        if warn_state is None or not warn_state.get("missing_dir"):
            print(f"[WARN] Folder not found (yy8_dir): {yy8_dir}", file=sys.stderr, flush=True)
            if warn_state is not None:
                warn_state["missing_dir"] = True
        return 0, 0
    if warn_state is not None:
        warn_state["missing_dir"] = False

    csv_files = discover_csv_files(yy8_dir)
    if not csv_files:
        if warn_state is None or not warn_state.get("no_csv"):
            print(f"[WARN] No CSV files found under: {furukawa_dir} (or {yy8_dir})", file=sys.stderr, flush=True)
            if warn_state is not None:
                warn_state["no_csv"] = True
        return 0, 0
    if warn_state is not None:
        warn_state["no_csv"] = False

    min_date = str(cfg.get("min_date", "2026-12-01"))
    batch_size = int(cfg.get("batch_size", 100))
    max_payload_bytes = int(cfg.get("max_payload_bytes", 1500000))
    timeout_sec = float(cfg.get("request_timeout_sec", 15.0))
    server_url = cfg["server_url"]

    offsets: dict[str, dict[str, Any]] = state["offsets"]
    uploaded_list: list[str] = state["uploaded_images"]
    uploaded_set = set(uploaded_list)

    total_sent = 0
    total_skipped_old = 0

    for csv_path in csv_files:
        key = str(csv_path)
        try:
            file_size = csv_path.stat().st_size
        except OSError:
            continue

        file_state = offsets.get(key, {"offset": 0, "headers": None})
        prev_offset = int(file_state.get("offset", 0))
        headers: list[str] | None = file_state.get("headers")

        if file_size < prev_offset:
            prev_offset = 0
            headers = None
        if file_size == prev_offset:
            continue

        print(f"[YY8] Reading {csv_path.name} (offset {prev_offset} -> {file_size} bytes)...", flush=True)

        with csv_path.open("rb") as fh:
            fh.seek(prev_offset)
            raw_chunk = fh.read()
            last_nl = raw_chunk.rfind(b"\n")
            if last_nl == -1:
                # If file has data without trailing newline on single chunk, still process it if >0 bytes
                if not raw_chunk.strip():
                    continue
                complete_bytes = raw_chunk
                new_offset = prev_offset + len(raw_chunk)
            else:
                complete_bytes = raw_chunk[: last_nl + 1]
                new_offset = prev_offset + last_nl + 1

        text = complete_bytes.decode("utf-8", errors="replace").lstrip("\ufeff")
        reader = csv.reader(io.StringIO(text))

        if headers is None:
            for row in reader:
                if not row:
                    continue
                cols = [c.strip() for c in row]
                cols_lower = {c.lower() for c in cols if c}
                if "date" in cols_lower and "time" in cols_lower:
                    headers = cols
                    break
            if not headers:
                continue

        pending_batch: list[dict[str, Any]] = []
        pending_bytes = 0
        pending_img_keys: list[str] = []

        def flush_batch() -> bool:
            nonlocal pending_batch, pending_bytes, pending_img_keys, total_sent
            if not pending_batch:
                return True
            if dry_run:
                total_sent += len(pending_batch)
            else:
                res = post_batch(server_url, pending_batch, timeout_sec)
                if not res or not res.get("ok"):
                    return False
                total_sent += int(res.get("upserted", len(pending_batch)))
                for ik in pending_img_keys:
                    if ik not in uploaded_set:
                        uploaded_set.add(ik)
                        uploaded_list.append(ik)
            pending_batch = []
            pending_bytes = 0
            pending_img_keys = []
            return True

        sync_ok = True
        unparsed_count = 0
        sample_unparsed: list[str] | None = None
        for values in reader:
            parsed = parse_csv_row(values, headers)
            if not parsed:
                if values and any(v.strip() for v in values):
                    unparsed_count += 1
                    if sample_unparsed is None:
                        sample_unparsed = values[:5]
                continue
            if parsed["recordDate"] < min_date:
                total_skipped_old += 1
                continue
            parsed["sourceFile"] = csv_path.name
            enriched, approx_bytes = attach_images_to_record(parsed, img_cache, uploaded_set)

            if pending_batch and (
                len(pending_batch) >= batch_size or (pending_bytes + approx_bytes) > max_payload_bytes
            ):
                if not flush_batch():
                    sync_ok = False
                    break

            pending_batch.append(enriched)
            pending_bytes += approx_bytes
            for fk in ("check1Image", "check2Image"):
                if fk in enriched:
                    pending_img_keys.append(f"{enriched['dateFolder']}/{enriched[fk]['filename']}")

        if sync_ok:
            sync_ok = flush_batch()

        if unparsed_count > 0:
            print(f"[WARN] {csv_path.name}: skipped {unparsed_count} unparsed row(s), sample={sample_unparsed}", file=sys.stderr, flush=True)

        if sync_ok:
            offsets[key] = {"offset": new_offset, "headers": headers}

    return total_sent, total_skipped_old


def main() -> int:
    parser = argparse.ArgumentParser(description="YY8 Line Ferruel Crimping CSV & Image sync agent")
    parser.add_argument("--config", default=str(Path(__file__).with_name("config.json")), help="Path to config.json")
    parser.add_argument("--once", action="store_true", help="Run one sync pass and exit")
    parser.add_argument("--dry-run", action="store_true", help="Parse and match without HTTP POST or saving state")
    parser.add_argument("--reset", action="store_true", help="Reset saved offsets/state and re-sync from byte 0")
    args = parser.parse_args()

    cfg = load_config(Path(args.config))
    yy8_dir = Path(cfg["yy8_dir"])
    state_path = Path(cfg.get("state_file") or "yy8_agent_state.json")
    if not state_path.is_absolute():
        state_path = Path(args.config).resolve().parent / state_path

    if args.reset or args.dry_run or cfg.get("reset_on_start"):
        state = {"version": AGENT_STATE_VERSION, "offsets": {}, "uploaded_images": []}
    else:
        state = load_state(state_path)
    img_cache = ImageIndexCache(yy8_dir)
    poll_sec = float(cfg.get("poll_interval_sec", 2.0))

    print(f"[YY8] Watching: {yy8_dir} (min_date={cfg.get('min_date', '2026-12-01')}) -> {cfg['server_url']}", flush=True)
    initial_csvs = discover_csv_files(yy8_dir)
    if initial_csvs:
        print(f"[YY8] Found {len(initial_csvs)} CSV file(s): {', '.join(p.name for p in initial_csvs)}", flush=True)

    first_pass = True
    warn_state: dict[str, bool] = {}
    while True:
        sent, skipped = sync_once(cfg, state, img_cache, dry_run=args.dry_run, warn_state=warn_state)
        if sent > 0 or skipped > 0:
            if not args.dry_run:
                save_state(state_path, state)
            print(f"[YY8] Synced={sent}, Skipped(<min_date)={skipped}", flush=True)
        elif first_pass and initial_csvs:
            print("[YY8] Up to date (0 new rows).", flush=True)
        first_pass = False
        if args.once or args.dry_run:
            break
        time.sleep(poll_sec)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
