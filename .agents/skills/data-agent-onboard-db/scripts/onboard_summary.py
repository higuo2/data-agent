"""Compact candidate/pack health summary for newly onboarded Data Agent databases."""
from __future__ import annotations
import argparse
from collections import Counter
from pathlib import Path
import yaml


def summarize_dir(target: Path) -> int:
    if not target.is_dir():
        print(f"Directory not found: {target}")
        return 1
    kinds = Counter()
    statuses = Counter()
    aggs = Counter()
    parallel_links: list[str] = []
    pii_tables: list[str] = []
    domains: Counter[str] = Counter()

    files = sorted(target.rglob("*.yaml"))
    for fp in files:
        obj = yaml.safe_load(fp.read_text(encoding="utf-8"))
        if not isinstance(obj, dict):
            continue
        kind = str(obj.get("kind") or "unknown")
        spec = obj.get("spec") if isinstance(obj.get("spec"), dict) else {}
        meta = obj.get("metadata") if isinstance(obj.get("metadata"), dict) else {}
        dom = str(meta.get("domain") or "unknown")
        domains[dom] += 1
        kinds[kind] += 1
        statuses[str(spec.get("status") or "unset")] += 1
        if kind == "metric_set":
            aggs[str(spec.get("aggregation") or "unset")] += 1
        if kind == "entity_set" and spec.get("sensitive_columns"):
            pii_tables.append(f"{meta.get('name')}({','.join(spec['sensitive_columns'])})")
        if kind == "entity_set_link" and spec.get("parallel_role_conflict"):
            parallel_links.append(
                f"{spec.get('from')} -> {spec.get('to')} [{spec.get('status')}]"
            )

    print(f"=== ONBOARD PACK SUMMARY: {target} ===")
    print(f"  Total YAMLs : {len(files)} | Domains: {dict(domains)}")
    print(f"  By status   : {dict(statuses)}")
    print(f"  By kind     : {dict(kinds)}")
    print(f"  Metrics agg : {dict(aggs)}")
    print(f"  PII tables  : {len(pii_tables)} ({'; '.join(pii_tables[:6]) or 'none'})")
    print(f"  Parallel FK : {len(parallel_links)} conflict links held")
    for ln in parallel_links[:10]:
        print(f"    - {ln}")
    if len(parallel_links) > 10:
        print(f"    ... +{len(parallel_links) - 10} more")
    return 0


def main() -> int:
    p = argparse.ArgumentParser(description="Summarize candidate or certified UModel YAMLs for onboarding review.")
    p.add_argument("--dir", type=Path, required=True, help="Proposal or models/<domain> directory to inspect")
    args = p.parse_args()
    return summarize_dir(args.dir)


if __name__ == "__main__":
    raise SystemExit(main())
