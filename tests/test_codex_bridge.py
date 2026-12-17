"""Unit tests for codex_bridge_mcp."""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import codex_bridge_mcp as mod  # noqa: E402


class CodexBridgeTests(unittest.TestCase):
    """Test helper logic, session listing, and concurrency safety."""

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
            gen_dir = fake_home / "generated_images" / "sess-img"
            gen_dir.mkdir(parents=True)
            out_file = base / "out" / "result.png"

            def fake_turn_ok(**kwargs):
                img = gen_dir / "ig_01.png"
                img.write_bytes(b"NEW_PNG")
                return {
                    "ok": True,
                    "session_id": "sess-img",
                    "reply": "Done",
                    "generated_images": [str(img.resolve())],
                    "usage": None,
                    "codex_exe": "mock",
                }

            with mock.patch.dict(os.environ, {"CODEX_HOME": str(fake_home)}):
                with mock.patch.object(mod, "_run_codex_turn_sync", side_effect=fake_turn_ok):
                    res = asyncio.run(mod.codex_generate_image("draw cat", output_path=str(out_file)))
                    self.assertEqual(res["saved_path"], str(out_file.resolve()))
                    self.assertEqual(out_file.read_bytes(), b"NEW_PNG")

                # If a subsequent run fails to generate a new image, stale target must not be reported as saved_path.
                def fake_turn_empty(**kwargs):
                    return {
                        "ok": False,
                        "session_id": "sess-img",
                        "reply": "",
                        "generated_images": [],
                        "usage": None,
                        "codex_exe": "mock",
                        "error": "failed",
                    }

                with mock.patch.object(mod, "_run_codex_turn_sync", side_effect=fake_turn_empty):
                    res2 = asyncio.run(mod.codex_generate_image("draw dog", output_path=str(out_file)))
                    self.assertNotIn("saved_path", res2)

    def test_find_codex_executable_honors_env_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_exe = Path(tmp) / "codex.exe"
            fake_exe.write_bytes(b"MZ")
            with mock.patch.dict(os.environ, {"CODEX_CLI_PATH": str(fake_exe)}):
                self.assertEqual(mod.find_codex_executable(), fake_exe)


if __name__ == "__main__":
    unittest.main()
