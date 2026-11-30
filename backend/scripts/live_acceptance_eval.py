"""Two-round live acceptance & performance benchmark script against a running aid-match-sys backend.

Usage:
  Round 1 (Single-model baseline / comparison):
    python backend/scripts/live_acceptance_eval.py --round 1 --save-baseline r1_before.json
    python backend/scripts/live_acceptance_eval.py --round 1 --compare-baseline r1_before.json

  Round 2 (Full 50-household 20+20+10 acceptance + single-household + GPU co-location concurrency check):
    python backend/scripts/live_acceptance_eval.py --round 2 --max-single-sec 8.0 --max-batch50-sec 90.0
"""

from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import time
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_FAMILIES_FILE = ROOT.parent / "batch-api-console" / "src" / "data" / "families.json"


def load_families(path: Path) -> list[dict[str, Any]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    return [
        {
            "family_id": f["family_id"],
            "family_name": f.get("family_name") or f["family_id"],
            "region": f.get("region_full") or f.get("region"),
            "surveys": f.get("surveys") or [],
            "family_resources": f.get("family_resources"),
            "raw_text": (
                (f.get("archive_text") or f.get("raw_text") or "")
                if (f.get("city") or "") in (f.get("archive_text") or f.get("raw_text") or "")
                or (f.get("region") or "") in (f.get("archive_text") or f.get("raw_text") or "")
                else f"{f.get('region_full', '')}\n{f.get('archive_text') or f.get('raw_text') or ''}"
            ),
        }
        for f in data
    ]


async def check_system_readiness(client: httpx.AsyncClient) -> dict[str, Any]:
    health = (await client.get("/health")).json()
    models = (await client.get("/api/v1/models")).json()
    idx = models.get("embedding_index") or {}
    profiles = models.get("profiles") or {}
    print("=== System & Model Readiness ===")
    print(f"Service: {health.get('service')} v{health.get('version')}")
    for role in ("chat", "embedding", "reranker"):
        p = profiles.get(role) or {}
        print(f"  - {role:9s}: model={p.get('model_name','-')} status={p.get('status','-')} endpoint={p.get('endpoint_url','-')}")
    print(f"  - embedding_index: {idx.get('indexed', 0)} / {idx.get('total', 0)}")
    return models


async def run_batch_call(
    client: httpx.AsyncClient,
    families: list[dict[str, Any]],
    *,
    request_id: str,
    batch_task_id: str,
    chunk_index: int = 1,
    chunk_total: int = 1,
) -> tuple[dict[str, Any], float]:
    t0 = time.perf_counter()
    resp = await client.post(
        "/api/v1/recommendations/batch",
        json={
            "request_id": request_id,
            "batch_task_id": batch_task_id,
            "batch_chunk_index": chunk_index,
            "batch_chunk_total": chunk_total,
            "batch_size_limit": 500,
            "include_unverified_leads": True,
            "families": families,
        },
        timeout=180.0,
    )
    resp.raise_for_status()
    return resp.json(), (time.perf_counter() - t0) * 1000


def summarize_results(results: list[dict[str, Any]]) -> dict[str, Any]:
    by_id: dict[str, dict[str, Any]] = {}
    source_counts: dict[str, int] = {}
    model_counts: dict[str, dict[str, int]] = {}
    for r in results:
        items = [it["measure_id"] for it in (r.get("items") or [])]
        leads = [ld["measure_id"] for ld in (r.get("policy_leads") or [])]
        by_id[r["family_id"]] = {
            "status_code": r["status_code"],
            "items": items,
            "top3_items": items[:3],
            "leads": leads,
            "models_used": (r.get("pipeline_trace") or {}).get("models_used") or {},
            "timings": (r.get("pipeline_trace") or {}).get("stage_timings_ms") or {},
        }
        for row in [*(r.get("items") or []), *(r.get("policy_leads") or [])]:
            for src in row.get("retrieval_sources") or []:
                source_counts[src] = source_counts.get(src, 0) + 1
        for k, v in by_id[r["family_id"]]["models_used"].items():
            model_counts.setdefault(k, {})
            model_counts[k][v] = model_counts[k].get(v, 0) + 1
    return {"by_id": by_id, "source_counts": source_counts, "model_counts": model_counts}


def compare_snapshots(before: dict[str, Any], after: dict[str, Any]) -> None:
    b_map = before["summary"]["by_id"]
    a_map = after["summary"]["by_id"]
    changed_items = 0
    gained_items = 0
    lost_items = 0
    top3_reordered = 0
    for fid, a in a_map.items():
        b = b_map.get(fid)
        if not b:
            continue
        b_set, a_set = set(b["items"]), set(a["items"])
        if b_set != a_set:
            changed_items += 1
            gained_items += len(a_set - b_set)
            lost_items += len(b_set - a_set)
        elif b["top3_items"] != a["top3_items"]:
            top3_reordered += 1
    print("\n=== Diff vs Baseline ===")
    print(f"  Families with item-set change: {changed_items} (gained={gained_items}, lost={lost_items})")
    print(f"  Families with Top-3 priority reorder (same items): {top3_reordered}")
    print(f"  Before retrieval sources: {before['summary']['source_counts']}")
    print(f"  After  retrieval sources: {after['summary']['source_counts']}")


async def run_round_1(client: httpx.AsyncClient, families: list[dict[str, Any]], args: argparse.Namespace) -> None:
    sample = families[: args.sample_size]
    single_latencies: list[float] = []
    all_results: list[dict[str, Any]] = []
    print(f"\n=== Round 1: Single-Model Controlled Benchmark ({len(sample)} families, 1-by-1) ===")
    for idx, fam in enumerate(sample, start=1):
        res, ms = await run_batch_call(
            client, [fam], request_id=f"R1_{idx:02d}", batch_task_id="R1_CONTROLLED"
        )
        single_latencies.append(ms)
        all_results.extend(res.get("results") or [])

    summary = summarize_results(all_results)
    p50 = statistics.median(single_latencies)
    p95 = sorted(single_latencies)[max(0, int(len(single_latencies) * 0.95) - 1)]
    print(f"  Single-family latency: P50={p50:.1f}ms P95={p95:.1f}ms Max={max(single_latencies):.1f}ms")
    print(f"  Models used counts: {summary['model_counts']}")
    print(f"  Retrieval sources:  {summary['source_counts']}")

    snapshot = {
        "round": 1,
        "sample_size": len(sample),
        "single_latencies_ms": single_latencies,
        "summary": summary,
    }
    if args.save_baseline:
        Path(args.save_baseline).write_text(json.dumps(snapshot, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"  Saved baseline snapshot to {args.save_baseline}")
    if args.compare_baseline:
        before = json.loads(Path(args.compare_baseline).read_text(encoding="utf-8"))
        compare_snapshots(before, snapshot)


async def run_round_2(client: httpx.AsyncClient, families: list[dict[str, Any]], args: argparse.Namespace) -> int:
    # 1. Single household probe
    _, single_ms = await run_batch_call(
        client, [families[0]], request_id="R2_SINGLE", batch_task_id="R2_SINGLE_PROBE"
    )
    single_sec = single_ms / 1000.0

    # 2. Full 50-household 20 + 20 + 10 batch (exact batch-api-console cadence)
    f50 = families[:50]
    task_id = f"R2_50_{int(time.time())}"
    chunk_times: list[float] = []
    all_results: list[dict[str, Any]] = []
    t_total_0 = time.perf_counter()
    for chunk_idx, start in enumerate(range(0, len(f50), 20), start=1):
        chunk = f50[start:start + 20]
        res, ms = await run_batch_call(
            client,
            chunk,
            request_id=f"{task_id}_{chunk_idx}",
            batch_task_id=task_id,
            chunk_index=chunk_idx,
            chunk_total=3,
        )
        chunk_times.append(ms)
        all_results.extend(res.get("results") or [])
    batch50_sec = time.perf_counter() - t_total_0

    summary = summarize_results(all_results)
    matched = sum(1 for r in all_results if r.get("status_code") == 0)

    # 3. Optional GPU co-location contention test (2 concurrent 5-family requests)
    contend_sec = 0.0
    if args.test_contention:
        t_c0 = time.perf_counter()
        await asyncio.gather(
            run_batch_call(client, f50[:5], request_id=f"{task_id}_C1", batch_task_id=f"{task_id}_CONTEND"),
            run_batch_call(client, f50[5:10], request_id=f"{task_id}_C2", batch_task_id=f"{task_id}_CONTEND"),
        )
        contend_sec = time.perf_counter() - t_c0

    print("\n=== Round 2: 50-Household End-to-End Acceptance ===")
    print(f"  Single-household duration: {single_sec:.2f}s (gate <= {args.max_single_sec:.2f}s)")
    print(f"  50-household (20+20+10) duration: {batch50_sec:.2f}s (gate <= {args.max_batch50_sec:.2f}s)")
    print(f"  Chunk durations (ms): {[round(x, 1) for x in chunk_times]}")
    print(f"  Matched families: {matched} / {len(f50)}")
    print(f"  Models used counts: {summary['model_counts']}")
    print(f"  Retrieval sources:  {summary['source_counts']}")
    if args.test_contention:
        print(f"  Co-location concurrency probe (2x5 parallel): {contend_sec:.2f}s")

    gate_single = single_sec <= args.max_single_sec
    gate_batch = batch50_sec <= args.max_batch50_sec
    gate_matched = matched >= args.min_matched_50
    passed = gate_single and gate_batch and gate_matched
    print(f"\n  Acceptance Gate Result: {'PASS' if passed else 'FAIL'} "
          f"(single={gate_single}, batch50={gate_batch}, matched={gate_matched})")

    snapshot = {
        "round": 2,
        "single_sec": round(single_sec, 3),
        "batch50_sec": round(batch50_sec, 3),
        "matched": matched,
        "summary": summary,
    }
    if args.save_baseline:
        Path(args.save_baseline).write_text(json.dumps(snapshot, ensure_ascii=False, indent=2), encoding="utf-8")
    if args.compare_baseline:
        before = json.loads(Path(args.compare_baseline).read_text(encoding="utf-8"))
        compare_snapshots(before, snapshot)
    return 0 if passed else 2


async def async_main(args: argparse.Namespace) -> int:
    families = load_families(Path(args.families_file))
    async with httpx.AsyncClient(base_url=args.base_url.rstrip("/")) as client:
        await check_system_readiness(client)
        if args.round == 1:
            await run_round_1(client, families, args)
            return 0
        return await run_round_2(client, families, args)


def main() -> int:
    parser = argparse.ArgumentParser(description="Two-round live acceptance & latency evaluator.")
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--families-file", default=str(DEFAULT_FAMILIES_FILE))
    parser.add_argument("--round", type=int, choices=(1, 2), default=2)
    parser.add_argument("--sample-size", type=int, default=10)
    parser.add_argument("--max-single-sec", type=float, default=8.0)
    parser.add_argument("--max-batch50-sec", type=float, default=90.0)
    parser.add_argument("--min-matched-50", type=int, default=45)
    parser.add_argument("--test-contention", action="store_true")
    parser.add_argument("--save-baseline", default="")
    parser.add_argument("--compare-baseline", default="")
    args = parser.parse_args()
    return asyncio.run(async_main(args))


if __name__ == "__main__":
    raise SystemExit(main())
