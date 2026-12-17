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
`codex_chat`, `codex_generate_image`) whenever bridging tasks to the local
Codex CLI.

## Multi-Turn Mutual Dialogue Protocol

1. **Start or Resume**:
   - Call `codex_chat` with a clear prompt and `cwd` (active workspace path if
     applicable). Leave `session_id` unset for a new thread, or pass a known
     `session_id` (from `codex_list_sessions` or a prior `codex_chat` result) to
     continue with full context.
   - When multiple Antigravity windows may talk to Codex concurrently, always
     pass an explicit `session_id` per window—avoid `resume_last=True` and do
     not share the same `session_id` or `output_path` across windows.
   - Default to `sandbox="read-only"` for discussion, Q&A, and review. Use
     `sandbox="workspace-write"` only when Codex needs to edit files or write
     assets into the workspace.
2. **Orchestrate Turn-by-Turn Exchange**:
   - Treat each `codex_chat` call as one conversational turn.
   - Read Codex's `reply`, evaluate it critically (verify claims against local
     files or test results when relevant), and send focused follow-up feedback
     back to the same `session_id`.
   - Cap autonomous back-and-forth loops at **3–5 rounds** (unless the user
     requests more) and stop early once both sides converge or Codex resolves the
     open questions.
   - Summarize the key points exchanged and final consensus clearly for the user.

## Image Generation & Visual Iteration

1. Call `codex_generate_image(prompt=..., output_path=..., reference_images=...)`.
   - Pass `output_path` whenever the image belongs in a project or scratch
     location so the bridge automatically copies the newest file from
     `$CODEX_HOME/generated_images/<session_id>/`.
2. Inspect `saved_path` (or the latest entry in `generated_images`) directly with
   `read_file` to verify subject, layout, and text quality.
3. To refine the image, pass the same `session_id` (and optionally
   `reference_images=[saved_path]`) into another `codex_generate_image` call
   describing the single targeted change.

## Verification & Troubleshooting

- Run `codex_health` to confirm the resolved `codex.exe` path, CLI version,
  login status (`Logged in using ChatGPT`), and `image_generation_enabled`.
- Because `codex-bridge` persists sessions in `$CODEX_HOME/sessions`, any
  thread started via Antigravity also appears in the Codex Desktop App and can
  be resumed there (`codex resume <session_id>`).
