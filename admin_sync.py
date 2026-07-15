from __future__ import annotations

import hmac
from datetime import date, timedelta

import pandas as pd
import streamlit as st

from nationals_load_core import (
    SHEET_AUTO_GROUPS,
    SHEET_INDIVIDUAL,
    SHEET_MANUAL_GROUPS,
    SHEET_PLANNING,
    SHEET_RAW,
    SHEET_SUGGESTIONS,
    SHEET_SYNC_LOG,
    approved_suggestion_definitions,
    build_automatic_group_definitions,
    build_combined_profiles,
    build_individual_profiles,
    build_planning_profiles,
    definitions_to_frame,
    get_secret,
    get_sheet_id,
    manual_definitions_from_frame,
    open_google_workbook,
    preserve_suggestion_decisions,
    pull_range,
    replace_worksheet,
    worksheet_to_frame,
)

st.set_page_config(
    page_title="Nationals Practice Database Admin",
    page_icon="🔄",
    layout="wide",
    initial_sidebar_state="expanded",
)

NAVY = "#041E42"
RED = "#C8102E"
LIGHT = "#F5F7FB"
BORDER = "#DCE3ED"

st.markdown(
    f"""
    <style>
    [data-testid="stAppViewContainer"] {{background: {LIGHT};}}
    .block-container {{padding-top: 1.35rem; padding-bottom: 3rem; max-width: 1500px;}}
    div[data-testid="stMetric"] {{background:white; border:1px solid {BORDER}; border-radius:14px; padding:14px 16px;}}
    div[data-testid="stForm"] {{background:white; border:1px solid {BORDER}; border-radius:16px; padding:18px;}}
    .hero {{background:linear-gradient(115deg,{NAVY},#0A326B); color:white; padding:22px 26px; border-radius:18px; margin-bottom:18px;}}
    .hero-eyebrow {{font-size:.72rem; letter-spacing:.16em; font-weight:800; color:#F3A6B3;}}
    .hero-title {{font-size:1.75rem; font-weight:800; margin-top:4px;}}
    .hero-sub {{font-size:.92rem; color:#DCE7F7; margin-top:6px;}}
    </style>
    """,
    unsafe_allow_html=True,
)


def require_admin_access() -> None:
    configured = str(get_secret("ADMIN_ACCESS_CODE", "") or "").strip()
    if not configured:
        st.error("ADMIN_ACCESS_CODE is not configured in Streamlit secrets.")
        st.stop()
    if st.session_state.get("admin_authenticated"):
        return

    st.markdown(
        """
        <div class="hero">
          <div class="hero-eyebrow">WASHINGTON NATIONALS · ADMIN</div>
          <div class="hero-title">Practice Database Administration</div>
          <div class="hero-sub">Restricted access for data refreshes and profile approval.</div>
        </div>
        """,
        unsafe_allow_html=True,
    )
    with st.form("admin_login"):
        entered = st.text_input("Administrator access code", type="password")
        submitted = st.form_submit_button("Open administration", type="primary", width="stretch")
    if submitted:
        if hmac.compare_digest(entered, configured):
            st.session_state.admin_authenticated = True
            st.rerun()
        st.error("The administrator access code was not recognized.")
    st.stop()


def open_book(sheet_id: str):
    return open_google_workbook(sheet_id.strip())


def read_existing_configuration(workbook):
    return (
        worksheet_to_frame(workbook, SHEET_SUGGESTIONS),
        worksheet_to_frame(workbook, SHEET_MANUAL_GROUPS),
    )


def rebuild_from_frames(
    workbook,
    raw: pd.DataFrame,
    individual: pd.DataFrame,
    suggestions: pd.DataFrame,
    manual_groups: pd.DataFrame,
):
    automatic_definitions, _ = build_automatic_group_definitions(
        individual["profile_name"].dropna().astype(str).tolist()
    )
    approved = approved_suggestion_definitions(suggestions)
    manual = manual_definitions_from_frame(manual_groups)
    combined = build_combined_profiles(
        raw,
        individual,
        [*automatic_definitions, *approved, *manual],
    )
    planning = build_planning_profiles(individual, combined)

    replace_worksheet(workbook, SHEET_AUTO_GROUPS, definitions_to_frame(automatic_definitions))
    replace_worksheet(workbook, SHEET_SUGGESTIONS, suggestions)
    replace_worksheet(workbook, SHEET_MANUAL_GROUPS, manual_groups)
    replace_worksheet(workbook, SHEET_PLANNING, planning)
    return planning, automatic_definitions, approved, manual


require_admin_access()

st.markdown(
    """
    <div class="hero">
      <div class="hero-eyebrow">WASHINGTON NATIONALS · PERFORMANCE ADMIN</div>
      <div class="hero-title">Practice Database Administration</div>
      <div class="hero-sub">Refresh the historical drill database, review borderline name matches, and publish approved staff planning profiles.</div>
    </div>
    """,
    unsafe_allow_html=True,
)

with st.sidebar:
    st.markdown("### Database connection")
    sheet_id = st.text_input("Google Sheet ID", value=get_sheet_id())
    st.caption("The staff app reads the published planning and saved-practice tabs from this workbook.")
    if st.button("Sign out", width="stretch"):
        st.session_state.admin_authenticated = False
        st.rerun()

try:
    workbook = open_book(sheet_id)
except Exception as exc:
    st.error(f"Could not open the Google Sheet: {exc}")
    st.stop()

sync_tab, suggestions_tab, manual_tab, health_tab = st.tabs(
    ["Refresh Database", "Review Suggested Groups", "Manual Groups", "Database Health"]
)

with sync_tab:
    st.subheader("Refresh historical drill profiles")
    st.write(
        "This private process connects to STATSports, pulls the designated practice and baserunning drills, "
        "recalculates the historical profiles, and publishes the clean staff database."
    )
    with st.form("refresh_database"):
        date_columns = st.columns(2)
        latest_complete_day = date.today() - timedelta(days=1)
        start_date = date_columns[0].date_input(
            "Start date",
            value=latest_complete_day - timedelta(days=90),
            max_value=date.today(),
        )
        end_date = date_columns[1].date_input(
            "End date",
            value=latest_complete_day,
            max_value=date.today(),
            help="Yesterday is the default because the current day may return no content until STATSports sessions are available.",
        )
        refresh_clicked = st.form_submit_button(
            "Pull STATSports and publish database",
            type="primary",
            width="stretch",
        )

    if refresh_clicked:
        if start_date > end_date:
            st.error("Start date must be on or before the end date.")
        else:
            try:
                existing_suggestions, manual_groups = read_existing_configuration(workbook)
                progress = st.progress(0.0)
                progress_text = st.empty()

                def update_progress(done, total, current_date, rows):
                    progress.progress(done / max(total, 1))
                    progress_text.write(
                        f"Pulling {current_date.isoformat()} — {rows:,} included player-drill observations"
                    )

                raw = pull_range(
                    start_date.isoformat(),
                    end_date.isoformat(),
                    progress_callback=update_progress,
                )
                if raw.empty:
                    st.warning("The pull completed, but no included practice drills were found.")
                    st.stop()

                individual = build_individual_profiles(raw)
                _, suggestion_definitions = build_automatic_group_definitions(
                    individual["profile_name"].dropna().astype(str).tolist()
                )
                suggestions = preserve_suggestion_decisions(
                    suggestion_definitions,
                    existing_suggestions,
                )
                if manual_groups.empty:
                    manual_groups = pd.DataFrame(
                        columns=[
                            "group_name",
                            "source_drills",
                            "weighting",
                            "group_source",
                            "active",
                        ]
                    )

                replace_worksheet(workbook, SHEET_RAW, raw)
                replace_worksheet(workbook, SHEET_INDIVIDUAL, individual)
                planning, automatic, approved, manual = rebuild_from_frames(
                    workbook,
                    raw,
                    individual,
                    suggestions,
                    manual_groups,
                )

                sync_log = pd.DataFrame(
                    [
                        {
                            "synced_at": pd.Timestamp.now().isoformat(timespec="seconds"),
                            "start_date": start_date.isoformat(),
                            "end_date": end_date.isoformat(),
                            "raw_rows": len(raw),
                            "unique_drills": raw["drill_name"].nunique(),
                            "individual_profiles": len(individual),
                            "automatic_groups": len(automatic),
                            "approved_suggestions": len(approved),
                            "manual_groups": len(manual),
                            "planning_profiles": len(planning),
                        }
                    ]
                )
                replace_worksheet(workbook, SHEET_SYNC_LOG, sync_log)
                progress.progress(1.0)
                progress_text.write("Database refresh complete.")
                st.success(
                    f"Published {len(planning):,} staff planning profiles from {len(raw):,} observations."
                )
                st.rerun()
            except Exception as exc:
                st.exception(exc)

    sync_log = worksheet_to_frame(workbook, SHEET_SYNC_LOG)
    if not sync_log.empty:
        latest = sync_log.iloc[0]
        st.markdown("### Latest published refresh")
        metrics = st.columns(5)
        metrics[0].metric("Last sync", str(latest.get("synced_at", ""))[:19])
        metrics[1].metric("Observations", f"{int(float(latest.get('raw_rows') or 0)):,}")
        metrics[2].metric("Unique drills", f"{int(float(latest.get('unique_drills') or 0)):,}")
        metrics[3].metric("Automatic groups", f"{int(float(latest.get('automatic_groups') or 0)):,}")
        metrics[4].metric("Staff profiles", f"{int(float(latest.get('planning_profiles') or 0)):,}")

with suggestions_tab:
    st.subheader("Borderline drill-name matches")
    st.write(
        "Strong three-word matches are combined automatically. Two-word matches are held here for review. "
        "Choose Combine, Keep Separate, or leave the decision at Review."
    )
    raw = worksheet_to_frame(workbook, SHEET_RAW)
    individual = worksheet_to_frame(workbook, SHEET_INDIVIDUAL)
    suggestions = worksheet_to_frame(workbook, SHEET_SUGGESTIONS)
    manual_groups = worksheet_to_frame(workbook, SHEET_MANUAL_GROUPS)

    if suggestions.empty:
        st.info("There are no borderline combinations to review.")
    else:
        for column, default in [
            ("decision", "Review"),
            ("approved_group_name", ""),
            ("weighting", "pooled"),
        ]:
            if column not in suggestions.columns:
                suggestions[column] = default
        edited = st.data_editor(
            suggestions,
            width="stretch",
            hide_index=True,
            disabled=[
                column
                for column in suggestions.columns
                if column not in {"decision", "approved_group_name", "weighting"}
            ],
            column_config={
                "decision": st.column_config.SelectboxColumn(
                    "Decision",
                    options=["Review", "Combine", "Keep Separate"],
                    required=True,
                ),
                "weighting": st.column_config.SelectboxColumn(
                    "Weighting",
                    options=["pooled", "equal"],
                    required=True,
                ),
                "source_drills": st.column_config.TextColumn("Drills in suggestion", width="large"),
            },
        )
        if st.button("Save decisions and republish profiles", type="primary"):
            try:
                replace_worksheet(workbook, SHEET_SUGGESTIONS, edited)
                planning, _, approved, _ = rebuild_from_frames(
                    workbook,
                    raw,
                    individual,
                    edited,
                    manual_groups,
                )
                st.success(
                    f"Published {len(planning):,} staff profiles, including {len(approved):,} approved borderline groups."
                )
                st.rerun()
            except Exception as exc:
                st.exception(exc)

with manual_tab:
    st.subheader("Manual combination groups")
    st.caption(
        "Use manual groups when drill names are not similar enough for automatic matching. "
        "Source drills may be entered as a JSON list or separated with | characters."
    )
    raw = worksheet_to_frame(workbook, SHEET_RAW)
    individual = worksheet_to_frame(workbook, SHEET_INDIVIDUAL)
    suggestions = worksheet_to_frame(workbook, SHEET_SUGGESTIONS)
    manual_groups = worksheet_to_frame(workbook, SHEET_MANUAL_GROUPS)
    if manual_groups.empty:
        manual_groups = pd.DataFrame(
            [
                {
                    "group_name": "",
                    "source_drills": "",
                    "weighting": "pooled",
                    "group_source": "Manual",
                    "active": True,
                }
            ]
        )
    edited_manual = st.data_editor(
        manual_groups,
        width="stretch",
        hide_index=True,
        num_rows="dynamic",
        column_config={
            "weighting": st.column_config.SelectboxColumn(
                "Weighting",
                options=["pooled", "equal"],
                required=True,
            ),
            "active": st.column_config.CheckboxColumn("Active"),
            "source_drills": st.column_config.TextColumn("Source drills", width="large"),
        },
    )
    if st.button("Save manual groups and republish profiles", type="primary"):
        try:
            replace_worksheet(workbook, SHEET_MANUAL_GROUPS, edited_manual)
            planning, _, _, manual = rebuild_from_frames(
                workbook,
                raw,
                individual,
                suggestions,
                edited_manual,
            )
            st.success(
                f"Published {len(planning):,} staff profiles with {len(manual):,} active manual groups."
            )
            st.rerun()
        except Exception as exc:
            st.exception(exc)

with health_tab:
    st.subheader("Published database health")
    raw = worksheet_to_frame(workbook, SHEET_RAW)
    individual = worksheet_to_frame(workbook, SHEET_INDIVIDUAL)
    planning = worksheet_to_frame(workbook, SHEET_PLANNING)
    suggestions = worksheet_to_frame(workbook, SHEET_SUGGESTIONS)

    metrics = st.columns(5)
    metrics[0].metric("Raw observations", f"{len(raw):,}")
    metrics[1].metric("Individual profiles", f"{len(individual):,}")
    metrics[2].metric("Published profiles", f"{len(planning):,}")
    metrics[3].metric("Pending reviews", f"{int((suggestions.get('decision', pd.Series(dtype=str)) == 'Review').sum()):,}")
    low_sample_count = 0
    if not planning.empty and "samples" in planning.columns:
        sample_values = pd.to_numeric(planning["samples"], errors="coerce").fillna(0)
        low_sample_count = int((sample_values < 10).sum())
    metrics[4].metric("Profiles under 10 samples", f"{low_sample_count:,}")

    if planning.empty:
        st.warning("No planning profiles have been published.")
    else:
        health = planning.copy()
        for column in ["samples", "players", "sessions", "median_hsr_per_min", "median_accels_per_min"]:
            if column in health.columns:
                health[column] = pd.to_numeric(health[column], errors="coerce")
        health["data_status"] = health["samples"].apply(
            lambda value: "High" if float(value or 0) >= 50 else "Moderate" if float(value or 0) >= 20 else "Limited"
        )
        st.dataframe(
            health[
                [
                    column
                    for column in [
                        "profile_name",
                        "profile_type",
                        "category",
                        "data_status",
                        "samples",
                        "players",
                        "sessions",
                        "median_hsr_per_min",
                        "median_accels_per_min",
                        "group_source",
                    ]
                    if column in health.columns
                ]
            ].sort_values(["data_status", "samples"], ascending=[True, True]),
            width="stretch",
            hide_index=True,
        )
