"""Optional Streamlit dashboard — thin wrapper over the CLI tooling.

Run with::

    streamlit run app.py

Streamlit is **not** in the default ``requirements.txt`` — install it
explicitly (``pip install streamlit``) or use the launchers, which install it
automatically. If Streamlit is missing, this module surfaces a clear install
hint and exits.

This file contains no business logic. Every tab reads from the same files
(``events.jsonl``, ``conversation_state.json``, ``eval/results/``) and calls
the same library functions that ``python -m tools.*`` uses. Engine is started
by subprocess-spawning ``engine.py`` (PID tracked in session state) rather
than as a Streamlit-thread, so engine and dashboard fail independently.
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

try:
    import streamlit as st
except ImportError:
    sys.stderr.write(
        "\nStreamlit is not installed. To run the dashboard:\n"
        "  pip install streamlit && streamlit run app.py\n"
        "Or use the double-click launchers in launchers/.\n\n"
    )
    sys.exit(1)

# Local imports — config / providers must work without LLM SDKs in demo mode.
from config import get_config, get_demo_mode, get_llm_provider
from modules import conversation
from tools import stats as stats_tool

EVENTS_PATH = Path("events.jsonl")
CONFIG_PATH = Path("config.yaml")
RESULTS_PATH = Path("eval/results/responder_eval.json")

st.set_page_config(page_title="AoL Lead Engager", layout="wide", page_icon="🪷")


# ---------- sidebar: environment badges ----------

with st.sidebar:
    st.title("🪷 AoL Lead Engager")
    demo = get_demo_mode()
    provider = get_llm_provider()
    st.markdown(
        f"**Mode:** {'🧪 DEMO' if demo else '🚀 REAL'}  \n"
        f"**LLM:** `{provider}`"
    )
    st.divider()
    st.caption(
        "The CLI is the load-bearing surface — this dashboard reads the same "
        "files and calls the same library functions. Run `python -m tools.*` "
        "from a terminal for the same data."
    )


# ---------- engine subprocess control (session state) ----------

if "engine_pid" not in st.session_state:
    st.session_state.engine_pid = None
if "engine_proc" not in st.session_state:
    st.session_state.engine_proc = None


def _engine_is_running() -> bool:
    proc = st.session_state.engine_proc
    if proc is None:
        return False
    return proc.poll() is None


def _start_engine() -> None:
    if _engine_is_running():
        return
    proc = subprocess.Popen(
        [sys.executable, "engine.py"],
        cwd=str(Path(".").resolve()),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=os.environ.copy(),
    )
    st.session_state.engine_proc = proc
    st.session_state.engine_pid = proc.pid


def _stop_engine() -> None:
    proc = st.session_state.engine_proc
    if proc is None or proc.poll() is not None:
        return
    try:
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
    finally:
        st.session_state.engine_proc = None
        st.session_state.engine_pid = None


# ---------- event log reader ----------

def _read_events(n: int = 30) -> list[dict]:
    if not EVENTS_PATH.exists():
        return []
    lines: list[str] = []
    with EVENTS_PATH.open(encoding="utf-8") as f:
        lines = [ln for ln in f if ln.strip()]
    out: list[dict] = []
    for ln in lines[-n:]:
        try:
            out.append(json.loads(ln))
        except json.JSONDecodeError:
            continue
    return out


# ---------- tabs ----------

tab_config, tab_engine, tab_convs, tab_eval = st.tabs(
    ["⚙️ Config", "🚀 Engine", "💬 Conversations", "📊 Eval"]
)


# --- Config tab ---

with tab_config:
    st.subheader("Configuration")
    st.caption(
        "Edit `config.yaml` to change persona, message templates, or cadence. "
        "Changes take effect on the engine's next iteration (mtime hot-reload)."
    )
    if CONFIG_PATH.exists():
        content = CONFIG_PATH.read_text(encoding="utf-8")
        edited = st.text_area("config.yaml", value=content, height=480)
        col1, col2 = st.columns([1, 4])
        with col1:
            if st.button("💾 Save"):
                CONFIG_PATH.write_text(edited, encoding="utf-8")
                st.success("Saved. Engine will pick up changes on next iteration.")
        with col2:
            st.caption(
                "Tip: don't change `max_turns` mid-conversation — it only "
                "affects new conversations."
            )
    else:
        st.error("config.yaml not found — is the project root correct?")

    with st.expander("Preview initial message"):
        cfg = get_config()
        try:
            preview = cfg.initial_message.format(
                name="Sample Lead", program="Happiness Program"
            )
            st.code(preview)
        except KeyError as e:
            st.warning(f"Template missing placeholder: {e}")


# --- Engine tab ---

with tab_engine:
    col1, col2, col3 = st.columns([1, 1, 4])
    running = _engine_is_running()
    with col1:
        if st.button("▶ Start", disabled=running, type="primary"):
            _start_engine()
            time.sleep(0.5)
            st.rerun()
    with col2:
        if st.button("■ Stop", disabled=not running):
            _stop_engine()
            st.rerun()
    with col3:
        if running:
            st.success(
                f"Engine running (PID {st.session_state.engine_pid})"
            )
        else:
            st.info("Engine stopped")

    st.divider()
    st.subheader("Recent events")
    st.caption("Tails `events.jsonl`. Click the rerun button (or the ⋮ menu → Rerun) to refresh.")

    events = _read_events(30)
    if not events:
        st.info("No events yet. Start the engine to see activity here.")
    else:
        # Render most-recent-first.
        rows = []
        for e in reversed(events):
            level = e.get("level", "info")
            icon = {"info": "ℹ️", "warning": "⚠️", "error": "❌", "debug": "🐛"}.get(level, "•")
            rows.append({
                "Time": (e.get("timestamp") or "")[11:19],
                "": icon,
                "Type": e.get("type", ""),
                "Phone": e.get("phone", ""),
                "Message": (e.get("message") or "")[:100],
            })
        st.dataframe(rows, use_container_width=True, hide_index=True)


# --- Conversations tab ---

with tab_convs:
    # Stats card at the top.
    today_stats = stats_tool.compute("today")
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("New leads today", today_stats["new_leads"])
    c2.metric("Messages sent", today_stats["sent"])
    c3.metric(
        "Success rate",
        f"{today_stats['success_rate']*100:.0f}%" if today_stats["success_rate"] is not None else "—",
    )
    c4.metric("Failed today", today_stats["failed"], delta=None)

    st.divider()

    state = conversation.load_state()
    status_filter = st.radio(
        "Filter",
        options=["all", "engaged", "handed_off", "failed"],
        horizontal=True,
    )

    rows = list(state.values())
    if status_filter != "all":
        rows = [cs for cs in rows if cs.status == status_filter]

    if not rows:
        st.info(f"No conversations{f' with status={status_filter!r}' if status_filter != 'all' else ''}.")
    else:
        rows.sort(key=lambda cs: cs.last_updated or "", reverse=True)
        df = [
            {
                "Phone": cs.lead_phone,
                "Name": cs.lead_name,
                "Program": cs.program_interest,
                "Status": cs.status,
                "Turns": f"{cs.turn_count}/{cs.max_turns}",
                "Lang": cs.detected_language or "",
                "Reason": cs.failure_reason or "",
                "Last updated": (cs.last_updated or "").replace("T", " ")[:16],
            }
            for cs in rows
        ]
        st.dataframe(df, use_container_width=True, hide_index=True)

        st.subheader("Drill into a conversation")
        phone = st.selectbox(
            "Choose a phone",
            options=[cs.lead_phone for cs in rows],
            key="conv_phone",
        )
        if phone:
            cs = state[phone]
            st.markdown(
                f"**{cs.lead_name}** • {cs.program_interest} • "
                f"status `{cs.status}` • turns {cs.turn_count}/{cs.max_turns}"
            )
            if cs.status == "failed":
                st.error(f"Failure reason: {cs.failure_reason}")
                if st.button("↻ Retry this lead", key=f"retry_{phone}"):
                    st.info(
                        "Run `python -m tools.conversations retry "
                        f"{phone}` from a terminal — that updates the Sheet."
                    )
            for turn in cs.history:
                role = turn.get("role", "")
                text = turn.get("text", "")
                ts = (turn.get("timestamp") or "").replace("T", " ")[:16]
                if role == "coordinator":
                    st.markdown(f"🧘 **Coordinator** _{ts}_  \n> {text}")
                else:
                    st.markdown(f"👤 **Lead** _{ts}_  \n> {text}")


# --- Eval tab ---

with tab_eval:
    st.subheader("Eval harness")
    if not RESULTS_PATH.exists():
        st.info(
            "No eval results yet — the eval harness ships in Phase 6.\n\n"
            "Once it's in, run `python eval/run_eval.py --prompts v1,v2,v3 --cases all` "
            "to populate this tab."
        )
    else:
        try:
            with RESULTS_PATH.open(encoding="utf-8") as f:
                data = json.load(f)
            prompts = data.get("prompt_versions") or data.get("prompts") or {}
            if prompts:
                rows = []
                metric_names = sorted({m for p in prompts.values() for m in p})
                for metric in metric_names:
                    row = {"Metric": metric}
                    for p_name, scores in prompts.items():
                        v = scores.get(metric)
                        row[p_name] = f"{v*100:.0f}%" if isinstance(v, (int, float)) and 0 <= v <= 1 else (str(v) if v is not None else "—")
                    rows.append(row)
                st.dataframe(rows, use_container_width=True, hide_index=True)
            else:
                st.warning("responder_eval.json has no prompt_versions data.")
        except (OSError, json.JSONDecodeError) as e:
            st.error(f"Failed to load eval results: {e}")
