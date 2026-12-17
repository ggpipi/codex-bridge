"""Stdio MCP server bridging Antigravity with the local OpenAI Codex CLI."""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

import anyio
from mcp.server.fastmcp import FastMCP

IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
VALID_SANDBOXES = {"read-only", "workspace-write", "danger-full-access"}

mcp = FastMCP(
    "codex-bridge",
    instructions=(
        "Use codex_chat to start or resume multi-turn conversations with the local "
        "OpenAI Codex CLI, codex_generate_image to generate or edit raster images via "
        "Codex's built-in image_gen tool, codex_list_sessions to inspect recent local "
        "Codex threads, and codex_health to verify the local installation."
    ),
    log_level="WARNING",
)


def get_codex_home() -> Path:
    """Return the active CODEX_HOME directory."""
    env_home = os.environ.get("CODEX_HOME")
    if env_home:
        return Path(env_home).expanduser()
    return Path.home() / ".codex"


def _parse_version_key(path_obj: Path) -> tuple[int, ...]:
    """Extract numeric version segments from a path for newest-first sorting."""
    nums = [int(part) for part in re.findall(r"\d+", path_obj.as_posix())]
    return tuple(nums)


def _find_appx_codex_candidates() -> list[Path]:
    """Locate OpenAI.Codex Appx installs via Windows registry without listing WindowsApps."""
    found: list[Path] = []
    try:
        import winreg
    except ImportError:
        return found

    subkey = r"Software\Classes\Local Settings\Software\Microsoft\Windows\CurrentVersion\AppModel\Repository\Packages"
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey) as key:
            idx = 0
            while True:
                try:
                    pkg_name = winreg.EnumKey(key, idx)
                    idx += 1
                    if not pkg_name.startswith("OpenAI.Codex_"):
                        continue
                    with winreg.OpenKey(key, pkg_name) as pkg_key:
                        root_dir, _ = winreg.QueryValueEx(pkg_key, "PackageRootFolder")
                    exe = Path(root_dir) / "app" / "resources" / "codex.exe"
                    if exe.is_file():
                        found.append(exe)
                except OSError:
                    break
    except OSError:
        pass
    return found


def find_codex_executable() -> Path:
    """Locate the newest runnable local codex executable."""
    env_path = os.environ.get("CODEX_CLI_PATH")
    if env_path:
        candidate = Path(env_path).expanduser()
        if candidate.is_file():
            return candidate

    which_path = shutil.which("codex")
    if which_path:
        candidate = Path(which_path)
        if candidate.is_file():
            return candidate

    candidates: list[Path] = _find_appx_codex_candidates()

    program_files = Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
    windows_apps = program_files / "WindowsApps"
    if not candidates and windows_apps.is_dir():
        try:
            for pkg in windows_apps.glob("OpenAI.Codex_*"):
                exe = pkg / "app" / "resources" / "codex.exe"
                if exe.is_file():
                    candidates.append(exe)
        except OSError:
            pass

    home = Path.home()
    for ext_root in (home / ".vscode" / "extensions", home / ".antigravity" / "extensions"):
        if ext_root.is_dir():
            for ext_dir in ext_root.glob("openai.chatgpt-*"):
                for pattern in ("bin/windows-x86_64/codex.exe", "bin/*/codex", "bin/*/codex.exe"):
                    for exe in ext_dir.glob(pattern):
                        if exe.is_file():
                            candidates.append(exe)

    if not candidates:
        raise FileNotFoundError(
            "Could not locate codex executable. Install Codex or set CODEX_CLI_PATH."
        )

    # Prefer the Desktop app binary when present, then newest version overall.
    candidates.sort(
        key=lambda p: (1 if "WindowsApps" in p.parts else 0, _parse_version_key(p)),
        reverse=True,
    )
    return candidates[0]


def _snapshot_generated_images(codex_home: Path) -> dict[str, int]:
    """Snapshot file mtime_ns under CODEX_HOME/generated_images."""
    root = codex_home / "generated_images"
    snapshot: dict[str, int] = {}
    if not root.is_dir():
        return snapshot
    for path in root.rglob("*"):
        if path.is_file() and path.suffix.lower() in IMAGE_EXTENSIONS:
            try:
                snapshot[str(path.resolve())] = path.stat().st_mtime_ns
            except OSError:
                continue
    return snapshot


def _diff_generated_images(
    before: dict[str, int],
    after: dict[str, int],
    session_id: str | None = None,
    codex_home: Path | None = None,
) -> list[str]:
    """Return new or updated image paths scoped strictly to `session_id` when known."""
    changed: list[tuple[int, str]] = []
    for path_str, mtime_ns in after.items():
        if path_str not in before or mtime_ns > before[path_str]:
            changed.append((mtime_ns, path_str))

    if session_id and changed:
        base_home = (codex_home or get_codex_home()).resolve()
        gen_root = base_home / "generated_images"
        session_hits: list[tuple[int, str]] = []
        root_level_hits: list[tuple[int, str]] = []

        for mtime_ns, path_str in changed:
            resolved = Path(path_str).resolve()
            try:
                rel = resolved.relative_to(gen_root)
            except ValueError:
                # Fallback for unit tests or synthetic paths without matching gen_root.
                marker = f"{os.sep}generated_images{os.sep}{session_id}{os.sep}".lower()
                if marker in path_str.lower():
                    session_hits.append((mtime_ns, path_str))
                continue

            if len(rel.parts) >= 2:
                # Never fall back to images inside another concurrent session's directory.
                if rel.parts[0].lower() == session_id.lower():
                    session_hits.append((mtime_ns, path_str))
            elif len(rel.parts) == 1:
                root_level_hits.append((mtime_ns, path_str))

        changed = session_hits if session_hits else root_level_hits

    changed.sort(key=lambda item: item[0])
    return [path_str for _, path_str in changed]


def _parse_codex_jsonl(raw_stdout: str) -> dict[str, Any]:
    """Parse JSONL events emitted by `codex exec --json`."""
    thread_id: str | None = None
    messages: list[str] = []
    usage: dict[str, Any] | None = None
    errors: list[str] = []
    tool_events: list[str] = []

    for line in raw_stdout.splitlines():
        text = line.strip()
        if not text.startswith("{"):
            continue
        try:
            event = json.loads(text)
        except json.JSONDecodeError:
            continue

        evt_type = event.get("type")
        if evt_type == "thread.started":
            thread_id = event.get("thread_id") or thread_id
        elif evt_type == "turn.completed":
            usage = event.get("usage")
        elif evt_type == "turn.failed":
            err = event.get("error") or event
            errors.append(json.dumps(err, ensure_ascii=False))
        elif evt_type == "error":
            errors.append(str(event.get("message") or event))
        elif evt_type == "item.completed":
            item = event.get("item") or {}
            item_type = item.get("type")
            if item_type == "agent_message" and item.get("text"):
                messages.append(str(item["text"]))
            elif item_type and item_type != "reasoning":
                tool_events.append(str(item_type))

    return {
        "thread_id": thread_id,
        "messages": messages,
        "usage": usage,
        "errors": errors,
        "tool_events": tool_events,
    }


def _validate_images(images: list[str] | None) -> list[str]:
    """Resolve and verify all attachment image paths."""
    resolved: list[str] = []
    for raw_path in images or []:
        path = Path(raw_path).expanduser().resolve()
        if not path.is_file():
            raise FileNotFoundError(f"Image file not found: {raw_path}")
        resolved.append(str(path))
    return resolved


def _resolve_cwd(cwd: str | None) -> Path | None:
    """Validate optional working directory."""
    if not cwd:
        return None
    path = Path(cwd).expanduser().resolve()
    if not path.is_dir():
        raise NotADirectoryError(f"Working directory does not exist: {cwd}")
    return path


def _format_epoch_iso(ts: int | float | None) -> str | None:
    """Convert Unix seconds (or ms) timestamp to UTC ISO-8601 string."""
    if ts is None:
        return None
    try:
        val = float(ts)
        if val > 1e12:
            val /= 1000.0
        return datetime.fromtimestamp(val, tz=timezone.utc).isoformat().replace("+00:00", "Z")
    except (ValueError, OSError, OverflowError):
        return None


def _run_codex_turn_sync(
    *,
    prompt: str,
    session_id: str | None = None,
    resume_last: bool = False,
    cwd: str | None = None,
    sandbox: str = "read-only",
    model: str | None = None,
    images: list[str] | None = None,
    timeout_seconds: int = 180,
) -> dict[str, Any]:
    """Execute one non-interactive `codex exec` or `codex exec resume` turn."""
    if not prompt or not prompt.strip():
        return {"ok": False, "error": "Prompt must not be empty."}
    if sandbox not in VALID_SANDBOXES:
        return {
            "ok": False,
            "error": f"Invalid sandbox '{sandbox}'. Must be one of {sorted(VALID_SANDBOXES)}.",
        }

    try:
        codex_exe = find_codex_executable()
        resolved_cwd = _resolve_cwd(cwd)
        resolved_images = _validate_images(images)
    except (FileNotFoundError, NotADirectoryError) as exc:
        return {"ok": False, "error": str(exc)}

    codex_home = get_codex_home()
    before_images = _snapshot_generated_images(codex_home)

    with tempfile.TemporaryDirectory(prefix="codex_bridge_") as tmp_dir:
        last_msg_file = Path(tmp_dir) / "last_message.txt"
        cleaned_sid = session_id.strip() if session_id else ""
        is_resume = bool(cleaned_sid or resume_last)

        cmd: list[str] = [str(codex_exe), "exec"]
        if is_resume:
            cmd.append("resume")
            if cleaned_sid:
                cmd.extend(["--all", cleaned_sid])
            else:
                cmd.append("--last")
                if resolved_cwd is None:
                    cmd.append("--all")
        else:
            cmd.extend(["-s", sandbox])
            if resolved_cwd is not None:
                cmd.extend(["-C", str(resolved_cwd)])

        cmd.extend(
            [
                "--json",
                "-o",
                str(last_msg_file),
                "--skip-git-repo-check",
                "-c",
                'approval_policy="never"',
            ]
        )
        if is_resume and sandbox != "read-only":
            cmd.extend(["-c", f'sandbox_mode="{sandbox}"'])
        if model:
            cmd.extend(["-m", model])
        for img_path in resolved_images:
            cmd.extend(["-i", img_path])
        # Pass prompt via stdin ('-') to avoid Windows CreateProcess length/quoting limits.
        cmd.append("-")

        try:
            proc = subprocess.run(
                cmd,
                input=prompt,
                cwd=str(resolved_cwd or Path.home()),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=max(10, timeout_seconds),
            )
        except subprocess.TimeoutExpired:
            return {
                "ok": False,
                "error": f"Codex timed out after {timeout_seconds}s.",
                "codex_exe": str(codex_exe),
                "session_id": cleaned_sid or None,
            }

        parsed = _parse_codex_jsonl(proc.stdout)
        active_session_id = parsed["thread_id"] or cleaned_sid or None

        reply = ""
        if last_msg_file.is_file():
            reply = last_msg_file.read_text(encoding="utf-8", errors="replace").strip()
        if not reply and parsed["messages"]:
            reply = "\n\n".join(parsed["messages"]).strip()

        after_images = _snapshot_generated_images(codex_home)
        new_images = _diff_generated_images(
            before_images,
            after_images,
            session_id=active_session_id,
            codex_home=codex_home,
        )

        stderr_tail = "\n".join(proc.stderr.splitlines()[-15:]).strip()
        ok = proc.returncode == 0 and not parsed["errors"]

        result: dict[str, Any] = {
            "ok": ok,
            "session_id": active_session_id,
            "reply": reply,
            "generated_images": new_images,
            "usage": parsed["usage"],
            "codex_exe": str(codex_exe),
        }
        if not ok:
            result["returncode"] = proc.returncode
            result["error"] = "; ".join(parsed["errors"]) or stderr_tail or "Codex returned non-zero status."
        if stderr_tail and not ok:
            result["stderr_tail"] = stderr_tail
        return result


@mcp.tool()
async def codex_health() -> dict[str, Any]:
    """Inspect local Codex CLI path, version, login status, and image generation setup."""

    def _probe() -> dict[str, Any]:
        codex_exe = find_codex_executable()
        ver_proc = subprocess.run(
            [str(codex_exe), "--version"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
        login_proc = subprocess.run(
            [str(codex_exe), "login", "status"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
        feat_proc = subprocess.run(
            [str(codex_exe), "features", "list"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
        image_gen_enabled = False
        for line in feat_proc.stdout.splitlines():
            if line.startswith("image_generation "):
                image_gen_enabled = line.strip().endswith("true")
                break

        codex_home = get_codex_home()
        gen_dir = codex_home / "generated_images"
        return {
            "ok": ver_proc.returncode == 0,
            "codex_exe": str(codex_exe),
            "version": ver_proc.stdout.strip(),
            "login_status": (login_proc.stdout or login_proc.stderr).strip(),
            "codex_home": str(codex_home),
            "image_generation_enabled": image_gen_enabled,
            "generated_images_dir": str(gen_dir),
            "generated_images_dir_exists": gen_dir.is_dir(),
        }

    try:
        return await anyio.to_thread.run_sync(_probe)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)}


@mcp.tool()
async def codex_list_sessions(
    limit: int = 10,
    include_exec: bool = True,
    include_archived: bool = False,
) -> dict[str, Any]:
    """List recent local Codex sessions from state_5.sqlite and session_index.jsonl."""

    def _read_sessions() -> dict[str, Any]:
        codex_home = get_codex_home()
        capped = max(1, min(limit, 50))

        index_map: dict[str, dict[str, Any]] = {}
        index_order: list[dict[str, Any]] = []
        index_path = codex_home / "session_index.jsonl"
        if index_path.is_file():
            with index_path.open("r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    raw = line.strip()
                    if not raw:
                        continue
                    try:
                        entry = json.loads(raw)
                    except json.JSONDecodeError:
                        continue
                    sid = entry.get("id")
                    if sid:
                        index_map[sid] = entry
                        index_order.append(entry)

        db_path = codex_home / "state_5.sqlite"
        if db_path.is_file():
            try:
                uri = f"file:{db_path.resolve().as_posix()}?mode=ro"
                conn = sqlite3.connect(uri, uri=True, timeout=5.0)
                try:
                    clauses = []
                    if not include_exec:
                        clauses.append("source != 'exec'")
                    if not include_archived:
                        clauses.append("COALESCE(archived, 0) = 0")
                    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
                    total = conn.execute(
                        f"SELECT COUNT(*) FROM threads {where_sql}"
                    ).fetchone()[0]
                    rows = conn.execute(
                        f"""
                        SELECT id, source, title, cwd, updated_at, archived
                        FROM threads
                        {where_sql}
                        ORDER BY updated_at DESC
                        LIMIT ?
                        """,
                        (capped,),
                    ).fetchall()
                finally:
                    conn.close()

                sessions: list[dict[str, Any]] = []
                for sid, source, title, cwd_val, updated_at, archived in rows:
                    idx_entry = index_map.get(sid, {})
                    display_title = idx_entry.get("thread_name") or title or ""
                    clean_cwd = str(cwd_val).removeprefix("\\\\?\\") if cwd_val else None
                    sessions.append(
                        {
                            "id": sid,
                            "title": display_title,
                            "source": source,
                            "cwd": clean_cwd,
                            "updated_at": idx_entry.get("updated_at") or _format_epoch_iso(updated_at),
                            "archived": bool(archived),
                            "resume_command": f"codex resume {sid}",
                        }
                    )
                return {
                    "ok": True,
                    "source_store": "state_5.sqlite",
                    "sessions": sessions,
                    "total_indexed": total,
                }
            except sqlite3.Error:
                pass

        index_order.reverse()
        fallback_sessions = [
            {
                "id": item.get("id"),
                "title": item.get("thread_name", ""),
                "source": "session_index",
                "updated_at": item.get("updated_at"),
                "resume_command": f"codex resume {item.get('id')}" if item.get("id") else None,
            }
            for item in index_order[:capped]
        ]
        return {
            "ok": True,
            "source_store": "session_index.jsonl",
            "sessions": fallback_sessions,
            "total_indexed": len(index_order),
        }

    return await anyio.to_thread.run_sync(_read_sessions)


@mcp.tool()
async def codex_chat(
    prompt: str,
    session_id: str | None = None,
    resume_last: bool = False,
    cwd: str | None = None,
    sandbox: Literal["read-only", "workspace-write", "danger-full-access"] = "read-only",
    model: str | None = None,
    images: list[str] | None = None,
    timeout_seconds: int = 180,
) -> dict[str, Any]:
    """Send a prompt to Codex, starting a new session or continuing an existing one.

    Pass `session_id` (returned from a previous call or `codex_list_sessions`) to hold
    multi-turn conversations safely across concurrent windows. Avoid `resume_last=True`
    when multiple windows are running concurrently.
    """
    return await anyio.to_thread.run_sync(
        lambda: _run_codex_turn_sync(
            prompt=prompt,
            session_id=session_id,
            resume_last=resume_last,
            cwd=cwd,
            sandbox=sandbox,
            model=model,
            images=images,
            timeout_seconds=timeout_seconds,
        )
    )


@mcp.tool()
async def codex_generate_image(
    prompt: str,
    output_path: str | None = None,
    reference_images: list[str] | None = None,
    session_id: str | None = None,
    cwd: str | None = None,
    model: str | None = None,
    timeout_seconds: int = 240,
) -> dict[str, Any]:
    """Generate or edit a raster image using Codex's built-in image_gen tool.

    Detects new images written under CODEX_HOME/generated_images/<session_id>/ and
    optionally copies the final generated image to `output_path`.
    """
    target_path = Path(output_path).expanduser().resolve() if output_path else None
    before_target_mtime = (
        target_path.stat().st_mtime_ns if target_path and target_path.is_file() else None
    )
    effective_cwd = cwd or (str(target_path.parent) if target_path else None)
    if effective_cwd:
        Path(effective_cwd).mkdir(parents=True, exist_ok=True)

    image_instruction = (
        "Use your built-in `image_gen` tool (the `imagegen` skill default built-in mode) "
        "to generate or edit the requested raster image. Do not substitute SVG/HTML/CSS "
        "code unless explicitly asked, and do not switch to scripts/image_gen.py. "
        "If reference images are attached, inspect them first and preserve requested invariants.\n\n"
        f"Image request:\n{prompt}"
    )

    result = await anyio.to_thread.run_sync(
        lambda: _run_codex_turn_sync(
            prompt=image_instruction,
            session_id=session_id,
            cwd=effective_cwd,
            sandbox="workspace-write",
            model=model,
            images=reference_images,
            timeout_seconds=timeout_seconds,
        )
    )

    if target_path and result.get("generated_images"):
        latest_generated = Path(result["generated_images"][-1])
        if latest_generated.is_file():
            target_path.parent.mkdir(parents=True, exist_ok=True)
            if latest_generated.resolve() != target_path.resolve():
                shutil.copy2(latest_generated, target_path)
            result["saved_path"] = str(target_path)
    elif target_path and target_path.is_file():
        after_target_mtime = target_path.stat().st_mtime_ns
        if before_target_mtime is None or after_target_mtime > before_target_mtime:
            result["saved_path"] = str(target_path)

    return result


def main() -> None:
    """Run the Codex Bridge MCP server over stdio."""
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
