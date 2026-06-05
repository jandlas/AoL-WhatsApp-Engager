"""CLI tooling — the first-class interface for inspecting and controlling the engine.

All commands run as ``python -m tools.<name>`` from the project root. They read
the same ``events.jsonl``, ``conversation_state.json``, and ``eval/results/``
files that the optional Streamlit dashboard reads — there is one source of
truth for everything, and the dashboard is just a thin wrapper over these CLIs.
"""
