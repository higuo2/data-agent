"""One-off read-only importer: convert RMS seed JSON files into a local SQLite database.

Never modifies the source directory; only reads candidates.json and resumes.json to create
a local SQLite database for onboarding via `enterprise_data_agent.cli`.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
from pathlib import Path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build local RMS SQLite database from seed JSON files.")
    parser.add_argument("--source", type=Path, required=True, help="Directory containing candidates.json and resumes.json")
    parser.add_argument("--out", type=Path, default=Path("warehouse/sqlite/rms.sqlite"), help="Output SQLite file path")
    args = parser.parse_args(argv)

    src_dir = args.source
    out_db = args.out
    out_db.parent.mkdir(parents=True, exist_ok=True)
    if out_db.exists():
        out_db.unlink()

    candidates = json.loads((src_dir / "candidates.json").read_text(encoding="utf-8"))
    resumes = json.loads((src_dir / "resumes.json").read_text(encoding="utf-8"))

    conn = sqlite3.connect(out_db)
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(
        """
        CREATE TABLE candidates (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            phone TEXT,
            email TEXT,
            position TEXT NOT NULL,
            status TEXT NOT NULL,
            source TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE TABLE resumes (
            candidate_id TEXT PRIMARY KEY REFERENCES candidates(id),
            resume_text TEXT NOT NULL
        );
        """
    )
    conn.executemany(
        "INSERT INTO candidates VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (
                c["id"],
                c["name"],
                c["phone"],
                c["email"],
                c["position"],
                c["status"],
                c["source"],
                c["createdAt"],
            )
            for c in candidates
        ],
    )
    conn.executemany(
        "INSERT INTO resumes VALUES (?, ?)",
        [(r["candidateId"], r["resumeText"]) for r in resumes],
    )
    conn.commit()
    conn.close()
    print(f"Created {out_db}: {len(candidates)} candidates, {len(resumes)} resumes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
