"""Stdio MCP server bridging Antigravity with the local OpenAI Codex CLI."""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import tempfile
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

import anyio
from mcp.server.fastmcp import FastMCP

IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
VALID_SANDBOXES = {"read-only", "workspace-write", "danger-full-access"}
EXIT_GRACE_SECONDS = 3.0
POLL_INTERVAL_SECONDS = 0.25
TERMINAL_STATUSES = {"completed", "failed", "timed_out", "cancelled"}

_JOBS_LOCK = threading.Lock()
_ACTIVE_PROCS: dict[str, subprocess.Popen[bytes]] = {}
_JOB_META: dict[str, dict[str, Any]] = {}

mcp = FastMCP(
    "codex-bridge",
    instructions=(
        "Use codex_chat for short multi-turn conversations (<2.5 min) with the local "
        "OpenAI Codex CLI. Because some MCP clients enforce a 3-minute per-call timeout, "
        "use codex_start + codex_poll (and codex_cancel if needed) for long-running "
        "tasks such as multi-step coding, rendering, or heavy image generation. Use "
        "codex_generate_image for quick single-image generation/editing, "
        "codex_list_sessions to inspect recent local threads, and codex_health to verify "
        "the local installation."
    ),
    log_level="WARNING",
)


def get_codex_home() -> Path:
    """Return the active CODEX_HOME directory."""
    env_home = os.environ.get("CODEX_HOME")
    if env_home:
        return Path(env_home).expanduser()
    return Path.home() / ".codex"


def get_jobs_root() -> Path:
    """Return the root directory storing async job metadata and logs."""
    env_dir = os.environ.get("CODEX_BRIDGE_JOBS_DIR")
    if env_dir:
        return Path(env_dir).expanduser()
    return Path(tempfile.gettempdir()) / "codex_bridge_jobs"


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
    turn_completed = False
    turn_failed = False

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
            turn_completed = True
            usage = event.get("usage")
        elif evt_type == "turn.failed":
            turn_failed = True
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
        "turn_completed": turn_completed,
        "turn_failed": turn_failed,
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


def _wrap_image_prompt(prompt: str) -> str:
    """Wrap a user image request so Codex uses its built-in image_gen tool."""
    return (
        "Use your built-in `image_gen` tool (the `imagegen` skill default built-in mode) "
        "to generate or edit the requested raster image. Do not substitute SVG/HTML/CSS "
        "code unless explicitly asked, and do not switch to scripts/image_gen.py. "
        "If reference images are attached, inspect them first and preserve requested invariants.\n\n"
        f"Image request:\n{prompt}"
    )


def _popen_creation_kwargs() -> dict[str, Any]:
    """Return platform-specific kwargs so we can kill the spawned process tree cleanly."""
    if os.name == "nt":
        flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        flags |= getattr(subprocess, "CREATE_NO_WINDOW", 0)
        return {"creationflags": flags}
    return {"start_new_session": True}


def _terminate_process_tree(pid: int) -> None:
    """Forcefully terminate a spawned process and its descendant subtree."""
    if pid <= 0:
        return
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(pid)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except (OSError, subprocess.SubprocessError):
            pass
    else:
        try:
            os.killpg(os.getpgid(pid), signal.SIGKILL)
        except (OSError, ProcessLookupError):
            pass


def _read_text_safe(path: Path) -> str:
    """Read UTF-8 text defensively while a child process may still be writing."""
    if not path.is_file():
        return ""
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    """Atomically write JSON metadata so polling reads never see partial files."""
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def _load_job_meta(job_id: str) -> dict[str, Any] | None:
    """Load job metadata from memory or disk."""
    with _JOBS_LOCK:
        cached = _JOB_META.get(job_id)
        if cached is not None:
            return dict(cached)
    meta_path = get_jobs_root() / job_id / "meta.json"
    if meta_path.is_file():
        try:
            return json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
    return None


def _save_job_meta(job_id: str, meta: dict[str, Any]) -> None:
    """Persist job metadata in memory and on disk."""
    job_dir = Path(meta["job_dir"])
    with _JOBS_LOCK:
        _JOB_META[job_id] = dict(meta)
    try:
        _write_json_atomic(job_dir / "meta.json", meta)
    except OSError:
        pass


def _is_pid_alive(pid: int) -> bool:
    """Best-effort check whether an OS PID still exists (for cross-restart polling)."""
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            proc = subprocess.run(
                ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=5,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            return f'"{pid}"' in proc.stdout
        except (OSError, subprocess.SubprocessError):
            return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _finalize_image_copy(meta: dict[str, Any], result: dict[str, Any]) -> None:
    """Copy newly generated image to requested output_path without claiming stale files."""
    raw_target = meta.get("output_path")
    if not raw_target:
        return
    target_path = Path(raw_target)
    before_target_mtime = meta.get("before_target_mtime")

    if result.get("generated_images"):
        latest_generated = Path(result["generated_images"][-1])
        if latest_generated.is_file():
            target_path.parent.mkdir(parents=True, exist_ok=True)
            if latest_generated.resolve() != target_path.resolve():
                shutil.copy2(latest_generated, target_path)
            result["saved_path"] = str(target_path)
    elif target_path.is_file():
        after_target_mtime = target_path.stat().st_mtime_ns
        if before_target_mtime is None or after_target_mtime > before_target_mtime:
            result["saved_path"] = str(target_path)


def _start_codex_job_sync(
    *,
    prompt: str,
    session_id: str | None = None,
    resume_last: bool = False,
    cwd: str | None = None,
    sandbox: str = "read-only",
    model: str | None = None,
    images: list[str] | None = None,
    output_path: str | None = None,
    is_image_gen: bool = False,
    timeout_seconds: int | None = 0,
) -> dict[str, Any]:
    """Launch `codex exec` using file-backed stdin/stdout/stderr (no pipe deadlocks).

    Pass `timeout_seconds=0` (or `<= 0` / `None`) for no elapsed-time limit.
    """
    if not prompt or not prompt.strip():
        return {"ok": False, "error": "Prompt must not be empty."}
    if sandbox not in VALID_SANDBOXES:
        return {
            "ok": False,
            "error": f"Invalid sandbox '{sandbox}'. Must be one of {sorted(VALID_SANDBOXES)}.",
        }

    target_path = Path(output_path).expanduser().resolve() if output_path else None
    before_target_mtime = (
        target_path.stat().st_mtime_ns if target_path and target_path.is_file() else None
    )
    effective_cwd_raw = cwd or (str(target_path.parent) if target_path else None)
    if target_path and effective_cwd_raw:
        Path(effective_cwd_raw).mkdir(parents=True, exist_ok=True)

    try:
        codex_exe = find_codex_executable()
        resolved_cwd = _resolve_cwd(effective_cwd_raw)
        resolved_images = _validate_images(images)
    except (FileNotFoundError, NotADirectoryError) as exc:
        return {"ok": False, "error": str(exc)}

    effective_prompt = _wrap_image_prompt(prompt) if is_image_gen else prompt
    codex_home = get_codex_home()
    before_images = _snapshot_generated_images(codex_home)

    job_id = uuid.uuid4().hex[:12]
    job_dir = get_jobs_root() / job_id
    job_dir.mkdir(parents=True, exist_ok=True)

    prompt_file = job_dir / "prompt.txt"
    stdout_file = job_dir / "stdout.jsonl"
    stderr_file = job_dir / "stderr.log"
    last_msg_file = job_dir / "last_message.txt"
    prompt_file.write_text(effective_prompt, encoding="utf-8")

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
    # Read prompt from file-backed stdin ('-') to avoid CLI length limits and pipe deadlocks.
    cmd.append("-")

    try:
        with (
            prompt_file.open("rb") as in_fh,
            stdout_file.open("wb") as out_fh,
            stderr_file.open("wb") as err_fh,
        ):
            proc = subprocess.Popen(
                cmd,
                stdin=in_fh,
                stdout=out_fh,
                stderr=err_fh,
                cwd=str(resolved_cwd or Path.home()),
                close_fds=True,
                **_popen_creation_kwargs(),
            )
    except OSError as exc:
        return {"ok": False, "error": f"Failed to launch Codex: {exc}", "codex_exe": str(codex_exe)}

    now = time.time()
    normalized_timeout = (
        None if (timeout_seconds is None or timeout_seconds <= 0) else max(10, int(timeout_seconds))
    )
    meta: dict[str, Any] = {
        "job_id": job_id,
        "job_dir": str(job_dir),
        "status": "running",
        "pid": proc.pid,
        "codex_exe": str(codex_exe),
        "codex_home": str(codex_home),
        "requested_session_id": cleaned_sid or None,
        "output_path": str(target_path) if target_path else None,
        "before_target_mtime": before_target_mtime,
        "before_images": before_images,
        "started_at": now,
        "timeout_seconds": normalized_timeout,
        "turn_seen_at": None,
        "result": None,
    }
    with _JOBS_LOCK:
        _ACTIVE_PROCS[job_id] = proc
    _save_job_meta(job_id, meta)

    return {
        "ok": True,
        "job_id": job_id,
        "status": "running",
        "pid": proc.pid,
        "session_id": cleaned_sid or None,
        "timeout_seconds": meta["timeout_seconds"],
        "unlimited": meta["timeout_seconds"] is None,
        "codex_exe": str(codex_exe),
        "started_at": _format_epoch_iso(now),
    }


def _poll_job_once_sync(job_id: str) -> dict[str, Any]:
    """Inspect a running or finished job once, finalizing cleanly when complete."""
    meta = _load_job_meta(job_id)
    if meta is None:
        return {"ok": False, "job_id": job_id, "status": "not_found", "error": f"Unknown job_id: {job_id}"}

    if meta.get("status") in TERMINAL_STATUSES and meta.get("result") is not None:
        return dict(meta["result"])

    job_dir = Path(meta["job_dir"])
    stdout_file = job_dir / "stdout.jsonl"
    stderr_file = job_dir / "stderr.log"
    last_msg_file = job_dir / "last_message.txt"

    raw_stdout = _read_text_safe(stdout_file)
    raw_stderr = _read_text_safe(stderr_file)
    parsed = _parse_codex_jsonl(raw_stdout)
    active_session_id = parsed["thread_id"] or meta.get("requested_session_id")
    stderr_tail = "\n".join(raw_stderr.splitlines()[-15:]).strip()
    now = time.time()
    elapsed = round(max(0.0, now - float(meta["started_at"])), 2)

    with _JOBS_LOCK:
        proc = _ACTIVE_PROCS.get(job_id)

    returncode: int | None = None
    running = False
    if proc is not None:
        returncode = proc.poll()
        running = returncode is None
    else:
        running = _is_pid_alive(int(meta.get("pid") or 0))

    turn_done = parsed["turn_completed"] or parsed["turn_failed"]
    if turn_done and meta.get("turn_seen_at") is None:
        meta["turn_seen_at"] = now
        _save_job_meta(job_id, meta)

    timeout_limit = meta.get("timeout_seconds")
    timed_out = (
        running
        and timeout_limit is not None
        and float(timeout_limit) > 0
        and elapsed >= float(timeout_limit)
    )
    grace_expired = (
        running
        and turn_done
        and meta.get("turn_seen_at") is not None
        and (now - float(meta["turn_seen_at"])) >= EXIT_GRACE_SECONDS
    )

    if running and not timed_out and not grace_expired:
        return {
            "ok": True,
            "job_id": job_id,
            "status": "running",
            "elapsed_seconds": elapsed,
            "session_id": active_session_id,
            "tool_events_count": len(parsed["tool_events"]),
            "tool_events_tail": parsed["tool_events"][-5:],
            "partial_reply": parsed["messages"][-1] if parsed["messages"] else "",
            "codex_exe": meta["codex_exe"],
        }

    # Terminate lingering descendant processes if timed out or stalled after turn completion.
    if timed_out or grace_expired:
        _terminate_process_tree(int(meta.get("pid") or 0))
        if proc is not None:
            try:
                returncode = proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass

    with _JOBS_LOCK:
        _ACTIVE_PROCS.pop(job_id, None)

    reply = _read_text_safe(last_msg_file).strip()
    if not reply and parsed["messages"]:
        reply = "\n\n".join(parsed["messages"]).strip()

    codex_home = Path(meta.get("codex_home") or get_codex_home())
    after_images = _snapshot_generated_images(codex_home)
    new_images = _diff_generated_images(
        meta.get("before_images") or {},
        after_images,
        session_id=active_session_id,
        codex_home=codex_home,
    )

    if timed_out:
        status = "timed_out"
        ok = False
    elif parsed["turn_failed"]:
        status = "failed"
        ok = False
    elif parsed["turn_completed"] and not parsed["errors"]:
        status = "completed"
        ok = True
    elif (returncode == 0 or returncode is None) and not parsed["errors"] and reply:
        status = "completed"
        ok = True
    else:
        status = "failed"
        ok = False

    result: dict[str, Any] = {
        "ok": ok,
        "job_id": job_id,
        "status": status,
        "elapsed_seconds": elapsed,
        "session_id": active_session_id,
        "reply": reply,
        "generated_images": new_images,
        "usage": parsed["usage"],
        "codex_exe": meta["codex_exe"],
    }
    if grace_expired:
        result["forced_exit_after_turn"] = True
    if not ok:
        if returncode is not None:
            result["returncode"] = returncode
        if timed_out:
            result["error"] = (
                f"Codex timed out after {meta['timeout_seconds']}s; process tree terminated. "
                "Resume with session_id or use codex_start + codex_poll with a larger timeout."
            )
        else:
            result["error"] = (
                "; ".join(parsed["errors"])
                or stderr_tail
                or "Codex returned non-zero status."
            )
        if stderr_tail:
            result["stderr_tail"] = stderr_tail

    _finalize_image_copy(meta, result)

    meta["status"] = status
    meta["finished_at"] = now
    meta["result"] = result
    _save_job_meta(job_id, meta)
    return result


def _wait_for_job_sync(job_id: str, wait_seconds: float) -> dict[str, Any]:
    """Poll a job until terminal status or `wait_seconds` elapses."""
    deadline = time.monotonic() + max(0.0, wait_seconds)
    while True:
        state = _poll_job_once_sync(job_id)
        if state.get("status") != "running" or time.monotonic() >= deadline:
            return state
        remaining = deadline - time.monotonic()
        time.sleep(min(POLL_INTERVAL_SECONDS, max(0.05, remaining)))


def _cancel_job_sync(job_id: str) -> dict[str, Any]:
    """Cancel a running job and terminate its process tree."""
    meta = _load_job_meta(job_id)
    if meta is None:
        return {"ok": False, "job_id": job_id, "status": "not_found", "error": f"Unknown job_id: {job_id}"}
    if meta.get("status") in TERMINAL_STATUSES and meta.get("result") is not None:
        return dict(meta["result"])

    _terminate_process_tree(int(meta.get("pid") or 0))
    with _JOBS_LOCK:
        proc = _ACTIVE_PROCS.pop(job_id, None)
    if proc is not None:
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass

    job_dir = Path(meta["job_dir"])
    parsed = _parse_codex_jsonl(_read_text_safe(job_dir / "stdout.jsonl"))
    now = time.time()
    result: dict[str, Any] = {
        "ok": False,
        "job_id": job_id,
        "status": "cancelled",
        "elapsed_seconds": round(max(0.0, now - float(meta["started_at"])), 2),
        "session_id": parsed["thread_id"] or meta.get("requested_session_id"),
        "reply": _read_text_safe(job_dir / "last_message.txt").strip()
        or ("\n\n".join(parsed["messages"]).strip()),
        "error": "Job cancelled by caller.",
        "codex_exe": meta["codex_exe"],
    }
    meta["status"] = "cancelled"
    meta["finished_at"] = now
    meta["result"] = result
    _save_job_meta(job_id, meta)
    return result


def _run_codex_turn_sync(
    *,
    prompt: str,
    session_id: str | None = None,
    resume_last: bool = False,
    cwd: str | None = None,
    sandbox: str = "read-only",
    model: str | None = None,
    images: list[str] | None = None,
    output_path: str | None = None,
    is_image_gen: bool = False,
    timeout_seconds: int = 150,
) -> dict[str, Any]:
    """Execute one synchronous turn using the pipe-safe job runner."""
    effective_timeout = 150 if (timeout_seconds is None or timeout_seconds <= 0) else max(10, int(timeout_seconds))
    started = _start_codex_job_sync(
        prompt=prompt,
        session_id=session_id,
        resume_last=resume_last,
        cwd=cwd,
        sandbox=sandbox,
        model=model,
        images=images,
        output_path=output_path,
        is_image_gen=is_image_gen,
        timeout_seconds=effective_timeout,
    )
    if not started.get("ok"):
        return started
    return _wait_for_job_sync(started["job_id"], wait_seconds=effective_timeout + 10.0)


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
            "jobs_dir": str(get_jobs_root()),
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
async def codex_start(
    prompt: str,
    session_id: str | None = None,
    resume_last: bool = False,
    cwd: str | None = None,
    sandbox: Literal["read-only", "workspace-write", "danger-full-access"] = "read-only",
    model: str | None = None,
    images: list[str] | None = None,
    output_path: str | None = None,
    is_image_gen: bool = False,
    timeout_seconds: int = 0,
) -> dict[str, Any]:
    """Start a Codex turn asynchronously and return `job_id` immediately.

    Defaults to `timeout_seconds=0` (no elapsed-time limit) so complex tasks run until
    completion or explicit `codex_cancel`. Use with `codex_poll` to avoid MCP client
    3-minute per-call timeouts. Set `is_image_gen=True` (and optionally `output_path`)
    for long image generation or editing jobs.
    """
    effective_sandbox = "workspace-write" if is_image_gen else sandbox
    return await anyio.to_thread.run_sync(
        lambda: _start_codex_job_sync(
            prompt=prompt,
            session_id=session_id,
            resume_last=resume_last,
            cwd=cwd,
            sandbox=effective_sandbox,
            model=model,
            images=images,
            output_path=output_path,
            is_image_gen=is_image_gen,
            timeout_seconds=timeout_seconds,
        )
    )


@mcp.tool()
async def codex_poll(job_id: str, wait_seconds: int = 0) -> dict[str, Any]:
    """Poll an async job started by `codex_start`.

    Set `wait_seconds` (0–120) to wait cleanly until the job completes or the poll
    window elapses without tripping a 3-minute MCP transport timeout.
    """
    capped_wait = max(0, min(wait_seconds, 120))
    return await anyio.to_thread.run_sync(
        lambda: _wait_for_job_sync(job_id.strip(), wait_seconds=float(capped_wait))
    )


@mcp.tool()
async def codex_cancel(job_id: str) -> dict[str, Any]:
    """Cancel a running async job started by `codex_start` and terminate its process tree."""
    return await anyio.to_thread.run_sync(lambda: _cancel_job_sync(job_id.strip()))


@mcp.tool()
async def codex_chat(
    prompt: str,
    session_id: str | None = None,
    resume_last: bool = False,
    cwd: str | None = None,
    sandbox: Literal["read-only", "workspace-write", "danger-full-access"] = "read-only",
    model: str | None = None,
    images: list[str] | None = None,
    timeout_seconds: int = 150,
) -> dict[str, Any]:
    """Send a prompt to Codex synchronously, starting or resuming a session.

    Uses file-backed I/O (no pipe-EOF hangs) and defaults to 150s so timeouts return
    cleanly before a 3-minute MCP client deadline. For heavy or multi-step tasks
    expected to exceed ~2 minutes, use `codex_start` + `codex_poll` instead.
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
    timeout_seconds: int = 165,
) -> dict[str, Any]:
    """Generate or edit a raster image using Codex's built-in image_gen tool.

    Detects new images written under CODEX_HOME/generated_images/<session_id>/ and
    optionally copies the final generated image to `output_path`. For multi-step or
    heavy image jobs that may exceed ~2.5 minutes, use `codex_start(is_image_gen=True)`
    with `codex_poll`.
    """
    return await anyio.to_thread.run_sync(
        lambda: _run_codex_turn_sync(
            prompt=prompt,
            session_id=session_id,
            cwd=cwd,
            sandbox="workspace-write",
            model=model,
            images=reference_images,
            output_path=output_path,
            is_image_gen=True,
            timeout_seconds=timeout_seconds,
        )
    )


def main() -> None:
    """Run the Codex Bridge MCP server over stdio."""
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
