#!/usr/bin/env python3
"""到期清理：撤销满 30 天的备用版，并处理所有待删除对象。

规则：

* 当前正式版**豁免**到期清理；
* 备用版从退出正式位置的 UTC 时刻起算 30 天；
* 删除前重查活动引用（正式/备用仍引用的对象绝不删除）；
* 即使长期没有新发布也会执行（工作流按日调度）；
* 删除失败保留内部重试记录，下次对账继续。

用法::

    python scripts/cleanup.py --now 2027-01-06T00:00:00Z --site-out dist
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from presetlib.contract import ContractError, parse_time, utc_now  # noqa: E402
from presetlib.state import PublishState, publish_lock  # noqa: E402
from presetlib.storage import Storage  # noqa: E402


def cleanup(
    *,
    storage_root: Path,
    now: datetime | None = None,
    site_out: Path | None = None,
    dry_run: bool = False,
    pull_url: str = "",
) -> dict[str, Any]:
    storage = Storage(storage_root)
    moment = utc_now(now)
    with publish_lock(storage.lock_path):
        pulled = storage.hydrate(pull_url) if pull_url else None
        state = PublishState.load(storage.state_path)
        actions = state.expire(now=moment)
        report: dict[str, Any] = {
            "now": moment.isoformat().replace("+00:00", "Z"),
            "pulled": pulled,
            "revoked": actions.get("revoked"),
            "deleted": [],
            "failed": [],
            "referenced": sorted(state.referenced()),
            "dry_run": bool(dry_run),
        }
        if dry_run:
            report["would_delete"] = [
                item.get("sha256") for item in state.pending_deletes
            ]
            return report

        for sha in [item.get("sha256") for item in list(state.pending_deletes)]:
            if not sha:
                continue
            if sha in state.referenced():
                # 删除前重查：仍被引用就跳过（并清掉这条待删记录）
                state.mark_deleted(sha, ok=True)
                continue
            try:
                storage.delete_object(sha)
                state.mark_deleted(sha, ok=True)
                report["deleted"].append(sha)
            except ContractError as exc:
                state.mark_deleted(sha, ok=False, error=exc.message)
                report["failed"].append({"sha256": sha, "error": exc.message})

        state.save(storage.state_path)
        if site_out is not None:
            manifest = storage.read_manifest()
            report["site"] = storage.emit_site(
                site_out,
                manifest=manifest,
                referenced=state.referenced(),
                public_state=state.to_public(),
            )
        report["active"] = state.active.to_dict() if state.active else None
        report["previous_slot"] = state.previous.to_dict() if state.previous else None
        report["pending_deletes"] = [item.get("sha256") for item in state.pending_deletes]
        return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="到期清理")
    parser.add_argument("--storage", default=str(ROOT / "storage"))
    parser.add_argument("--now", default="", help="注入当前时刻（测试/演练）")
    parser.add_argument("--site-out", default="")
    parser.add_argument("--pull", default="", help="先从该站点补齐本地存储（CI 用）")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    now = None
    if args.now:
        now = parse_time(args.now)
        if now is None:
            print("--now 必须是带时区的 ISO 时间戳", file=sys.stderr)
            return 2

    try:
        report = cleanup(
            storage_root=Path(args.storage),
            now=now,
            site_out=Path(args.site_out) if args.site_out else None,
            dry_run=args.dry_run,
            pull_url=args.pull,
        )
    except ContractError as exc:
        print(f"[ABORT] {exc.kind}: {exc.message}", file=sys.stderr)
        return 1
    print(json.dumps(report, ensure_ascii=False, indent=1, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
