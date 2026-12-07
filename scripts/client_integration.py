#!/usr/bin/env python3
"""客户端业务联调：用**同一份候选产物**在临时目录跑完整链路。

流程（对应 ``vixy_presets.md`` §4）：

1. 从基线复制一份候选，给指定预设追加唯一模型 ID，按正式密钥签名；
2. 起本机 HTTP 服务（默认 127.0.0.1:18999）分发「正文 + 清单」；
3. 在临时目录启动栖狐客户端（隔离 ``VIXY_CONFIG`` / ``VIXY_DATA_DIR``）；
4. 检查：同步安装 → 预设 API 出现唯一候选 → 端点不可达时回退到远程推荐
   （``source=remote_preset``）→ 已保存方案的主机/凭据引用不变 → 撤项包生效 →
   恢复内置后候选消失且暂停 → 重启仍暂停；
5. 独立覆盖：正式模式（非回环地址）拒收未签名包。

用法::

    python scripts/client_integration.py --client-root "F:/栖狐 · Vixy" \\
        --key-id vixy-presets-2026a --key-file "F:/vixy-secrets/preset_signing_key.txt"
"""

from __future__ import annotations

import argparse
import functools
import http.server
import json
import os
import shutil
import sys
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from build_manifest import build  # noqa: E402
from presetlib.contract import ContractError  # noqa: E402
from presetlib.state import Slot  # noqa: E402

CANDIDATE = "vixy-probe-20261207"


class _Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args: Any) -> None:  # noqa: D102
        return


def _serve(directory: Path, port: int) -> http.server.ThreadingHTTPServer:
    handler = functools.partial(_Quiet, directory=str(directory))
    server = http.server.ThreadingHTTPServer(("127.0.0.1", port), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def _candidate_baseline(source: Path, target: Path, *, version: str, model: str) -> None:
    data = json.loads(source.read_text(encoding="utf-8"))
    for provider in data.get("providers") or []:
        if provider.get("id") == "deepseek":
            models = provider.setdefault("default_models", [])
            if not any(str(item.get("id")) == model for item in models):
                models.insert(0, {"id": model, "label": "联调候选", "capabilities": ["chat"]})
    data["version"] = version
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")


def _check(label: str, condition: bool, detail: Any = "") -> None:
    if not condition:
        raise AssertionError(f"{label}：{detail}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="客户端业务联调")
    parser.add_argument("--client-root", default="F:/栖狐 · Vixy")
    parser.add_argument("--key-id", required=True)
    parser.add_argument("--key-file", required=True)
    parser.add_argument("--port", type=int, default=18999)
    parser.add_argument("--version", default="")
    args = parser.parse_args(argv)

    client_root = Path(args.client_root).resolve()
    if not (client_root / "core" / "app.py").is_file():
        print(f"[ABORT] 客户端目录不正确：{client_root}", file=sys.stderr)
        return 2

    workdir = Path(tempfile.mkdtemp(prefix="vixy-integration-"))
    site = workdir / "site"
    site.mkdir(parents=True)
    version = args.version or datetime.now(timezone.utc).strftime("%Y.%m.%d") + ".9"
    baseline = workdir / "candidate.json"
    _candidate_baseline(
        ROOT / "presets" / "providers_presets.json", baseline, version=version, model=CANDIDATE
    )

    try:
        release = build(
            baseline,
            version=version,
            min_app_version="0.1.0",
            changelog="联调候选包",
            key_id=args.key_id,
            key_file=Path(args.key_file),
        )
    except ContractError as exc:
        print(f"[ABORT] 构建失败 {exc.kind}: {exc.message}", file=sys.stderr)
        return 1

    (site / "objects").mkdir()
    (site / "objects" / f"{release['sha256']}.json").write_bytes(release["body"])
    (site / "manifest.json").write_bytes(release["manifest"])

    server = _serve(site, args.port)
    manifest_url = f"http://127.0.0.1:{args.port}/manifest.json"
    config_path = workdir / "config.json"
    data_dir = workdir / "data"
    config_path.write_text(json.dumps({
        "presets_sync": {"auto_check": False, "manifest_url": manifest_url, "timeout_sec": 4},
    }), encoding="utf-8")

    os.environ["VIXY_CONFIG"] = str(config_path)
    os.environ["VIXY_DATA_DIR"] = str(data_dir)
    os.environ["VIXY_PRESETS_ALLOW_UNSIGNED"] = "0"
    sys.path.insert(0, str(client_root))

    import core.app as core_app  # noqa: PLC0415
    from fastapi.testclient import TestClient  # noqa: PLC0415

    report: dict[str, Any] = {
        "client_root": str(client_root),
        "manifest_url": manifest_url,
        "version": version,
        "sha256": release["sha256"],
        "key_id": args.key_id,
        "steps": [],
    }

    def step(name: str, detail: Any = "") -> None:
        report["steps"].append({"step": name, "ok": True, "detail": detail})

    try:
        with TestClient(core_app.create_app()) as client:
            ctx = client.app.state.ctx
            auth = {"X-Vixy-Control": ctx.control.token}

            saved_before = client.get("/api/providers/profiles").json()["llm"]
            target = saved_before["profiles"][0]
            step("读取已保存方案", f"{target['id']} · {target['base_url']}")

            synced = client.post(
                "/api/providers/presets/sync", json={"force": True}, headers=auth
            ).json()
            _check("同步安装", synced["result"] == "updated", synced)
            _check("活动层", synced["status"]["active_layer"] == "remote", synced["status"])
            _check("版本", synced["status"]["active_version"] == version, synced["status"])
            step("同步安装", f"{synced['result']} → {version}")

            presets = client.get("/api/providers/presets").json()
            deepseek = next(
                item for item in presets["llm"] if item.get("preset_id") == "deepseek"
            )
            _check("候选出现在预设 API", CANDIDATE in deepseek["suggested_models"], deepseek)
            _check("预设标出远程层", deepseek.get("preset_layer") == "remote", deepseek)
            step("预设 API 可见候选", CANDIDATE)

            models = client.post(
                "/api/llm/models",
                json={
                    "kind": "llm",
                    "draft": {
                        "preset_id": "deepseek",
                        "driver": "openai_compat",
                        "base_url": "http://127.0.0.1:9/v1",
                        "model": "",
                    },
                },
                headers=auth,
            ).json()
            _check("探测失败回退远程推荐", models["source"] == "remote_preset", models)
            _check("回退含唯一候选", CANDIDATE in models["suggested_models"], models)
            step("探测失败回退", models["source"])

            saved_after = client.get("/api/providers/profiles").json()["llm"]
            _check(
                "已有配置未被改写",
                saved_after["profiles"][0]["base_url"] == target["base_url"]
                and saved_after["profiles"][0]["credential_ref"] == target["credential_ref"],
                saved_after["profiles"][0],
            )
            step("已有配置主机/凭据引用不变")

            # 撤项：新版本里删掉候选
            withdrawn = workdir / "withdrawn.json"
            _candidate_baseline(
                ROOT / "presets" / "providers_presets.json",
                withdrawn,
                version=version,
                model="placeholder-not-used",
            )
            data = json.loads(withdrawn.read_text(encoding="utf-8"))
            for provider in data["providers"]:
                if provider.get("id") == "deepseek":
                    provider["default_models"] = [
                        item for item in provider["default_models"]
                        if item.get("id") != "placeholder-not-used"
                    ]
            withdrawn.write_text(
                json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8"
            )
            release2 = build(
                withdrawn,
                version=version.rsplit(".", 1)[0] + ".10",
                min_app_version="0.1.0",
                changelog="撤项包",
                key_id=args.key_id,
                key_file=Path(args.key_file),
            )
            (site / "objects" / f"{release2['sha256']}.json").write_bytes(release2["body"])
            (site / "manifest.json").write_bytes(release2["manifest"])

            synced2 = client.post(
                "/api/providers/presets/sync", json={"force": True}, headers=auth
            ).json()
            _check("撤项包安装", synced2["result"] == "updated", synced2)
            presets2 = client.get("/api/providers/presets").json()
            deepseek2 = next(
                item for item in presets2["llm"] if item.get("preset_id") == "deepseek"
            )
            _check("候选已撤下", CANDIDATE not in deepseek2["suggested_models"], deepseek2)
            step("撤项生效", synced2["status"]["active_version"])

            reset = client.post("/api/providers/presets/reset", headers=auth).json()
            _check("恢复内置", reset["status"]["active_layer"] == "bundled", reset)
            _check("恢复后暂停", reset["status"]["paused"] is True, reset)
            step("恢复内置并暂停")

        with TestClient(core_app.create_app()) as client2:
            status = client2.get("/api/providers/presets/status").json()
            _check("重启仍随包", status["active_layer"] == "bundled", status)
            _check("重启仍暂停", status["paused"] is True, status)
            step("重启保持暂停")

        # 正式模式拒收未签名包：直接对非回环地址验签
        from core.providers.preset_contract import PresetContractError, TrustStore, verify_manifest

        descriptor = json.loads(
            __import__("base64").b64decode(
                json.loads(release["manifest"].decode("utf-8"))["payload_b64"]
            )
        )
        unsigned = json.dumps(descriptor).encode("utf-8")
        try:
            verify_manifest(
                unsigned,
                trust=TrustStore(allow_test_keys=False),
                app_version="v0.1.0",
                source_url="https://presets.example.com/manifest.json",
            )
        except PresetContractError as exc:
            report["unsigned_rejected"] = exc.kind
            step("正式模式拒收未签名包", exc.kind)
        else:  # pragma: no cover
            raise AssertionError("正式模式竟然接受了未签名包")
    except AssertionError as exc:
        report["failed"] = str(exc)
        print(json.dumps(report, ensure_ascii=False, indent=1))
        print(f"[FAIL] {exc}", file=sys.stderr)
        return 1
    finally:
        server.shutdown()
        server.server_close()
        shutil.rmtree(workdir, ignore_errors=True)

    print(json.dumps(report, ensure_ascii=False, indent=1))
    print(f"[OK] 客户端业务联调通过（{len(report['steps'])} 步）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
