"""内容寻址存储与站点产物。

布局（``storage/``）::

    manifest.json                  # 小入口，最后写入（= 切换）
    objects/<sha256>.json          # 不可变正文，文件名即摘要
    state/publish_state.json       # 两个槽位 + 审核留痕（不对外）
    state/publish.lock             # 发布互斥

站点产物（``--site-out``，用于 Pages 部署）：``manifest.json`` + ``objects/`` +
``state.json`` + ``.nojekyll``。GitHub Pages 的一次部署是整体切换，等价于
「先正文、后清单」的原子替换；对象名即摘要，旧对象只有在清理时才从站点消失。
"""

from __future__ import annotations

import json
import os
import shutil
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Iterable, Mapping

from presetlib.contract import ContractError, digest


class Storage:
    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self.objects_dir = self.root / "objects"
        self.manifest_path = self.root / "manifest.json"
        self.state_dir = self.root / "state"
        self.state_path = self.state_dir / "publish_state.json"
        self.lock_path = self.state_dir / "publish.lock"
        self.objects_dir.mkdir(parents=True, exist_ok=True)
        self.state_dir.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------ 正文
    def object_path(self, sha256: str) -> Path:
        return self.objects_dir / f"{sha256}.json"

    def has_object(self, sha256: str) -> bool:
        return self.object_path(sha256).is_file()

    def read_object(self, sha256: str) -> bytes | None:
        try:
            return self.object_path(sha256).read_bytes()
        except OSError:
            return None

    def put_object(self, sha256: str, raw: bytes) -> bool:
        """写入不可变正文；同摘要不同字节视为严重错误（对象被篡改）。"""

        if digest(raw) != sha256:
            raise ContractError("digest", "正文摘要与文件名不一致，拒绝写入")
        target = self.object_path(sha256)
        if target.is_file():
            existing = target.read_bytes()
            if existing == raw:
                return False
            raise ContractError(
                "immutable", f"摘要 {sha256[:12]}… 已存在但内容不同（不可变对象被改写）"
            )
        target.parent.mkdir(parents=True, exist_ok=True)
        temp = target.with_suffix(".json.tmp")
        temp.write_bytes(raw)
        os.replace(temp, target)
        return True

    def verify_object(self, sha256: str) -> bool:
        """回读校验：落盘字节的摘要必须与对象名一致。"""

        raw = self.read_object(sha256)
        return raw is not None and digest(raw) == sha256

    def delete_object(self, sha256: str) -> bool:
        target = self.object_path(sha256)
        try:
            target.unlink()
            return True
        except FileNotFoundError:
            return False
        except OSError as exc:
            raise ContractError("io", f"删除对象失败：{type(exc).__name__}") from exc

    def list_objects(self) -> list[str]:
        return sorted(path.stem for path in self.objects_dir.glob("*.json"))

    # ------------------------------------------------------------ 清单
    def write_manifest(self, raw: bytes) -> None:
        temp = self.manifest_path.with_suffix(".json.tmp")
        temp.write_bytes(raw)
        os.replace(temp, self.manifest_path)

    def read_manifest(self) -> bytes | None:
        try:
            return self.manifest_path.read_bytes()
        except OSError:
            return None

    # ------------------------------------------------------------ 站点
    def emit_site(
        self,
        out_dir: Path,
        *,
        manifest: bytes | None,
        referenced: Iterable[str],
        public_state: Mapping[str, Any],
    ) -> dict[str, Any]:
        """生成可部署站点：先正文、再清单、最后状态。"""

        target = Path(out_dir)
        if target.exists():
            shutil.rmtree(target)
        (target / "objects").mkdir(parents=True)
        written: list[str] = []
        missing: list[str] = []
        for sha in sorted(set(referenced)):
            raw = self.read_object(sha)
            if raw is None:
                missing.append(sha)
                continue
            (target / "objects" / f"{sha}.json").write_bytes(raw)
            written.append(sha)
        if manifest is not None:
            (target / "manifest.json").write_bytes(manifest)
        (target / "state.json").write_bytes(
            (json.dumps(dict(public_state), ensure_ascii=False, indent=1) + "\n").encode("utf-8")
        )
        (target / ".nojekyll").write_bytes(b"")
        return {"dir": str(target), "objects": written, "missing": missing}

    # ------------------------------------------------------------ 拉取
    def hydrate(
        self, base_url: str, *, timeout: float = 4.0, strict: bool = True,
    ) -> dict[str, Any]:
        """从线上站点补齐本地存储（CI 的临时运行器使用）。

        只拉取「当前清单 + 其引用正文 + 公开状态」，不信任任何未校验内容：

        * 清单缺失 → ``strict`` 时中止；``strict=False``（首次发布）视为空站点；
        * 公开状态 ``state.json`` 缺失/损坏 → 中止（**不得**把空状态当作无变更）；
        * 清单与状态的正式槽位摘要不一致 → 中止（站点自相矛盾）；
        * 任何被引用的正文缺失或摘要不符 → 中止。

        成功时同时写出 ``state/publish_state.json``（内部状态格式），使
        :meth:`PublishState.load` 在全新运行器上能还原正式/备用槽位、有效期与
        全部有效引用。
        """

        from presetlib.state import STATE_FORMAT, Slot

        base = str(base_url or "").rstrip("/")
        if not base:
            raise ContractError("url", "缺少站点地址")
        report: dict[str, Any] = {"manifest": False, "objects": [], "state": False}
        raw_manifest = _http_get(f"{base}/manifest.json", timeout)
        if raw_manifest is None:
            if strict:
                raise ContractError("missing", f"站点缺少 manifest.json：{base}")
            return report
        self.write_manifest(raw_manifest)
        report["manifest"] = True

        descriptor = _descriptor_of(raw_manifest)
        active_sha = str(descriptor.get("sha256") or "")
        if len(active_sha) != 64:
            raise ContractError("format", "清单缺少合法的 sha256，拒绝继续")

        public_state = _http_json(f"{base}/state.json", timeout)
        if not isinstance(public_state, dict):
            raise ContractError("missing", "站点缺少 state.json（或无法解析），拒绝把空状态当作无变更")

        active = public_state.get("active")
        if not isinstance(active, dict) or not active.get("sha256"):
            raise ContractError("state", "state.json 缺少正式槽位，拒绝继续")
        if str(active.get("sha256")) != active_sha:
            raise ContractError(
                "state",
                f"清单摘要 {active_sha[:12]}… 与站点正式槽位 "
                f"{str(active.get('sha256'))[:12]}… 不一致",
            )
        previous = public_state.get("previous")
        if previous is not None and not isinstance(previous, dict):
            raise ContractError("state", "state.json 的备用槽位格式非法")

        shas: list[str] = [active_sha]
        for slot in (active, previous):
            if isinstance(slot, dict) and slot.get("sha256"):
                sha = str(slot["sha256"])
                if len(sha) == 64 and sha not in shas:
                    shas.append(sha)

        for sha in shas:
            if self.has_object(sha):
                if not self.verify_object(sha):
                    raise ContractError("digest", f"本地对象 {sha[:12]}… 摘要不符")
                continue
            raw = _http_get(f"{base}/objects/{sha}.json", timeout)
            if raw is None:
                raise ContractError("missing", f"站点缺少被引用正文 {sha[:12]}…")
            if digest(raw) != sha:
                raise ContractError("digest", f"远端对象 {sha[:12]}… 摘要不符")
            self.put_object(sha, raw)
            report["objects"].append(sha)

        # 还原内部状态（PublishState.load 读的就是这个文件）。
        state_body = {
            "format": STATE_FORMAT,
            "contract": str(public_state.get("contract") or ""),
            "active": Slot.from_dict(active).to_dict() if Slot.from_dict(active) else None,
            "previous": (
                Slot.from_dict(previous).to_dict()
                if isinstance(previous, dict) and Slot.from_dict(previous)
                else None
            ),
            "history": [],
            "pending_deletes": [],
            "updated_at": str(public_state.get("updated_at") or ""),
        }
        if state_body["active"] is None:
            raise ContractError("state", "state.json 的正式槽位字段不完整，拒绝继续")
        (self.state_dir / "site_state.json").write_bytes(
            (json.dumps(public_state, ensure_ascii=False, indent=1) + "\n").encode("utf-8")
        )
        self.state_path.write_bytes(
            (json.dumps(state_body, ensure_ascii=False, indent=1) + "\n").encode("utf-8")
        )
        report["state"] = True
        return report


def _http_get(url: str, timeout: float) -> bytes | None:
    request = urllib.request.Request(url, headers={"Cache-Control": "no-cache"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
            if response.status != 200:
                return None
            return response.read()
    except (urllib.error.URLError, OSError, ValueError):
        return None


def _http_json(url: str, timeout: float) -> Any:
    raw = _http_get(url, timeout)
    if raw is None:
        return None
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None


def _descriptor_of(manifest: bytes) -> dict[str, Any]:
    import base64

    envelope = json.loads(manifest.decode("utf-8"))
    payload = base64.b64decode(envelope["payload_b64"], validate=True)
    return json.loads(payload.decode("utf-8"))


__all__ = ["Storage"]
