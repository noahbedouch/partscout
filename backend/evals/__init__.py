"""Evaluation suite for the design agent.

Cases and reference designs live in the repo's evals/ folder; this package loads them,
runs the real agent loop (app.agent.run_design) on each one, grades the result with
deterministic checks, and writes per-case results. See evals/README.md.
"""
