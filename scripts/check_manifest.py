#!/usr/bin/env python3
"""Pre-commit hook: fail if any AGENT-MANIFEST block is stale.

Recomputes SHA-256 of every tracked file owned by each CLAUDE.md and
compares it against the hashes embedded in that CLAUDE.md's
```manifest ... ``` block. Any mismatch (changed file, new file, removed
file) is a failure.

Exit non-zero on drift; print exactly which CLAUDE.md is out of date and
what changed. The fix is always:

    python scripts/update_manifest.py

and to also update the prose in the affected CLAUDE.md so it still
matches the code.

Pure stdlib. No deps.
"""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

# Reuse the rendering / ownership logic from update_manifest.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from update_manifest import (  # noqa: E402
    build_ownership,
    render_manifest,
    repo_root,
    tracked_files,
)

# Source-file extensions the manifest contract should cover. Limited
# scope so we don't trip on stray text files.
_SOURCE_EXTS = {".py", ".cpp", ".h", ".hpp", ".c", ".ino", ".ini"}


def untracked_source_files(root: Path) -> list[Path]:
    """Return source files present in the working tree but not git-tracked.

    Honors ``.gitignore`` (via ``--exclude-standard``) so the venv,
    ``__pycache__``, build artefacts, etc. are excluded.
    """
    out = subprocess.check_output(
        ["git", "ls-files", "--others", "--exclude-standard"],
        cwd=root, text=True,
    ).splitlines()
    untracked = []
    for rel in out:
        if not rel:
            continue
        p = Path(rel)
        if p.suffix in _SOURCE_EXTS:
            untracked.append(root / p)
    return untracked

MANIFEST_RE = re.compile(
    r"```manifest\n(?P<body>.*?)\n```",
    re.DOTALL,
)


def extract_manifest(path: Path) -> str | None:
    matches = list(MANIFEST_RE.finditer(path.read_text()))
    if len(matches) > 1:
        raise SystemExit(
            f"{path}: found {len(matches)} ```manifest blocks; expected exactly one."
        )
    return matches[0].group("body").strip() if matches else None


def main() -> int:
    root = repo_root()
    files = tracked_files(root)
    for cm in root.rglob("CLAUDE.md"):
        if cm not in files:
            files.append(cm)

    owners, claude_mds = build_ownership(root, files)

    failures: list[str] = []
    for claude_md in claude_mds:
        expected_body = render_manifest(owners[claude_md]).strip()
        actual_body = extract_manifest(claude_md)
        if actual_body is None:
            failures.append(
                f"{claude_md.relative_to(root)}: no `manifest` block found"
            )
            continue
        if actual_body != expected_body:
            failures.append(
                f"{claude_md.relative_to(root)}: manifest is stale"
            )

    # Untracked source files: invisible to `git ls-files` and therefore
    # invisible to the manifest, even though they may be loaded by tests
    # or imports at runtime. Catch them here so they can't silently
    # diverge from the rest of the codebase.
    untracked = untracked_source_files(root)
    for path in untracked:
        failures.append(
            f"{path.relative_to(root)}: untracked source file (run `git add` "
            "then `python scripts/update_manifest.py`)"
        )

    if failures:
        print("AGENT-MANIFEST drift detected:\n", file=sys.stderr)
        for f in failures:
            print(f"  - {f}", file=sys.stderr)
        print(
            "\nThe code changed but the owning CLAUDE.md was not updated.\n"
            "1. `git add` any new source files so the manifest can hash them.\n"
            "2. Update the prose in the affected CLAUDE.md so it matches the new code.\n"
            "3. Run:  python scripts/update_manifest.py\n"
            "4. Stage the updated CLAUDE.md and retry the commit.\n",
            file=sys.stderr,
        )
        return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())
