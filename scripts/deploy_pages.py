#!/usr/bin/env python3
"""把 ``dist/`` 部署到 GitHub Pages（gh-pages 分支，单提交强制推送）。

为什么用「单提交强制推送」而不是把产物写进 main：

* 正式分发产物与源码历史**分开核算**：main 只有源码与基线；
* `gh-pages` 分支永远只有一个提交，内容就是当前站点（≤2 个正文对象 + 清单 + 状态），
  不会随发布次数线性膨胀；
* 旧提交变成不可达对象，由 GitHub 侧按常规 GC 回收，不作为归档长期保留；
* 私钥只在发布者本机使用，GitHub 上不保存任何密钥。

用法::

    python scripts/deploy_pages.py --dist dist --branch gh-pages
    python scripts/deploy_pages.py --dist dist --dry-run
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _run(args: list[str], *, cwd: Path, check: bool = True) -> subprocess.CompletedProcess:
    proc = subprocess.run(
        args, cwd=str(cwd), capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    if check and proc.returncode != 0:
        raise RuntimeError(f"{' '.join(args)} 失败：{(proc.stderr or proc.stdout)[:400]}")
    return proc


def deploy(dist: Path, *, branch: str, remote: str, message: str, dry_run: bool = False) -> dict:
    dist = Path(dist).resolve()
    if not (dist / "manifest.json").is_file():
        raise SystemExit(f"[ABORT] {dist} 里没有 manifest.json，先运行 publish.py --site-out dist")
    files = sorted(
        str(path.relative_to(dist)).replace("\\", "/")
        for path in dist.rglob("*") if path.is_file()
    )

    if dry_run:
        return {"dry_run": True, "branch": branch, "remote": remote, "files": files}

    work = Path(tempfile.mkdtemp(prefix="vixy-pages-"))
    try:
        for item in dist.rglob("*"):
            target = work / item.relative_to(dist)
            if item.is_dir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(item, target)
        _run(["git", "init", "-q", "-b", branch], cwd=work)
        _run(["git", "config", "user.name", "vixy-publish"], cwd=work)
        _run(["git", "config", "user.email", "publish@users.noreply.github.com"], cwd=work)
        _run(["git", "add", "-A"], cwd=work)
        _run(["git", "commit", "-q", "-m", message], cwd=work)
        _run(["git", "push", "-f", remote, f"HEAD:{branch}"], cwd=work)
    finally:
        shutil.rmtree(work, ignore_errors=True)

    return {"dry_run": False, "branch": branch, "remote": remote, "files": files}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="部署 dist/ 到 gh-pages")
    parser.add_argument("--dist", default=str(ROOT / "dist"))
    parser.add_argument("--branch", default="gh-pages")
    parser.add_argument(
        "--remote", default="",
        help="远端地址；留空取当前仓库 origin",
    )
    parser.add_argument("--message", default="")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    remote = args.remote
    if not remote:
        proc = _run(["git", "remote", "get-url", "origin"], cwd=ROOT, check=False)
        remote = (proc.stdout or "").strip()
    if not remote and not args.dry_run:
        print("[ABORT] 找不到远端 origin，请用 --remote 指定", file=sys.stderr)
        return 1

    message = args.message
    if not message:
        manifest = Path(args.dist) / "manifest.json"
        try:
            import base64

            envelope = json.loads(manifest.read_text(encoding="utf-8"))
            descriptor = json.loads(base64.b64decode(envelope["payload_b64"]).decode("utf-8"))
            message = f"deploy {descriptor.get('version')} ({descriptor.get('sha256', '')[:12]})"
        except (OSError, ValueError, KeyError):
            message = "deploy"

    try:
        report = deploy(
            Path(args.dist), branch=args.branch, remote=remote,
            message=message, dry_run=args.dry_run,
        )
    except (RuntimeError, SystemExit) as exc:
        print(f"[ABORT] {exc}", file=sys.stderr)
        return 1

    print(json.dumps(report, ensure_ascii=False, indent=1))
    if not report["dry_run"]:
        print(f"[OK] 已强制推送单提交到 {args.branch}（{len(report['files'])} 个文件）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
