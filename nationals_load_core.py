from __future__ import annotations

import io
import json
import math
import os
import re
import time
import uuid
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Iterable

import numpy as np
import pandas as pd
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry


BASE_URL = "https://statsportsproseries.com"
API_VERSION = "7"
DEFAULT_GOOGLE_SHEET_ID = "14QiOmsTwpiKRE5HsfPpc4tGK8WdXV4XbinGXaeKBUMs"
DEFAULT_SERVICE_ACCOUNT_FILE = "/Users/nsier/Desktop/service_account.json"
MIN_DURATION_MIN = 0.25
REQUEST_TIMEOUT = 90
SLEEP_BETWEEN_DAYS = 0.10
DEFAULT_PRIMARY_DRILL_PREFIX = "Bir" "ch -"

SHEET_RAW = "Nationals Raw Sessions"
SHEET_INDIVIDUAL = "Nationals Individual Profiles"
SHEET_AUTO_GROUPS = "Nationals Automatic Groups"
SHEET_SUGGESTIONS = "Nationals Group Suggestions"
SHEET_MANUAL_GROUPS = "Nationals Manual Groups"
SHEET_PLANNING = "Nationals Planning Profiles"
SHEET_SYNC_LOG = "Nationals Sync Log"
SHEET_SAVED_PRACTICES = "Nationals Saved Practices"
SHEET_DRILL_TAGS = "Nationals Drill Tags"

BASERUNNING_NAME_PATTERNS = [
    r"\bbaserun(?:ning)?\b",
    r"\bbase[\s-]+running\b",
    r"^\s*br\s*[-:|/]",
    r"\bhome\s*(?:to|[-–—>])\s*(?:first|1st)\b",
    r"\b(?:first|1st)\s*(?:to|[-–—>])\s*(?:second|2nd|third|3rd|home)\b",
    r"\b(?:second|2nd)\s*(?:to|[-–—>])\s*(?:third|3rd|home)\b",
    r"\b(?:third|3rd)\s*(?:to|[-–—>])\s*home\b",
    r"\btag[\s-]*up(?:s)?\b",
    r"\bsteal(?:s|ing)?\b",
    r"\blead[\s-]*(?:off|offs)\b",
    r"\bdirt[\s-]*ball\s+reads?\b",
    r"\bsecondary\s+leads?\b",
]

PROFILE_METRICS = [
    "mean_duration_min",
    "median_duration_min",
    "mean_hsr_per_min",
    "median_hsr_per_min",
    "p25_hsr_per_min",
    "p75_hsr_per_min",
    "mean_accels_per_min",
    "median_accels_per_min",
    "p25_accels_per_min",
    "p75_accels_per_min",
]


def get_secret(name: str, default: Any = None) -> Any:
    value = os.getenv(name)
    if value not in (None, ""):
        return value
    try:
        import streamlit as st

        if name in st.secrets:
            return st.secrets[name]
    except Exception:
        pass
    return default


def get_sheet_id() -> str:
    return str(get_secret("GOOGLE_SHEET_ID", DEFAULT_GOOGLE_SHEET_ID)).strip()


def get_statsports_credentials() -> tuple[str, str]:
    api_key = str(get_secret("STATSPORTS_API_KEY", "") or "").strip()
    third_party_id = str(
        get_secret("STATSPORTS_THIRD_PARTY_ID", api_key) or api_key
    ).strip()
    if not api_key:
        raise RuntimeError(
            "STATSPORTS_API_KEY is missing. Add it to .streamlit/secrets.toml "
            "or set it as an environment variable."
        )
    return api_key, third_party_id


def _service_account_dict_from_streamlit() -> dict[str, Any] | None:
    try:
        import streamlit as st

        if "gcp_service_account" in st.secrets:
            return dict(st.secrets["gcp_service_account"])
    except Exception:
        return None
    return None


def get_gspread_client():
    import gspread
    from google.oauth2.service_account import Credentials

    scopes = [
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/drive",
    ]

    secret_dict = _service_account_dict_from_streamlit()
    if secret_dict:
        credentials = Credentials.from_service_account_info(secret_dict, scopes=scopes)
        return gspread.authorize(credentials)

    candidates = [
        get_secret("GOOGLE_SERVICE_ACCOUNT_FILE", ""),
        os.getenv("GOOGLE_APPLICATION_CREDENTIALS", ""),
        DEFAULT_SERVICE_ACCOUNT_FILE,
        str(Path.cwd() / "service_account.json"),
        str(Path(__file__).resolve().parent / "service_account.json"),
    ]
    for candidate in candidates:
        candidate = str(candidate or "").strip()
        if not candidate:
            continue
        path = Path(candidate).expanduser()
        if path.is_file():
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
                if payload.get("type") == "service_account":
                    credentials = Credentials.from_service_account_file(
                        str(path), scopes=scopes
                    )
                    return gspread.authorize(credentials)
            except Exception:
                continue

    raise RuntimeError(
        "Google service-account credentials were not found. Locally, place "
        "service_account.json beside the app or use "
        "/Users/nsier/Desktop/service_account.json. For Streamlit Cloud, add "
        "the gcp_service_account block to Secrets."
    )


def open_google_workbook(sheet_id: str | None = None):
    client = get_gspread_client()
    return client.open_by_key(sheet_id or get_sheet_id())


def get_or_create_worksheet(workbook, title: str, rows: int = 1000, cols: int = 30):
    try:
        worksheet = workbook.worksheet(title)
    except Exception:
        worksheet = workbook.add_worksheet(title=title, rows=rows, cols=cols)
    return worksheet


def serialize_cell(value: Any) -> Any:
    if value is None:
        return ""
    if isinstance(value, (list, tuple, set, dict)):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, (pd.Timestamp, datetime, date)):
        return value.isoformat()
    try:
        if pd.isna(value):
            return ""
    except Exception:
        pass
    if isinstance(value, (np.integer,)):
        return int(value)
    if isinstance(value, (np.floating,)):
        return float(value)
    if isinstance(value, (np.bool_,)):
        return bool(value)
    return value


def normalize_frame_for_sheet(frame: pd.DataFrame) -> list[list[Any]]:
    if frame is None or frame.empty:
        return []
    clean = frame.copy()
    values: list[list[Any]] = [list(clean.columns)]
    for row in clean.itertuples(index=False, name=None):
        values.append([serialize_cell(value) for value in row])
    return values


def replace_worksheet(workbook, title: str, frame: pd.DataFrame, chunk_rows: int = 3000):
    columns = max(1, len(frame.columns) if frame is not None else 1)
    row_count = max(100, (len(frame) if frame is not None else 0) + 20)
    worksheet = get_or_create_worksheet(workbook, title, rows=row_count, cols=columns)
    worksheet.clear()
    worksheet.resize(rows=row_count, cols=max(columns, 5))

    values = normalize_frame_for_sheet(frame)
    if not values:
        worksheet.update(values=[["No data"]], range_name="A1")
        return worksheet

    for start in range(0, len(values), chunk_rows):
        chunk = values[start : start + chunk_rows]
        start_row = start + 1
        worksheet.update(values=chunk, range_name=f"A{start_row}")
    try:
        worksheet.freeze(rows=1)
    except Exception:
        pass
    return worksheet


def worksheet_to_frame(workbook, title: str) -> pd.DataFrame:
    try:
        worksheet = workbook.worksheet(title)
    except Exception:
        return pd.DataFrame()
    values = worksheet.get_all_values()
    if not values or len(values) < 2:
        return pd.DataFrame(columns=values[0] if values else [])
    width = max(len(row) for row in values)
    padded = [row + [""] * (width - len(row)) for row in values]
    headers = padded[0]
    seen: dict[str, int] = {}
    unique_headers = []
    for index, header in enumerate(headers):
        base = str(header or f"column_{index + 1}")
        count = seen.get(base, 0)
        seen[base] = count + 1
        unique_headers.append(base if count == 0 else f"{base}_{count + 1}")
    return pd.DataFrame(padded[1:], columns=unique_headers)


def append_frame(workbook, title: str, frame: pd.DataFrame):
    if frame is None or frame.empty:
        return
    worksheet = get_or_create_worksheet(
        workbook, title, rows=max(100, len(frame) + 20), cols=max(5, len(frame.columns))
    )
    existing = worksheet.get_all_values()
    if not existing:
        worksheet.append_row([serialize_cell(c) for c in frame.columns])
    rows = [
        [serialize_cell(value) for value in row]
        for row in frame.itertuples(index=False, name=None)
    ]
    worksheet.append_rows(rows, value_input_option="RAW")


def _http_session(api_key: str) -> requests.Session:
    session = requests.Session()
    session.headers.update(
        {
            "Internal": api_key,
            "api-version": API_VERSION,
            "Content-Type": "application/json",
        }
    )
    session.mount(
        "https://",
        HTTPAdapter(
            max_retries=Retry(
                total=5,
                connect=5,
                read=5,
                backoff_factor=1.2,
                status_forcelist=[429, 500, 502, 503, 504],
                allowed_methods=["GET", "POST"],
                raise_on_status=False,
            )
        ),
    )
    return session


def api_post(http: requests.Session, endpoint: str, payload: dict[str, Any]) -> tuple[int, Any]:
    try:
        response = http.post(
            f"{BASE_URL}{endpoint}", json=payload, timeout=REQUEST_TIMEOUT
        )
        try:
            return response.status_code, response.json()
        except Exception:
            return response.status_code, response.text
    except Exception as exc:
        return 0, str(exc)


def player_name(session_player: dict[str, Any]) -> str:
    details = session_player.get("playerDetails") or {}
    for key in ["displayName", "name", "fullName"]:
        value = details.get(key)
        if value:
            return str(value).strip()
    first_name = details.get("firstName", "")
    last_name = details.get("lastName", "")
    if first_name or last_name:
        return f"{first_name} {last_name}".strip()
    return f"Player {session_player.get('id', '?')}"


def _position_value_text(value: Any) -> str:
    """Flatten common STATSports position payload shapes into readable text."""
    if value is None:
        return ""
    if isinstance(value, dict):
        preferred = [
            value.get("displayName"), value.get("name"), value.get("positionName"),
            value.get("abbreviation"), value.get("shortName"), value.get("code"),
        ]
        text = " / ".join(str(item).strip() for item in preferred if item not in (None, ""))
        if text:
            return text
        return " / ".join(_position_value_text(item) for item in value.values() if item not in (None, ""))
    if isinstance(value, (list, tuple, set)):
        return " / ".join(filter(None, (_position_value_text(item) for item in value)))
    return str(value).strip()


def player_position(session_player: dict[str, Any]) -> str:
    """Read a player's position from several API field variants."""
    details = session_player.get("playerDetails") or {}
    keys = [
        "position", "positionName", "primaryPosition", "playerPosition",
        "playingPosition", "positions", "sportPosition", "role",
    ]
    values: list[str] = []
    for source in (details, session_player):
        if not isinstance(source, dict):
            continue
        for key in keys:
            text = _position_value_text(source.get(key))
            if text and text.lower() not in {item.lower() for item in values}:
                values.append(text)
    return " / ".join(values)


def classify_player_position(position_text: str) -> str:
    """Map roster positions into Infield, Outfield, Both, or Other."""
    text = re.sub(r"[^A-Z0-9]+", " ", str(position_text or "").upper()).strip()
    tokens = set(text.split())
    if not tokens:
        return "Other"
    infield_tokens = {"IF", "INF", "INFIELD", "INFIELDER", "1B", "2B", "3B", "SS", "SHORTSTOP"}
    outfield_tokens = {"OF", "OUTFIELD", "OUTFIELDER", "LF", "CF", "RF"}
    has_infield = bool(tokens & infield_tokens) or "FIRST BASE" in text or "SECOND BASE" in text or "THIRD BASE" in text
    has_outfield = bool(tokens & outfield_tokens) or "LEFT FIELD" in text or "CENTER FIELD" in text or "RIGHT FIELD" in text
    if "UTILITY" in tokens or "UT" in tokens:
        has_infield = True
        has_outfield = True
    if has_infield and has_outfield:
        return "Both"
    if has_infield:
        return "Infield"
    if has_outfield:
        return "Outfield"
    return "Other"


def kpi(drill: dict[str, Any], field: str, cast=None) -> float:
    value = (drill.get("drillKpi") or {}).get(field)
    if cast:
        try:
            return cast(value)
        except Exception:
            return np.nan
    try:
        number = float(value)
        return np.nan if math.isnan(number) else number
    except Exception:
        return np.nan


def safe_divide(numerator: Any, denominator: Any) -> float:
    try:
        numerator = float(numerator)
        denominator = float(denominator)
        if denominator <= 0 or math.isnan(numerator) or math.isnan(denominator):
            return np.nan
        return numerator / denominator
    except Exception:
        return np.nan


def get_primary_drill_prefix() -> str:
    return str(get_secret("PRIMARY_DRILL_PREFIX", DEFAULT_PRIMARY_DRILL_PREFIX) or DEFAULT_PRIMARY_DRILL_PREFIX).strip()


def is_primary_planning_drill(drill_name: str) -> bool:
    prefix = get_primary_drill_prefix()
    return bool(prefix) and str(drill_name or "").strip().lower().startswith(prefix.lower())


def is_baserunning_drill(drill_name: str) -> bool:
    name = re.sub(r"\s+", " ", str(drill_name or "").strip().lower())
    return bool(name) and any(
        re.search(pattern, name, flags=re.IGNORECASE)
        for pattern in BASERUNNING_NAME_PATTERNS
    )


def is_included_planning_drill(drill_name: str) -> bool:
    return is_primary_planning_drill(drill_name) or is_baserunning_drill(drill_name)


def drill_source_type(drill_name: str) -> str:
    if is_primary_planning_drill(drill_name):
        return "Nationals"
    if is_baserunning_drill(drill_name):
        return "Baserunning"
    return "Other"


def clean_drill_name(drill_name: str) -> str:
    name = str(drill_name or "").strip()
    name = re.sub(rf"^{re.escape(get_primary_drill_prefix())}", "", name, flags=re.IGNORECASE).strip()
    return re.sub(r"\s+", " ", name)


def infer_naming_group(clean_name: str) -> str:
    name = str(clean_name or "").strip()
    if not name:
        return "Uncategorized"
    first = re.split(
        r"\s+-\s+|\s+–\s+|\s+—\s+|\s*/\s*|\s*:\s*|\s*\|\s*",
        name,
        maxsplit=1,
    )[0].strip()
    first = re.sub(r"\s*\([^)]*\)\s*$", "", first).strip()
    return first if first and len(first) <= 32 else "General"


def categorize_drill(clean_name: str) -> str:
    name = str(clean_name or "").lower()
    naming_group = infer_naming_group(clean_name).lower()
    text = f"{naming_group} {name}"
    rules = [
        ("Baserunning", ["base", "baserun", "steal", "1st", "first", "2nd", "second", "3rd", "third", "home", "tag", "lead", "turn"]),
        ("Outfield", ["of", "outfield", "drop step", "route", "crow hop", "gap", "wall", "fly ball"]),
        ("Infield", ["inf", "infield", "ground ball", "gb", "double play", "dp", "feed", "fungo", "backhand", "forehand"]),
        ("Catcher", ["catcher", "pop time", "block", "throw down", "exchange"]),
        ("Speed / Sprint", ["sprint", "speed", "flying", "build up", "build-up", "wicket"]),
        ("Acceleration / COD", ["accel", "acceleration", "decel", "shuffle", "cut", "cod", "change of direction", "pro agility", "5-10-5", "stop start", "stop-start"]),
        ("Conditioning / Volume", ["conditioning", "tempo", "interval", "repeat", "capacity", "aerobic", "volume"]),
        ("Team Defense", ["team defense", "picks", "pfp", "bunt", "relay", "cutoff", "rundown"]),
        ("Hitting / BP", ["bp", "batting", "hitting", "cage"]),
        ("Warm-Up / Activation", ["warm", "activation", "dynamic", "prep", "stretch", "movement prep"]),
    ]
    for category, keywords in rules:
        if any(keyword in text for keyword in keywords):
            return category
    return infer_naming_group(clean_name) or "General"


def pull_day(day_string: str, http: requests.Session, third_party_id: str) -> list[dict[str, Any]]:
    status, data = api_post(
        http,
        "/thirdpartyapi/api/thirdPartyData/getFullSessionsByDateRange",
        {
            "thirdPartyApiId": third_party_id,
            "sessionStartDate": f"{day_string}T00:00:00",
            "sessionEndDate": f"{day_string}T23:59:59",
        },
    )
    # STATSports returns HTTP 204 when the requested date has no available
    # session content. This is a valid empty day, not a failed range pull.
    if status == 204:
        return []
    if status != 200:
        raise RuntimeError(f"STATSports pull failed for {day_string}: HTTP {status} | {data}")
    if data in (None, "", []):
        return []

    rows: list[dict[str, Any]] = []
    sessions = data if isinstance(data, list) else [data]
    for session in sessions:
        if not isinstance(session, dict):
            continue
        session_name = str(session.get("sessionName") or "")
        session_id = session.get("id") or session.get("sessionId") or ""
        for session_player in session.get("sessionPlayers") or session.get("players") or []:
            if not isinstance(session_player, dict):
                continue
            athlete_name = player_name(session_player)
            player_id = session_player.get("id") or session_player.get("playerId") or ""
            position_raw = player_position(session_player)
            position_group = classify_player_position(position_raw)
            for drill in session_player.get("drills") or []:
                if not isinstance(drill, dict):
                    continue
                raw_name = str(drill.get("drillName") or "").strip()
                if not is_included_planning_drill(raw_name):
                    continue
                drill_name = clean_drill_name(raw_name)
                day_value = date.fromisoformat(day_string)
                duration_min = kpi(drill, "totalTime", lambda v: float(v) / 60 if v is not None else np.nan)
                hsr_distance_m = kpi(drill, "highSpeedRunningRel")
                accelerations = kpi(drill, "accelerationsRel", lambda v: int(float(v)) if v is not None else np.nan)
                row = {
                    "date": day_string,
                    "week": f"{day_value.isocalendar()[0]}-W{day_value.isocalendar()[1]:02d}",
                    "week_start": (day_value - timedelta(days=day_value.weekday())).isoformat(),
                    "session_id": session_id,
                    "session_name": session_name,
                    "player_id": player_id,
                    "player_name": athlete_name,
                    "player_position_raw": position_raw,
                    "player_position_group": position_group,
                    "drill_name_raw": raw_name,
                    "drill_name": drill_name,
                    "drill_source": drill_source_type(raw_name),
                    "naming_group": infer_naming_group(drill_name),
                    "category": categorize_drill(drill_name),
                    "duration_min": duration_min,
                    "hsr_distance_m": hsr_distance_m,
                    "n_accelerations": accelerations,
                    "total_distance_m": kpi(drill, "distanceTotal"),
                    "hmld_m": kpi(drill, "hmld"),
                    "sprint_distance_m": kpi(drill, "sprintDistance"),
                    "n_sprints": kpi(drill, "sprints", lambda v: int(float(v)) if v is not None else np.nan),
                    "top_speed_ms": kpi(drill, "maxSpeed"),
                    "max_accel_ms2": kpi(drill, "maxAcceleration"),
                }
                row["hsr_per_min"] = safe_divide(hsr_distance_m, duration_min)
                row["accels_per_min"] = safe_divide(accelerations, duration_min)
                row["total_distance_per_min"] = safe_divide(row["total_distance_m"], duration_min)
                rows.append(row)
    return rows


def pull_range(
    start_string: str,
    end_string: str,
    progress_callback=None,
) -> pd.DataFrame:
    start_day = date.fromisoformat(start_string)
    end_day = date.fromisoformat(end_string)
    if end_day < start_day:
        raise ValueError("The end date must be on or after the start date.")

    api_key, third_party_id = get_statsports_credentials()
    http = _http_session(api_key)
    total_days = (end_day - start_day).days + 1
    all_rows: list[dict[str, Any]] = []
    for index in range(total_days):
        current = start_day + timedelta(days=index)
        day_rows = pull_day(current.isoformat(), http, third_party_id)
        all_rows.extend(day_rows)
        if progress_callback:
            progress_callback(index + 1, total_days, current, len(day_rows))
        time.sleep(SLEEP_BETWEEN_DAYS)

    if not all_rows:
        return pd.DataFrame()
    frame = pd.DataFrame(all_rows)
    numeric_columns = [
        "duration_min", "hsr_distance_m", "n_accelerations", "total_distance_m",
        "hmld_m", "sprint_distance_m", "n_sprints", "top_speed_ms",
        "max_accel_ms2", "hsr_per_min", "accels_per_min", "total_distance_per_min",
    ]
    for column in numeric_columns:
        frame[column] = pd.to_numeric(frame.get(column), errors="coerce")
    frame = frame[frame["duration_min"].fillna(0) >= MIN_DURATION_MIN].copy()
    frame = frame.replace([np.inf, -np.inf], np.nan)
    return frame.sort_values(["date", "player_name", "drill_name"]).reset_index(drop=True)


def percentile(series: pd.Series, quantile: float) -> float:
    values = pd.to_numeric(series, errors="coerce").dropna()
    return float(values.quantile(quantile)) if not values.empty else np.nan


def summarize_observations(rows: pd.DataFrame) -> dict[str, Any]:
    if rows.empty:
        return {}
    hsr = pd.to_numeric(rows["hsr_per_min"], errors="coerce")
    accels = pd.to_numeric(rows["accels_per_min"], errors="coerce")
    duration = pd.to_numeric(rows["duration_min"], errors="coerce")
    return {
        "samples": int(len(rows)),
        "players": int(rows["player_name"].nunique()) if "player_name" in rows else 0,
        "sessions": int(rows["session_id"].nunique()) if "session_id" in rows else 0,
        "mean_duration_min": float(duration.mean()) if duration.notna().any() else np.nan,
        "median_duration_min": float(duration.median()) if duration.notna().any() else np.nan,
        "mean_hsr_per_min": float(hsr.mean()) if hsr.notna().any() else np.nan,
        "median_hsr_per_min": float(hsr.median()) if hsr.notna().any() else np.nan,
        "p25_hsr_per_min": percentile(hsr, 0.25),
        "p75_hsr_per_min": percentile(hsr, 0.75),
        "mean_accels_per_min": float(accels.mean()) if accels.notna().any() else np.nan,
        "median_accels_per_min": float(accels.median()) if accels.notna().any() else np.nan,
        "p25_accels_per_min": percentile(accels, 0.25),
        "p75_accels_per_min": percentile(accels, 0.75),
    }


VALID_DRILL_TAGS = {"Infield", "Outfield", "Both"}


def _bool_value(value: Any) -> bool:
    return str(value).strip().lower() in {"true", "1", "yes", "y"}


def _fallback_drill_tag(drill_name: str, category: str) -> tuple[str, str]:
    text = f"{drill_name} {category}".lower()
    if any(word in text for word in ["outfield", "drop step", "route", "crow hop", "fly ball", "wall"]):
        return "Outfield", "Estimated from the drill name because player positions were unavailable."
    if any(word in text for word in ["infield", "ground ball", "double play", "fungo", "backhand", "forehand"]):
        return "Infield", "Estimated from the drill name because player positions were unavailable."
    return "Both", "No clear participant-position signal; defaulted to Both for staff visibility."


def build_drill_tag_estimates(raw: pd.DataFrame, existing: pd.DataFrame | None = None) -> pd.DataFrame:
    """Estimate drill eligibility from the unique infielders/outfielders who performed it."""
    columns = [
        "drill_name", "suggested_tag", "final_tag", "confirmed", "confidence", "reason",
        "infield_players", "outfield_players", "both_players", "other_players",
        "infield_observations", "outfield_observations", "both_observations", "other_observations",
        "tag_source", "updated_at",
    ]
    if raw is None or raw.empty or "drill_name" not in raw.columns:
        return pd.DataFrame(columns=columns)

    work = raw.copy()
    if "player_position_group" not in work.columns:
        if "player_position_raw" in work.columns:
            work["player_position_group"] = work["player_position_raw"].apply(classify_player_position)
        else:
            work["player_position_group"] = "Other"
    work["player_position_group"] = work["player_position_group"].fillna("Other").astype(str)
    work["player_position_group"] = work["player_position_group"].where(
        work["player_position_group"].isin({"Infield", "Outfield", "Both", "Other"}), "Other"
    )

    existing_lookup: dict[str, dict[str, Any]] = {}
    if existing is not None and not existing.empty and "drill_name" in existing.columns:
        existing_lookup = existing.drop_duplicates("drill_name", keep="last").set_index("drill_name").to_dict("index")

    rows: list[dict[str, Any]] = []
    now = pd.Timestamp.now().isoformat(timespec="seconds")
    for drill_name, group in work.groupby("drill_name", sort=True):
        player_counts = {}
        obs_counts = {}
        for label in ["Infield", "Outfield", "Both", "Other"]:
            subset = group[group["player_position_group"] == label]
            player_counts[label] = int(subset["player_name"].nunique()) if "player_name" in subset else 0
            obs_counts[label] = int(len(subset))

        # A player classified as Both contributes evidence to both sides.
        infield_evidence = player_counts["Infield"] + player_counts["Both"]
        outfield_evidence = player_counts["Outfield"] + player_counts["Both"]
        recognized = infield_evidence + outfield_evidence
        category = str(group["category"].mode().iloc[0]) if "category" in group and group["category"].notna().any() else "General"

        if recognized > 0:
            if infield_evidence > 0 and outfield_evidence == 0:
                suggested = "Infield"
            elif outfield_evidence > 0 and infield_evidence == 0:
                suggested = "Outfield"
            else:
                infield_share = infield_evidence / max(recognized, 1)
                if infield_share >= 0.75:
                    suggested = "Infield"
                elif infield_share <= 0.25:
                    suggested = "Outfield"
                else:
                    suggested = "Both"
            if recognized >= 8:
                confidence = "High"
            elif recognized >= 3:
                confidence = "Medium"
            else:
                confidence = "Low"
            reason = (
                f"Based on unique participants: {player_counts['Infield']} infield, "
                f"{player_counts['Outfield']} outfield, {player_counts['Both']} multi-position, "
                f"and {player_counts['Other']} other/unknown."
            )
        else:
            suggested, reason = _fallback_drill_tag(str(drill_name), category)
            confidence = "Low"

        previous = existing_lookup.get(str(drill_name), {})
        previous_final = str(previous.get("final_tag") or "").strip()
        previous_confirmed = _bool_value(previous.get("confirmed"))
        final_tag = previous_final if previous_confirmed and previous_final in VALID_DRILL_TAGS else suggested
        confirmed = bool(previous_confirmed and previous_final in VALID_DRILL_TAGS)
        rows.append(
            {
                "drill_name": str(drill_name),
                "suggested_tag": suggested,
                "final_tag": final_tag,
                "confirmed": confirmed,
                "confidence": confidence,
                "reason": reason,
                "infield_players": player_counts["Infield"],
                "outfield_players": player_counts["Outfield"],
                "both_players": player_counts["Both"],
                "other_players": player_counts["Other"],
                "infield_observations": obs_counts["Infield"],
                "outfield_observations": obs_counts["Outfield"],
                "both_observations": obs_counts["Both"],
                "other_observations": obs_counts["Other"],
                "tag_source": "Confirmed by admin" if confirmed else "Participant estimate",
                "updated_at": str(previous.get("updated_at") or now) if confirmed else now,
            }
        )
    return pd.DataFrame(rows, columns=columns).sort_values(["confirmed", "confidence", "drill_name"]).reset_index(drop=True)


def apply_drill_tags_to_planning(planning: pd.DataFrame, drill_tags: pd.DataFrame | None) -> pd.DataFrame:
    """Attach Infield/Outfield/Both eligibility to every staff-facing profile."""
    if planning is None or planning.empty:
        return planning
    out = planning.copy()
    lookup: dict[str, dict[str, Any]] = {}
    if drill_tags is not None and not drill_tags.empty and "drill_name" in drill_tags.columns:
        lookup = drill_tags.drop_duplicates("drill_name", keep="last").set_index("drill_name").to_dict("index")

    tags: list[str] = []
    sources: list[str] = []
    confidences: list[str] = []
    for _, row in out.iterrows():
        source_drills = parse_json_list(row.get("source_drills"))
        source_rows = [lookup.get(name, {}) for name in source_drills]
        source_tags = [str(item.get("final_tag") or item.get("suggested_tag") or "Both") for item in source_rows]
        source_tags = [tag for tag in source_tags if tag in VALID_DRILL_TAGS]
        if not source_tags:
            final_tag = "Both"
        elif len(set(source_tags)) == 1:
            final_tag = source_tags[0]
        else:
            final_tag = "Both"
        all_confirmed = bool(source_rows) and all(_bool_value(item.get("confirmed")) for item in source_rows)
        confidence_values = {str(item.get("confidence") or "Low") for item in source_rows}
        confidence = "High" if confidence_values == {"High"} else ("Medium" if "Low" not in confidence_values and source_rows else "Low")
        tags.append(final_tag)
        sources.append("Confirmed" if all_confirmed else "Estimated")
        confidences.append(confidence)
    out["position_tag"] = tags
    out["position_tag_source"] = sources
    out["position_tag_confidence"] = confidences
    return out


def build_individual_profiles(raw: pd.DataFrame) -> pd.DataFrame:
    if raw.empty:
        return pd.DataFrame()
    rows: list[dict[str, Any]] = []
    for drill_name, group in raw.groupby("drill_name", sort=True):
        summary = summarize_observations(group)
        summary.update(
            {
                "profile_key": f"Individual — {drill_name}",
                "profile_name": drill_name,
                "profile_type": "Individual drill",
                "category": group["category"].mode().iloc[0] if group["category"].notna().any() else "General",
                "source_drills": [drill_name],
                "source_drill_count": 1,
                "weighting": "Pooled observations",
                "group_source": "Individual",
            }
        )
        rows.append(summary)
    profiles = pd.DataFrame(rows)
    profiles[PROFILE_METRICS] = profiles[PROFILE_METRICS].apply(pd.to_numeric, errors="coerce").round(3)
    return profiles.sort_values(["profile_name"]).reset_index(drop=True)


def drill_name_tokens(name: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", str(name or "").lower())


def display_prefix_from_name(name: str, word_count: int) -> str:
    words = re.findall(r"[A-Za-z0-9]+", str(name or ""))
    return " ".join(words[:word_count]).strip()


def build_automatic_group_definitions(drill_names: list[str]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    names = sorted({str(name).strip() for name in drill_names if str(name).strip()})
    token_lookup = {name: drill_name_tokens(name) for name in names}
    candidate_sets: dict[tuple[str, ...], dict[str, Any]] = {}

    prefix3: dict[tuple[str, ...], list[str]] = {}
    for name, tokens in token_lookup.items():
        if len(tokens) >= 3:
            prefix3.setdefault(tuple(tokens[:3]), []).append(name)
    for _prefix, members in prefix3.items():
        members = sorted(set(members))
        if len(members) >= 2:
            candidate_sets[tuple(members)] = {
                "group_name": display_prefix_from_name(members[0], 3),
                "source_drills": members,
                "weighting": "pooled",
                "group_source": "Automatic — first 3 words match",
                "active": True,
            }

    separator_groups: dict[str, list[str]] = {}
    separator_labels: dict[str, str] = {}
    for name in names:
        first_segment = re.split(
            r"\s+-\s+|\s+–\s+|\s+—\s+|\s*/\s*|\s*:\s*|\s*\|\s*",
            name,
            maxsplit=1,
        )[0].strip()
        segment_tokens = drill_name_tokens(first_segment)
        if len(segment_tokens) >= 3:
            key = " ".join(segment_tokens)
            separator_groups.setdefault(key, []).append(name)
            separator_labels[key] = first_segment
    for key, members in separator_groups.items():
        members = sorted(set(members))
        if len(members) >= 2:
            candidate_sets.setdefault(
                tuple(members),
                {
                    "group_name": separator_labels[key],
                    "source_drills": members,
                    "weighting": "pooled",
                    "group_source": "Automatic — shared name prefix",
                    "active": True,
                },
            )

    automatic = sorted(candidate_sets.values(), key=lambda item: item["group_name"].lower())
    automatic_sets = {tuple(item["source_drills"]) for item in automatic}

    prefix2: dict[tuple[str, ...], list[str]] = {}
    for name, tokens in token_lookup.items():
        if len(tokens) >= 2:
            prefix2.setdefault(tuple(tokens[:2]), []).append(name)
    suggestions = []
    seen: set[tuple[str, ...]] = set()
    for _prefix, members in prefix2.items():
        members = sorted(set(members))
        member_key = tuple(members)
        if len(members) < 2 or member_key in automatic_sets or member_key in seen:
            continue
        seen.add(member_key)
        suggestions.append(
            {
                "suggestion_id": str(uuid.uuid5(uuid.NAMESPACE_DNS, "|".join(members))),
                "suggested_group_name": display_prefix_from_name(members[0], 2),
                "source_drills": members,
                "source_drill_count": len(members),
                "reason": "First 2 words match",
                "decision": "Review",
                "approved_group_name": display_prefix_from_name(members[0], 2),
                "weighting": "pooled",
            }
        )
    return automatic, sorted(suggestions, key=lambda item: item["suggested_group_name"].lower())


def parse_json_list(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(item).strip() for item in value if str(item).strip()]
    text = str(value or "").strip()
    if not text:
        return []
    try:
        parsed = json.loads(text)
        if isinstance(parsed, list):
            return [str(item).strip() for item in parsed if str(item).strip()]
    except Exception:
        pass
    return [item.strip() for item in re.split(r"\s*\|\s*|\s*;\s*", text) if item.strip()]


def normalize_group_definition(item: dict[str, Any]) -> dict[str, Any] | None:
    name = str(item.get("group_name") or item.get("name") or "").strip()
    drills = sorted(set(parse_json_list(item.get("source_drills") or item.get("drills"))))
    weighting = str(item.get("weighting") or "pooled").strip().lower()
    if weighting not in {"pooled", "equal"}:
        weighting = "pooled"
    active_value = item.get("active", True)
    active = str(active_value).strip().lower() not in {"false", "0", "no", "inactive"}
    if not name or len(drills) < 2 or not active:
        return None
    return {
        "group_name": name,
        "source_drills": drills,
        "weighting": weighting,
        "group_source": str(item.get("group_source") or item.get("source") or "Manual").strip(),
        "active": True,
    }


def preserve_suggestion_decisions(new_suggestions: list[dict[str, Any]], existing: pd.DataFrame) -> pd.DataFrame:
    existing_lookup: dict[str, dict[str, Any]] = {}
    if existing is not None and not existing.empty:
        for _, row in existing.iterrows():
            suggestion_id = str(row.get("suggestion_id") or "").strip()
            if suggestion_id:
                existing_lookup[suggestion_id] = row.to_dict()
    rows = []
    for item in new_suggestions:
        prior = existing_lookup.get(item["suggestion_id"], {})
        merged = dict(item)
        if prior:
            merged["decision"] = str(prior.get("decision") or "Review")
            merged["approved_group_name"] = str(
                prior.get("approved_group_name") or item["approved_group_name"]
            )
            weighting = str(prior.get("weighting") or "pooled").lower()
            merged["weighting"] = weighting if weighting in {"pooled", "equal"} else "pooled"
        rows.append(merged)
    return pd.DataFrame(rows)


def approved_suggestion_definitions(suggestions: pd.DataFrame) -> list[dict[str, Any]]:
    definitions = []
    if suggestions is None or suggestions.empty:
        return definitions
    for _, row in suggestions.iterrows():
        if str(row.get("decision") or "").strip().lower() != "combine":
            continue
        definition = normalize_group_definition(
            {
                "group_name": row.get("approved_group_name") or row.get("suggested_group_name"),
                "source_drills": row.get("source_drills"),
                "weighting": row.get("weighting"),
                "group_source": "Approved suggestion",
                "active": True,
            }
        )
        if definition:
            definitions.append(definition)
    return definitions


def build_combined_profiles(raw: pd.DataFrame, individual_profiles: pd.DataFrame, definitions: list[dict[str, Any]]) -> pd.DataFrame:
    if raw.empty or not definitions:
        return pd.DataFrame()
    rows: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, tuple[str, ...]]] = set()
    seen_names: set[str] = set()
    for item in definitions:
        definition = normalize_group_definition(item)
        if not definition:
            continue
        name_key = definition["group_name"].lower()
        key = (name_key, tuple(definition["source_drills"]))
        if key in seen_keys or name_key in seen_names:
            continue
        seen_keys.add(key)
        seen_names.add(name_key)
        selected_raw = raw[raw["drill_name"].isin(definition["source_drills"])].copy()
        if selected_raw.empty:
            continue
        available_drills = sorted(selected_raw["drill_name"].dropna().unique().tolist())
        if len(available_drills) < 2:
            continue
        if definition["weighting"] == "equal":
            selected_profiles = individual_profiles[individual_profiles["profile_name"].isin(available_drills)].copy()
            summary = {
                metric: float(pd.to_numeric(selected_profiles[metric], errors="coerce").mean())
                for metric in PROFILE_METRICS
            }
            summary.update(
                {
                    "samples": int(pd.to_numeric(selected_profiles["samples"], errors="coerce").fillna(0).sum()),
                    "players": int(selected_raw["player_name"].nunique()),
                    "sessions": int(selected_raw["session_id"].nunique()),
                }
            )
            weighting_label = "Equal drill weighting"
        else:
            summary = summarize_observations(selected_raw)
            weighting_label = "Pooled observations"
        category_counts = selected_raw.groupby("category").size().sort_values(ascending=False)
        category = category_counts.index[0] if not category_counts.empty else "Combined"
        summary.update(
            {
                "profile_key": f"Combined — {definition['group_name']}",
                "profile_name": definition["group_name"],
                "profile_type": "Combined group",
                "category": category,
                "source_drills": available_drills,
                "source_drill_count": len(available_drills),
                "weighting": weighting_label,
                "group_source": definition["group_source"],
            }
        )
        rows.append(summary)
    if not rows:
        return pd.DataFrame()
    profiles = pd.DataFrame(rows)
    profiles[PROFILE_METRICS] = profiles[PROFILE_METRICS].apply(pd.to_numeric, errors="coerce").round(3)
    return profiles.sort_values(["profile_name"]).reset_index(drop=True)


def definitions_to_frame(definitions: list[dict[str, Any]]) -> pd.DataFrame:
    rows = []
    for item in definitions:
        definition = normalize_group_definition(item)
        if definition:
            rows.append(
                {
                    "group_name": definition["group_name"],
                    "source_drills": definition["source_drills"],
                    "source_drill_count": len(definition["source_drills"]),
                    "weighting": definition["weighting"],
                    "group_source": definition["group_source"],
                    "active": True,
                }
            )
    return pd.DataFrame(rows)


def manual_definitions_from_frame(frame: pd.DataFrame) -> list[dict[str, Any]]:
    if frame is None or frame.empty:
        return []
    definitions = []
    for _, row in frame.iterrows():
        definition = normalize_group_definition(row.to_dict())
        if definition:
            definitions.append(definition)
    return definitions


def build_planning_profiles(individual: pd.DataFrame, combined: pd.DataFrame) -> pd.DataFrame:
    if individual.empty and combined.empty:
        return pd.DataFrame()
    covered: set[str] = set()
    if combined is not None and not combined.empty:
        for value in combined["source_drills"]:
            covered.update(parse_json_list(value))
    individual_out = individual.copy()
    if not individual_out.empty:
        individual_out["visible_default"] = ~individual_out["profile_name"].isin(covered)
        individual_out["display_order"] = np.where(individual_out["visible_default"], 20, 90)
    combined_out = combined.copy() if combined is not None else pd.DataFrame()
    if not combined_out.empty:
        combined_out["visible_default"] = True
        combined_out["display_order"] = 10
    planning = pd.concat([combined_out, individual_out], ignore_index=True, sort=False)
    planning["source_drills"] = planning["source_drills"].apply(parse_json_list)
    planning = planning.sort_values(["display_order", "category", "profile_name"]).reset_index(drop=True)
    planning.insert(0, "profile_id", [str(uuid.uuid5(uuid.NAMESPACE_DNS, key)) for key in planning["profile_key"].astype(str)])
    return planning


def clean_numeric_columns(frame: pd.DataFrame) -> pd.DataFrame:
    out = frame.copy()
    numeric = [
        "samples", "players", "sessions", "source_drill_count", "display_order",
        *PROFILE_METRICS,
    ]
    for column in numeric:
        if column in out.columns:
            out[column] = pd.to_numeric(out[column], errors="coerce")
    if "visible_default" in out.columns:
        out["visible_default"] = out["visible_default"].astype(str).str.lower().isin({"true", "1", "yes"})
    if "source_drills" in out.columns:
        out["source_drills"] = out["source_drills"].apply(parse_json_list)
    return out


def numeric_value(value: Any, default: float = 0.0) -> float:
    try:
        number = float(value)
        return default if math.isnan(number) else number
    except Exception:
        return default


def calculate_practice(
    plan_rows: list[dict[str, Any]],
    profiles: pd.DataFrame,
    aggregation_method: str = "median",
) -> tuple[pd.DataFrame, pd.DataFrame]:
    if not plan_rows:
        return pd.DataFrame(), pd.DataFrame()

    method = aggregation_method if aggregation_method in {"median", "mean"} else "median"
    lookup = (
        profiles.drop_duplicates("profile_key").set_index("profile_key").to_dict("index")
        if profiles is not None and not profiles.empty and "profile_key" in profiles.columns
        else {}
    )

    calculated: list[dict[str, Any]] = []
    for index, row in enumerate(plan_rows, start=1):
        profile_key = str(row.get("profile_key") or row.get("load_profile") or "").strip()
        is_custom = profile_key == "__custom__" or bool(row.get("is_custom"))

        if is_custom:
            profile = {
                "profile_name": str(row.get("custom_profile_name") or row.get("profile_name") or "Custom / Untracked").strip(),
                "profile_type": "Custom",
            }
            hsr_rate = max(0.0, numeric_value(row.get("custom_hsr_per_min"), 0.0))
            accel_rate = max(0.0, numeric_value(row.get("custom_accels_per_min"), 0.0))
            hsr_low = max(0.0, numeric_value(row.get("custom_hsr_low_per_min"), hsr_rate))
            hsr_high = max(hsr_low, numeric_value(row.get("custom_hsr_high_per_min"), hsr_rate))
            accel_low = max(0.0, numeric_value(row.get("custom_accels_low_per_min"), accel_rate))
            accel_high = max(accel_low, numeric_value(row.get("custom_accels_high_per_min"), accel_rate))
        else:
            if not profile_key or profile_key not in lookup:
                continue
            profile = lookup[profile_key]
            hsr_rate = numeric_value(profile.get(f"{method}_hsr_per_min"), 0.0)
            accel_rate = numeric_value(profile.get(f"{method}_accels_per_min"), 0.0)
            hsr_low = numeric_value(profile.get("p25_hsr_per_min"), hsr_rate)
            hsr_high = numeric_value(profile.get("p75_hsr_per_min"), hsr_rate)
            accel_low = numeric_value(profile.get("p25_accels_per_min"), accel_rate)
            accel_high = numeric_value(profile.get("p75_accels_per_min"), accel_rate)

        minutes = max(0.0, numeric_value(row.get("minutes"), 0.0))
        participation_pct = min(100.0, max(0.0, numeric_value(row.get("participation_pct"), 100.0)))
        effective_minutes = minutes * participation_pct / 100.0
        position_group = str(row.get("position_group") or "Unassigned").strip() or "Unassigned"

        calculated.append(
            {
                "order": int(numeric_value(row.get("order"), index)),
                "block_id": str(row.get("block_id") or ""),
                "block_name": str(row.get("block_name") or profile.get("profile_name") or f"Block {index}").strip(),
                "position_group": position_group,
                "profile_key": profile_key or "__custom__",
                "profile_name": profile.get("profile_name", ""),
                "profile_type": profile.get("profile_type", ""),
                "minutes": round(minutes, 2),
                "participation_pct": round(participation_pct, 1),
                "effective_minutes": round(effective_minutes, 2),
                "hsr_per_min": round(hsr_rate, 3),
                "accels_per_min": round(accel_rate, 3),
                "estimated_hsr_m": round(hsr_rate * effective_minutes, 1),
                "hsr_middle_50_low_m": round(hsr_low * effective_minutes, 1),
                "hsr_middle_50_high_m": round(hsr_high * effective_minutes, 1),
                "estimated_accels": round(accel_rate * effective_minutes, 1),
                "accels_middle_50_low": round(accel_low * effective_minutes, 1),
                "accels_middle_50_high": round(accel_high * effective_minutes, 1),
                "notes": str(row.get("notes") or "").strip(),
            }
        )

    block_frame = pd.DataFrame(calculated)
    if block_frame.empty:
        return block_frame, pd.DataFrame()

    summary = (
        block_frame.groupby("position_group", as_index=False)
        .agg(
            blocks=("block_name", "count"),
            scheduled_minutes=("minutes", "sum"),
            effective_minutes=("effective_minutes", "sum"),
            estimated_hsr_m=("estimated_hsr_m", "sum"),
            hsr_middle_50_low_m=("hsr_middle_50_low_m", "sum"),
            hsr_middle_50_high_m=("hsr_middle_50_high_m", "sum"),
            estimated_accels=("estimated_accels", "sum"),
            accels_middle_50_low=("accels_middle_50_low", "sum"),
            accels_middle_50_high=("accels_middle_50_high", "sum"),
        )
        .sort_values("position_group")
        .reset_index(drop=True)
    )
    numeric_cols = summary.select_dtypes(include="number").columns
    summary[numeric_cols] = summary[numeric_cols].round(1)
    return block_frame.sort_values(["order", "position_group"]), summary

def load_planning_profiles(workbook) -> pd.DataFrame:
    frame = worksheet_to_frame(workbook, SHEET_PLANNING)
    return clean_numeric_columns(frame)


def build_saved_plan_rows(
    plan_name: str,
    practice_date: str,
    planner_name: str,
    aggregation_method: str,
    block_frame: pd.DataFrame,
    affiliate: str = "",
    practice_type: str = "",
    day_type: str = "",
    practice_notes: str = "",
    plan_id: str | None = None,
) -> pd.DataFrame:
    if block_frame.empty:
        return pd.DataFrame()
    plan_id = plan_id or str(uuid.uuid4())
    timestamp = datetime.now().isoformat(timespec="seconds")
    output = block_frame.copy()
    output.insert(0, "practice_notes", practice_notes)
    output.insert(0, "day_type", day_type)
    output.insert(0, "practice_type", practice_type)
    output.insert(0, "affiliate", affiliate)
    output.insert(0, "saved_at", timestamp)
    output.insert(0, "aggregation_method", aggregation_method)
    output.insert(0, "planner_name", planner_name)
    output.insert(0, "practice_date", practice_date)
    output.insert(0, "plan_name", plan_name)
    output.insert(0, "plan_id", plan_id)
    return output

def dataframe_csv_bytes(frame: pd.DataFrame) -> bytes:
    return frame.to_csv(index=False).encode("utf-8")
