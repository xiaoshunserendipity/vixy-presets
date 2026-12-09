#!/usr/bin/env python3
"""正式发布：构建一次、先正文后清单、串行化、可重复执行。

顺序（与契约一致）：

1. 取发布锁（同一时刻只允许一个发布）；
2. 需要时先从线上站点补齐本地存储（CI 临时运行器）；
3. 校验基线 → 构建正文与签名清单（一次构建，后续步骤都用同一份字节）；
4. 写入不可变正文（``objects/<sha256>.json``）→ **回读校验**；
5. 登记发布状态（两个槽位 + 30 天计时 + 审核留痕）；
6. 原子切换小清单（``manifest.json``）；
7. 生成站点产物（正文 → 清单 → 状态），供 Pages 部署。

重复执行只补齐缺失步骤：同版同摘要幂等；同版异摘要、低版本、已发布版本指向
不同正文都会中止。

用法::

    python scripts/publish.py --version 2026.12.08.1 --changelog "..." \\
        --key-id vixy-presets-2026b --key-file "<仓库外受控路径>/<签名私钥文件>" \\
        --site-out dist
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from build_manifest import build  # noqa: E402
from presetlib.contract import ContractError, iso, utc_now  # noqa: E402
from presetlib.state import PublishState, Slot, publish_lock  # noqa: E402
from presetlib.storage import Storage  # noqa: E402


def publish(
    *,
    storage_root: Path,
    presets_path: Path,
    version: str,
    changelog: str,
    key_id: str,
    key_file: Path,
    min_app_version: str = "0.1.0",
    published_at: str | None = None,
    pull_url: str = "",
    site_out: Path | None = None,
    review: str = "approved",
    now: datetime | None = None,
    dry_run: bool = False,
    today: date | None = None,
    strict_evidence: bool = False,
    revoke_sha256: list[str] | None = None,
) -> dict[str, Any]:
    storage = Storage(storage_root)
    moment = utc_now(now)
    with publish_lock(storage.lock_path):
        pulled = (
            storage.hydrate(pull_url, strict=False) if pull_url else None
        )
        state = PublishState.load(storage.state_path)

        result = build(
            presets_path,
            version=version,
            min_app_version=min_app_version,
            changelog=changelog,
            key_id=key_id,
            key_file=key_file,
            published_at=published_at,
            today=today,
            strict_evidence=strict_evidence,
            revoke_sha256=revoke_sha256 or [],
        )
        slot = Slot(
            version=version,
            sha256=result["sha256"],
            published_at=result["descriptor"]["published_at"],
            key_id=key_id,
            changelog=changelog,
        )

        try:
            actions = state.register(slot, now=moment, review=review)
        except ContractError as exc:
            # 冲突/低版本：不写任何东西，保留当前正式版
            raise

        report: dict[str, Any] = {
            "result": actions.get("result", "published"),
            "version": version,
            "sha256": result["sha256"],
            "key_id": key_id,
            "previous": actions.get("previous"),
            "previous_expires_at": actions.get("previous_expires_at"),
            "dropped_previous": actions.get("dropped_previous"),
            "pulled": pulled,
            "dry_run": bool(dry_run),
            "stats": result["stats"],
            "warnings": result["warnings"],
            "public_key": result["public_key"],
        }

        if dry_run:
            report["site"] = None
            return report

        created = storage.put_object(result["sha256"], result["body"])
        if not storage.verify_object(result["sha256"]):
            raise ContractError("digest", "正文回读校验失败，已中止（清单未切换）")
        report["object_created"] = created

        # 清单是切换点：正文已可读、回读校验通过后才写
        storage.write_manifest(result["manifest"])
        state.save(storage.state_path)

        if site_out is not None:
            report["site"] = storage.emit_site(
                site_out,
                manifest=result["manifest"],
                referenced=state.referenced(),
                public_state=state.to_public(),
            )
        report["active"] = state.active.to_dict() if state.active else None
        report["previous_slot"] = state.previous.to_dict() if state.previous else None
        report["pending_deletes"] = [item.get("sha256") for item in state.pending_deletes]
        return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="正式发布预设")
    parser.add_argument("--presets", default=str(ROOT / "presets" / "providers_presets.json"))
    parser.add_argument("--storage", default=str(ROOT / "storage"))
    parser.add_argument("--version", required=True)
    parser.add_argument("--changelog", required=True)
    parser.add_argument("--key-id", required=True)
    parser.add_argument("--key-file", required=True)
    parser.add_argument("--min-app-version", default="0.1.0")
    parser.add_argument("--published-at", default="")
    parser.add_argument("--pull", default="", help="先从该站点补齐本地存储（CI 用）")
    parser.add_argument("--site-out", default="", help="生成可部署站点目录")
    parser.add_argument("--review", default="approved")
    parser.add_argument("--now", default="", help="注入当前时刻（测试/演练）")
    parser.add_argument("--date", default="", help="以该 UTC 日期判定到期")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--strict-evidence", action="store_true")
    parser.add_argument(
        "--revoke-sha256", action="append", default=[],
        help="受信撤销的正文摘要（可重复）；写入签名描述对象",
    )
    args = parser.parse_args(argv)

    now = None
    if args.now:
        from presetlib.contract import parse_time

        now = parse_time(args.now)
        if now is None:
            print("--now 必须是带时区的 ISO 时间戳", file=sys.stderr)
            return 2
    today = None
    if args.date:
        try:
            today = date.fromisoformat(args.date)
        except ValueError:
            print("--date 必须是 YYYY-MM-DD", file=sys.stderr)
            return 2

    try:
        report = publish(
            storage_root=Path(args.storage),
            presets_path=Path(args.presets),
            version=args.version,
            changelog=args.changelog,
            key_id=args.key_id,
            key_file=Path(args.key_file),
            min_app_version=args.min_app_version,
            published_at=args.published_at or None,
            pull_url=args.pull,
            site_out=Path(args.site_out) if args.site_out else None,
            review=args.review,
            now=now,
            dry_run=args.dry_run,
            today=today,
            strict_evidence=args.strict_evidence,
            revoke_sha256=args.revoke_sha256,
        )
    except ContractError as exc:
        print(f"[ABORT] {exc.kind}: {exc.message}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"[ABORT] io: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    print(json.dumps(report, ensure_ascii=False, indent=1, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
