"""Unit tests for codex_bridge_mcp."""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import codex_bridge_mcp as mod  # noqa: E402


def _write_fake_codex_wrapper(directory: Path, script_body: str) -> Path:
    """Create a runnable wrapper (.cmd on Windows, sh on POSIX) invoking Python."""
    py_script = directory / "fake_codex.py"
    py_script.write_text(textwrap.dedent(script_body), encoding="utf-8")
    if os.name == "nt":
        wrapper = directory / "fake_codex.cmd"
        wrapper.write_text(
            f'@echo off\r\n"{sys.executable}" "{py_script}" %*\r\n',
            encoding="utf-8",
        )
    else:
        wrapper = directory / "fake_codex"
        wrapper.write_text(
            f'#!/usr/bin/env sh\nexec "{sys.executable}" "{py_script}" "$@"\n',
            encoding="utf-8",
        )
        wrapper.chmod(0o755)
    return wrapper


class CodexBridgeTests(unittest.TestCase):
    """Test helper logic, session listing, concurrency safety, and async job lifecycle."""

    def test_diff_generated_images_isolates_concurrent_sessions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            codex_home = Path(tmp)
            sess_a = codex_home / "generated_images" / "sess-a"
            sess_b = codex_home / "generated_images" / "sess-b"
            sess_a.mkdir(parents=True)
            sess_b.mkdir(parents=True)

            old_a = sess_a / "old.png"
            old_a.write_bytes(b"old")
            before = mod._snapshot_generated_images(codex_home)

            # Only sess-b creates a new image while sess-a runs concurrently.
            new_b = sess_b / "other.png"
            new_b.write_bytes(b"b")
            after = mod._snapshot_generated_images(codex_home)

            self.assertEqual(
                mod._diff_generated_images(before, after, session_id="sess-a", codex_home=codex_home),
                [],
            )
            self.assertEqual(
                mod._diff_generated_images(before, after, session_id="sess-b", codex_home=codex_home),
                [str(new_b.resolve())],
            )

            # Now sess-a also generates an image.
            new_a = sess_a / "mine.png"
            new_a.write_bytes(b"a")
            after2 = mod._snapshot_generated_images(codex_home)
            self.assertEqual(
                mod._diff_generated_images(before, after2, session_id="sess-a", codex_home=codex_home),
                [str(new_a.resolve())],
            )

    def test_diff_generated_images_root_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            codex_home = Path(tmp)
            gen_dir = codex_home / "generated_images"
            gen_dir.mkdir(parents=True)
            before = mod._snapshot_generated_images(codex_home)

            root_img = gen_dir / "flat.png"
            root_img.write_bytes(b"flat")
            after = mod._snapshot_generated_images(codex_home)

            self.assertEqual(
                mod._diff_generated_images(before, after, session_id="sess-x", codex_home=codex_home),
                [str(root_img.resolve())],
            )

    def test_parse_codex_jsonl_extracts_thread_messages_and_errors(self) -> None:
        raw = "\n".join(
            [
                "not-json-line",
                json.dumps({"type": "thread.started", "thread_id": "t-123"}),
                json.dumps({"type": "item.completed", "item": {"type": "reasoning", "text": "skip"}}),
                json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "hello"}}),
                json.dumps({"type": "turn.completed", "usage": {"output_tokens": 5}}),
                json.dumps({"type": "error", "message": "warn"}),
            ]
        )
        parsed = mod._parse_codex_jsonl(raw)
        self.assertEqual(parsed["thread_id"], "t-123")
        self.assertEqual(parsed["messages"], ["hello"])
        self.assertEqual(parsed["usage"], {"output_tokens": 5})
        self.assertEqual(parsed["errors"], ["warn"])
        self.assertTrue(parsed["turn_completed"])
        self.assertFalse(parsed["turn_failed"])

    def test_codex_list_sessions_merges_sqlite_and_index(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            codex_home = Path(tmp)
            index_path = codex_home / "session_index.jsonl"
            index_path.write_text(
                json.dumps({"id": "s-vscode", "thread_name": "Friendly Name", "updated_at": "2026-12-18T01:00:00Z"})
                + "\n",
                encoding="utf-8",
            )
            db_path = codex_home / "state_5.sqlite"
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                """
                CREATE TABLE threads (
                    id TEXT PRIMARY KEY,
                    source TEXT,
                    title TEXT,
                    cwd TEXT,
                    updated_at INTEGER,
                    archived INTEGER
                )
                """
            )
            conn.execute(
                "INSERT INTO threads VALUES (?, ?, ?, ?, ?, ?)",
                ("s-vscode", "vscode", "Raw Title", r"\\?\C:\proj", 1797500000, 0),
            )
            conn.execute(
                "INSERT INTO threads VALUES (?, ?, ?, ?, ?, ?)",
                ("s-exec", "exec", "Bridge Turn", r"\\?\C:\work", 1797500100, 0),
            )
            conn.execute(
                "INSERT INTO threads VALUES (?, ?, ?, ?, ?, ?)",
                ("s-arch", "exec", "Old Archived", r"\\?\C:\old", 1797400000, 1),
            )
            conn.commit()
            conn.close()

            with mock.patch.dict(os.environ, {"CODEX_HOME": str(codex_home)}):
                all_active = asyncio.run(mod.codex_list_sessions(limit=10, include_exec=True))
                self.assertTrue(all_active["ok"])
                self.assertEqual(all_active["source_store"], "state_5.sqlite")
                self.assertEqual([s["id"] for s in all_active["sessions"]], ["s-exec", "s-vscode"])
                self.assertEqual(all_active["sessions"][1]["title"], "Friendly Name")
                self.assertEqual(all_active["sessions"][1]["cwd"], r"C:\proj")

                no_exec = asyncio.run(mod.codex_list_sessions(limit=10, include_exec=False))
                self.assertEqual([s["id"] for s in no_exec["sessions"]], ["s-vscode"])

                with_arch = asyncio.run(mod.codex_list_sessions(limit=10, include_archived=True))
                self.assertEqual(len(with_arch["sessions"]), 3)

    def test_codex_generate_image_copies_output_and_ignores_stale_target(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            fake_home = base / "codex_home"
            jobs_dir = base / "jobs"
            gen_dir = fake_home / "generated_images" / "sess-img"
            gen_dir.mkdir(parents=True)
            out_file = base / "out" / "result.png"

            ok_dir = base / "img_ok"
            ok_dir.mkdir()
            ok_wrapper = _write_fake_codex_wrapper(
                ok_dir,
                f"""
                import json, sys
                from pathlib import Path
                sys.stdin.read()
                args = sys.argv[1:]
                out_msg = args[args.index("-o") + 1]
                img = Path({str(gen_dir)!r}) / "ig_01.png"
                img.write_bytes(b"NEW_PNG")
                print(json.dumps({{"type": "thread.started", "thread_id": "sess-img"}}), flush=True)
                print(json.dumps({{"type": "item.completed", "item": {{"type": "agent_message", "text": "Done"}}}}), flush=True)
                Path(out_msg).write_text("Done", encoding="utf-8")
                print(json.dumps({{"type": "turn.completed", "usage": {{"output_tokens": 2}}}}), flush=True)
                """,
            )
            env = {
                "CODEX_CLI_PATH": str(ok_wrapper),
                "CODEX_HOME": str(fake_home),
                "CODEX_BRIDGE_JOBS_DIR": str(jobs_dir),
            }
            with mock.patch.dict(os.environ, env):
                res = asyncio.run(mod.codex_generate_image("draw cat", output_path=str(out_file)))
                self.assertTrue(res["ok"])
                self.assertEqual(res["saved_path"], str(out_file.resolve()))
                self.assertEqual(out_file.read_bytes(), b"NEW_PNG")

            fail_dir = base / "img_fail"
            fail_dir.mkdir()
            fail_wrapper = _write_fake_codex_wrapper(
                fail_dir,
                """
                import json, sys
                sys.stdin.read()
                print(json.dumps({"type": "thread.started", "thread_id": "sess-img"}), flush=True)
                print(json.dumps({"type": "turn.failed", "error": {"message": "failed"}}), flush=True)
                sys.exit(1)
                """,
            )
            env["CODEX_CLI_PATH"] = str(fail_wrapper)
            with mock.patch.dict(os.environ, env):
                res2 = asyncio.run(mod.codex_generate_image("draw dog", output_path=str(out_file)))
                self.assertFalse(res2["ok"])
                self.assertNotIn("saved_path", res2)

    def test_find_codex_executable_honors_env_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_exe = Path(tmp) / "codex.exe"
            fake_exe.write_bytes(b"MZ")
            with mock.patch.dict(os.environ, {"CODEX_CLI_PATH": str(fake_exe)}):
                self.assertEqual(mod.find_codex_executable(), fake_exe)

    def test_sync_returns_after_turn_completed_even_if_child_lingers(self) -> None:
        """Simulate Codex finishing turn.completed while a descendant holds handles and hangs."""
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            jobs_dir = base / "jobs"
            fake_home = base / "codex_home"
            fake_home.mkdir()
            wrapper = _write_fake_codex_wrapper(
                base,
                """
                import json, subprocess, sys, time
                # Read prompt from stdin file
                prompt = sys.stdin.read()
                args = sys.argv[1:]
                out_file = args[args.index("-o") + 1]
                # Spawn a lingering grandchild inheriting stdout/stderr handles
                subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
                print(json.dumps({"type": "thread.started", "thread_id": "t-linger"}), flush=True)
                print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": f"ECHO:{prompt.strip()}"}}), flush=True)
                open(out_file, "w", encoding="utf-8").write(f"ECHO:{prompt.strip()}")
                print(json.dumps({"type": "turn.completed", "usage": {"output_tokens": 4}}), flush=True)
                # Hang after emitting turn.completed (mirrors stalled post-turn cleanup)
                time.sleep(30)
                """,
            )
            env = {
                "CODEX_CLI_PATH": str(wrapper),
                "CODEX_HOME": str(fake_home),
                "CODEX_BRIDGE_JOBS_DIR": str(jobs_dir),
            }
            t0 = time.monotonic()
            with mock.patch.dict(os.environ, env):
                with mock.patch.object(mod, "EXIT_GRACE_SECONDS", 0.6):
                    res = asyncio.run(mod.codex_chat("PING", timeout_seconds=15))
            elapsed = time.monotonic() - t0
            self.assertTrue(res["ok"])
            self.assertEqual(res["reply"], "ECHO:PING")
            self.assertEqual(res["session_id"], "t-linger")
            self.assertTrue(res.get("forced_exit_after_turn"))
            self.assertLess(elapsed, 8.0)

    def test_async_start_poll_and_cancel_lifecycle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            jobs_dir = base / "jobs"
            fake_home = base / "codex_home"
            fake_home.mkdir()

            # 1. Start + poll until completed
            fast_wrapper = _write_fake_codex_wrapper(
                base,
                """
                import json, sys, time
                prompt = sys.stdin.read()
                args = sys.argv[1:]
                out_file = args[args.index("-o") + 1]
                print(json.dumps({"type": "thread.started", "thread_id": "t-async"}), flush=True)
                time.sleep(0.5)
                print(json.dumps({"type": "item.completed", "item": {"type": "command_execution"}}), flush=True)
                print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "ASYNC_OK"}}), flush=True)
                open(out_file, "w", encoding="utf-8").write("ASYNC_OK")
                print(json.dumps({"type": "turn.completed", "usage": {"output_tokens": 2}}), flush=True)
                """,
            )
            env = {
                "CODEX_CLI_PATH": str(fast_wrapper),
                "CODEX_HOME": str(fake_home),
                "CODEX_BRIDGE_JOBS_DIR": str(jobs_dir),
            }
            with mock.patch.dict(os.environ, env):
                started = asyncio.run(mod.codex_start("run task", timeout_seconds=30))
                self.assertTrue(started["ok"])
                self.assertEqual(started["status"], "running")

                done = asyncio.run(mod.codex_poll(started["job_id"], wait_seconds=10))
                self.assertTrue(done["ok"])
                self.assertEqual(done["status"], "completed")
                self.assertEqual(done["reply"], "ASYNC_OK")
                self.assertEqual(done["session_id"], "t-async")

            # 2. Start + cancel a slow job
            slow_dir = base / "slow"
            slow_dir.mkdir()
            slow_wrapper = _write_fake_codex_wrapper(
                slow_dir,
                """
                import json, sys, time
                sys.stdin.read()
                print(json.dumps({"type": "thread.started", "thread_id": "t-slow"}), flush=True)
                time.sleep(30)
                """,
            )
            env["CODEX_CLI_PATH"] = str(slow_wrapper)
            with mock.patch.dict(os.environ, env):
                started2 = asyncio.run(mod.codex_start("slow task", timeout_seconds=60))
                self.assertTrue(started2["ok"])
                time.sleep(0.4)
                running = asyncio.run(mod.codex_poll(started2["job_id"], wait_seconds=0))
                self.assertEqual(running["status"], "running")
                cancelled = asyncio.run(mod.codex_cancel(started2["job_id"]))
                self.assertFalse(cancelled["ok"])
                self.assertEqual(cancelled["status"], "cancelled")

    def test_async_unlimited_timeout_never_times_out(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            jobs_dir = base / "jobs"
            fake_home = base / "codex_home"
            fake_home.mkdir()
            wrapper = _write_fake_codex_wrapper(
                base,
                """
                import json, sys, time
                sys.stdin.read()
                print(json.dumps({"type": "thread.started", "thread_id": "t-unlim"}), flush=True)
                time.sleep(30)
                """,
            )
            env = {
                "CODEX_CLI_PATH": str(wrapper),
                "CODEX_HOME": str(fake_home),
                "CODEX_BRIDGE_JOBS_DIR": str(jobs_dir),
            }
            with mock.patch.dict(os.environ, env):
                started = asyncio.run(mod.codex_start("long task"))
                self.assertTrue(started["ok"])
                self.assertIsNone(started["timeout_seconds"])
                self.assertTrue(started["unlimited"])

                # Simulate a job that has already been running for 2 hours.
                meta = mod._load_job_meta(started["job_id"])
                assert meta is not None
                meta["started_at"] = time.time() - 7200
                mod._save_job_meta(started["job_id"], meta)

                polled = asyncio.run(mod.codex_poll(started["job_id"], wait_seconds=0))
                self.assertTrue(polled["ok"])
                self.assertEqual(polled["status"], "running")
                self.assertGreaterEqual(polled["elapsed_seconds"], 7190)

                cancelled = asyncio.run(mod.codex_cancel(started["job_id"]))
                self.assertEqual(cancelled["status"], "cancelled")


if __name__ == "__main__":
    unittest.main()
