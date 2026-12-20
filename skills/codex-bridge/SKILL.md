---
name: codex-bridge
description: >-
  Collaborate with the user's local OpenAI Codex CLI via the `codex-bridge` MCP
  server. Use this skill when the user wants Antigravity and Codex to converse
  back and forth across multiple turns, cross-review code or architecture,
  resume an existing Codex session, or call Codex's built-in image generation.
---

# Codex Bridge Workflow

Use the `codex-bridge` MCP tools (`codex_health`, `codex_list_sessions`,
`codex_chat`, `codex_start`, `codex_poll`, `codex_cancel`,
`codex_generate_image`) whenever bridging tasks to the local Codex CLI.

## Choosing Sync vs Async (Avoid 3-Minute MCP Timeouts)

- **Short turns (<2.5 min)**: Use `codex_chat` (default `timeout_seconds=150`)
  or `codex_generate_image` (default `timeout_seconds=165`).
- **Heavy / multi-step tasks (>2 min)** — e.g. large codebase reviews, Blender
  or build scripts, multi-tool runs, or slow image edits: **prefer `codex_start`
  (omit `timeout_seconds` so it defaults to `0` = no time limit!) +
  `codex_poll(job_id, wait_seconds=45)`** (up to `wait_seconds=120` per poll)
  so Antigravity's 3-minute per-call MCP transport timeout never cuts off Codex
  mid-run. Do not set arbitrary caps like `600` or `900` unless the user
  explicitly requests a deadline. Use `codex_cancel(job_id)` to abort a stuck
  or unwanted job.

## Multi-Turn Mutual Dialogue Protocol

1. **Start or Resume**:
   - Leave `session_id` unset for a new thread, or pass a known `session_id`
     (from `codex_list_sessions` or a prior result) to continue with full
     context.
   - When multiple Antigravity windows may talk to Codex concurrently, always
     pass an explicit `session_id` per window—avoid `resume_last=True` and do
     not share the same `session_id` or `output_path` across windows.
   - Default to `sandbox="read-only"` for discussion, Q&A, and review. Use
     `sandbox="workspace-write"` only when Codex needs to edit files or write
     assets into the workspace.
2. **Orchestrate Turn-by-Turn Exchange**:
   - Treat each Codex turn as one conversational round.
   - Read Codex's `reply`, evaluate it critically (verify claims against local
     files or test results when relevant), and send focused follow-up feedback
     back to the same `session_id`.
   - Cap autonomous back-and-forth loops at **3–5 rounds** (unless the user
     requests more) and stop early once both sides converge.
   - Summarize the key points exchanged and final consensus clearly for the user.

## Image Generation & Visual Iteration

1. Call `codex_generate_image(...)` for quick images, or
   `codex_start(is_image_gen=True, output_path=..., ...)` + `codex_poll` for
   slower image generation/editing jobs.
2. Inspect `saved_path` (or the latest entry in `generated_images`) directly with
   `read_file` to verify subject, layout, and text quality.
3. To refine the image, pass the same `session_id` (and optionally
   `reference_images=[saved_path]`) into another image call describing the
   single targeted change.

## Verification & Troubleshooting

- Run `codex_health` to confirm the resolved `codex.exe` path, CLI version,
  login status (`Logged in using ChatGPT`), and `image_generation_enabled`.
- Bridge sessions are persisted in `$CODEX_HOME/sessions` and indexed in
  `state_5.sqlite` with `source = 'exec'`. Use `codex_list_sessions` or
  `codex resume <session_id>` (or `codex resume --include-non-interactive --all`)
  to inspect them in the CLI.
