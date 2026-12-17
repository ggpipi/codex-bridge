"""Install codex-bridge as an Antigravity user plugin with local Python paths."""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path


def main() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    target_dir = Path.home() / ".gemini" / "config" / "plugins" / "codex-bridge"
    target_dir.mkdir(parents=True, exist_ok=True)

    for rel_file in ("plugin.json", "README.md"):
        shutil.copy2(repo_root / rel_file, target_dir / rel_file)

    for rel_dir in ("assets", "skills"):
        src = repo_root / rel_dir
        dst = target_dir / rel_dir
        if src.is_dir():
            shutil.copytree(src, dst, dirs_exist_ok=True)

    scripts_dst = target_dir / "scripts"
    scripts_dst.mkdir(parents=True, exist_ok=True)
    mcp_script_dst = scripts_dst / "codex_bridge_mcp.py"
    shutil.copy2(repo_root / "scripts" / "codex_bridge_mcp.py", mcp_script_dst)

    mcp_config = {
        "mcpServers": {
            "codex-bridge": {
                "command": str(Path(sys.executable).resolve()),
                "args": [str(mcp_script_dst.resolve())],
                "env": {
                    "PYTHONUNBUFFERED": "1",
                    "PYTHONIOENCODING": "utf-8",
                },
            }
        }
    }
    (target_dir / "mcp_config.json").write_text(
        json.dumps(mcp_config, indent=2) + "\n", encoding="utf-8"
    )
    print(f"Installed codex-bridge plugin to: {target_dir}")
    print(f"Configured Python interpreter: {sys.executable}")


if __name__ == "__main__":
    main()
