from __future__ import annotations

import hmac
from datetime import date, timedelta
from typing import Any

import pandas as pd
import streamlit as st

from nationals_load_core import (
    SHEET_AUTO_GROUPS,
    SHEET_DRILL_TAGS,
    SHEET_INDIVIDUAL,
    SHEET_MANUAL_GROUPS,
    SHEET_PLANNING,
    SHEET_RAW,
    SHEET_SUGGESTIONS,
    SHEET_SYNC_LOG,
    VALID_DRILL_TAGS,
    apply_drill_tags_to_planning,
    approved_suggestion_definitions,
    build_automatic_group_definitions,
    build_combined_profiles,
    build_drill_tag_estimates,
    build_individual_profiles,
    build_planning_profiles,
    clean_numeric_columns,
    definitions_to_frame,
    get_secret,
    get_sheet_id,
    manual_definitions_from_frame,
    open_google_workbook,
    parse_json_list,
    preserve_suggestion_decisions,
    pull_range,
    replace_worksheet,
    worksheet_to_frame,
)

st.set_page_config(
    page_title="Nationals Practice Database Admin",
    page_icon="⚾",
    layout="wide",
    initial_sidebar_state="expanded",
)

NAVY = "#041E42"
RED = "#C8102E"
LIGHT = "#F5F7FB"
BORDER = "#DCE3ED"
GREEN = "#16803A"
AMBER = "#A45B00"

st.markdown(
    f"""
    <style>
    [data-testid="stAppViewContainer"] {{background:{LIGHT};}}
    .block-container {{padding-top:1.2rem; padding-bottom:3rem; max-width:1320px;}}
    div[data-testid="stMetric"] {{background:white; border:1px solid {BORDER}; border-radius:14px; padding:14px 16px;}}
    div[data-testid="stForm"] {{background:white; border:1px solid {BORDER}; border-radius:16px; padding:18px;}}
    .hero {{background:linear-gradient(115deg,{NAVY},#0A326B); color:white; padding:22px 26px; border-radius:18px; margin-bottom:18px;}}
    .hero-eyebrow {{font-size:.72rem; letter-spacing:.16em; font-weight:800; color:#F3A6B3;}}
    .hero-title {{font-size:1.72rem; font-weight:800; margin-top:4px;}}
    .hero-sub {{font-size:.93rem; color:#DCE7F7; margin-top:6px;}}
    .card {{background:white; border:1px solid {BORDER}; border-radius:18px; padding:20px;}}
    .soft {{background:#EEF6FF; border:1px solid #C9E1FF; border-radius:13px; padding:13px 15px; color:#244B73;}}
    .tag-if {{display:inline-block; background:#FFF0F2; color:#A20D27; border-radius:999px; padding:4px 10px; font-weight:800;}}
    .tag-of {{display:inline-block; background:#EAF2FF; color:#124A91; border-radius:999px; padding:4px 10px; font-weight:800;}}
    .tag-both {{display:inline-block; background:#EDF8EE; color:#146B2E; border-radius:999px; padding:4px 10px; font-weight:800;}}
    </style>
    """,
    unsafe_allow_html=True,
)


def require_admin_access() -> None:
    configured = str(get_secret("ADMIN_ACCESS_CODE", "") or "").strip()
    if not configured:
        st.error("ADMIN_ACCESS_CODE is missing from Streamlit secrets.")
        st.stop()
    if st.session_state.get("admin_authenticated"):
        return

    st.markdown(
        """
        <div class="hero">
          <div class="hero-eyebrow">WASHINGTON NATIONALS · RESTRICTED</div>
          <div class="hero-title">Practice Database Admin</div>
          <div class="hero-sub">Update the database, confirm drill tags, and manage combined drill options.</div>
        </div>
        """,
        unsafe_allow_html=True,
    )
    with st.form("admin_login"):
        entered = st.text_input("Admin access code", type="password")
        submitted = st.form_submit_button("Open Admin", type="primary", use_container_width=True)
    if submitted and hmac.compare_digest(entered, configured):
        st.session_state.admin_authenticated = True
        st.rerun()
    if submitted:
        st.error("That access code was not recognized.")
    st.stop()


def safe_int(value: Any) -> int:
    try:
        return int(float(value or 0))
    except Exception:
        return 0


def bool_value(value: Any) -> bool:
    return str(value).strip().lower() in {"true", "1", "yes", "y"}


def set_flash(message: str, kind: str = "success") -> None:
    st.session_state.admin_flash = (kind, message)


def show_flash() -> None:
    payload = st.session_state.pop("admin_flash", None)
    if not payload:
        return
    kind, message = payload
    if kind == "error":
        st.error(message)
    elif kind == "warning":
        st.warning(message)
    else:
        st.success(message)


def empty_manual_groups() -> pd.DataFrame:
    return pd.DataFrame(
        columns=["group_name", "source_drills", "weighting", "group_source", "active"]
    )


def load_frames(workbook) -> dict[str, pd.DataFrame]:
    return {
        "raw": worksheet_to_frame(workbook, SHEET_RAW),
        "individual": worksheet_to_frame(workbook, SHEET_INDIVIDUAL),
        "automatic": worksheet_to_frame(workbook, SHEET_AUTO_GROUPS),
        "suggestions": worksheet_to_frame(workbook, SHEET_SUGGESTIONS),
        "manual": worksheet_to_frame(workbook, SHEET_MANUAL_GROUPS),
        "tags": worksheet_to_frame(workbook, SHEET_DRILL_TAGS),
        "planning": worksheet_to_frame(workbook, SHEET_PLANNING),
        "sync_log": worksheet_to_frame(workbook, SHEET_SYNC_LOG),
    }


def rebuild_and_publish(
    workbook,
    raw: pd.DataFrame,
    individual: pd.DataFrame,
    suggestions: pd.DataFrame,
    manual_groups: pd.DataFrame,
    tags: pd.DataFrame,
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
    planning = apply_drill_tags_to_planning(planning, tags)

    replace_worksheet(workbook, SHEET_AUTO_GROUPS, definitions_to_frame(automatic_definitions))
    replace_worksheet(workbook, SHEET_SUGGESTIONS, suggestions)
    replace_worksheet(workbook, SHEET_MANUAL_GROUPS, manual_groups)
    replace_worksheet(workbook, SHEET_DRILL_TAGS, tags)
    replace_worksheet(workbook, SHEET_PLANNING, planning)
    return planning, automatic_definitions, approved, manual


def confirm_tag(workbook, frames: dict[str, pd.DataFrame], drill_name: str, final_tag: str) -> int:
    tags = frames["tags"].copy()
    if tags.empty or "drill_name" not in tags.columns:
        return 0
    mask = tags["drill_name"].astype(str) == str(drill_name)
    tags.loc[mask, "final_tag"] = final_tag
    tags.loc[mask, "confirmed"] = True
    tags.loc[mask, "tag_source"] = "Confirmed by admin"
    tags.loc[mask, "updated_at"] = pd.Timestamp.now().isoformat(timespec="seconds")
    planning, *_ = rebuild_and_publish(
        workbook,
        frames["raw"],
        frames["individual"],
        frames["suggestions"],
        frames["manual"] if not frames["manual"].empty else empty_manual_groups(),
        tags,
    )
    return len(planning)


def save_suggestion(
    workbook,
    frames: dict[str, pd.DataFrame],
    suggestion_id: str,
    decision: str,
    group_name: str,
) -> int:
    suggestions = frames["suggestions"].copy()
    mask = suggestions["suggestion_id"].astype(str) == str(suggestion_id)
    suggestions.loc[mask, "decision"] = decision
    suggestions.loc[mask, "approved_group_name"] = group_name
    suggestions.loc[mask, "weighting"] = "pooled"
    planning, *_ = rebuild_and_publish(
        workbook,
        frames["raw"],
        frames["individual"],
        suggestions,
        frames["manual"] if not frames["manual"].empty else empty_manual_groups(),
        frames["tags"],
    )
    return len(planning)


def tag_badge(tag: str) -> str:
    css = {"Infield": "tag-if", "Outfield": "tag-of", "Both": "tag-both"}.get(tag, "tag-both")
    return f'<span class="{css}">{tag}</span>'


require_admin_access()

with st.sidebar:
    st.markdown("## Nationals Admin")
    page = st.radio(
        "Admin task",
        ["Home", "1 · Update Data", "2 · Tag Drills", "3 · Combine Drills", "4 · Published Library"],
        label_visibility="collapsed",
    )
    st.divider()
    sheet_id = st.text_input("Google Sheet ID", value=get_sheet_id())
    if st.button("Sign out", use_container_width=True):
        st.session_state.admin_authenticated = False
        st.rerun()

st.markdown(
    """
    <div class="hero">
      <div class="hero-eyebrow">WASHINGTON NATIONALS · PERFORMANCE</div>
      <div class="hero-title">Practice Database Admin</div>
      <div class="hero-sub">Four simple jobs: update data, confirm drill tags, combine similar drills, and review what staff can use.</div>
    </div>
    """,
    unsafe_allow_html=True,
)

try:
    workbook = open_google_workbook(sheet_id.strip())
    frames = load_frames(workbook)
except Exception as exc:
    st.error("Could not connect to the Google Sheet.")
    with st.expander("Technical details"):
        st.exception(exc)
    st.stop()

show_flash()
raw = frames["raw"]
individual = frames["individual"]
suggestions = frames["suggestions"]
manual_groups = frames["manual"] if not frames["manual"].empty else empty_manual_groups()
tags = frames["tags"]
planning = clean_numeric_columns(frames["planning"]) if not frames["planning"].empty else frames["planning"]
sync_log = frames["sync_log"]
latest = sync_log.iloc[0].to_dict() if not sync_log.empty else {}

if not tags.empty:
    if "confirmed" not in tags.columns:
        tags["confirmed"] = False
    tags["confirmed"] = tags["confirmed"].apply(bool_value)
unconfirmed_tags = tags[~tags.get("confirmed", pd.Series(False, index=tags.index))].copy() if not tags.empty else tags

if not suggestions.empty:
    if "decision" not in suggestions.columns:
        suggestions["decision"] = "Review"
    suggestions["decision"] = suggestions["decision"].fillna("Review")
pending_suggestions = suggestions[
    suggestions.get("decision", pd.Series(dtype=str)).astype(str).str.lower().eq("review")
].copy() if not suggestions.empty else suggestions


if page == "Home":
    metrics = st.columns(4)
    metrics[0].metric("Published options", f"{len(planning):,}")
    metrics[1].metric("Drills needing a tag", f"{len(unconfirmed_tags):,}")
    metrics[2].metric("Combinations to review", f"{len(pending_suggestions):,}")
    metrics[3].metric("Last update", str(latest.get("synced_at", "Never"))[:10])

    st.markdown("### What to do")
    cols = st.columns(3)
    with cols[0]:
        st.markdown('<div class="card"><b>1. Update Data</b><br><br>Pull recent STATSports observations and publish fresh per-minute values.</div>', unsafe_allow_html=True)
        if st.button("Go to Update Data", use_container_width=True):
            st.session_state["_nav_hint"] = "update"
            st.info("Choose “1 · Update Data” in the left menu.")
    with cols[1]:
        st.markdown('<div class="card"><b>2. Tag Drills</b><br><br>Confirm whether each drill is for Infield, Outfield, or Both.</div>', unsafe_allow_html=True)
        st.caption("The estimate uses the positions of players who performed the drill.")
    with cols[2]:
        st.markdown('<div class="card"><b>3. Combine Drills</b><br><br>Approve similar names or create one combined option from several drills.</div>', unsafe_allow_html=True)

    st.markdown("### Database health")
    if len(unconfirmed_tags) == 0 and len(pending_suggestions) == 0 and not planning.empty:
        st.success("The database is ready for staff use.")
    else:
        if len(unconfirmed_tags):
            st.warning(f"{len(unconfirmed_tags)} drill tags still need confirmation.")
        if len(pending_suggestions):
            st.info(f"{len(pending_suggestions)} possible drill combinations are waiting for review.")


elif page == "1 · Update Data":
    st.header("Update the practice database")
    st.markdown(
        '<div class="soft"><b>Safe update:</b> this only replaces the Nationals-owned database tabs. It does not change your other Google Sheet tabs.</div>',
        unsafe_allow_html=True,
    )
    st.write("")

    with st.form("refresh_form"):
        preset = st.radio("How much history?", ["Last 30 days", "Last 90 days", "Current year", "Choose dates"], horizontal=True)
        default_end = date.today() - timedelta(days=1)
        if preset == "Last 30 days":
            selected_end = default_end
            selected_start = selected_end - timedelta(days=29)
        elif preset == "Last 90 days":
            selected_end = default_end
            selected_start = selected_end - timedelta(days=89)
        elif preset == "Current year":
            selected_end = default_end
            selected_start = date(selected_end.year, 1, 1)
        else:
            date_cols = st.columns(2)
            selected_start = date_cols[0].date_input("Start date", value=default_end - timedelta(days=89))
            selected_end = date_cols[1].date_input("End date", value=default_end, max_value=date.today())
        st.caption(f"Pulling {selected_start.strftime('%b %d, %Y')} through {selected_end.strftime('%b %d, %Y')}.")
        refresh_clicked = st.form_submit_button("Update and Publish", type="primary", use_container_width=True)

    if refresh_clicked:
        try:
            progress = st.progress(0.0)
            status_box = st.empty()

            def update_progress(done, total, current_date, rows):
                progress.progress(done / max(total, 1))
                status_box.write(f"Checking {current_date.strftime('%b %d')} · {rows:,} included observations")

            pulled_raw = pull_range(selected_start.isoformat(), selected_end.isoformat(), progress_callback=update_progress)
            if pulled_raw.empty:
                st.warning("No included practice drills were found in that range.")
                st.stop()

            pulled_individual = build_individual_profiles(pulled_raw)
            _, suggestion_defs = build_automatic_group_definitions(
                pulled_individual["profile_name"].dropna().astype(str).tolist()
            )
            updated_suggestions = preserve_suggestion_decisions(suggestion_defs, suggestions)
            updated_tags = build_drill_tag_estimates(pulled_raw, tags)

            replace_worksheet(workbook, SHEET_RAW, pulled_raw)
            replace_worksheet(workbook, SHEET_INDIVIDUAL, pulled_individual)
            published, automatic_defs, approved_defs, manual_defs = rebuild_and_publish(
                workbook,
                pulled_raw,
                pulled_individual,
                updated_suggestions,
                manual_groups,
                updated_tags,
            )

            log = pd.DataFrame([{
                "synced_at": pd.Timestamp.now().isoformat(timespec="seconds"),
                "start_date": selected_start.isoformat(),
                "end_date": selected_end.isoformat(),
                "raw_rows": len(pulled_raw),
                "unique_drills": pulled_raw["drill_name"].nunique(),
                "individual_profiles": len(pulled_individual),
                "automatic_groups": len(automatic_defs),
                "approved_suggestions": len(approved_defs),
                "manual_groups": len(manual_defs),
                "planning_profiles": len(published),
                "unconfirmed_tags": int((~updated_tags["confirmed"].apply(bool_value)).sum()),
            }])
            replace_worksheet(workbook, SHEET_SYNC_LOG, log)
            progress.progress(1.0)
            set_flash(f"Update complete. Published {len(published):,} drill options from {len(pulled_raw):,} observations.")
            st.rerun()
        except Exception as exc:
            st.error("The update did not finish.")
            with st.expander("Technical details"):
                st.exception(exc)

    if latest:
        st.markdown("### Last update")
        cols = st.columns(4)
        cols[0].metric("Updated", str(latest.get("synced_at", ""))[:19])
        cols[1].metric("Observations", f"{safe_int(latest.get('raw_rows')):,}")
        cols[2].metric("Unique drills", f"{safe_int(latest.get('unique_drills')):,}")
        cols[3].metric("Published", f"{safe_int(latest.get('planning_profiles')):,}")


elif page == "2 · Tag Drills":
    st.header("Tag drills for the staff planner")
    st.write("The app estimates each tag from the positions of the unique players who performed the drill. Confirm or change the estimate with one click.")

    if tags.empty:
        st.info("Run Update Data first. The tagging queue is created during the pull.")
    else:
        confirmed_count = int(tags["confirmed"].sum())
        st.progress(confirmed_count / max(len(tags), 1), text=f"{confirmed_count} of {len(tags)} drill tags confirmed")

        high_conf = unconfirmed_tags[unconfirmed_tags.get("confidence", "").astype(str).eq("High")]
        if not high_conf.empty:
            if st.button(f"Accept all {len(high_conf)} high-confidence estimates", type="primary"):
                updated = tags.copy()
                mask = (~updated["confirmed"]) & updated["confidence"].astype(str).eq("High")
                updated.loc[mask, "final_tag"] = updated.loc[mask, "suggested_tag"]
                updated.loc[mask, "confirmed"] = True
                updated.loc[mask, "tag_source"] = "Confirmed by admin"
                updated.loc[mask, "updated_at"] = pd.Timestamp.now().isoformat(timespec="seconds")
                rebuild_and_publish(workbook, raw, individual, suggestions, manual_groups, updated)
                set_flash(f"Confirmed {int(mask.sum())} high-confidence drill tags.")
                st.rerun()

        if unconfirmed_tags.empty:
            st.success("Every drill has a confirmed tag.")
        else:
            item = unconfirmed_tags.iloc[0]
            drill_name = str(item.get("drill_name") or "")
            suggested = str(item.get("suggested_tag") or "Both")
            st.markdown('<div class="card">', unsafe_allow_html=True)
            st.subheader(drill_name)
            st.markdown(f"Suggested: {tag_badge(suggested)} &nbsp;&nbsp; Confidence: **{item.get('confidence', 'Low')}**", unsafe_allow_html=True)
            metric_cols = st.columns(4)
            metric_cols[0].metric("Infield players", safe_int(item.get("infield_players")))
            metric_cols[1].metric("Outfield players", safe_int(item.get("outfield_players")))
            metric_cols[2].metric("Multi-position", safe_int(item.get("both_players")))
            metric_cols[3].metric("Other / unknown", safe_int(item.get("other_players")))
            st.caption(str(item.get("reason") or ""))
            choices = st.columns(3)
            clicked = None
            if choices[0].button("Infield", type="primary" if suggested == "Infield" else "secondary", use_container_width=True):
                clicked = "Infield"
            if choices[1].button("Outfield", type="primary" if suggested == "Outfield" else "secondary", use_container_width=True):
                clicked = "Outfield"
            if choices[2].button("Both", type="primary" if suggested == "Both" else "secondary", use_container_width=True):
                clicked = "Both"
            st.markdown('</div>', unsafe_allow_html=True)
            if clicked:
                published_count = confirm_tag(workbook, frames, drill_name, clicked)
                set_flash(f"Tagged “{drill_name}” as {clicked}. {published_count:,} staff options were republished.")
                st.rerun()

        with st.expander("Change a tag that was already confirmed"):
            confirmed = tags[tags["confirmed"]].copy()
            if confirmed.empty:
                st.caption("No confirmed tags yet.")
            else:
                selected_drill = st.selectbox("Drill", confirmed["drill_name"].astype(str).sort_values().tolist())
                current = confirmed.loc[confirmed["drill_name"].astype(str) == selected_drill, "final_tag"].iloc[0]
                new_tag = st.radio("Tag", ["Infield", "Outfield", "Both"], index=["Infield", "Outfield", "Both"].index(current), horizontal=True)
                if st.button("Save tag change"):
                    confirm_tag(workbook, frames, selected_drill, new_tag)
                    set_flash(f"Updated “{selected_drill}” to {new_tag}.")
                    st.rerun()


elif page == "3 · Combine Drills":
    st.header("Combine similar drills")
    suggested_tab, custom_tab = st.tabs(["Suggested matches", "Create a custom group"])

    with suggested_tab:
        st.write("Only borderline name matches appear here. Obvious three-word matches are already combined automatically.")
        if pending_suggestions.empty:
            st.success("There are no suggested combinations waiting for review.")
        else:
            item = pending_suggestions.iloc[0]
            names = parse_json_list(item.get("source_drills"))
            suggestion_id = str(item.get("suggestion_id"))
            default_name = str(item.get("approved_group_name") or item.get("suggested_group_name") or "Combined Drill")
            st.markdown('<div class="card">', unsafe_allow_html=True)
            st.subheader("Should staff see these as one drill?")
            for name in names:
                st.markdown(f"- **{name}**")
            group_name = st.text_input("Combined name", value=default_name, key=f"combine_{suggestion_id}")
            cols = st.columns(2)
            combine = cols[0].button("Combine Them", type="primary", use_container_width=True)
            separate = cols[1].button("Keep Them Separate", use_container_width=True)
            st.markdown('</div>', unsafe_allow_html=True)
            if combine:
                save_suggestion(workbook, frames, suggestion_id, "Combine", group_name.strip() or default_name)
                set_flash(f"Combined those drills as “{group_name.strip() or default_name}”.")
                st.rerun()
            if separate:
                save_suggestion(workbook, frames, suggestion_id, "Keep Separate", default_name)
                set_flash("Those drills will remain separate.")
                st.rerun()

    with custom_tab:
        st.write("Use this when differently named drills should share one historical estimate.")
        drill_options = individual["profile_name"].dropna().astype(str).sort_values().unique().tolist() if not individual.empty else []
        with st.form("custom_group"):
            chosen = st.multiselect("Select drills", drill_options)
            group_name = st.text_input("Name staff should see")
            create = st.form_submit_button("Create Combined Drill", type="primary", use_container_width=True)
        if create:
            if len(chosen) < 2:
                st.error("Select at least two drills.")
            elif not group_name.strip():
                st.error("Enter a name for the combined drill.")
            else:
                new_row = pd.DataFrame([{
                    "group_name": group_name.strip(),
                    "source_drills": chosen,
                    "weighting": "pooled",
                    "group_source": "Manual",
                    "active": True,
                }])
                updated_manual = pd.concat([manual_groups, new_row], ignore_index=True)
                rebuild_and_publish(workbook, raw, individual, suggestions, updated_manual, tags)
                set_flash(f"Created combined drill “{group_name.strip()}”.")
                st.rerun()

        if not manual_groups.empty:
            st.markdown("### Existing custom groups")
            display = manual_groups.copy()
            display["source_drills"] = display["source_drills"].apply(lambda value: ", ".join(parse_json_list(value)))
            st.dataframe(display[["group_name", "source_drills"]], hide_index=True, use_container_width=True)
            remove_name = st.selectbox("Remove a custom group", [""] + manual_groups["group_name"].astype(str).tolist())
            if remove_name and st.button("Remove selected group"):
                updated_manual = manual_groups[manual_groups["group_name"].astype(str) != remove_name].copy()
                rebuild_and_publish(workbook, raw, individual, suggestions, updated_manual, tags)
                set_flash(f"Removed custom group “{remove_name}”.")
                st.rerun()


elif page == "4 · Published Library":
    st.header("What staff can use")
    if planning.empty:
        st.info("Nothing has been published yet. Run Update Data first.")
    else:
        search = st.text_input("Search drills")
        tag_filter = st.multiselect("Position tag", ["Infield", "Outfield", "Both"], default=["Infield", "Outfield", "Both"])
        view = planning.copy()
        if search.strip():
            view = view[view["profile_name"].astype(str).str.contains(search.strip(), case=False, na=False)]
        if "position_tag" in view.columns:
            view = view[view["position_tag"].isin(tag_filter)]
        columns = [
            "profile_name", "position_tag", "position_tag_source", "profile_type", "samples", "players",
            "median_hsr_per_min", "median_accels_per_min",
        ]
        columns = [column for column in columns if column in view.columns]
        st.dataframe(view[columns], hide_index=True, use_container_width=True)
        st.caption("Infield staff plans show Infield + Both. Outfield staff plans show Outfield + Both.")
