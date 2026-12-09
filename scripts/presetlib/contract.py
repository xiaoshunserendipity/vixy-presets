"""发布契约 v1（发布侧实现）。

与客户端 ``core/providers/preset_contract.py`` 同一份规则，版本号
``CONTRACT_VERSION = "1"``；两仓各自实现读取/发布，共享同一批固定样例
（``contract/samples``）。

要点：

* ``version=YYYY.MM.DD.N``：前三段 UTC 合法日期，N 为当日序号（从 1 起）；
* 分发正文（``objects/<sha256>.json``）与签名描述对象分离：``sha256`` 指向前者，
  因此不会自指；
* 描述对象以 UTF-8 无 BOM 编码后 Base64 写入 ``payload_b64``，Ed25519 对
  **解码后的原始字节**签名；
* 正文与清单统一 UTF-8、``\n`` 换行；摘要对**实际上传的最终字节**计算。
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Mapping

CONTRACT_VERSION = "1"
#: 支持的正文格式版本（客户端 SUPPORTED_SCHEMA_VERSIONS 必须包含同一集合）。
SCHEMA_VERSIONS = ("1.0", "1.1")
#: 保留期：备用版从退出正式位置起最多 30 天。
RETENTION_DAYS = 30
#: 更新时效：正式发布后两个月内客户端应能发现。
MAX_DISCOVERY_MONTHS = 2

_RELEASE_RE = re.compile(r"^(\d{4})\.(\d{2})\.(\d{2})\.(\d{1,9})$")


class ContractError(Exception):
    """契约层拒绝（``kind`` 供 CI 与报告分类）。"""

    def __init__(self, kind: str, message: str) -> None:
        super().__init__(message)
        self.kind = str(kind or "format")
        self.message = str(message)


# ====================================================================
# 版本与时间
# ====================================================================
def parse_version(value: Any) -> tuple[int, int, int, int] | None:
    match = _RELEASE_RE.match(str(value or "").strip())
    if not match:
        return None
    year, month, day, seq = (int(part) for part in match.groups())
    if seq < 1:
        return None
    try:
        date(year, month, day)
    except ValueError:
        return None
    return year, month, day, seq


def compare_versions(left: Any, right: Any) -> int:
    a = left if isinstance(left, tuple) else parse_version(left)
    b = right if isinstance(right, tuple) else parse_version(right)
    if a is None or b is None:
        raise ContractError("version", f"版本号非法：{left!r} / {right!r}")
    return (a > b) - (a < b)


def parse_time(value: Any) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    if moment.tzinfo is None:
        return None
    return moment.astimezone(timezone.utc)


def iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def utc_now(now: datetime | None = None) -> datetime:
    return (now or datetime.now(timezone.utc)).astimezone(timezone.utc)


# ====================================================================
# 规范化字节
# ====================================================================
def body_bytes(data: Mapping[str, Any]) -> bytes:
    """分发正文的最终字节：UTF-8 无 BOM、``indent=1``、``\n`` 换行、无尾随空格。"""

    text = json.dumps(dict(data), ensure_ascii=False, indent=1)
    return (text.replace("\r\n", "\n") + "\n").encode("utf-8")


def compact_bytes(data: Mapping[str, Any]) -> bytes:
    """描述对象/信封的字节：紧凑分隔符，保证签名输入稳定。"""

    return json.dumps(
        dict(data), ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")


def digest(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def object_rel_path(sha256: str) -> str:
    return f"objects/{sha256}.json"


# ====================================================================
# 描述对象与签名
# ====================================================================
@dataclass(frozen=True)
class Descriptor:
    key_id: str
    version: str
    schema_version: str
    min_app_version: str
    published_at: str
    presets_url: str
    sha256: str
    changelog: str
    #: 受信撤销摘要：客户端据此拒绝历史回滚重新启用已撤销正文。
    #: 空元组时**不写入**描述对象，保证旧包字节不变。
    revoked_sha256: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        body = {
            "key_id": self.key_id,
            "version": self.version,
            "schema_version": self.schema_version,
            "min_app_version": self.min_app_version,
            "published_at": self.published_at,
            "presets_url": self.presets_url,
            "sha256": self.sha256,
            "changelog": self.changelog,
        }
        if self.revoked_sha256:
            body["revoked_sha256"] = list(self.revoked_sha256)
        return body


def normalize_revocations(values: Any, *, own_sha: str = "") -> tuple[str, ...]:
    """校验撤销摘要列表：64 位小写十六进制、去重、不得包含本版本正文。"""

    if values in (None, "", ()):
        return ()
    if isinstance(values, str):
        values = [values]
    if not isinstance(values, (list, tuple, set)):
        raise ContractError("revoked", "revoked_sha256 必须是数组")
    out: list[str] = []
    for item in values:
        text = str(item or "").strip().lower()
        if not re.match(r"^[0-9a-f]{64}$", text):
            raise ContractError("revoked", f"撤销摘要非法：{item!r}")
        if own_sha and text == str(own_sha):
            raise ContractError("revoked", "撤销列表不得包含本版本正文摘要")
        if text not in out:
            out.append(text)
    return tuple(out)


def build_descriptor(
    *,
    key_id: str,
    version: str,
    schema_version: str,
    min_app_version: str,
    published_at: str,
    sha256: str,
    changelog: str,
    revoked_sha256: Any = (),
) -> Descriptor:
    if parse_version(version) is None:
        raise ContractError("version", f"版本号必须是 YYYY.MM.DD.N：{version!r}")
    if schema_version not in SCHEMA_VERSIONS:
        raise ContractError("schema", f"schema_version 不受支持：{schema_version!r}")
    if not re.match(r"^v?\d+(\.\d+){0,2}$", str(min_app_version or "")):
        raise ContractError("min_app_version", f"min_app_version 格式非法：{min_app_version!r}")
    if parse_time(published_at) is None:
        raise ContractError("format", "published_at 必须是带时区的 ISO 时间戳")
    if not re.match(r"^[0-9a-f]{64}$", str(sha256 or "")):
        raise ContractError("digest", "sha256 必须是 64 位小写十六进制")
    if not str(key_id or "").strip():
        raise ContractError("key_id", "key_id 不能为空")
    return Descriptor(
        key_id=str(key_id),
        version=str(version),
        schema_version=str(schema_version),
        min_app_version=str(min_app_version),
        published_at=str(published_at),
        presets_url=object_rel_path(sha256),
        sha256=str(sha256),
        changelog=str(changelog or ""),
        revoked_sha256=normalize_revocations(revoked_sha256, own_sha=str(sha256)),
    )


def load_private_key(path: str | Path):
    """读取受控发布环境里的 Ed25519 私钥（32 字节种子的 base64 或 PEM）。"""

    target = Path(path)
    if not target.is_file():
        raise ContractError("key", f"签名私钥不存在：{target}")
    raw = target.read_bytes()
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        from cryptography.hazmat.primitives.serialization import load_pem_private_key
    except ImportError as exc:  # pragma: no cover
        raise ContractError("key", "缺少 cryptography，无法签名") from exc

    text = raw.decode("utf-8", errors="ignore").strip()
    if text.startswith("-----BEGIN"):
        try:
            key = load_pem_private_key(raw, password=None)
        except Exception as exc:  # noqa: BLE001
            raise ContractError("key", f"私钥 PEM 无法解析：{type(exc).__name__}") from exc
        if not isinstance(key, Ed25519PrivateKey):
            raise ContractError("key", "私钥不是 Ed25519")
        return key
    try:
        seed = base64.b64decode(text, validate=True)
    except Exception as exc:  # noqa: BLE001
        raise ContractError("key", "私钥既不是 PEM 也不是 Base64 种子") from exc
    if len(seed) != 32:
        raise ContractError("key", f"私钥种子长度应为 32 字节（实得 {len(seed)}）")
    return Ed25519PrivateKey.from_private_bytes(seed)


def public_key_b64(private_key: Any) -> str:
    from cryptography.hazmat.primitives import serialization

    raw = private_key.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )
    return base64.b64encode(raw).decode("ascii")


def sign_descriptor(descriptor: Descriptor, private_key: Any) -> bytes:
    """签名并封装信封；对描述对象**原始字节**签名，不做重新序列化。"""

    payload = compact_bytes(descriptor.to_dict())
    signature = private_key.sign(payload)
    envelope = {
        "key_id": descriptor.key_id,
        "payload_b64": base64.b64encode(payload).decode("ascii"),
        "signature": base64.b64encode(signature).decode("ascii"),
    }
    return compact_bytes(envelope)


def verify_manifest(raw: bytes, public_key_b64_value: str) -> Descriptor:
    """发布侧自检：用公钥复验刚生成的清单（防止签错钥/序列化漂移）。"""

    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    envelope = json.loads(raw.decode("utf-8"))
    payload = base64.b64decode(envelope["payload_b64"], validate=True)
    signature = base64.b64decode(envelope["signature"], validate=True)
    key = Ed25519PublicKey.from_public_bytes(
        base64.b64decode(public_key_b64_value, validate=True)
    )
    key.verify(signature, payload)
    body = json.loads(payload.decode("utf-8"))
    if body.get("key_id") != envelope.get("key_id"):
        raise ContractError("signature", "签名内 key_id 与外层不一致")
    values = {name: body[name] for name in Descriptor.__dataclass_fields__ if name in body}
    values["revoked_sha256"] = normalize_revocations(
        body.get("revoked_sha256"), own_sha=str(body.get("sha256") or "")
    )
    return Descriptor(**values)


__all__ = [
    "CONTRACT_VERSION",
    "ContractError",
    "Descriptor",
    "MAX_DISCOVERY_MONTHS",
    "RETENTION_DAYS",
    "SCHEMA_VERSIONS",
    "body_bytes",
    "build_descriptor",
    "compact_bytes",
    "compare_versions",
    "digest",
    "iso",
    "load_private_key",
    "object_rel_path",
    "parse_time",
    "parse_version",
    "public_key_b64",
    "sign_descriptor",
    "utc_now",
    "verify_manifest",
]
