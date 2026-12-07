"""发布状态：两个云端槽位（正式 / 备用）、审核留痕与 30 天保留。

槽位规则（契约「正式正文保留」）：

* 长期保留当前正式正文；最多另保留**一版**回退备用；
* 旧正式版从**退出正式位置的 UTC 时刻**起算，最多保留 30 天；
* 新版本再次接替时，更早的备用立即退出；
* 到期且无新版本时，只留正式版；
* 相同正文按摘要复用（对象名即摘要，天然只有一份）。
"""

from __future__ import annotations

import json
import os
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator, Mapping

from presetlib.contract import (
    CONTRACT_VERSION,
    RETENTION_DAYS,
    ContractError,
    compare_versions,
    iso,
    parse_time,
    parse_version,
    utc_now,
)

STATE_FORMAT = 1
#: 历史留痕上限（版本 / 摘要 / 审核结论，不存正文）。
MAX_HISTORY = 200
#: 待删除重试记录上限。
MAX_PENDING = 50


@dataclass
class Slot:
    version: str
    sha256: str
    published_at: str
    key_id: str = ""
    changelog: str = ""
    #: 仅备用槽位：退出正式位置的时间与到期时间。
    retired_at: str = ""
    expires_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "sha256": self.sha256,
            "published_at": self.published_at,
            "key_id": self.key_id,
            "changelog": self.changelog,
            "retired_at": self.retired_at,
            "expires_at": self.expires_at,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any] | None) -> "Slot | None":
        if not data:
            return None
        version = str(data.get("version") or "")
        sha256 = str(data.get("sha256") or "")
        if parse_version(version) is None or len(sha256) != 64:
            return None
        return cls(
            version=version,
            sha256=sha256,
            published_at=str(data.get("published_at") or ""),
            key_id=str(data.get("key_id") or ""),
            changelog=str(data.get("changelog") or ""),
            retired_at=str(data.get("retired_at") or ""),
            expires_at=str(data.get("expires_at") or ""),
        )

    def expired(self, now: datetime) -> bool:
        moment = parse_time(self.expires_at)
        return moment is not None and moment <= now


@dataclass
class PublishState:
    """发布状态（落盘为 ``storage/state/publish_state.json``）。"""

    active: Slot | None = None
    previous: Slot | None = None
    history: list[dict[str, Any]] = field(default_factory=list)
    pending_deletes: list[dict[str, Any]] = field(default_factory=list)
    updated_at: str = ""

    # ---- 读写 ----
    @classmethod
    def load(cls, path: Path) -> "PublishState":
        try:
            raw = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return cls()
        if not isinstance(raw, dict) or raw.get("format") != STATE_FORMAT:
            return cls()
        state = cls(
            active=Slot.from_dict(raw.get("active")),
            previous=Slot.from_dict(raw.get("previous")),
            history=[item for item in raw.get("history") or [] if isinstance(item, dict)],
            pending_deletes=[
                item for item in raw.get("pending_deletes") or [] if isinstance(item, dict)
            ],
            updated_at=str(raw.get("updated_at") or ""),
        )
        return state

    def save(self, path: Path) -> None:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        self.updated_at = iso(utc_now())
        body = {
            "format": STATE_FORMAT,
            "contract": CONTRACT_VERSION,
            "active": self.active.to_dict() if self.active else None,
            "previous": self.previous.to_dict() if self.previous else None,
            "history": self.history[-MAX_HISTORY:],
            "pending_deletes": self.pending_deletes[-MAX_PENDING:],
            "updated_at": self.updated_at,
        }
        temp = target.with_suffix(".json.tmp")
        temp.write_bytes((json.dumps(body, ensure_ascii=False, indent=1) + "\n").encode("utf-8"))
        os.replace(temp, target)

    # ---- 查询 ----
    def referenced(self) -> set[str]:
        return {
            slot.sha256 for slot in (self.active, self.previous) if slot is not None
        }

    def slot_for(self, version: str) -> Slot | None:
        for slot in (self.active, self.previous):
            if slot is not None and slot.version == version:
                return slot
        return None

    def published_sha(self, version: str) -> str:
        """历史上该版本曾用过的摘要（用于「已发布版本拒绝指向不同正文」）。"""

        for item in self.history:
            if str(item.get("version") or "") == version:
                return str(item.get("sha256") or "")
        return ""

    # ---- 变更 ----
    def register(
        self,
        slot: Slot,
        *,
        now: datetime | None = None,
        review: str = "approved",
    ) -> dict[str, Any]:
        """登记一次正式发布；返回本次动作（供发布脚本打印与测试断言）。"""

        moment = utc_now(now)
        if parse_version(slot.version) is None:
            raise ContractError("version", f"版本号非法：{slot.version!r}")
        if self.active is not None:
            order = compare_versions(slot.version, self.active.version)
            if order == 0:
                if slot.sha256 == self.active.sha256:
                    return {"result": "idempotent", "version": slot.version}
                raise ContractError(
                    "conflict",
                    f"同版异摘要：{slot.version} 已发布 {self.active.sha256[:12]}…，"
                    f"候选 {slot.sha256[:12]}…",
                )
            if order < 0:
                raise ContractError(
                    "older", f"拒绝低版本：{slot.version} < 当前正式 {self.active.version}"
                )
        known = self.published_sha(slot.version)
        if known and known != slot.sha256:
            raise ContractError(
                "conflict",
                f"版本 {slot.version} 曾以摘要 {known[:12]}… 发布，不能指向不同正文",
            )

        actions: dict[str, Any] = {"result": "published", "version": slot.version}
        if self.active is not None:
            old_active = self.active
            old_previous = self.previous
            retired = Slot(
                version=old_active.version,
                sha256=old_active.sha256,
                published_at=old_active.published_at,
                key_id=old_active.key_id,
                changelog=old_active.changelog,
                retired_at=iso(moment),
                expires_at=iso(moment + timedelta(days=RETENTION_DAYS)),
            )
            self.previous = retired
            self.active = slot
            # 更早的备用立即退出（此时已不被引用，可安全排队删除）
            if old_previous is not None and old_previous.sha256 != old_active.sha256:
                self._queue_delete(old_previous.sha256, "被新版本挤出备用槽位", moment)
                actions["dropped_previous"] = old_previous.version
            actions["previous"] = retired.version
            actions["previous_expires_at"] = retired.expires_at
        else:
            self.active = slot
        self.history.append({
            "version": slot.version,
            "sha256": slot.sha256,
            "published_at": slot.published_at,
            "key_id": slot.key_id,
            "review": str(review or ""),
            "at": iso(moment),
            "status": "active",
        })
        self.history = self.history[-MAX_HISTORY:]
        self._prune_pending()
        return actions

    def _queue_delete(self, sha256: str, reason: str, now: datetime) -> None:
        if not sha256 or sha256 in self.referenced():
            return
        if any(item.get("sha256") == sha256 for item in self.pending_deletes):
            return
        self.pending_deletes.append({
            "sha256": sha256,
            "reason": str(reason),
            "queued_at": iso(now),
            "attempts": 0,
        })

    def _prune_pending(self) -> None:
        referenced = self.referenced()
        self.pending_deletes = [
            item for item in self.pending_deletes
            if str(item.get("sha256") or "") not in referenced
        ][-MAX_PENDING:]

    def expire(self, *, now: datetime | None = None) -> dict[str, Any]:
        """到期撤销备用槽位；当前正式版豁免。"""

        moment = utc_now(now)
        actions: dict[str, Any] = {"revoked": None, "queued": []}
        if self.previous is not None and self.previous.expired(moment):
            revoked = self.previous
            actions["revoked"] = revoked.version
            # 先退出槽位，再排队删除：否则「仍被引用」的保护会阻止排队
            self.previous = None
            self._queue_delete(revoked.sha256, "备用版满 30 天", moment)
            self.history.append({
                "version": revoked.version,
                "sha256": revoked.sha256,
                "status": "revoked",
                "at": iso(moment),
                "review": "retention_expired",
            })
        self._prune_pending()
        actions["queued"] = [item.get("sha256") for item in self.pending_deletes]
        return actions

    def mark_deleted(self, sha256: str, *, ok: bool, error: str = "") -> None:
        for item in list(self.pending_deletes):
            if item.get("sha256") != sha256:
                continue
            if ok:
                self.pending_deletes.remove(item)
                self.history.append({
                    "sha256": sha256,
                    "status": "deleted",
                    "at": iso(utc_now()),
                    "review": "cleanup",
                })
            else:
                item["attempts"] = int(item.get("attempts") or 0) + 1
                item["last_error"] = str(error)[:200]
                item["last_attempt_at"] = iso(utc_now())

    # ---- 展示 ----
    def to_public(self) -> dict[str, Any]:
        """对外可见的状态（站点 ``state.json``）：只有版本/摘要/时间，无审核细节。"""

        def _slot(slot: Slot | None) -> dict[str, Any] | None:
            if slot is None:
                return None
            return {
                "version": slot.version,
                "sha256": slot.sha256,
                "published_at": slot.published_at,
                "retired_at": slot.retired_at,
                "expires_at": slot.expires_at,
            }

        return {
            "contract": CONTRACT_VERSION,
            "active": _slot(self.active),
            "previous": _slot(self.previous),
            "updated_at": self.updated_at,
        }


@contextmanager
def publish_lock(path: Path, *, timeout: float = 30.0) -> Iterator[None]:
    """发布互斥：独占创建锁文件；超过 10 分钟的锁视为残留并接管。"""

    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.time() + float(timeout)
    handle = None
    while True:
        try:
            handle = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            break
        except FileExistsError:
            try:
                age = time.time() - target.stat().st_mtime
            except OSError:
                age = 0.0
            if age > 600:
                try:
                    target.unlink()
                except OSError:
                    pass
                continue
            if time.time() >= deadline:
                raise ContractError("lock", f"发布锁被占用超过 {timeout:.0f} 秒：{target}")
            time.sleep(0.2)
    try:
        os.write(handle, f"{os.getpid()}".encode("ascii"))
        yield
    finally:
        try:
            os.close(handle)
        except OSError:
            pass
        try:
            target.unlink()
        except OSError:
            pass


__all__ = [
    "MAX_HISTORY",
    "PublishState",
    "Slot",
    "STATE_FORMAT",
    "publish_lock",
]
