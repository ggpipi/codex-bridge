# Codex Bridge

An [Antigravity](https://antigravity.google/) plugin and Stdio **MCP server** that connects Antigravity to your local **OpenAI Codex CLI** (`codex`) for:

- **Stateful multi-turn conversations** (`codex exec` + `codex exec resume --json`)
- **Collaborative code reviews & design debates** between Antigravity and Codex
- **Built-in image generation & editing** via Codex's native `image_gen` tool (no separate `OPENAI_API_KEY` required when logged in via ChatGPT)
- **Async job execution** (`codex_start` / `codex_poll` / `codex_cancel`) to bypass MCP client 3-minute per-call transport timeouts
- **Pipe-safe Windows process management** (file-backed stdin/stdout/stderr, early `turn.completed` detection, and process-tree cleanup)
- **Session discovery** across both interactive Desktop/VS Code threads (`state_5.sqlite` / `session_index.jsonl`) and headless `exec` threads

## Why This Exists

Recent OpenAI Codex CLI builds (`0.171+` / `0.178+` / `0.179+`) removed the legacy `codex mcp-server` subcommand and expose `codex exec` (with JSONL streaming + `resume`) and `app-server` instead. On Windows, Codex Desktop (`OpenAI.Codex` from Microsoft Store) and the VS Code extension also bundle `codex.exe` outside `PATH`.

`codex-bridge` wraps `codex exec` cleanly behind a standard Python `FastMCP` Stdio server and automatically locates the newest installed `codex` binary.

## Exposed MCP Tools

| Tool | Description |
| :--- | :--- |
| `codex_health` | Resolves the active `codex` executable, CLI version, login status, `jobs_dir`, and whether `image_generation` is enabled. |
| `codex_list_sessions` | Reads `$CODEX_HOME/state_5.sqlite` (read-only) and `session_index.jsonl` to list recent local threads (`include_exec`, `include_archived`). |
| `codex_chat` | Synchronous turn runner (`default timeout_seconds=150`) using file-backed I/O so calls return cleanly before a 3-minute MCP deadline. Supports `session_id`, `sandbox`, `model`, and `-i` image attachments. |
| `codex_start` | Starts a Codex turn asynchronously (`default timeout_seconds=0`, i.e., **no time limit**; pass a positive number only if you want a deadline) and returns `job_id` immediately. Pass `is_image_gen=True` (and optional `output_path`) for heavy image jobs. |
| `codex_poll` | Polls an async job (`wait_seconds` 0–120 for clean long-polling). Returns live `elapsed_seconds`, `session_id`, `tool_events_tail`, and `partial_reply` while running, then the full result once complete. |
| `codex_cancel` | Cancels a running async job and terminates its spawned process tree. |
| `codex_generate_image` | Quick synchronous image generation/editing (`default timeout_seconds=165`) using Codex's built-in `image_gen` tool, tracking only images created under `$CODEX_HOME/generated_images/<session_id>/` and copying to `output_path` if specified. |

## Avoiding 3-Minute MCP Timeouts

Many MCP clients (including Antigravity) enforce a **3-minute (`3m0s`) per-call deadline**.

- Use `codex_chat` / `codex_generate_image` for quick turns expected to finish under ~2.5 minutes.
- Use `codex_start` followed by `codex_poll(job_id, wait_seconds=45)` for multi-step coding, rendering, or slow image jobs.
- Under the hood, all calls redirect `stdin`/`stdout`/`stderr` to temporary files instead of OS pipes so descendant processes spawned by Codex can never deadlock `communicate()` after `turn.completed`.

## Prerequisites

- Python 3.10+
- Local OpenAI Codex CLI / Codex Desktop App / VS Code Codex extension (authenticated via `codex login` or `OPENAI_API_KEY`)
- Python packages:

```bash
pip install -r requirements.txt
```

## Installation (Antigravity Plugin)

### Option 1: One-step local install

Run from the repository root using the Python environment where `mcp` is installed:

```bash
python scripts/install_plugin.py
```

This copies the plugin bundle into `~/.gemini/config/plugins/codex-bridge/` and writes `mcp_config.json` with your exact Python interpreter path.

### Option 2: Manual setup

1. Copy this repository (excluding `.git` and `tests`) into `~/.gemini/config/plugins/codex-bridge/`.
2. Copy [`mcp_config.example.json`](./mcp_config.example.json) to `mcp_config.json` inside `~/.gemini/config/plugins/codex-bridge/` and fill in your Python interpreter and `scripts/codex_bridge_mcp.py` paths.

Antigravity automatically discovers `~/.gemini/config/plugins/codex-bridge/` on the next turn/session.

### Standalone MCP Client Usage

Any MCP-compatible client can also launch the server directly over Stdio:

```bash
python scripts/codex_bridge_mcp.py
```

## Multi-Window Concurrency Notes

- Safe to run across multiple Antigravity windows simultaneously as long as each window passes its own explicit `session_id` (avoid `resume_last=True` when running concurrently).
- `codex_generate_image` and `codex_start(is_image_gen=True)` strictly filter new files inside `$CODEX_HOME/generated_images/<session_id>/` so concurrent sessions do not pick up each other's generated images.
- Avoid writing to the same `output_path` or sharing `sandbox="workspace-write"` edits on the same repository files across concurrent windows.

## Viewing Bridge Conversations in Codex

Sessions started through `codex exec` are saved as full rollouts under `$CODEX_HOME/sessions/` and indexed in `state_5.sqlite` with `source = 'exec'`. Because Codex Desktop / VS Code sidebars filter out non-interactive `exec` threads by default, inspect or continue a bridge session from the CLI with:

```bash
codex resume <session_id>
# or browse all sessions including non-interactive ones:
codex resume --include-non-interactive --all
```

## Running Tests

```bash
python -m unittest discover -s tests -v
```

## License

[MIT](./LICENSE)
