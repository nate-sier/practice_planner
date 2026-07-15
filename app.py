from __future__ import annotations

import hmac
import io
import re
import uuid
from datetime import date, timedelta

import pandas as pd
import streamlit as st
from reportlab.lib import colors
from reportlab.lib.enums import TA_LEFT
from reportlab.lib.pagesizes import landscape, letter
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import inch
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from nationals_load_core import (
    SHEET_SAVED_PRACTICES,
    append_frame,
    build_saved_plan_rows,
    calculate_practice,
    clean_numeric_columns,
    dataframe_csv_bytes,
    get_secret,
    get_sheet_id,
    load_planning_profiles,
    open_google_workbook,
    parse_json_list,
    worksheet_to_frame,
)

st.set_page_config(
    page_title="Nationals Practice Load Planner",
    page_icon="⚾",
    layout="wide",
    initial_sidebar_state="expanded",
)

NAVY = "#041E42"
RED = "#C8102E"
LIGHT = "#F5F7FB"
BORDER = "#DCE3ED"
MUTED = "#667085"

st.markdown(
    f"""
    <style>
    [data-testid="stAppViewContainer"] {{background: {LIGHT};}}
    [data-testid="stHeader"] {{background: rgba(245,247,251,.92);}}
    .block-container {{padding-top: 1.35rem; padding-bottom: 3rem; max-width: 1550px;}}
    div[data-testid="stMetric"] {{background: white; border: 1px solid {BORDER}; border-radius: 14px; padding: 14px 16px; box-shadow: 0 1px 2px rgba(16,24,40,.04);}}
    div[data-testid="stForm"] {{background: white; border: 1px solid {BORDER}; border-radius: 16px; padding: 18px;}}
    div[data-testid="stDataFrame"], div[data-testid="stDataEditor"] {{background: white; border-radius: 12px;}}
    .hero {{background: linear-gradient(115deg, {NAVY}, #0A326B); color: white; padding: 22px 26px; border-radius: 18px; margin-bottom: 18px; box-shadow: 0 8px 22px rgba(4,30,66,.16);}}
    .hero-eyebrow {{font-size: .72rem; letter-spacing: .16em; font-weight: 800; color: #F3A6B3;}}
    .hero-title {{font-size: 1.85rem; font-weight: 800; margin-top: 4px;}}
    .hero-sub {{font-size: .92rem; color: #DCE7F7; margin-top: 6px; max-width: 900px;}}
    .section-card {{background: white; border: 1px solid {BORDER}; border-radius: 14px; padding: 16px 18px;}}
    .muted {{color: {MUTED}; font-size: .86rem;}}
    .status-good {{background:#ECFDF3; border:1px solid #A6F4C5; color:#067647; border-radius:10px; padding:10px 12px;}}
    .status-warn {{background:#FFFAEB; border:1px solid #FEDF89; color:#B54708; border-radius:10px; padding:10px 12px;}}
    .stTabs [data-baseweb="tab-list"] {{gap: 8px;}}
    .stTabs [data-baseweb="tab"] {{background:white; border:1px solid {BORDER}; border-radius:10px; padding:8px 14px;}}
    .stTabs [aria-selected="true"] {{background:{NAVY}; color:white;}}
    </style>
    """,
    unsafe_allow_html=True,
)

AFFILIATES = [
    "Major League",
    "Rochester",
    "Harrisburg",
    "Wilmington",
    "Fredericksburg",
    "FCL",
    "DSL",
    "Rehab",
    "Other",
]
POSITION_GROUPS = [
    "All Position Players",
    "Catchers",
    "Infielders",
    "Outfielders",
    "Pitchers",
    "Rehab",
    "Individual",
]
PRACTICE_TYPES = ["Full Practice", "Early Work", "Defense", "Baserunning", "Conditioning", "Rehab", "Other"]
DAY_TYPES = ["Low", "Moderate", "High", "Recovery", "Game Day", "Off Day", "Custom"]
CUSTOM_LABEL = "Custom / untracked drill"


def require_access_code() -> None:
    configured = str(get_secret("STAFF_ACCESS_CODE", "") or "").strip()
    if not configured:
        return
    if st.session_state.get("staff_authenticated"):
        return

    st.markdown(
        f"""
        <div class="hero">
          <div class="hero-eyebrow">WASHINGTON NATIONALS</div>
          <div class="hero-title">Practice Load Planner</div>
          <div class="hero-sub">Staff access is required.</div>
        </div>
        """,
        unsafe_allow_html=True,
    )
    with st.form("staff_login"):
        entered = st.text_input("Staff access code", type="password")
        submitted = st.form_submit_button("Open planner", type="primary", width="stretch")
    if submitted:
        if hmac.compare_digest(entered, configured):
            st.session_state.staff_authenticated = True
            st.rerun()
        st.error("The access code was not recognized.")
    st.stop()


def initialize_state() -> None:
    defaults = {
        "practice_blocks": [],
        "plan_name": "Daily Practice",
        "practice_date": date.today(),
        "planner_name": "",
        "affiliate": "FCL",
        "practice_type": "Full Practice",
        "day_type": "Moderate",
        "practice_notes": "",
        "aggregation_method": "median",
        "show_individual_versions": False,
        "loaded_plan_id": "",
    }
    for key, value in defaults.items():
        st.session_state.setdefault(key, value)


def open_book():
    return open_google_workbook(get_sheet_id())


@st.cache_data(ttl=300, show_spinner=False)
def load_profiles_cached() -> pd.DataFrame:
    return load_planning_profiles(open_book())


@st.cache_data(ttl=180, show_spinner=False)
def load_saved_plans_cached() -> pd.DataFrame:
    frame = worksheet_to_frame(open_book(), SHEET_SAVED_PRACTICES)
    numeric = [
        "order",
        "minutes",
        "participation_pct",
        "effective_minutes",
        "hsr_per_min",
        "accels_per_min",
        "estimated_hsr_m",
        "estimated_accels",
    ]
    for column in numeric:
        if column in frame.columns:
            frame[column] = pd.to_numeric(frame[column], errors="coerce")
    return frame


def safe_filename(value: str) -> str:
    clean = re.sub(r"[^A-Za-z0-9_-]+", "_", str(value or "Practice")).strip("_")
    return clean or "Practice"


def as_float(value, default: float = 0.0) -> float:
    try:
        number = float(value)
        return default if pd.isna(number) else number
    except Exception:
        return default


def as_int(value, default: int = 0) -> int:
    return int(round(as_float(value, float(default))))


def confidence_label(samples: float) -> str:
    samples = as_float(samples, 0.0)
    if samples >= 50:
        return "High"
    if samples >= 20:
        return "Moderate"
    return "Limited"


def reset_current_plan() -> None:
    st.session_state.practice_blocks = []
    st.session_state.loaded_plan_id = ""
    st.session_state.plan_name = "Daily Practice"
    st.session_state.practice_date = date.today()
    st.session_state.practice_notes = ""


def pdf_bytes(
    plan_name: str,
    practice_date: str,
    affiliate: str,
    practice_type: str,
    day_type: str,
    planner_name: str,
    method: str,
    practice_notes: str,
    blocks: pd.DataFrame,
    summary: pd.DataFrame,
) -> bytes:
    buffer = io.BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=landscape(letter),
        rightMargin=0.35 * inch,
        leftMargin=0.35 * inch,
        topMargin=0.35 * inch,
        bottomMargin=0.35 * inch,
    )
    styles = getSampleStyleSheet()
    title_style = ParagraphStyle(
        "TitleCustom",
        parent=styles["Title"],
        fontName="Helvetica-Bold",
        fontSize=18,
        leading=22,
        textColor=colors.HexColor(NAVY),
        alignment=TA_LEFT,
    )
    body_style = ParagraphStyle(
        "BodySmall",
        parent=styles["BodyText"],
        fontName="Helvetica",
        fontSize=7,
        leading=8.5,
    )
    header_style = ParagraphStyle(
        "HeaderSmall",
        parent=body_style,
        fontName="Helvetica-Bold",
        textColor=colors.white,
    )

    subtitle = (
        f"{affiliate} | {practice_date} | {practice_type} | {day_type} day | "
        f"Planner: {planner_name or 'Unassigned'} | Historical method: {method.title()}"
    )
    story = [
        Paragraph(plan_name or "Practice Load Plan", title_style),
        Paragraph(subtitle, body_style),
    ]
    if practice_notes.strip():
        story.extend([Spacer(1, 0.06 * inch), Paragraph(f"Notes: {practice_notes}", body_style)])
    story.append(Spacer(1, 0.14 * inch))

    summary_columns = ["position_group", "scheduled_minutes", "effective_minutes", "estimated_hsr_m", "estimated_accels"]
    summary_headers = ["Position Group", "Scheduled Min", "Effective Min", "Est. HSR (m)", "Est. Accels"]
    summary_data = [[Paragraph(header, header_style) for header in summary_headers]]
    for _, row in summary.iterrows():
        summary_data.append([Paragraph(str(row.get(column, "")), body_style) for column in summary_columns])
    summary_table = Table(summary_data, colWidths=[2.2 * inch, 1.15 * inch, 1.15 * inch, 1.15 * inch, 1.15 * inch])
    summary_table.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor(NAVY)),
                ("GRID", (0, 0), (-1, -1), 0.3, colors.HexColor("#CBD5E1")),
                ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F8FAFC")]),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING", (0, 0), (-1, -1), 4),
                ("RIGHTPADDING", (0, 0), (-1, -1), 4),
                ("TOPPADDING", (0, 0), (-1, -1), 4),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
            ]
        )
    )
    story.extend([summary_table, Spacer(1, 0.18 * inch)])

    block_columns = [
        "order",
        "block_name",
        "position_group",
        "profile_name",
        "minutes",
        "participation_pct",
        "estimated_hsr_m",
        "estimated_accels",
        "notes",
    ]
    block_headers = ["#", "Block", "Group", "Load Profile", "Min", "Participation %", "Est. HSR", "Est. Accels", "Notes"]
    block_data = [[Paragraph(header, header_style) for header in block_headers]]
    for _, row in blocks.iterrows():
        block_data.append([Paragraph(str(row.get(column, "")), body_style) for column in block_columns])
    block_table = Table(
        block_data,
        colWidths=[0.35 * inch, 1.25 * inch, 1.05 * inch, 2.0 * inch, 0.45 * inch, 0.75 * inch, 0.7 * inch, 0.7 * inch, 1.55 * inch],
        repeatRows=1,
    )
    block_table.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor(RED)),
                ("GRID", (0, 0), (-1, -1), 0.25, colors.HexColor("#CBD5E1")),
                ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F8FAFC")]),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING", (0, 0), (-1, -1), 3),
                ("RIGHTPADDING", (0, 0), (-1, -1), 3),
                ("TOPPADDING", (0, 0), (-1, -1), 3),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
            ]
        )
    )
    story.append(block_table)
    doc.build(story)
    buffer.seek(0)
    return buffer.getvalue()


def normalized_blocks_from_editor(edited: pd.DataFrame, label_to_key: dict[str, str]) -> list[dict]:
    rows: list[dict] = []
    for index, item in enumerate(edited.to_dict("records"), start=1):
        label = str(item.get("profile_label") or CUSTOM_LABEL)
        profile_key = "__custom__" if label == CUSTOM_LABEL else label_to_key.get(label, "")
        if not profile_key:
            continue
        rows.append(
            {
                "block_id": str(item.get("block_id") or uuid.uuid4()),
                "order": as_int(item.get("order"), index),
                "block_name": str(item.get("block_name") or "").strip(),
                "position_group": str(item.get("position_group") or "All Position Players"),
                "profile_key": profile_key,
                "profile_label": label,
                "custom_profile_name": str(item.get("block_name") or "Custom / Untracked"),
                "custom_hsr_per_min": as_float(item.get("custom_hsr_per_min"), 0.0),
                "custom_accels_per_min": as_float(item.get("custom_accels_per_min"), 0.0),
                "minutes": as_float(item.get("minutes"), 0.0),
                "participation_pct": as_float(item.get("participation_pct"), 100.0),
                "notes": str(item.get("notes") or ""),
            }
        )
    return rows


def load_saved_plan_into_state(selected_saved: pd.DataFrame, profiles: pd.DataFrame, label_by_key: dict[str, str]) -> None:
    first = selected_saved.iloc[0]
    st.session_state.plan_name = str(first.get("plan_name") or "Daily Practice")
    try:
        st.session_state.practice_date = pd.to_datetime(first.get("practice_date")).date()
    except Exception:
        st.session_state.practice_date = date.today()
    st.session_state.planner_name = str(first.get("planner_name") or "")
    loaded_affiliate = str(first.get("affiliate") or "FCL")
    loaded_practice_type = str(first.get("practice_type") or "Full Practice")
    loaded_day_type = str(first.get("day_type") or "Moderate")
    st.session_state.affiliate = loaded_affiliate if loaded_affiliate in AFFILIATES else "Other"
    st.session_state.practice_type = loaded_practice_type if loaded_practice_type in PRACTICE_TYPES else "Other"
    st.session_state.day_type = loaded_day_type if loaded_day_type in DAY_TYPES else "Custom"
    st.session_state.practice_notes = str(first.get("practice_notes") or "")
    loaded_method = str(first.get("aggregation_method") or "median").lower()
    st.session_state.aggregation_method = loaded_method if loaded_method in {"median", "mean"} else "median"
    st.session_state.loaded_plan_id = str(first.get("plan_id") or "")

    valid_keys = set(profiles["profile_key"].astype(str))
    loaded: list[dict] = []
    for _, row in selected_saved.sort_values("order").iterrows():
        profile_key = str(row.get("profile_key") or "")
        is_custom = profile_key not in valid_keys or str(row.get("profile_type") or "").lower() == "custom"
        if is_custom:
            profile_key = "__custom__"
            profile_label = CUSTOM_LABEL
        else:
            profile_label = label_by_key.get(profile_key, CUSTOM_LABEL)
        loaded.append(
            {
                "block_id": str(uuid.uuid4()),
                "order": as_int(row.get("order"), len(loaded) + 1),
                "block_name": str(row.get("block_name") or ""),
                "position_group": (
                    str(row.get("position_group") or "All Position Players")
                    if str(row.get("position_group") or "All Position Players") in POSITION_GROUPS
                    else "Individual"
                ),
                "profile_key": profile_key,
                "profile_label": profile_label,
                "custom_profile_name": str(row.get("profile_name") or row.get("block_name") or "Custom / Untracked"),
                "custom_hsr_per_min": as_float(row.get("hsr_per_min"), 0.0) if is_custom else 0.0,
                "custom_accels_per_min": as_float(row.get("accels_per_min"), 0.0) if is_custom else 0.0,
                "minutes": as_float(row.get("minutes"), 0.0),
                "participation_pct": as_float(row.get("participation_pct"), 100.0),
                "notes": str(row.get("notes") or ""),
            }
        )
    st.session_state.practice_blocks = loaded


require_access_code()
initialize_state()

st.markdown(
    """
    <div class="hero">
      <div class="hero-eyebrow">WASHINGTON NATIONALS · PERFORMANCE</div>
      <div class="hero-title">Practice Load Planner</div>
      <div class="hero-sub">Build, estimate, save, and share position-group practice plans from the centralized drill-load database.</div>
    </div>
    """,
    unsafe_allow_html=True,
)

try:
    profiles = load_profiles_cached()
except Exception as exc:
    st.error(f"Could not load the planning database from Google Sheets: {exc}")
    st.stop()

if profiles.empty:
    st.warning("The planning database is empty. An administrator must run the data-sync app first.")
    st.stop()

if "visible_default" not in profiles.columns:
    profiles["visible_default"] = True
if "source_drills" not in profiles.columns:
    profiles["source_drills"] = [[] for _ in range(len(profiles))]
profiles = clean_numeric_columns(profiles)
profiles["profile_name"] = profiles["profile_name"].fillna("").astype(str)
if "category" not in profiles.columns:
    profiles["category"] = "General"
if "profile_type" not in profiles.columns:
    profiles["profile_type"] = "Individual"
profiles["category"] = profiles["category"].fillna("General").astype(str)
profiles["profile_type"] = profiles["profile_type"].fillna("Individual").astype(str)
profiles["selector_label"] = profiles.apply(
    lambda row: f"{row['profile_name']} · {row['category']} · {row['profile_type']}", axis=1
)
duplicate_labels = profiles["selector_label"].duplicated(keep=False)
profiles.loc[duplicate_labels, "selector_label"] = profiles.loc[duplicate_labels].apply(
    lambda row: f"{row['selector_label']} · {str(row['profile_key'])[-6:]}", axis=1
)
profiles = profiles.drop_duplicates("profile_key").sort_values(
    ["display_order", "category", "profile_name"], na_position="last"
)

visible_profiles = profiles.copy()
if not st.session_state.show_individual_versions:
    visible_profiles = visible_profiles[visible_profiles["visible_default"] == True].copy()  # noqa: E712

all_label_to_key = dict(zip(profiles["selector_label"], profiles["profile_key"].astype(str)))
all_label_by_key = {value: key for key, value in all_label_to_key.items()}
visible_label_to_key = dict(zip(visible_profiles["selector_label"], visible_profiles["profile_key"].astype(str)))
profile_lookup = profiles.set_index("profile_key").to_dict("index")

with st.sidebar:
    st.markdown("### Plan details")
    st.text_input("Practice name", key="plan_name")
    st.date_input("Practice date", key="practice_date")
    st.selectbox("Affiliate / group", AFFILIATES, key="affiliate")
    st.text_input("Planner name", key="planner_name")
    st.selectbox("Practice type", PRACTICE_TYPES, key="practice_type")
    st.selectbox("Day type", DAY_TYPES, key="day_type")
    st.radio(
        "Historical estimate",
        options=["median", "mean"],
        format_func=str.title,
        horizontal=True,
        key="aggregation_method",
    )
    st.text_area("Practice-level notes", key="practice_notes", height=90)
    st.checkbox(
        "Show individual versions inside combined profiles",
        key="show_individual_versions",
        help="Combined profiles are shown by default. Turn this on when a specific drill version is needed.",
    )
    if st.button("Refresh drill database", width="stretch"):
        load_profiles_cached.clear()
        st.rerun()
    st.button(
        "Start a new practice",
        width="stretch",
        on_click=reset_current_plan,
    )
    if str(get_secret("STAFF_ACCESS_CODE", "") or "").strip() and st.button("Sign out", width="stretch"):
        st.session_state.staff_authenticated = False
        st.rerun()

build_tab, saved_tab, library_tab, guide_tab = st.tabs(
    ["Build Practice", "Saved Practices", "Drill Library", "Staff Guide"]
)

with build_tab:
    top_left, top_right = st.columns([2.2, 1])
    with top_left:
        st.subheader("Add a practice block")
        mode = st.radio(
            "Load source",
            ["Historical drill profile", "Custom / untracked drill"],
            horizontal=True,
            label_visibility="collapsed",
        )

        selected_profile_label = CUSTOM_LABEL
        selected_profile = None
        if mode == "Historical drill profile":
            categories = ["All categories"] + sorted(visible_profiles["category"].dropna().unique().tolist())
            category_filter = st.selectbox("Filter drill category", categories)
            filtered_profiles = visible_profiles.copy()
            if category_filter != "All categories":
                filtered_profiles = filtered_profiles[filtered_profiles["category"] == category_filter]
            search = st.text_input("Search drill profiles", placeholder="Type part of a drill name")
            if search.strip():
                filtered_profiles = filtered_profiles[
                    filtered_profiles["profile_name"].str.contains(search.strip(), case=False, na=False)
                ]
            available_labels = filtered_profiles["selector_label"].tolist()
            if not available_labels:
                st.warning("No profiles match the current filter.")
            else:
                selected_profile_label = st.selectbox("Drill / combined profile", available_labels)
                selected_key = visible_label_to_key[selected_profile_label]
                selected_profile = profile_lookup.get(selected_key, {})
        else:
            selected_key = "__custom__"

        with st.form("add_block_form", clear_on_submit=False):
            row1 = st.columns([1.35, 1.1, 0.65, 0.75])
            block_name = row1[0].text_input(
                "Block name",
                placeholder="Uses the profile name when left blank",
            )
            selected_groups = row1[1].multiselect(
                "Position group(s)",
                POSITION_GROUPS,
                default=["All Position Players"],
            )
            minutes = row1[2].number_input("Minutes", min_value=0.0, max_value=180.0, value=10.0, step=1.0)
            participation_pct = row1[3].number_input(
                "Participation %", min_value=0.0, max_value=100.0, value=100.0, step=5.0
            )

            custom_hsr = 0.0
            custom_accels = 0.0
            if mode == "Custom / untracked drill":
                custom_row = st.columns(2)
                custom_hsr = custom_row[0].number_input("Estimated HSR per minute", min_value=0.0, value=0.0, step=0.1)
                custom_accels = custom_row[1].number_input("Estimated accelerations per minute", min_value=0.0, value=0.0, step=0.1)
            notes = st.text_input("Block notes", placeholder="Optional coaching or participation note")
            add_clicked = st.form_submit_button("Add block to practice", type="primary", width="stretch")

        if add_clicked:
            if not selected_groups:
                st.error("Select at least one position group.")
            elif mode == "Historical drill profile" and not selected_profile:
                st.error("Select a historical drill profile.")
            else:
                default_name = (
                    str(selected_profile.get("profile_name") or "")
                    if selected_profile
                    else "Custom / Untracked"
                )
                for group in selected_groups:
                    st.session_state.practice_blocks.append(
                        {
                            "block_id": str(uuid.uuid4()),
                            "order": len(st.session_state.practice_blocks) + 1,
                            "block_name": block_name.strip() or default_name,
                            "position_group": group,
                            "profile_key": selected_key,
                            "profile_label": selected_profile_label,
                            "custom_profile_name": block_name.strip() or default_name,
                            "custom_hsr_per_min": custom_hsr,
                            "custom_accels_per_min": custom_accels,
                            "minutes": minutes,
                            "participation_pct": participation_pct,
                            "notes": notes.strip(),
                        }
                    )
                st.success(f"Added {len(selected_groups)} practice block row(s).")
                st.rerun()

    with top_right:
        st.subheader("Selected profile")
        if selected_profile:
            estimate_prefix = st.session_state.aggregation_method
            st.metric("HSR per minute", f"{as_float(selected_profile.get(f'{estimate_prefix}_hsr_per_min'), 0.0):.2f} m")
            st.metric("Accelerations per minute", f"{as_float(selected_profile.get(f'{estimate_prefix}_accels_per_min'), 0.0):.2f}")
            st.markdown(
                f"**Category:** {selected_profile.get('category', 'General')}  \n"
                f"**Samples:** {as_int(selected_profile.get('samples'), 0)}  \n"
                f"**Players:** {as_int(selected_profile.get('players'), 0)}  \n"
                f"**Data confidence:** {confidence_label(selected_profile.get('samples', 0))}"
            )
            source_drills = parse_json_list(selected_profile.get("source_drills"))
            if len(source_drills) > 1:
                with st.expander(f"Combined from {len(source_drills)} drills"):
                    for source in source_drills:
                        st.write(f"• {source}")
        else:
            st.info("Custom blocks can be included with zero load or with staff-entered per-minute estimates.")

    st.divider()

    if not st.session_state.practice_blocks:
        st.info("Add the first block above. Select multiple position groups to create the same block for each group in one click.")
    else:
        st.subheader("Practice schedule")
        editor_frame = pd.DataFrame(st.session_state.practice_blocks)
        editor_frame.insert(0, "select", False)
        editable_columns = [
            "select",
            "block_id",
            "order",
            "block_name",
            "position_group",
            "profile_label",
            "minutes",
            "participation_pct",
            "custom_hsr_per_min",
            "custom_accels_per_min",
            "notes",
        ]
        editor_frame = editor_frame[[column for column in editable_columns if column in editor_frame.columns]]
        existing_profile_labels = [
            str(row.get("profile_label") or "")
            for row in st.session_state.practice_blocks
            if str(row.get("profile_label") or "")
        ]
        profile_options = list(dict.fromkeys([CUSTOM_LABEL] + visible_profiles["selector_label"].tolist() + existing_profile_labels))
        edited = st.data_editor(
            editor_frame,
            key="practice_editor",
            width="stretch",
            hide_index=True,
            num_rows="dynamic",
            column_config={
                "select": st.column_config.CheckboxColumn("Select", help="Use for duplicate or remove actions"),
                "block_id": None,
                "order": st.column_config.NumberColumn("Order", min_value=1, step=1, required=True),
                "position_group": st.column_config.SelectboxColumn("Position group", options=POSITION_GROUPS, required=True),
                "profile_label": st.column_config.SelectboxColumn("Load profile", options=profile_options, required=True, width="large"),
                "minutes": st.column_config.NumberColumn("Minutes", min_value=0.0, max_value=180.0, step=1.0, required=True),
                "participation_pct": st.column_config.NumberColumn("Participation %", min_value=0.0, max_value=100.0, step=5.0, required=True),
                "custom_hsr_per_min": st.column_config.NumberColumn("Custom HSR/min", min_value=0.0, step=0.1),
                "custom_accels_per_min": st.column_config.NumberColumn("Custom Accels/min", min_value=0.0, step=0.1),
                "notes": st.column_config.TextColumn("Notes", width="large"),
            },
        )

        selected_flags = edited.get("select", pd.Series(False, index=edited.index)).fillna(False).astype(bool)
        working = edited.drop(columns=["select"], errors="ignore")
        st.session_state.practice_blocks = normalized_blocks_from_editor(working, all_label_to_key)

        controls = st.columns([1, 1, 1, 1, 4])
        if controls[0].button("Duplicate selected", width="stretch"):
            selected_rows = working[selected_flags].to_dict("records")
            for item in selected_rows:
                copied = normalized_blocks_from_editor(pd.DataFrame([item]), all_label_to_key)
                if copied:
                    copied[0]["block_id"] = str(uuid.uuid4())
                    copied[0]["order"] = len(st.session_state.practice_blocks) + 1
                    st.session_state.practice_blocks.append(copied[0])
            st.rerun()
        if controls[1].button("Remove selected", width="stretch"):
            remove_ids = set(working.loc[selected_flags, "block_id"].astype(str)) if "block_id" in working else set()
            st.session_state.practice_blocks = [
                row for row in st.session_state.practice_blocks if str(row.get("block_id")) not in remove_ids
            ]
            st.rerun()
        if controls[2].button("Re-number", width="stretch"):
            for index, row in enumerate(sorted(st.session_state.practice_blocks, key=lambda x: x.get("order", 999)), start=1):
                row["order"] = index
            st.rerun()
        if controls[3].button("Clear all", width="stretch"):
            st.session_state.practice_blocks = []
            st.rerun()

        block_frame, summary_frame = calculate_practice(
            st.session_state.practice_blocks,
            profiles,
            st.session_state.aggregation_method,
        )

        if not block_frame.empty:
            st.markdown("### Estimated loads")
            metrics = st.columns(5)
            metrics[0].metric("Practice blocks", f"{len(block_frame):,}")
            metrics[1].metric("Position groups", f"{summary_frame['position_group'].nunique():,}")
            metrics[2].metric("Effective minutes", f"{summary_frame['effective_minutes'].sum():.1f}")
            metrics[3].metric("Estimated HSR", f"{summary_frame['estimated_hsr_m'].sum():.0f} m")
            metrics[4].metric("Estimated accelerations", f"{summary_frame['estimated_accels'].sum():.1f}")

            display_summary = summary_frame.copy()
            display_summary["HSR middle 50%"] = display_summary.apply(
                lambda row: f"{row['hsr_middle_50_low_m']:.0f}–{row['hsr_middle_50_high_m']:.0f} m", axis=1
            )
            display_summary["Accel middle 50%"] = display_summary.apply(
                lambda row: f"{row['accels_middle_50_low']:.1f}–{row['accels_middle_50_high']:.1f}", axis=1
            )
            st.dataframe(
                display_summary[
                    [
                        "position_group",
                        "blocks",
                        "scheduled_minutes",
                        "effective_minutes",
                        "estimated_hsr_m",
                        "HSR middle 50%",
                        "estimated_accels",
                        "Accel middle 50%",
                    ]
                ],
                width="stretch",
                hide_index=True,
            )

            chart_left, chart_right = st.columns(2)
            with chart_left:
                st.caption("Estimated HSR by position group")
                st.bar_chart(summary_frame.set_index("position_group")["estimated_hsr_m"])
            with chart_right:
                st.caption("Estimated accelerations by position group")
                st.bar_chart(summary_frame.set_index("position_group")["estimated_accels"])

            checks: list[str] = []
            if not st.session_state.planner_name.strip():
                checks.append("Planner name is blank.")
            if (block_frame["minutes"] <= 0).any():
                checks.append("At least one block has zero minutes.")
            low_sample_keys = {
                key
                for key in block_frame["profile_key"].astype(str)
                if key in profile_lookup and as_float(profile_lookup[key].get("samples"), 0.0) < 10
            }
            if low_sample_keys:
                checks.append(f"{len(low_sample_keys)} selected profile(s) have fewer than 10 historical observations.")
            if checks:
                st.markdown("<div class='status-warn'><b>Review before sharing</b><br>" + "<br>".join(checks) + "</div>", unsafe_allow_html=True)
            else:
                st.markdown("<div class='status-good'><b>Plan check complete.</b> Required fields and block durations are populated.</div>", unsafe_allow_html=True)

            with st.expander("Calculated block details"):
                st.dataframe(
                    block_frame[
                        [
                            "order",
                            "block_name",
                            "position_group",
                            "profile_name",
                            "minutes",
                            "participation_pct",
                            "effective_minutes",
                            "hsr_per_min",
                            "estimated_hsr_m",
                            "accels_per_min",
                            "estimated_accels",
                            "notes",
                        ]
                    ],
                    width="stretch",
                    hide_index=True,
                )

            export = st.columns([1, 1, 1.2, 3])
            base_filename = f"{safe_filename(st.session_state.plan_name)}_{st.session_state.practice_date.isoformat()}"
            export[0].download_button(
                "Download CSV",
                data=dataframe_csv_bytes(block_frame),
                file_name=f"{base_filename}.csv",
                mime="text/csv",
                width="stretch",
            )
            export[1].download_button(
                "Download PDF",
                data=pdf_bytes(
                    st.session_state.plan_name,
                    st.session_state.practice_date.isoformat(),
                    st.session_state.affiliate,
                    st.session_state.practice_type,
                    st.session_state.day_type,
                    st.session_state.planner_name,
                    st.session_state.aggregation_method,
                    st.session_state.practice_notes,
                    block_frame,
                    summary_frame,
                ),
                file_name=f"{base_filename}.pdf",
                mime="application/pdf",
                width="stretch",
            )
            if export[2].button("Save shared practice", type="primary", width="stretch"):
                if not st.session_state.plan_name.strip():
                    st.error("Enter a practice name before saving.")
                else:
                    try:
                        saved_rows = build_saved_plan_rows(
                            plan_name=st.session_state.plan_name,
                            practice_date=st.session_state.practice_date.isoformat(),
                            planner_name=st.session_state.planner_name,
                            aggregation_method=st.session_state.aggregation_method,
                            block_frame=block_frame,
                            affiliate=st.session_state.affiliate,
                            practice_type=st.session_state.practice_type,
                            day_type=st.session_state.day_type,
                            practice_notes=st.session_state.practice_notes,
                        )
                        append_frame(open_book(), SHEET_SAVED_PRACTICES, saved_rows)
                        load_saved_plans_cached.clear()
                        st.success("Practice saved to the shared Google Sheet.")
                    except Exception as exc:
                        st.error(f"Could not save the practice: {exc}")

with saved_tab:
    st.subheader("Saved practice plans")
    try:
        saved = load_saved_plans_cached()
    except Exception as exc:
        st.error(f"Could not load saved practices: {exc}")
        saved = pd.DataFrame()

    if saved.empty or "plan_id" not in saved.columns:
        st.info("No practices have been saved yet.")
    else:
        for column in ["affiliate", "practice_type", "day_type", "planner_name"]:
            if column not in saved.columns:
                saved[column] = ""
        filters = st.columns([1, 1, 1, 1.2])
        affiliate_filter = filters[0].selectbox("Affiliate", ["All"] + sorted(saved["affiliate"].dropna().astype(str).unique().tolist()))
        start_filter = filters[1].date_input("From", value=date.today() - timedelta(days=30))
        end_filter = filters[2].date_input("Through", value=date.today() + timedelta(days=30))
        saved_search = filters[3].text_input("Search plan or planner")

        filtered_saved = saved.copy()
        saved_dates = pd.to_datetime(filtered_saved["practice_date"], errors="coerce").dt.date
        filtered_saved = filtered_saved[(saved_dates >= start_filter) & (saved_dates <= end_filter)]
        if affiliate_filter != "All":
            filtered_saved = filtered_saved[filtered_saved["affiliate"] == affiliate_filter]
        if saved_search.strip():
            mask = (
                filtered_saved["plan_name"].astype(str).str.contains(saved_search.strip(), case=False, na=False)
                | filtered_saved["planner_name"].astype(str).str.contains(saved_search.strip(), case=False, na=False)
            )
            filtered_saved = filtered_saved[mask]

        if filtered_saved.empty:
            st.info("No saved practices match the current filters.")
        else:
            plan_index = (
                filtered_saved.groupby("plan_id", as_index=False)
                .agg(
                    plan_name=("plan_name", "first"),
                    practice_date=("practice_date", "first"),
                    affiliate=("affiliate", "first"),
                    practice_type=("practice_type", "first"),
                    day_type=("day_type", "first"),
                    planner_name=("planner_name", "first"),
                    saved_at=("saved_at", "first"),
                    blocks=("block_name", "count"),
                    estimated_hsr_m=("estimated_hsr_m", "sum"),
                    estimated_accels=("estimated_accels", "sum"),
                )
                .sort_values(["practice_date", "saved_at"], ascending=False)
            )
            plan_index["label"] = plan_index.apply(
                lambda row: (
                    f"{row['practice_date']} · {row['affiliate'] or 'Unassigned'} · "
                    f"{row['plan_name']} · {row['planner_name'] or 'Unassigned'}"
                ),
                axis=1,
            )
            selected_plan_id = st.selectbox(
                "Choose a saved practice",
                options=plan_index["plan_id"].tolist(),
                format_func=lambda value: plan_index.loc[plan_index["plan_id"] == value, "label"].iloc[0],
            )
            selected_saved = filtered_saved[filtered_saved["plan_id"] == selected_plan_id].copy()
            selected_meta = plan_index[plan_index["plan_id"] == selected_plan_id].iloc[0]
            summary_metrics = st.columns(4)
            summary_metrics[0].metric("Blocks", int(selected_meta["blocks"]))
            summary_metrics[1].metric("Estimated HSR", f"{float(selected_meta['estimated_hsr_m']):.0f} m")
            summary_metrics[2].metric("Estimated accels", f"{float(selected_meta['estimated_accels']):.1f}")
            summary_metrics[3].metric("Day type", str(selected_meta["day_type"] or "Not set"))
            st.dataframe(
                selected_saved[
                    [
                        column
                        for column in [
                            "order",
                            "block_name",
                            "position_group",
                            "profile_name",
                            "minutes",
                            "participation_pct",
                            "estimated_hsr_m",
                            "estimated_accels",
                            "notes",
                        ]
                        if column in selected_saved.columns
                    ]
                ],
                width="stretch",
                hide_index=True,
            )
            st.button(
                "Load as an editable copy",
                type="primary",
                on_click=load_saved_plan_into_state,
                args=(selected_saved, profiles, all_label_by_key),
            )

with library_tab:
    st.subheader("Central drill-load library")
    filter_row = st.columns([1, 1, 1.3])
    category_options = sorted(profiles["category"].dropna().astype(str).unique().tolist())
    selected_categories = filter_row[0].multiselect("Categories", category_options, default=category_options)
    type_options = sorted(profiles["profile_type"].dropna().astype(str).unique().tolist())
    selected_types = filter_row[1].multiselect("Profile types", type_options, default=type_options)
    library_search = filter_row[2].text_input("Search profile or source drill")

    library = profiles.copy()
    if selected_categories:
        library = library[library["category"].isin(selected_categories)]
    if selected_types:
        library = library[library["profile_type"].isin(selected_types)]
    library["source_drills_display"] = library["source_drills"].apply(lambda value: " | ".join(parse_json_list(value)))
    if library_search.strip():
        search_value = library_search.strip()
        library = library[
            library["profile_name"].str.contains(search_value, case=False, na=False)
            | library["source_drills_display"].str.contains(search_value, case=False, na=False)
        ]
    library["confidence"] = library["samples"].apply(confidence_label)
    columns = [
        "profile_name",
        "profile_type",
        "category",
        "confidence",
        "samples",
        "players",
        "sessions",
        "median_hsr_per_min",
        "median_accels_per_min",
        "mean_hsr_per_min",
        "mean_accels_per_min",
        "source_drills_display",
    ]
    st.dataframe(
        library[[column for column in columns if column in library.columns]],
        width="stretch",
        hide_index=True,
        column_config={
            "median_hsr_per_min": st.column_config.NumberColumn("Median HSR/min", format="%.2f"),
            "median_accels_per_min": st.column_config.NumberColumn("Median Accels/min", format="%.2f"),
            "mean_hsr_per_min": st.column_config.NumberColumn("Mean HSR/min", format="%.2f"),
            "mean_accels_per_min": st.column_config.NumberColumn("Mean Accels/min", format="%.2f"),
            "source_drills_display": st.column_config.TextColumn("Source drills", width="large"),
        },
    )
    st.caption(
        "Confidence labels are based only on the number of historical observations: Limited <20, Moderate 20–49, High 50+."
    )

with guide_tab:
    st.subheader("Staff workflow")
    st.markdown(
        """
        1. Complete the plan details in the left sidebar.
        2. Filter and select a historical drill profile, or choose a custom/untracked drill.
        3. Select one or more position groups, enter the expected duration and participation, and add the block.
        4. Edit, duplicate, remove, or re-order rows in the schedule table.
        5. Review the position-group estimates and historical middle-50% ranges.
        6. Download the plan or save it to the shared practice database.

        **How participation works:** a 10-minute block at 50% participation is calculated as five effective minutes.

        **Combined profiles:** profiles built from similar drill names appear before individual versions. The individual versions can be shown from the sidebar.

        **Custom drills:** use zero rates when a block should appear on the schedule but should not add projected GPS load. Staff-entered rates can also be used when a reasonable estimate is known.
        """
    )
