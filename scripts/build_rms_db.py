"""One-off read-only importer: convert RMS_demo seed JSON files into testdata/rms/rms.sqlite.

Never modifies RMS_demo; only reads candidates.json and resumes.json to create a local
SQLite database for onboarding via `enterprise_data_agent.cli`.
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

RMS_DATA = Path(r"C:\Users\s2489\Documents\agent-loop-github-umodel-umodel-agent\RMS_demo\apps\backend\src\data")
OUT_DB = Path("testdata/rms/rms.sqlite")


def main() -> None:
    OUT_DB.parent.mkdir(parents=True, exist_ok=True)
    if OUT_DB.exists():
        OUT_DB.unlink()

    candidates = json.loads((RMS_DATA / "candidates.json").read_text(encoding="utf-8"))
    resumes = json.loads((RMS_DATA / "resumes.json").read_text(encoding="utf-8"))

    conn = sqlite3.connect(OUT_DB)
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
    print(f"Created {OUT_DB}: {len(candidates)} candidates, {len(resumes)} resumes")


if __name__ == "__main__":
    main()
