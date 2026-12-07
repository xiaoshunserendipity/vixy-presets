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
import base64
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
        # 全新运行器：hydrate 已把站点状态还原成 publish_state.json。
        # 没有可用状态时必须中止——把空状态当作「无变更」会重建空站点。
        if not storage.state_path.is_file():
            raise ContractError(
                "state", "缺少发布状态（publish_state.json），拒绝按空状态继续清理"
            )
        state = PublishState.load(storage.state_path)
        if state.active is None:
            raise ContractError("state", "发布状态没有正式槽位，拒绝继续")
        manifest = storage.read_manifest()
        if manifest is None:
            raise ContractError("missing", "缺少 manifest.json，拒绝继续")
        active_sha = _manifest_sha(manifest)
        if active_sha != state.active.sha256:
            raise ContractError(
                "state",
                f"清单摘要 {active_sha[:12]}… 与状态正式槽位 "
                f"{state.active.sha256[:12]}… 不一致",
            )

        actions = state.expire(now=moment)
        report: dict[str, Any] = {
            "now": moment.isoformat().replace("+00:00", "Z"),
            "pulled": pulled,
            "revoked": actions.get("revoked"),
            "deleted": [],
            "failed": [],
            "referenced": sorted(state.referenced()),
            "dry_run": bool(dry_run),
            "changed": bool(actions.get("revoked")),
        }
        if dry_run:
            report["would_delete"] = [
                item.get("sha256") for item in state.pending_deletes
            ]
            report["site"] = None
            report["active"] = state.active.to_dict() if state.active else None
            report["previous_slot"] = state.previous.to_dict() if state.previous else None
            return report

        for sha in [item.get("sha256") for item in list(state.pending_deletes)]:
            if not sha:
                continue
            if sha in state.referenced():
                # 删除前重查：仍被引用就跳过（并清掉这条待删记录）
                state.mark_deleted(sha, ok=True)
                continue
            try:
                removed = storage.delete_object(sha)
                state.mark_deleted(sha, ok=True)
                if removed:
                    report["deleted"].append(sha)
                    report["changed"] = True
            except ContractError as exc:
                state.mark_deleted(sha, ok=False, error=exc.message)
                report["failed"].append({"sha256": sha, "error": exc.message})

        if not report["changed"] and not report["failed"]:
            # 无变更：不写状态、不生成站点，避免产生无意义的部署提交。
            report["site"] = None
            report["active"] = state.active.to_dict() if state.active else None
            report["previous_slot"] = state.previous.to_dict() if state.previous else None
            report["pending_deletes"] = [
                item.get("sha256") for item in state.pending_deletes
            ]
            return report

        state.save(storage.state_path)
        if site_out is not None:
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


def _manifest_sha(raw: bytes) -> str:
    """从清单信封取正文摘要（不验签：清理不持有公钥，只做一致性核对）。"""

    try:
        envelope = json.loads(raw.decode("utf-8"))
        payload = base64.b64decode(str(envelope["payload_b64"]), validate=True)
        descriptor = json.loads(payload.decode("utf-8"))
        return str(descriptor.get("sha256") or "")
    except (ValueError, KeyError, TypeError, UnicodeDecodeError) as exc:
        raise ContractError("format", f"清单无法解析：{type(exc).__name__}") from exc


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
