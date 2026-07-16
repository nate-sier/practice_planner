from __future__ import annotations

import hmac
import io
import json
import re
import uuid
from datetime import date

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
    worksheet_to_frame,
)

st.set_page_config(
    page_title="Nationals Practice Planner",
    page_icon="⚾",
    layout="wide",
    initial_sidebar_state="collapsed",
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
    [data-testid="stHeader"] {{background: rgba(245,247,251,.94);}}
    .block-container {{padding-top: 1.25rem; padding-bottom: 3rem; max-width: 1180px;}}
    div[data-testid="stMetric"] {{background: white; border: 1px solid {BORDER}; border-radius: 14px; padding: 14px 16px;}}
    div[data-testid="stForm"] {{background: white; border: 1px solid {BORDER}; border-radius: 16px; padding: 18px;}}
    div[data-testid="stDataFrame"], div[data-testid="stDataEditor"] {{background: white; border-radius: 12px;}}
    .hero {{background: linear-gradient(115deg, {NAVY}, #0A326B); color: white; padding: 21px 25px; border-radius: 18px; margin-bottom: 18px; box-shadow: 0 8px 22px rgba(4,30,66,.16);}}
    .hero-eyebrow {{font-size: .72rem; letter-spacing: .16em; font-weight: 800; color: #F3A6B3;}}
    .hero-title {{font-size: 1.8rem; font-weight: 800; margin-top: 4px;}}
    .hero-sub {{font-size: .94rem; color: #DCE7F7; margin-top: 6px;}}
    .muted {{color: {MUTED}; font-size: .88rem;}}
    .stTabs [data-baseweb="tab-list"] {{gap: 8px;}}
    .stTabs [data-baseweb="tab"] {{background:white; border:1px solid {BORDER}; border-radius:10px; padding:8px 14px;}}
    .stTabs [aria-selected="true"] {{background:{NAVY}; color:white;}}
    </style>
    """,
    unsafe_allow_html=True,
)


def require_access_code() -> None:
    configured = str(get_secret("STAFF_ACCESS_CODE", "") or "").strip()
    if not configured or st.session_state.get("staff_authenticated"):
        return

    st.markdown(
        """
        <div class="hero">
          <div class="hero-eyebrow">WASHINGTON NATIONALS</div>
          <div class="hero-title">Practice Planner</div>
          <div class="hero-sub">Staff access is required.</div>
        </div>
        """,
        unsafe_allow_html=True,
    )
    with st.form("staff_login"):
        entered = st.text_input("Staff access code", type="password")
        submitted = st.form_submit_button("Open planner", type="primary", use_container_width=True)
    if submitted:
        if hmac.compare_digest(entered, configured):
            st.session_state.staff_authenticated = True
            st.rerun()
        st.error("The access code was not recognized.")
    st.stop()


def initialize_state() -> None:
    st.session_state.setdefault("practice_blocks", [])
    st.session_state.setdefault("aggregation_method", "median")
    st.session_state.setdefault("save_name", f"Practice {date.today().strftime('%b %d')}")
    st.session_state.setdefault("save_date", date.today())
    st.session_state.setdefault("position_mode", "Infield")
    st.session_state.setdefault("target_rule", "Minimum")
    st.session_state.setdefault("infield_target_value", 10.0)
    st.session_state.setdefault("outfield_target_value", 30.0)


def open_book():
    return open_google_workbook(get_sheet_id())


@st.cache_data(ttl=300, show_spinner=False)
def load_profiles_cached() -> pd.DataFrame:
    return load_planning_profiles(open_book())


@st.cache_data(ttl=180, show_spinner=False)
def load_saved_plans_cached() -> pd.DataFrame:
    frame = worksheet_to_frame(open_book(), SHEET_SAVED_PRACTICES)
    for column in ["order", "minutes", "estimated_hsr_m", "estimated_accels"]:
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


def make_pdf(
    plan_name: str,
    practice_date: str,
    blocks: pd.DataFrame,
    position_mode: str,
    target_rule: str,
    target_value: float,
) -> bytes:
    buffer = io.BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=landscape(letter),
        rightMargin=0.45 * inch,
        leftMargin=0.45 * inch,
        topMargin=0.4 * inch,
        bottomMargin=0.4 * inch,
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
        fontSize=8,
        leading=10,
    )
    header_style = ParagraphStyle(
        "HeaderSmall",
        parent=body_style,
        fontName="Helvetica-Bold",
        textColor=colors.white,
    )

    metric_label = "Total Accelerations" if position_mode == "Infield" else "HSR (m)"
    projected_total = (
        blocks["estimated_accels"].sum()
        if position_mode == "Infield"
        else blocks["estimated_hsr_m"].sum()
    )
    story = [
        Paragraph(plan_name or "Practice Plan", title_style),
        Paragraph(
            f"Practice date: {practice_date} &nbsp;&nbsp; | &nbsp;&nbsp; "
            f"Group: {position_mode} &nbsp;&nbsp; | &nbsp;&nbsp; "
            f"{target_rule} target: {target_value:.1f} {metric_label}",
            body_style,
        ),
        Spacer(1, 0.15 * inch),
    ]

    if position_mode == "Infield":
        headers = ["#", "Drill", "Minutes", "Estimated Accelerations"]
        columns = ["order", "profile_name", "minutes", "estimated_accels"]
        widths = [0.45 * inch, 5.0 * inch, 1.0 * inch, 1.7 * inch]
    else:
        headers = ["#", "Drill", "Minutes", "Estimated HSR (m)"]
        columns = ["order", "profile_name", "minutes", "estimated_hsr_m"]
        widths = [0.45 * inch, 5.0 * inch, 1.0 * inch, 1.7 * inch]
    table_data = [[Paragraph(header, header_style) for header in headers]]
    for _, row in blocks.iterrows():
        table_data.append(
            [Paragraph(str(row.get(column, "")), body_style) for column in columns]
        )

    table = Table(
        table_data,
        colWidths=widths,
        repeatRows=1,
    )
    table.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor(RED)),
                ("GRID", (0, 0), (-1, -1), 0.3, colors.HexColor("#CBD5E1")),
                ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F8FAFC")]),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING", (0, 0), (-1, -1), 5),
                ("RIGHTPADDING", (0, 0), (-1, -1), 5),
                ("TOPPADDING", (0, 0), (-1, -1), 5),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
            ]
        )
    )
    story.append(table)
    story.append(Spacer(1, 0.16 * inch))
    if target_rule == "Minimum":
        target_status = "Target met" if projected_total >= target_value else f"{target_value - projected_total:.1f} remaining"
    else:
        target_status = "Within maximum" if projected_total <= target_value else f"{projected_total - target_value:.1f} over maximum"
    story.append(
        Paragraph(
            f"Total planned time: {blocks['minutes'].sum():.0f} min &nbsp;&nbsp; | &nbsp;&nbsp; "
            f"Projected {metric_label}: {projected_total:.1f} &nbsp;&nbsp; | &nbsp;&nbsp; "
            f"{target_status}",
            body_style,
        )
    )
    doc.build(story)
    buffer.seek(0)
    return buffer.getvalue()


def current_target_value() -> float:
    key = "infield_target_value" if st.session_state.position_mode == "Infield" else "outfield_target_value"
    return max(0.0, as_float(st.session_state.get(key), 0.0))


def target_note() -> str:
    return json.dumps(
        {
            "position_mode": st.session_state.position_mode,
            "target_rule": st.session_state.target_rule,
            "target_value": current_target_value(),
        },
        separators=(",", ":"),
    )


def restore_target_from_saved_plan(plan_rows: pd.DataFrame) -> None:
    if plan_rows.empty or "practice_notes" not in plan_rows.columns:
        return
    raw = str(plan_rows.iloc[0].get("practice_notes") or "").strip()
    if not raw:
        return
    try:
        payload = json.loads(raw)
    except Exception:
        return
    position_mode = str(payload.get("position_mode") or "")
    target_rule = str(payload.get("target_rule") or "")
    if position_mode in {"Infield", "Outfield"}:
        st.session_state.position_mode = position_mode
    if target_rule in {"Minimum", "Maximum"}:
        st.session_state.target_rule = target_rule
    value = max(0.0, as_float(payload.get("target_value"), 0.0))
    if position_mode == "Outfield":
        st.session_state.outfield_target_value = value
    elif position_mode == "Infield":
        st.session_state.infield_target_value = value


def build_label_maps(profiles: pd.DataFrame, position_mode: str | None = None) -> tuple[pd.DataFrame, dict[str, str], dict[str, str]]:
    visible = profiles.copy()
    if position_mode and "position_tag" in visible.columns:
        allowed = {position_mode, "Both"}
        visible = visible[visible["position_tag"].fillna("Both").astype(str).isin(allowed)].copy()
    if "visible_default" in visible.columns:
        visible = visible[visible["visible_default"] == True].copy()  # noqa: E712
    visible["profile_name"] = visible["profile_name"].fillna("").astype(str)
    if "category" not in visible.columns:
        visible["category"] = "General"
    visible["category"] = visible["category"].fillna("General").astype(str)
    visible["display_label"] = visible["profile_name"]

    duplicated = visible["display_label"].duplicated(keep=False)
    visible.loc[duplicated, "display_label"] = visible.loc[duplicated].apply(
        lambda row: f"{row['profile_name']} ({row['category']})", axis=1
    )
    duplicated = visible["display_label"].duplicated(keep=False)
    visible.loc[duplicated, "display_label"] = visible.loc[duplicated].apply(
        lambda row: f"{row['display_label']} · {str(row['profile_key'])[-5:]}", axis=1
    )
    visible = visible.drop_duplicates("profile_key").sort_values(
        ["category", "profile_name"], na_position="last"
    )
    label_to_key = dict(zip(visible["display_label"], visible["profile_key"].astype(str)))
    key_to_label = {key: label for label, key in label_to_key.items()}
    return visible, label_to_key, key_to_label


def normalize_editor_rows(edited: pd.DataFrame, label_to_key: dict[str, str]) -> list[dict]:
    rows: list[dict] = []
    for index, item in enumerate(edited.to_dict("records"), start=1):
        label = str(item.get("drill") or "").strip()
        key = label_to_key.get(label)
        if not key:
            continue
        rows.append(
            {
                "block_id": str(item.get("block_id") or uuid.uuid4()),
                "order": index,
                "block_name": label,
                "position_group": "Practice",
                "profile_key": key,
                "profile_label": label,
                "minutes": max(0.0, as_float(item.get("minutes"), 0.0)),
                "participation_pct": 100.0,
                "notes": "",
            }
        )
    return rows


def load_saved_plan(plan_rows: pd.DataFrame, key_to_label: dict[str, str]) -> int:
    loaded: list[dict] = []
    for _, row in plan_rows.sort_values("order").iterrows():
        key = str(row.get("profile_key") or "")
        if key not in key_to_label:
            continue
        label = key_to_label[key]
        loaded.append(
            {
                "block_id": str(uuid.uuid4()),
                "order": len(loaded) + 1,
                "block_name": label,
                "position_group": "Practice",
                "profile_key": key,
                "profile_label": label,
                "minutes": max(0.0, as_float(row.get("minutes"), 0.0)),
                "participation_pct": 100.0,
                "notes": "",
            }
        )
    st.session_state.practice_blocks = loaded
    restore_target_from_saved_plan(plan_rows)
    if not plan_rows.empty:
        first = plan_rows.iloc[0]
        st.session_state.save_name = str(first.get("plan_name") or "Practice")
        try:
            st.session_state.save_date = pd.to_datetime(first.get("practice_date")).date()
        except Exception:
            st.session_state.save_date = date.today()
    return len(loaded)


require_access_code()
initialize_state()

st.markdown(
    """
    <div class="hero">
      <div class="hero-eyebrow">WASHINGTON NATIONALS · PERFORMANCE</div>
      <div class="hero-title">Practice Planner</div>
      <div class="hero-sub">Choose the position group and target, then add drills and minutes.</div>
    </div>
    """,
    unsafe_allow_html=True,
)

if st.session_state.pop("loaded_notice", None):
    st.success("Saved practice loaded. It is ready to edit below.")

try:
    profiles = load_profiles_cached()
except Exception as exc:
    st.error(f"Could not load the drill database from Google Sheets: {exc}")
    st.stop()

if profiles.empty:
    st.warning("The drill database is empty. An administrator must run the data-sync app first.")
    st.stop()

profiles = clean_numeric_columns(profiles)
visible_profiles, label_to_key, key_to_label = build_label_maps(profiles, st.session_state.position_mode)
_, _, all_key_to_label = build_label_maps(profiles, None)
profile_lookup = profiles.drop_duplicates("profile_key").set_index("profile_key").to_dict("index")
labels = visible_profiles["display_label"].tolist()

builder_tab, saved_tab = st.tabs(["Build Practice", "Saved Practices"])

with builder_tab:
    target_left, target_middle, target_right = st.columns([1.15, 1.15, 1])
    target_left.radio(
        "Position group",
        options=["Infield", "Outfield"],
        horizontal=True,
        key="position_mode",
    )
    target_middle.radio(
        "Target type",
        options=["Minimum", "Maximum"],
        horizontal=True,
        key="target_rule",
    )
    if st.session_state.position_mode == "Infield":
        target_right.number_input(
            "Total accelerations",
            min_value=0.0,
            max_value=500.0,
            step=1.0,
            key="infield_target_value",
        )
    else:
        target_right.number_input(
            "Total HSR (m)",
            min_value=0.0,
            max_value=5000.0,
            step=5.0,
            key="outfield_target_value",
        )

    with st.form("add_drill_form", clear_on_submit=False):
        drill_col, minutes_col, button_col = st.columns([3.4, 1, 1])
        selected_label = drill_col.selectbox("Drill", labels)
        minutes = minutes_col.number_input(
            "Minutes",
            min_value=1.0,
            max_value=180.0,
            value=10.0,
            step=1.0,
        )
        button_col.markdown("<div style='height:28px'></div>", unsafe_allow_html=True)
        add_clicked = button_col.form_submit_button("Add Drill", type="primary", use_container_width=True)

    if add_clicked:
        key = label_to_key[selected_label]
        st.session_state.practice_blocks.append(
            {
                "block_id": str(uuid.uuid4()),
                "order": len(st.session_state.practice_blocks) + 1,
                "block_name": selected_label,
                "position_group": "Practice",
                "profile_key": key,
                "profile_label": selected_label,
                "minutes": float(minutes),
                "participation_pct": 100.0,
                "notes": "",
            }
        )
        st.rerun()

    if not st.session_state.practice_blocks:
        st.info("Add the first drill above.")
    else:
        st.subheader("Practice")
        editor = pd.DataFrame(
            [
                {
                    "remove": False,
                    "block_id": row.get("block_id", ""),
                    "drill": row.get("profile_label", ""),
                    "minutes": row.get("minutes", 0.0),
                }
                for row in st.session_state.practice_blocks
            ]
        )
        edited = st.data_editor(
            editor,
            use_container_width=True,
            hide_index=True,
            key="simple_practice_editor",
            column_config={
                "remove": st.column_config.CheckboxColumn("Remove"),
                "block_id": None,
                "drill": st.column_config.SelectboxColumn("Drill", options=labels, required=True, width="large"),
                "minutes": st.column_config.NumberColumn("Minutes", min_value=1.0, max_value=180.0, step=1.0, required=True),
            },
        )

        remove_flags = edited["remove"].fillna(False).astype(bool)
        working = edited.loc[~remove_flags].drop(columns=["remove"], errors="ignore")
        st.session_state.practice_blocks = normalize_editor_rows(working, label_to_key)

        control_left, control_mid, control_right = st.columns([1.2, 1.2, 5])
        if control_left.button("Apply removals", use_container_width=True):
            st.rerun()
        if control_mid.button("Clear practice", use_container_width=True):
            st.session_state.practice_blocks = []
            st.rerun()

        block_frame, _ = calculate_practice(
            st.session_state.practice_blocks,
            profiles,
            st.session_state.aggregation_method,
        )

        if not block_frame.empty:
            total_minutes = block_frame["minutes"].sum()
            total_hsr = block_frame["estimated_hsr_m"].sum()
            total_accels = block_frame["estimated_accels"].sum()

            target_value = current_target_value()
            if st.session_state.position_mode == "Infield":
                projected_value = total_accels
                metric_label = "Projected accelerations"
                unit_label = "accelerations"
                detail = block_frame[["order", "profile_name", "minutes", "estimated_accels"]].copy()
                detail.columns = ["Order", "Drill", "Minutes", "Projected Accelerations"]
            else:
                projected_value = total_hsr
                metric_label = "Projected HSR"
                unit_label = "m HSR"
                detail = block_frame[["order", "profile_name", "minutes", "estimated_hsr_m"]].copy()
                detail.columns = ["Order", "Drill", "Minutes", "Projected HSR (m)"]

            if st.session_state.target_rule == "Minimum":
                target_met = projected_value >= target_value
                difference = max(0.0, target_value - projected_value)
                delta_text = "Target met" if target_met else f"{difference:.1f} remaining"
            else:
                target_met = projected_value <= target_value
                difference = max(0.0, projected_value - target_value)
                delta_text = "Within maximum" if target_met else f"{difference:.1f} over"

            metrics = st.columns(3)
            metrics[0].metric("Total practice time", f"{total_minutes:.0f} min")
            metrics[1].metric(metric_label, f"{projected_value:.1f}")
            metrics[2].metric(
                f"{st.session_state.target_rule} target",
                f"{target_value:.1f}",
                delta=delta_text,
                delta_color="normal" if target_met else "inverse",
            )

            if target_met:
                st.success(
                    f"{st.session_state.position_mode} target is on track: "
                    f"{projected_value:.1f} {unit_label} against a "
                    f"{st.session_state.target_rule.lower()} of {target_value:.1f}."
                )
            elif st.session_state.target_rule == "Minimum":
                st.warning(f"Add approximately {difference:.1f} more {unit_label} to reach the minimum.")
            else:
                st.error(f"The plan is approximately {difference:.1f} {unit_label} above the maximum.")

            st.dataframe(detail, use_container_width=True, hide_index=True)

            with st.expander("Save or export"):
                save_col, date_col = st.columns([2, 1])
                save_col.text_input("Practice name", key="save_name")
                date_col.date_input("Practice date", key="save_date")

                save_button, csv_col, pdf_col = st.columns(3)
                if save_button.button("Save to Google Sheet", type="primary", use_container_width=True):
                    try:
                        rows = build_saved_plan_rows(
                            plan_name=st.session_state.save_name.strip() or "Practice",
                            practice_date=st.session_state.save_date.isoformat(),
                            planner_name="",
                            aggregation_method=st.session_state.aggregation_method,
                            block_frame=block_frame,
                            affiliate="Nationals",
                            practice_type=st.session_state.position_mode,
                            day_type=st.session_state.target_rule,
                            practice_notes=target_note(),
                        )
                        append_frame(open_book(), SHEET_SAVED_PRACTICES, rows)
                        load_saved_plans_cached.clear()
                        st.success("Practice saved.")
                    except Exception as exc:
                        st.error(f"Could not save the practice: {exc}")

                csv_col.download_button(
                    "Download CSV",
                    data=dataframe_csv_bytes(detail),
                    file_name=f"{safe_filename(st.session_state.save_name)}.csv",
                    mime="text/csv",
                    use_container_width=True,
                )
                pdf_col.download_button(
                    "Download PDF",
                    data=make_pdf(
                        st.session_state.save_name,
                        st.session_state.save_date.isoformat(),
                        block_frame,
                        st.session_state.position_mode,
                        st.session_state.target_rule,
                        current_target_value(),
                    ),
                    file_name=f"{safe_filename(st.session_state.save_name)}.pdf",
                    mime="application/pdf",
                    use_container_width=True,
                )

            with st.expander("Calculation setting"):
                st.radio(
                    "Historical rate used for estimates",
                    options=["median", "mean"],
                    format_func=str.title,
                    horizontal=True,
                    key="aggregation_method",
                )
                st.caption("Median is recommended because it is less affected by unusually high or low sessions.")

with saved_tab:
    st.subheader("Saved practices")
    try:
        saved = load_saved_plans_cached()
    except Exception as exc:
        st.error(f"Could not load saved practices: {exc}")
        saved = pd.DataFrame()

    if saved.empty or "plan_id" not in saved.columns:
        st.info("No practices have been saved yet.")
    else:
        plans = (
            saved.groupby("plan_id", as_index=False)
            .agg(
                plan_name=("plan_name", "first"),
                practice_date=("practice_date", "first"),
                saved_at=("saved_at", "first"),
                drills=("profile_name", "count"),
            )
            .sort_values(["practice_date", "saved_at"], ascending=False)
        )
        plans["label"] = plans.apply(
            lambda row: f"{row['practice_date']} · {row['plan_name']} · {int(row['drills'])} drills",
            axis=1,
        )
        selected_plan_label = st.selectbox("Practice", plans["label"].tolist())
        selected_plan_id = plans.loc[plans["label"] == selected_plan_label, "plan_id"].iloc[0]
        selected_rows = saved[saved["plan_id"] == selected_plan_id].copy()

        if not selected_rows.empty:
            saved_group = str(selected_rows.iloc[0].get("practice_type") or "Practice")
            saved_rule = str(selected_rows.iloc[0].get("day_type") or "")
            saved_target = ""
            try:
                saved_target = json.loads(str(selected_rows.iloc[0].get("practice_notes") or "{}" )).get("target_value", "")
            except Exception:
                pass
            if saved_group in {"Infield", "Outfield"} and saved_rule in {"Minimum", "Maximum"}:
                saved_unit = "accelerations" if saved_group == "Infield" else "m HSR"
                st.caption(f"{saved_group} · {saved_rule} target: {saved_target} {saved_unit}")

        preview = selected_rows.sort_values("order")[["profile_name", "minutes", "estimated_hsr_m", "estimated_accels"]].copy()
        preview.columns = ["Drill", "Minutes", "Estimated HSR (m)", "Estimated Accelerations"]
        st.dataframe(preview, use_container_width=True, hide_index=True)

        if st.button("Load this practice", type="primary"):
            loaded_count = load_saved_plan(selected_rows, all_key_to_label)
            if loaded_count:
                st.session_state["loaded_notice"] = f"Loaded {loaded_count} drills from the saved practice."
                st.rerun()
            else:
                st.warning("None of the saved drills matched the current planning database.")

with st.sidebar:
    if st.button("Refresh drill database", use_container_width=True):
        load_profiles_cached.clear()
        st.rerun()
    if str(get_secret("STAFF_ACCESS_CODE", "") or "").strip() and st.button("Sign out", use_container_width=True):
        st.session_state.staff_authenticated = False
        st.rerun()
