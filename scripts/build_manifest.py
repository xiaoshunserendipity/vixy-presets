#!/usr/bin/env python3
"""构建并签名发布清单。

* 发布版本、最低客户端版本、变更摘要、key_id 全部显式传入（不接受默认猜测）；
* 正文统一 UTF-8 / LF，摘要对**最终要上传的字节**计算；
* 缺钥、私钥不可用、签名失败、自检失败一律中止（不产生半成品）；
* 结构校验用标准库；Ed25519 用 ``cryptography``。

用法::

    python scripts/build_manifest.py \\
        --version 2026.12.07.2 --changelog "新增 X" \\
        --key-id vixy-presets-2026b --key-file "<仓库外受控路径>/<签名私钥文件>" \\
        --out /tmp/manifest.json
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from presetlib.contract import (  # noqa: E402
    ContractError,
    body_bytes,
    build_descriptor,
    digest,
    iso,
    load_private_key,
    public_key_b64,
    sign_descriptor,
    verify_manifest,
)
from validate_presets import validate  # noqa: E402


def build(
    presets_path: Path,
    *,
    version: str,
    min_app_version: str,
    changelog: str,
    key_id: str,
    key_file: Path,
    published_at: str | None = None,
    today=None,
    strict_evidence: bool = False,
    revoke_sha256: Any = (),
) -> dict[str, Any]:
    """返回 ``{body, manifest, sha256, descriptor, public_key}``。"""

    raw = json.loads(Path(presets_path).read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ContractError("shape", "预设基线根节点必须是对象")

    report = validate(raw, today=today, strict_evidence=strict_evidence)
    if not report.ok:
        head = "；".join(f"{item.where} {item.message}" for item in report.errors[:3])
        raise ContractError("validate", f"校验未通过（{len(report.errors)} 项）：{head}")

    stamp = published_at or iso(datetime.now(timezone.utc))
    # 正文与清单版本必须一致：以显式发布参数为准
    raw["version"] = str(version)
    raw["published_at"] = stamp
    body = body_bytes(raw)
    sha256 = digest(body)

    descriptor = build_descriptor(
        key_id=key_id,
        version=version,
        schema_version=str(raw.get("schema_version") or "1.0"),
        min_app_version=min_app_version,
        published_at=stamp,
        sha256=sha256,
        changelog=changelog,
        revoked_sha256=revoke_sha256,
    )
    private_key = load_private_key(key_file)
    manifest = sign_descriptor(descriptor, private_key)

    # 自检：用同一把公钥复验，防止签错钥或序列化漂移
    public = public_key_b64(private_key)
    verify_manifest(manifest, public)

    return {
        "body": body,
        "manifest": manifest,
        "sha256": sha256,
        "descriptor": descriptor.to_dict(),
        "public_key": public,
        "stats": report.stats,
        "warnings": [item.to_dict() for item in report.warnings],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="构建签名发布清单")
    parser.add_argument("--presets", default=str(ROOT / "presets" / "providers_presets.json"))
    parser.add_argument("--version", required=True, help="YYYY.MM.DD.N")
    parser.add_argument("--min-app-version", default="0.1.0")
    parser.add_argument("--changelog", required=True)
    parser.add_argument("--key-id", required=True)
    parser.add_argument("--key-file", required=True, help="Ed25519 私钥（PEM 或 32 字节种子 base64）")
    parser.add_argument("--published-at", default="", help="UTC 时间戳，默认当前时刻")
    parser.add_argument("--out", default="", help="清单输出路径；留空只打印摘要")
    parser.add_argument("--strict-evidence", action="store_true")
    parser.add_argument(
        "--revoke-sha256", action="append", default=[],
        help="受信撤销的正文摘要（可重复）；写入签名描述对象",
    )
    args = parser.parse_args(argv)

    try:
        result = build(
            Path(args.presets),
            version=args.version,
            min_app_version=args.min_app_version,
            changelog=args.changelog,
            key_id=args.key_id,
            key_file=Path(args.key_file),
            published_at=args.published_at or None,
            strict_evidence=args.strict_evidence,
            revoke_sha256=args.revoke_sha256,
        )
    except ContractError as exc:
        print(f"[ABORT] {exc.kind}: {exc.message}", file=sys.stderr)
        return 1

    if args.out:
        target = Path(args.out)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(result["manifest"])
    print(json.dumps({
        "version": result["descriptor"]["version"],
        "sha256": result["sha256"],
        "key_id": result["descriptor"]["key_id"],
        "public_key": result["public_key"],
        "manifest_bytes": len(result["manifest"]),
        "body_bytes": len(result["body"]),
        "stats": result["stats"],
        "warnings": len(result["warnings"]),
    }, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
