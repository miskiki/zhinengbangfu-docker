"""批量生成政策语义画像。

用法：
    python scripts/build_policy_profiles.py                         # 全量（跳过已有）
    python scripts/build_policy_profiles.py --limit 50              # 试跑 50 条
    python scripts/build_policy_profiles.py --region 莲花县          # 按地区先跑
    python scripts/build_policy_profiles.py --force --revision 2    # 强制重算新版本
"""

import argparse
import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from app.domain.matching.policy_semantics import generate_profile_batch
from app.infrastructure.db.session import AsyncSessionLocal, init_db


async def run(args) -> None:
    """初始化数据库并按命令行参数批量生成政策语义画像。"""
    await init_db()
    async with AsyncSessionLocal() as db:
        stats = await generate_profile_batch(
            db,
            limit=args.limit,
            revision=args.revision,
            concurrency=args.concurrency,
            only_missing=not args.force,
            region_filter=args.region,
        )
    total = max(1, stats["total"])
    print(
        "画像生成完成：total={total} ok={ok} failed={failed} skipped={skipped} "
        "成功率={rate:.1f}%".format(rate=stats["ok"] / total * 100, **stats)
    )


def main() -> None:
    """解析命令行参数并运行批处理任务。"""
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--revision", type=int, default=1)
    parser.add_argument("--concurrency", type=int, default=6)
    parser.add_argument("--region", type=str, default=None)
    parser.add_argument("--force", action="store_true", help="忽略已有画像强制重算")
    args = parser.parse_args()
    asyncio.run(run(args))


if __name__ == "__main__":
    main()
