"""云端流水线测试：校验、签名、发布、槽位保留、清理与巡检。

全部离线：临时目录 + 现场生成的测试密钥 + 注入时钟。与客户端共享同一套契约
样例（签名对原始字节、摘要对最终字节、同版异摘要、低版本拒绝、30 天保留）。
"""

from __future__ import annotations

import base64
import json
import re
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from build_manifest import build  # noqa: E402
from build_manifest import main as build_main  # noqa: E402
from cleanup import cleanup  # noqa: E402
from patrol_check import scan  # noqa: E402
from presetlib.contract import (  # noqa: E402
    ContractError,
    body_bytes,
    compare_versions,
    digest,
    load_private_key,
    parse_version,
    public_key_b64,
    sign_descriptor,
    verify_manifest,
)
from presetlib.state import PublishState, Slot, publish_lock  # noqa: E402
from presetlib.storage import Storage  # noqa: E402
from publish import publish  # noqa: E402
from publish import main as publish_main  # noqa: E402
from validate_presets import validate  # noqa: E402

UTC = timezone.utc


# ====================================================================
# 夹具
# ====================================================================
def _key(tmp_path: Path, name: str = "a") -> tuple[Path, str]:
    seed = (name * 32).encode("ascii")[:32]
    path = tmp_path / f"key_{name}.txt"
    path.write_text(base64.b64encode(seed).decode("ascii") + "\n", encoding="ascii")
    return path, public_key_b64(load_private_key(path))


def _provider(pid: str = "acme", models=("acme-1",), **extra) -> dict:
    item = {
        "id": pid,
        "name": pid.title(),
        "category": "llm",
        "region": "global",
        "protocol": "openai_compat",
        "base_url": "https://api.acme.example/v1",
        "endpoint_path": "/chat/completions",
        "supports_streaming": True,
        "supports_model_list": True,
        "auth": {
            "type": "bearer",
            "required_fields": ["api_key"],
            "optional_fields": [],
            "extra_headers": {},
        },
        "default_models": [{"id": model, "label": model} for model in models],
        "tts_options": None,
        "stt_options": None,
        "notes": "",
        "doc_url": "https://docs.acme.example/deprecations",
        "driver": "openai_compat",
        "support_tier": "builtin",
    }
    item.update(extra)
    return item


def _payload(version: str = "2026.12.07.1", *, providers=None, warnings=None) -> dict:
    return {
        "schema_version": "1.0",
        "version": version,
        "published_at": "2026-12-07T00:00:00Z",
        "verified_at": "2026-12-07",
        "deprecated_warnings": list(warnings or []),
        "providers": list(providers if providers is not None else [_provider()]),
    }


def _write(tmp_path: Path, data: dict, name: str = "presets.json") -> Path:
    path = tmp_path / name
    path.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    return path


def _publish(
    tmp_path: Path,
    *,
    version: str,
    key: Path,
    data: dict | None = None,
    now: datetime | None = None,
    changelog: str = "测试发布",
    site: bool = False,
    key_id: str = "test-key",
) -> dict:
    presets = _write(tmp_path, data or _payload(version), name=f"presets_{version}.json")
    return publish(
        storage_root=tmp_path / "storage",
        presets_path=presets,
        version=version,
        changelog=changelog,
        key_id=key_id,
        key_file=key,
        published_at=(now or datetime(2026, 12, 7, 12, tzinfo=UTC))
        .isoformat().replace("+00:00", "Z"),
        now=now,
        site_out=(tmp_path / "site") if site else None,
    )


# ====================================================================
# 1. 校验器
# ====================================================================
def _baseline_day(data: dict) -> date:
    """快照测试的校验日取自基线自身的 ``verified_at``。

    日期只校验格式与自洽性，不再钉死某一天：刷新公告或换发版本时，
    单测跟着数据走，而不是每次都要手工改日期。
    """

    raw = str(data.get("verified_at") or "")
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw), f"verified_at 必须是 YYYY-MM-DD：{raw!r}"
    return date.fromisoformat(raw)


def test_repo_baseline_validates() -> None:
    data = json.loads((ROOT / "presets" / "providers_presets.json").read_text(encoding="utf-8"))
    report = validate(data, today=_baseline_day(data))
    assert report.ok, [item.message for item in report.errors]
    # 规模只锁下限与结构关系：增删厂商或发版都不再需要改单测
    stats = report.stats
    assert stats["providers"] >= 50
    assert stats["builtin"] >= 30
    assert stats["catalog"] > 0
    assert stats["builtin"] + stats["catalog"] == stats["providers"]
    # 唯一缺证据的公告只给警告，不阻断发布
    assert any("lingyiwanwu" in item.where for item in report.warnings)


def test_rejects_duplicate_ids_and_bad_headers() -> None:
    data = _payload(providers=[_provider(), _provider()])
    data["providers"][1]["auth"]["extra_headers"] = {"X-备注": "中文"}
    report = validate(data, today=date(2026, 12, 7))
    codes = {item.code for item in report.errors}
    assert "duplicate" in codes
    assert "headers" in codes


def test_rejects_language_auto_for_gsvi() -> None:
    provider = _provider(
        "gsvi", models=["日奈"], category="tts", driver="gsvi", protocol="gsvi",
        base_url="http://127.0.0.1:8000", endpoint_path="/infer_single",
        tts_options={"language_auto_allowed": True},
    )
    report = validate(_payload(providers=[provider]), today=date(2026, 12, 7))
    assert any(item.code == "language" for item in report.errors)


def test_rejects_expired_model_still_recommended() -> None:
    warning = {
        "provider_id": "acme",
        "deprecated_items": ["acme-1"],
        "sunset_date": "2026-12-01",
        "replacement": "acme-2",
    }
    data = _payload(warnings=[warning])
    report = validate(data, today=date(2026, 12, 7))
    assert any(item.code == "expired" for item in report.errors), report.to_dict()
    # 到期日之前不算错
    ok_report = validate(data, today=date(2026, 11, 30))
    assert not any(item.code == "expired" for item in ok_report.errors)


def test_scope_without_evidence_is_error() -> None:
    warning = {
        "provider_id": "acme",
        "deprecated_items": ["acme-1"],
        "sunset_date": "2027-01-01",
        "replacement": "acme-2",
        "interface": "chat",
    }
    report = validate(_payload(warnings=[warning]), today=date(2026, 12, 7))
    assert any(item.code == "announcement" and "source_url" in item.message for item in report.errors)


def test_protocol_driver_pair_must_be_registered() -> None:
    provider = _provider(protocol="made_up_protocol", driver="openai_compat")
    report = validate(_payload(providers=[provider]), today=date(2026, 12, 7))
    assert any(item.code == "protocol" for item in report.errors)


# ====================================================================
# 2. 签名与摘要
# ====================================================================
def test_signature_covers_raw_bytes(tmp_path: Path) -> None:
    key, public = _key(tmp_path)
    data = _payload()
    result = build(
        _write(tmp_path, data), version="2026.12.07.1", min_app_version="0.1.0",
        changelog="签名原始字节", key_id="test-key", key_file=key,
        published_at="2026-12-07T00:00:00Z",
    )
    # 自检通过
    descriptor = verify_manifest(result["manifest"], public)
    assert descriptor.sha256 == result["sha256"]

    # 篡改描述对象任意一个字节 → 验签失败
    envelope = json.loads(result["manifest"])
    payload = bytearray(base64.b64decode(envelope["payload_b64"]))
    payload[10] ^= 0x01
    envelope["payload_b64"] = base64.b64encode(bytes(payload)).decode()
    with pytest.raises(Exception):
        verify_manifest(json.dumps(envelope).encode(), public)

    # 重新序列化描述对象（键序/空白变化）同样验签失败 → 证明「不重新序列化」
    raw = base64.b64decode(json.loads(result["manifest"])["payload_b64"])
    pretty = json.dumps(json.loads(raw), ensure_ascii=False, indent=1).encode()
    with pytest.raises(Exception):
        verify_manifest(
            json.dumps({
                "key_id": envelope["key_id"],
                "payload_b64": base64.b64encode(pretty).decode(),
                "signature": envelope["signature"],
            }).encode(),
            public,
        )


def test_digest_matches_uploaded_bytes(tmp_path: Path) -> None:
    key, public = _key(tmp_path)
    data = _payload()
    result = build(
        _write(tmp_path, data), version="2026.12.07.1", min_app_version="0.1.0",
        changelog="摘要一致", key_id="test-key", key_file=key,
        published_at="2026-12-07T00:00:00Z",
    )
    assert digest(result["body"]) == result["sha256"]
    # 正文是 UTF-8 / LF、无 BOM
    assert not result["body"].startswith(b"\xef\xbb\xbf")
    assert b"\r\n" not in result["body"]
    # 描述对象里的摘要与正文一致
    assert verify_manifest(result["manifest"], public).sha256 == digest(result["body"])


def test_key_rotation(tmp_path: Path) -> None:
    key_a, public_a = _key(tmp_path, "a")
    key_b, public_b = _key(tmp_path, "b")
    result = build(
        _write(tmp_path, _payload()), version="2026.12.07.1", min_app_version="0.1.0",
        changelog="轮换", key_id="key-b", key_file=key_b,
        published_at="2026-12-07T00:00:00Z",
    )
    assert verify_manifest(result["manifest"], public_b).key_id == "key-b"
    with pytest.raises(Exception):
        verify_manifest(result["manifest"], public_a)


def test_build_aborts_without_key(tmp_path: Path) -> None:
    with pytest.raises(ContractError) as exc:
        build(
            _write(tmp_path, _payload()), version="2026.12.07.1", min_app_version="0.1.0",
            changelog="缺钥", key_id="test-key", key_file=tmp_path / "missing.txt",
        )
    assert exc.value.kind == "key"


def test_build_aborts_on_invalid_baseline(tmp_path: Path) -> None:
    data = _payload()
    data["providers"][0]["default_models"] = [{"id": ""}]
    with pytest.raises(ContractError) as exc:
        build(
            _write(tmp_path, data), version="2026.12.07.1", min_app_version="0.1.0",
            changelog="坏包", key_id="test-key", key_file=_key(tmp_path)[0],
        )
    assert exc.value.kind == "validate"


# ====================================================================
# 3. 发布顺序与幂等
# ====================================================================
def test_object_written_before_manifest(tmp_path: Path) -> None:
    key, _ = _key(tmp_path)
    report = _publish(tmp_path, version="2026.12.07.1", key=key, site=True)
    storage = Storage(tmp_path / "storage")
    assert storage.has_object(report["sha256"])
    assert storage.verify_object(report["sha256"])
    manifest = json.loads(storage.read_manifest())
    descriptor = json.loads(base64.b64decode(manifest["payload_b64"]))
    assert descriptor["presets_url"] == f"objects/{report['sha256']}.json"
    # 站点里正文先于清单存在，且带 .nojekyll
    site = tmp_path / "site"
    assert (site / "objects" / f"{report['sha256']}.json").is_file()
    assert (site / "manifest.json").is_file()
    assert (site / ".nojekyll").is_file()


def test_publish_aborts_when_manifest_write_fails(tmp_path: Path, monkeypatch) -> None:
    key, _ = _key(tmp_path)
    storage = Storage(tmp_path / "storage")

    def boom(*_args, **_kwargs):
        raise OSError("磁盘写满")

    monkeypatch.setattr(Storage, "write_manifest", boom)
    with pytest.raises(OSError):
        _publish(tmp_path, version="2026.12.07.1", key=key)
    # 正文已写入（内容寻址，可复用），清单未切换，状态未登记
    assert storage.list_objects()
    assert storage.read_manifest() is None
    assert PublishState.load(storage.state_path).active is None


def test_same_version_different_digest_aborts(tmp_path: Path) -> None:
    key, _ = _key(tmp_path)
    _publish(tmp_path, version="2026.12.07.1", key=key, data=_payload(providers=[_provider(models=["a-1"])]))
    with pytest.raises(ContractError) as exc:
        _publish(
            tmp_path, version="2026.12.07.1", key=key,
            data=_payload(providers=[_provider(models=["a-2"])]),
        )
    assert exc.value.kind == "conflict"
    state = PublishState.load(Storage(tmp_path / "storage").state_path)
    assert state.active.version == "2026.12.07.1"


def test_older_version_aborts(tmp_path: Path) -> None:
    key, _ = _key(tmp_path)
    _publish(tmp_path, version="2026.12.07.5", key=key)
    with pytest.raises(ContractError) as exc:
        _publish(tmp_path, version="2026.12.07.4", key=key)
    assert exc.value.kind == "older"


def test_rerun_is_idempotent(tmp_path: Path) -> None:
    key, _ = _key(tmp_path)
    first = _publish(tmp_path, version="2026.12.07.1", key=key)
    second = _publish(tmp_path, version="2026.12.07.1", key=key)
    assert first["sha256"] == second["sha256"]
    assert second["result"] == "idempotent"
    assert second["object_created"] is False
    state = PublishState.load(Storage(tmp_path / "storage").state_path)
    assert len([item for item in state.history if item.get("status") == "active"]) == 1


def test_recovery_requires_higher_version(tmp_path: Path) -> None:
    key, _ = _key(tmp_path)
    _publish(tmp_path, version="2026.12.07.1", key=key, data=_payload(providers=[_provider(models=["bad"])]))
    # 用更高版本重发正确正文
    report = _publish(
        tmp_path, version="2026.12.07.2", key=key,
        data=_payload(version="2026.12.07.2", providers=[_provider(models=["good"])]),
    )
    assert report["result"] == "published"
    assert report["previous"] == "2026.12.07.1"
    storage = Storage(tmp_path / "storage")
    body = storage.read_object(report["sha256"])
    assert b'"good"' in body and b'"bad"' not in body


# ====================================================================
# 4. 两个槽位与 30 天清理
# ====================================================================
def test_v1_survives_past_30_days(tmp_path: Path) -> None:
    key, _ = _key(tmp_path)
    t0 = datetime(2026, 12, 1, tzinfo=UTC)
    first = _publish(tmp_path, version="2026.12.01.1", key=key, now=t0)
    report = cleanup(storage_root=tmp_path / "storage", now=t0 + timedelta(days=45))
    assert report["revoked"] is None
    assert Storage(tmp_path / "storage").has_object(first["sha256"])


def test_v2_makes_v1_previous_and_cleanup_after_30_days(tmp_path: Path) -> None:
    key, _ = _key(tmp_path)
    t0 = datetime(2026, 12, 1, tzinfo=UTC)
    v1 = _publish(tmp_path, version="2026.12.01.1", key=key, now=t0)
    v2 = _publish(
        tmp_path, version="2026.12.02.1", key=key,
        data=_payload("2026.12.02.1", providers=[_provider(models=["acme-2"])]),
        now=t0 + timedelta(days=1),
    )
    storage = Storage(tmp_path / "storage")
    state = PublishState.load(storage.state_path)
    assert state.active.version == "2026.12.02.1"
    assert state.previous.version == "2026.12.01.1"
    assert state.previous.expires_at.startswith("2027-01-01")

    # 29 天：仍保留
    cleanup(storage_root=tmp_path / "storage", now=t0 + timedelta(days=30))
    assert storage.has_object(v1["sha256"])

    # 31 天（相对退出正式位置 30 天）：撤销备用并删除旧正文
    report = cleanup(storage_root=tmp_path / "storage", now=t0 + timedelta(days=31))
    assert report["revoked"] == "2026.12.01.1"
    assert v1["sha256"] in report["deleted"]
    assert not storage.has_object(v1["sha256"])
    assert storage.has_object(v2["sha256"])
    assert PublishState.load(storage.state_path).previous is None


def test_v3_within_window_drops_v1_early(tmp_path: Path) -> None:
    key, _ = _key(tmp_path)
    t0 = datetime(2026, 12, 1, tzinfo=UTC)
    v1 = _publish(tmp_path, version="2026.12.01.1", key=key, now=t0)
    v2 = _publish(
        tmp_path, version="2026.12.02.1", key=key,
        data=_payload("2026.12.02.1", providers=[_provider(models=["acme-2"])]),
        now=t0 + timedelta(days=1),
    )
    v3 = _publish(
        tmp_path, version="2026.12.03.1", key=key,
        data=_payload("2026.12.03.1", providers=[_provider(models=["acme-3"])]),
        now=t0 + timedelta(days=2),
    )
    storage = Storage(tmp_path / "storage")
    state = PublishState.load(storage.state_path)
    assert state.active.version == "2026.12.03.1"
    assert state.previous.version == "2026.12.02.1"
    assert state.pending_deletes and state.pending_deletes[0]["sha256"] == v1["sha256"]

    report = cleanup(storage_root=tmp_path / "storage", now=t0 + timedelta(days=2))
    assert v1["sha256"] in report["deleted"]
    assert storage.has_object(v2["sha256"]) and storage.has_object(v3["sha256"])


def test_cleanup_never_deletes_referenced_object(tmp_path: Path) -> None:
    key, _ = _key(tmp_path)
    t0 = datetime(2026, 12, 1, tzinfo=UTC)
    v1 = _publish(tmp_path, version="2026.12.01.1", key=key, now=t0)
    storage = Storage(tmp_path / "storage")
    state = PublishState.load(storage.state_path)
    # 人为把活动版正文塞进待删队列（模拟误排队）
    state.pending_deletes.append({"sha256": v1["sha256"], "reason": "误排", "attempts": 0})
    state.save(storage.state_path)

    report = cleanup(storage_root=tmp_path / "storage", now=t0 + timedelta(days=1))
    assert v1["sha256"] not in report["deleted"]
    assert storage.has_object(v1["sha256"])


def test_cleanup_retry_keeps_record_on_failure(tmp_path: Path, monkeypatch) -> None:
    key, _ = _key(tmp_path)
    t0 = datetime(2026, 12, 1, tzinfo=UTC)
    v1 = _publish(tmp_path, version="2026.12.01.1", key=key, now=t0)
    _publish(
        tmp_path, version="2026.12.02.1", key=key,
        data=_payload("2026.12.02.1", providers=[_provider(models=["acme-2"])]),
        now=t0 + timedelta(days=1),
    )

    def boom(self, sha256):
        raise ContractError("io", "模拟删除失败")

    monkeypatch.setattr(Storage, "delete_object", boom)
    report = cleanup(storage_root=tmp_path / "storage", now=t0 + timedelta(days=31))
    assert report["failed"] and report["failed"][0]["sha256"] == v1["sha256"]
    state = PublishState.load(Storage(tmp_path / "storage").state_path)
    assert state.pending_deletes and state.pending_deletes[0]["attempts"] == 1

    # 恢复后重试成功
    monkeypatch.undo()
    report2 = cleanup(storage_root=tmp_path / "storage", now=t0 + timedelta(days=32))
    assert v1["sha256"] in report2["deleted"]


def test_same_body_reused_once(tmp_path: Path) -> None:
    key, _ = _key(tmp_path)
    t0 = datetime(2026, 12, 1, tzinfo=UTC)
    first = _publish(tmp_path, version="2026.12.01.1", key=key, now=t0)
    again = _publish(tmp_path, version="2026.12.01.1", key=key, now=t0)
    storage = Storage(tmp_path / "storage")
    assert first["sha256"] == again["sha256"]
    assert again["object_created"] is False
    assert storage.list_objects() == [first["sha256"]]
    # 当前正式正文永不因到期清理被删
    report = cleanup(storage_root=tmp_path / "storage", now=t0 + timedelta(days=400))
    assert first["sha256"] not in report["deleted"]
    assert storage.has_object(first["sha256"])


# ====================================================================
# 5. 存储不可变性与锁
# ====================================================================
def test_object_immutability(tmp_path: Path) -> None:
    storage = Storage(tmp_path / "storage")
    raw = b'{"a":1}'
    sha = digest(raw)
    assert storage.put_object(sha, raw) is True
    # 同摘要同字节：幂等，不重写
    assert storage.put_object(sha, raw) is False
    # 字节与摘要不符：直接拒绝（内容寻址的第一道防线）
    with pytest.raises(ContractError) as exc:
        storage.put_object(sha, b'{"a":2}')
    assert exc.value.kind == "digest"


def test_publish_lock_is_exclusive(tmp_path: Path) -> None:
    lock = tmp_path / "publish.lock"
    with publish_lock(lock):
        assert lock.is_file()
        with pytest.raises(ContractError):
            with publish_lock(lock, timeout=0.3):
                pass
    assert not lock.exists()


# ====================================================================
# 6. 巡检
# ====================================================================
def test_patrol_buckets_and_patch() -> None:
    warnings = [
        {
            "provider_id": "acme", "deprecated_items": ["acme-1"], "sunset_date": "2026-12-05",
            "replacement": "acme-2", "source_url": "https://docs.acme.example/dep",
            "verified_at": "2026-12-01", "interface": "chat",
            "vendor_id": "acme", "region": "global",
            "applicable_endpoints": ["https://api.acme.example/v1"],
        },
        {
            "provider_id": "acme", "deprecated_items": ["acme-3"], "sunset_date": "2026-12-15",
            "replacement": "acme-4", "source_url": "https://docs.acme.example/dep",
            "verified_at": "2026-12-01", "interface": "chat",
            "vendor_id": "acme", "region": "global",
            "applicable_endpoints": ["https://api.acme.example/v1"],
        },
        {
            "provider_id": "acme", "deprecated_items": ["acme-5"], "sunset_date": "2026-12-30",
            "replacement": "acme-6", "source_url": "https://docs.acme.example/dep",
            "verified_at": "2026-12-01", "interface": "chat",
            "vendor_id": "acme", "region": "global",
            "applicable_endpoints": ["https://api.acme.example/v1"],
        },
    ]
    data = _payload(
        providers=[_provider(models=["acme-1", "acme-3", "acme-5", "acme-7"])],
        warnings=warnings,
    )
    report = scan(data, day=date(2026, 12, 10))
    assert [item["model"] for item in report["expired_in_recommendations"]] == ["acme-1"]
    assert [item["model"] for item in report["expiring_1_14"]] == ["acme-3"]
    assert [item["model"] for item in report["expiring_15_30"]] == ["acme-5"]
    assert report["patch_required"] is True

    from patrol_check import apply_removals

    applied = apply_removals(data, report)
    assert [item["model"] for item in applied["changes"]] == ["acme-1"]
    assert "acme-1" not in [m["id"] for m in data["providers"][0]["default_models"]]
    assert applied["changes"][0]["source_url"]


def test_patrol_clean_baseline_has_no_patch() -> None:
    data = json.loads((ROOT / "presets" / "providers_presets.json").read_text(encoding="utf-8"))
    report = scan(data, day=_baseline_day(data))
    assert report["ok"] is True
    assert report["expired_in_recommendations"] == []
    # 已停服模型在清洗阶段就已移出推荐，因此临期提醒只覆盖「仍在推荐」的模型
    assert report["expiring_1_14"] == []
    assert report["stats"]["expired_announcements"] >= 1


# ====================================================================
# 7. 版本比较
# ====================================================================
def test_version_ordering() -> None:
    assert parse_version("2026.12.07.10") == (2026, 12, 7, 10)
    assert compare_versions("2026.12.07.10", "2026.12.07.9") > 0
    assert compare_versions("2027.01.01.1", "2026.12.31.99") > 0
    with pytest.raises(ContractError):
        compare_versions("2026.13.01.1", "2026.12.07.1")


# ====================================================================
# 8. 部署脚本（只做本地预演，不触网）
# ====================================================================
def test_deploy_dry_run_lists_site_files(tmp_path: Path) -> None:
    from deploy_pages import deploy

    dist = tmp_path / "dist"
    (dist / "objects").mkdir(parents=True)
    (dist / "manifest.json").write_bytes(b"{}")
    (dist / "objects" / ("a" * 64 + ".json")).write_bytes(b"{}")
    (dist / ".nojekyll").write_bytes(b"")
    report = deploy(dist, branch="gh-pages", remote="https://example.invalid/r.git",
                    message="test", dry_run=True)
    assert report["dry_run"] is True
    assert "manifest.json" in report["files"]
    assert "objects/" + "a" * 64 + ".json" in report["files"]


def test_deploy_requires_manifest(tmp_path: Path) -> None:
    from deploy_pages import deploy

    with pytest.raises(SystemExit):
        deploy(tmp_path, branch="gh-pages", remote="https://example.invalid/r.git",
               message="test", dry_run=True)


# ====================================================================
# 11. 清理在全新运行器上的状态还原（hydrate → publish_state.json）
# ====================================================================
import contextlib  # noqa: E402
import functools  # noqa: E402
import http.server  # noqa: E402
import threading  # noqa: E402


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, fmt, *args):  # noqa: D401 - 静默
        pass


@contextlib.contextmanager
def _serve(directory: Path):
    handler = functools.partial(_QuietHandler, directory=str(directory))
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_address[1]}"
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def _two_releases(tmp_path: Path) -> tuple[Path, Path]:
    key, _ = _key(tmp_path)
    _publish(tmp_path, version="2026.12.07.1", key=key, site=True)
    _publish(tmp_path, version="2026.12.08.1", key=key, site=True)
    return key, tmp_path / "site"


def test_cleanup_hydrates_slots_on_fresh_runner(tmp_path: Path) -> None:
    """全新运行器：从站点还原正式/备用槽位与有效期，而不是空状态。"""

    _, site = _two_releases(tmp_path)
    fresh = tmp_path / "fresh"
    with _serve(site) as url:
        report = cleanup(
            storage_root=fresh,
            now=datetime(2026, 12, 20, tzinfo=UTC),
            pull_url=url,
            dry_run=True,
        )
    assert report["pulled"]["manifest"] is True
    assert report["pulled"]["state"] is True
    assert report["active"]["version"] == "2026.12.08.1"
    assert report["previous_slot"]["version"] == "2026.12.07.1"
    assert report["previous_slot"]["expires_at"]
    # 内部状态文件已按 PublishState 的格式落盘
    loaded = PublishState.load(fresh / "state" / "publish_state.json")
    assert loaded.active is not None and loaded.previous is not None


def test_cleanup_aborts_without_any_state(tmp_path: Path) -> None:
    with pytest.raises(ContractError) as exc:
        cleanup(storage_root=tmp_path / "empty")
    assert exc.value.kind == "state"


def test_cleanup_aborts_when_site_state_missing(tmp_path: Path) -> None:
    _, site = _two_releases(tmp_path)
    (site / "state.json").unlink()
    with _serve(site) as url:
        with pytest.raises(ContractError) as exc:
            cleanup(storage_root=tmp_path / "fresh", pull_url=url, dry_run=True)
    assert exc.value.kind == "missing"


def test_cleanup_aborts_when_manifest_disagrees_with_state(tmp_path: Path) -> None:
    _, site = _two_releases(tmp_path)
    state = json.loads((site / "state.json").read_text(encoding="utf-8"))
    state["active"]["sha256"] = "b" * 64
    (site / "state.json").write_text(json.dumps(state), encoding="utf-8")
    with _serve(site) as url:
        with pytest.raises(ContractError) as exc:
            cleanup(storage_root=tmp_path / "fresh", pull_url=url, dry_run=True)
    assert exc.value.kind == "state"


def test_cleanup_no_change_does_not_emit_site(tmp_path: Path) -> None:
    key, _ = _key(tmp_path)
    _publish(tmp_path, version="2026.12.07.1", key=key)
    report = cleanup(
        storage_root=tmp_path / "storage",
        now=datetime(2026, 12, 10, tzinfo=UTC),
        site_out=tmp_path / "dist",
    )
    assert report["changed"] is False
    assert report["site"] is None
    assert not (tmp_path / "dist").exists()


def test_cleanup_dry_run_writes_nothing(tmp_path: Path) -> None:
    key, _ = _key(tmp_path)
    # 固定发布时钟：备用槽位到期时间 = 发布时刻 + 30 天，用真实时钟会让本用例
    # 随日历漂移（真实日期 > 2026-12-11 时 expires_at 越过 2027-01-10 而不再撤销）。
    t0 = datetime(2026, 12, 7, 12, tzinfo=UTC)
    _publish(tmp_path, version="2026.12.07.1", key=key, now=t0)
    _publish(tmp_path, version="2026.12.08.1", key=key, now=t0)
    state_path = tmp_path / "storage" / "state" / "publish_state.json"
    before = state_path.read_bytes()
    report = cleanup(
        storage_root=tmp_path / "storage",
        now=datetime(2027, 1, 10, tzinfo=UTC),
        site_out=tmp_path / "dist",
        dry_run=True,
    )
    assert report["revoked"] == "2026.12.07.1"
    assert report["site"] is None
    assert state_path.read_bytes() == before
    assert not (tmp_path / "dist").exists()


def test_cleanup_shared_body_revokes_slot_without_deleting(tmp_path: Path) -> None:
    """正式版与备用版共用同一正文：物理删除为 0，但槽位变化必须落到站点状态。"""

    key, _ = _key(tmp_path)
    first = _publish(tmp_path, version="2026.12.07.1", key=key)
    sha = first["sha256"]

    # 人为构造「备用槽位与正式槽位指向同一摘要」：正文对象只有一份。
    storage = Storage(tmp_path / "storage")
    state = PublishState.load(storage.state_path)
    state.previous = Slot(
        version="2026.12.06.9",
        sha256=sha,
        published_at="2026-12-06T00:00:00Z",
        retired_at="2026-12-06T00:00:00Z",
        expires_at="2027-01-05T00:00:00Z",
    )
    state.save(storage.state_path)

    report = cleanup(
        storage_root=tmp_path / "storage",
        now=datetime(2027, 1, 20, tzinfo=UTC),
        site_out=tmp_path / "dist",
    )
    assert report["revoked"] == "2026.12.06.9"
    assert report["deleted"] == []          # 仍被正式槽位引用，不物理删除
    assert report["changed"] is True        # 但槽位变化必须反映到站点
    public = json.loads((tmp_path / "dist" / "state.json").read_text(encoding="utf-8"))
    assert public["previous"] is None
    assert (tmp_path / "dist" / "objects" / f"{sha}.json").is_file()


def test_cleanup_site_is_self_consistent(tmp_path: Path) -> None:
    """站点可读取清单与两个槽位引用的全部正文，摘要逐一对得上。"""

    key, site = _two_releases(tmp_path)
    report = cleanup(
        storage_root=tmp_path / "storage",
        now=datetime(2026, 12, 20, tzinfo=UTC),
        site_out=tmp_path / "dist",
    )
    assert report["changed"] is False
    dist = site  # 无变更时不重新生成站点：直接核对最近一次发布的站点
    public = json.loads((dist / "state.json").read_text(encoding="utf-8"))
    manifest_raw = (dist / "manifest.json").read_bytes()
    envelope = json.loads(manifest_raw.decode("utf-8"))
    descriptor = json.loads(base64.b64decode(envelope["payload_b64"]).decode("utf-8"))
    assert descriptor["sha256"] == public["active"]["sha256"]
    for slot in (public["active"], public["previous"]):
        if not slot:
            continue
        body = (dist / "objects" / f"{slot['sha256']}.json").read_bytes()
        assert digest(body) == slot["sha256"]
    assert (dist / ".nojekyll").is_file()


# ====================================================================
# 12. 部署：单提交 + force-with-lease（目标分支变化即中止）
# ====================================================================
from deploy_pages import _remote_head, _run, deploy  # noqa: E402


def _bare(tmp_path: Path) -> Path:
    remote = tmp_path / "remote.git"
    _run(["git", "init", "-q", "--bare", str(remote)], cwd=tmp_path)
    return remote


def _dist(tmp_path: Path, name: str = "dist") -> Path:
    dist = tmp_path / name
    (dist / "objects").mkdir(parents=True)
    (dist / "manifest.json").write_bytes(b'{"payload_b64": ""}')
    (dist / "state.json").write_bytes(b"{}")
    (dist / ".nojekyll").write_bytes(b"")
    return dist


def test_deploy_creates_single_commit_branch(tmp_path: Path) -> None:
    remote = _bare(tmp_path)
    dist = _dist(tmp_path)
    report = deploy(dist, branch="gh-pages", remote=str(remote), message="deploy 1", expect="")
    assert report["dry_run"] is False
    log = _run(["git", "log", "--oneline", "gh-pages"], cwd=remote).stdout.strip()
    assert len(log.splitlines()) == 1
    assert report["remote_head_after"] == _remote_head(str(remote), "gh-pages")


def test_deploy_aborts_when_remote_moved(tmp_path: Path) -> None:
    remote = _bare(tmp_path)
    dist = _dist(tmp_path)
    first = deploy(dist, branch="gh-pages", remote=str(remote), message="deploy 1", expect="")
    stale = first["remote_head_after"]

    # 另一个人在这期间发布了新站点
    other = tmp_path / "other"
    other.mkdir()
    _run(["git", "init", "-q", "-b", "gh-pages"], cwd=other)
    _run(["git", "config", "user.name", "other"], cwd=other)
    _run(["git", "config", "user.email", "other@example.com"], cwd=other)
    (other / "index.html").write_text("newer", encoding="utf-8")
    _run(["git", "add", "-A"], cwd=other)
    _run(["git", "commit", "-q", "-m", "newer"], cwd=other)
    _run(["git", "push", "-q", "-f", str(remote), "HEAD:refs/heads/gh-pages"], cwd=other)
    moved = _remote_head(str(remote), "gh-pages")
    assert moved != stale

    with pytest.raises(RuntimeError) as exc:
        deploy(dist, branch="gh-pages", remote=str(remote), message="deploy 2", expect=stale)
    assert "目标分支已变化" in str(exc.value)
    # 新发布没有被覆盖
    assert _remote_head(str(remote), "gh-pages") == moved


# ====================================================================
# 13. 受信撤销摘要（客户端据此拒绝历史回滚）
# ====================================================================
def test_revocation_list_is_optional_and_signed(tmp_path: Path) -> None:
    key, public = _key(tmp_path)
    data = _payload()

    # 未声明撤销：描述对象里不出现该键，旧包字节保持不变
    plain = build(
        _write(tmp_path, data), version="2026.12.07.1", min_app_version="0.1.0",
        changelog="无撤销", key_id="test-key", key_file=key,
        published_at="2026-12-07T00:00:00Z",
    )
    raw_plain = base64.b64decode(json.loads(plain["manifest"])["payload_b64"])
    assert b"revoked_sha256" not in raw_plain
    assert verify_manifest(plain["manifest"], public).revoked_sha256 == ()

    # 声明撤销：字段进入签名内，消费端能读到
    revoked = "b" * 64
    marked = build(
        _write(tmp_path, data), version="2026.12.07.1", min_app_version="0.1.0",
        changelog="撤销旧正文", key_id="test-key", key_file=key,
        published_at="2026-12-07T00:00:00Z", revoke_sha256=[revoked],
    )
    descriptor = verify_manifest(marked["manifest"], public)
    assert descriptor.revoked_sha256 == (revoked,)

    # 篡改撤销列表 → 验签失败（字段在签名内）
    envelope = json.loads(marked["manifest"])
    payload = json.loads(base64.b64decode(envelope["payload_b64"]))
    payload["revoked_sha256"] = ["c" * 64]
    envelope["payload_b64"] = base64.b64encode(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
    ).decode()
    with pytest.raises(Exception):
        verify_manifest(json.dumps(envelope).encode(), public)


def test_revocation_rejects_self_and_bad_digest(tmp_path: Path) -> None:
    key, _public = _key(tmp_path)
    data = _payload()
    presets = _write(tmp_path, data)

    result = build(
        presets, version="2026.12.07.1", min_app_version="0.1.0",
        changelog="自撤销", key_id="test-key", key_file=key,
        published_at="2026-12-07T00:00:00Z",
    )
    own = result["sha256"]
    with pytest.raises(ContractError) as exc:
        build(
            presets, version="2026.12.07.1", min_app_version="0.1.0",
            changelog="自撤销", key_id="test-key", key_file=key,
            published_at="2026-12-07T00:00:00Z", revoke_sha256=[own],
        )
    assert exc.value.kind == "revoked"

    with pytest.raises(ContractError) as bad:
        build(
            presets, version="2026.12.07.1", min_app_version="0.1.0",
            changelog="坏摘要", key_id="test-key", key_file=key,
            published_at="2026-12-07T00:00:00Z", revoke_sha256=["xyz"],
        )
    assert bad.value.kind == "revoked"


def test_revocation_deduplicates_and_normalizes(tmp_path: Path) -> None:
    """撤销列表按小写规范化并去重：同一摘要重复声明只落一条。"""

    key, public = _key(tmp_path)
    one = "d" * 64
    result = build(
        _write(tmp_path, _payload()), version="2026.12.07.1", min_app_version="0.1.0",
        changelog="重复撤销", key_id="test-key", key_file=key,
        published_at="2026-12-07T00:00:00Z", revoke_sha256=[one, one.upper()],
    )
    assert verify_manifest(result["manifest"], public).revoked_sha256 == (one,)


def test_build_cli_revoke_flag_is_repeatable(tmp_path: Path, capsys) -> None:
    """``--revoke-sha256`` 可重复；缺省时描述对象不写该键。"""

    key, public = _key(tmp_path)
    presets = _write(tmp_path, _payload())
    out = tmp_path / "manifest.json"

    code = build_main([
        "--presets", str(presets), "--version", "2026.12.07.1",
        "--changelog", "无撤销", "--key-id", "test-key", "--key-file", str(key),
        "--published-at", "2026-12-07T00:00:00Z", "--out", str(out),
    ])
    assert code == 0
    plain = verify_manifest(out.read_bytes(), public)
    assert plain.revoked_sha256 == ()
    assert b"revoked_sha256" not in base64.b64decode(
        json.loads(out.read_bytes())["payload_b64"]
    )
    assert json.loads(capsys.readouterr().out)["version"] == "2026.12.07.1"

    first, second = "a" * 64, "b" * 64
    code = build_main([
        "--presets", str(presets), "--version", "2026.12.07.2",
        "--changelog", "撤销两条", "--key-id", "test-key", "--key-file", str(key),
        "--published-at", "2026-12-07T00:00:00Z", "--out", str(out),
        "--revoke-sha256", first, "--revoke-sha256", second,
    ])
    assert code == 0
    assert verify_manifest(out.read_bytes(), public).revoked_sha256 == (first, second)
    assert json.loads(capsys.readouterr().out)["version"] == "2026.12.07.2"


def test_build_cli_rejects_bad_revoke_digest(tmp_path: Path, capsys) -> None:
    """非法摘要走 CLI 时以退出码 1 中止，并给出 revoked 类别。"""

    key, _public = _key(tmp_path)
    code = build_main([
        "--presets", str(_write(tmp_path, _payload())), "--version", "2026.12.07.1",
        "--changelog", "坏摘要", "--key-id", "test-key", "--key-file", str(key),
        "--revoke-sha256", "not-a-digest",
    ])
    assert code == 1
    assert "[ABORT] revoked" in capsys.readouterr().err


def test_publish_cli_revoke_end_to_end(tmp_path: Path) -> None:
    """``publish.py --revoke-sha256`` 落盘的清单与站点都带撤销列表。"""

    key, public = _key(tmp_path)
    revoked = "c" * 64
    storage, dist = tmp_path / "storage", tmp_path / "dist"

    code = publish_main([
        "--presets", str(_write(tmp_path, _payload())),
        "--storage", str(storage), "--site-out", str(dist),
        "--version", "2026.12.07.1", "--changelog", "撤销旧正文",
        "--key-id", "test-key", "--key-file", str(key),
        "--published-at", "2026-12-07T00:00:00Z", "--revoke-sha256", revoked,
    ])
    assert code == 0

    desc = verify_manifest((dist / "manifest.json").read_bytes(), public)
    assert desc.revoked_sha256 == (revoked,)
    body = (dist / "objects" / f"{desc.sha256}.json").read_bytes()
    assert digest(body) == desc.sha256
    assert json.loads((dist / "state.json").read_text(encoding="utf-8"))["active"]["version"] == "2026.12.07.1"


# ====================================================================
# 14. 结构化替代项
# ====================================================================
def test_replacement_candidates_validate() -> None:
    data = json.loads((ROOT / "presets" / "providers_presets.json").read_text(encoding="utf-8"))
    openai = next(
        item for item in data["deprecated_warnings"] if item["provider_id"] == "openai"
    )
    assert openai["replacement_candidates"], "随包公告应带结构化替代项"
    assert all(item["model"] for item in openai["replacement_candidates"])
    assert all(
        item["confidence"] in ("confirmed", "likely", "unknown")
        for item in openai["replacement_candidates"]
    )
    assert validate(data, today=_baseline_day(data)).ok


def test_replacement_candidates_reject_bad_confidence() -> None:
    data = json.loads((ROOT / "presets" / "providers_presets.json").read_text(encoding="utf-8"))
    openai = next(
        item for item in data["deprecated_warnings"] if item["provider_id"] == "openai"
    )
    openai["replacement_candidates"] = [{"model": "m-1", "confidence": "maybe"}]
    report = validate(data, today=_baseline_day(data))
    assert not report.ok
    assert any("confidence" in item.message for item in report.errors)

    openai["replacement_candidates"] = [{"confidence": "confirmed"}]
    report = validate(data, today=_baseline_day(data))
    assert not report.ok
    assert any("model" in item.message for item in report.errors)
