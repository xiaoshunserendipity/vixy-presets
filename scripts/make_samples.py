#!/usr/bin/env python3
"""生成两仓共享的验收样例（固定测试钥 + 固定时钟 + 已知摘要/签名）。

样例必须与客户端 ``core/providers/preset_contract.TEST_KEYS`` 的固定公钥一致：
测试种子 = ``sha256("vixy-presets-test-seed-a")``，Ed25519 签名确定性，
因此每次生成结果完全相同（可提交、可 diff）。

用法::

    python scripts/make_samples.py
"""

from __future__ import annotations

import base64
import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from presetlib.contract import (  # noqa: E402
    body_bytes,
    build_descriptor,
    digest,
    public_key_b64,
    sign_descriptor,
    verify_manifest,
)

SAMPLES = ROOT / "contract" / "samples"
#: 与客户端一致的固定种子标签（A 当前 / B 轮换）。
SEED_LABELS = {"a": "vixy-presets-test-seed-a", "b": "vixy-presets-test-seed-b"}
#: 客户端内置的测试公钥（用于断言两侧样例完全一致）。
CLIENT_EXPECTED = {
    "a": "ObTKX1/E3E4Kc2KEYvOOC+EPQEi0Gsdr+v6XK542FOU=",
    "b": "pmhb3381CTDo/t7NuuolomAbLWp8o1gQYYi4UWS2p4g=",
}


def _key(seed_bytes: bytes):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    return Ed25519PrivateKey.from_private_bytes(seed_bytes)


def _provider(models=("acme-1",)) -> dict:
    return {
        "id": "acme",
        "name": "Acme",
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


def main() -> int:
    SAMPLES.mkdir(parents=True, exist_ok=True)
    keys: dict[str, dict[str, str]] = {}
    private: dict[str, object] = {}
    for label, tag in SEED_LABELS.items():
        seed = hashlib.sha256(tag.encode("utf-8")).digest()
        key = _key(seed)
        private[label] = key
        public = public_key_b64(key)
        if public != CLIENT_EXPECTED[label]:  # 防止两仓样例漂移
            raise SystemExit(
                f"[ABORT] 测试公钥与客户端不一致：{label} {public} != {CLIENT_EXPECTED[label]}"
            )
        keys[label] = {
            "key_id": f"vixy-presets-test-{label}",
            "public_key_b64": public,
            "seed_b64": base64.b64encode(seed).decode("ascii"),
        }

    body_data = {
        "schema_version": "1.0",
        "version": "2026.12.07.1",
        "published_at": "2026-12-07T00:00:00Z",
        "verified_at": "2026-12-07",
        "deprecated_warnings": [
            {
                "provider_id": "acme",
                "vendor_id": "acme",
                "deprecated_items": ["acme-0"],
                "sunset_date": "2027-01-06",
                "replacement": "acme-1",
                "interface": "chat",
                "region": "global",
                "applicable_endpoints": ["https://api.acme.example/v1"],
                "source_url": "https://docs.acme.example/deprecations",
                "verified_at": "2026-12-07",
            }
        ],
        "providers": [_provider(("acme-0", "acme-1"))],
    }
    body = body_bytes(body_data)
    sha256 = digest(body)
    descriptor = build_descriptor(
        key_id=keys["a"]["key_id"],
        version="2026.12.07.1",
        schema_version="1.0",
        min_app_version="0.1.0",
        published_at="2026-12-07T00:00:00Z",
        sha256=sha256,
        changelog="共享验收样例",
    )
    manifest = sign_descriptor(descriptor, private["a"])
    verify_manifest(manifest, keys["a"]["public_key_b64"])

    target = SAMPLES / "valid"
    (target / "objects").mkdir(parents=True, exist_ok=True)
    (target / "objects" / f"{sha256}.json").write_bytes(body)
    (target / "manifest.json").write_bytes(manifest)

    expected = {
        "contract": "1",
        "clock": "2026-12-07T12:00:00Z",
        "version": "2026.12.07.1",
        "sha256": sha256,
        "published_at": "2026-12-07T00:00:00Z",
        "key_id": keys["a"]["key_id"],
        "signature_b64": json.loads(manifest)["signature"],
        "cases": [
            "valid_package",
            "missing_key",
            "bad_signature",
            "same_version_different_digest",
            "older_version",
            "incompatible_schema",
            "empty_list_withdrawal",
            "voice_preset_alias",
            "third_party_same_model",
            "expiry_day_before_on_after",
            "two_months_month_end",
        ],
    }
    (SAMPLES / "test_keys.json").write_bytes(
        (json.dumps(keys, ensure_ascii=False, indent=1) + "\n").encode("utf-8")
    )
    (SAMPLES / "expected.json").write_bytes(
        (json.dumps(expected, ensure_ascii=False, indent=1) + "\n").encode("utf-8")
    )
    print(json.dumps({
        "samples": str(SAMPLES),
        "sha256": sha256,
        "signature": expected["signature_b64"][:24] + "…",
        "keys": list(keys),
    }, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
