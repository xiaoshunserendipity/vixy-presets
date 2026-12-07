#!/usr/bin/env python3
"""生成 Ed25519 发布密钥对（私钥只落受控路径，绝不进仓库）。

用法::

    python scripts/keygen.py --key-id vixy-presets-2026a \\
        --out "F:/vixy-secrets/preset_signing_key.txt"

输出会给出**公钥 Base64**，用于两处：

1. 客户端 ``core/providers/preset_contract.py`` 的 ``PRODUCTION_KEYS`` 槽位；
2. 云端发布环境变量 ``VIXY_PRESET_PUBLIC_KEY``（供发布后自检）。
"""

from __future__ import annotations

import argparse
import base64
import os
import secrets
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from presetlib.contract import load_private_key, public_key_b64  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="生成 Ed25519 发布密钥对")
    parser.add_argument("--key-id", required=True)
    parser.add_argument("--out", required=True, help="私钥文件路径（建议仓库外）")
    parser.add_argument(
        "--allow-in-repo", action="store_true",
        help="允许写入仓库目录（仅用于临时测试，正式密钥不要这么做）",
    )
    parser.add_argument("--force", action="store_true", help="覆盖已存在的私钥文件")
    args = parser.parse_args(argv)

    target = Path(args.out).resolve()
    try:
        target.relative_to(ROOT)
        inside = True
    except ValueError:
        inside = False
    if inside and not args.allow_in_repo:
        print("[ABORT] 私钥不得写入仓库目录；请用 --out 指向仓库外路径", file=sys.stderr)
        return 1
    if target.exists() and not args.force:
        print(f"[ABORT] 私钥文件已存在：{target}（如需覆盖加 --force）", file=sys.stderr)
        return 1

    seed = secrets.token_bytes(32)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(base64.b64encode(seed).decode("ascii") + "\n", encoding="ascii")
    try:
        os.chmod(target, 0o600)
    except OSError:
        pass

    key = load_private_key(target)
    public = public_key_b64(key)
    print(f"key_id      {args.key_id}")
    print(f"private_key {target}")
    print(f"public_key  {public}")
    print()
    print("客户端 PRESET_PUBLIC_KEYS 槽位示例：")
    print(
        "    TrustedKey(\n"
        f"        key_id=\"{args.key_id}\",\n"
        f"        public_key_b64=\"{public}\",\n"
        "        scope=\"production\",\n"
        "    ),"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
