#!/usr/bin/env python3
"""巡检：过期仍在推荐、临期提醒、目录差异线索与补丁建议。

* ``--offline`` 完全离线（CI 默认）；``--date`` 注入判定日期；
* 过期仍在推荐 → **补丁建议**（阻断发布，需维护者核实后提交）；
* 距到期 1–14 天 / 15–30 天分别提醒；
* 可选 ``--compare modelsdev|openrouter``：只产出**复核线索**，绝不直接写停服公告；
* 输出 JSON 报告；``--apply`` 时才把「已到期模型」从推荐里移除，并附出处/范围/核验时间。

退出码：0 = 无变化；1 = 校验失败；3 = 存在待处理补丁或提醒。

用法::

    python scripts/patrol_check.py --offline --date 2026-12-20 --json reports/patrol.json
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.request
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Mapping

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from presetlib.contract import iso, parse_time  # noqa: E402
from validate_presets import validate  # noqa: E402

MODELS_DEV_URL = "https://models.dev/api.json"
OPENROUTER_URL = "https://openrouter.ai/api/v1/models"
MAX_FETCH_BYTES = 8 * 1024 * 1024


def _fetch_json(url: str, timeout: float = 20.0) -> Any:
    request = urllib.request.Request(url, headers={"User-Agent": "vixy-presets-patrol/1"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
            raw = response.read(MAX_FETCH_BYTES)
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return {"error": f"{type(exc).__name__}: {exc}"}
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        return {"error": f"JSON 解析失败：{exc}"}


def _catalog_ids(source: str, payload: Any) -> set[str]:
    """把外部目录收敛成模型 ID 集合（只用于「是否存在」比对）。"""

    ids: set[str] = set()
    if not isinstance(payload, dict) or payload.get("error"):
        return ids
    if source == "modelsdev":
        # models.dev: {provider: {models: {id: {...}}}}
        for provider in payload.values():
            if not isinstance(provider, dict):
                continue
            models = provider.get("models")
            if isinstance(models, dict):
                ids.update(str(key).split("/")[-1] for key in models)
            elif isinstance(models, list):
                for item in models:
                    if isinstance(item, dict) and item.get("id"):
                        ids.add(str(item["id"]).split("/")[-1])
    else:
        for item in payload.get("data") or []:
            if isinstance(item, dict) and item.get("id"):
                ids.add(str(item["id"]).split("/")[-1])
    return ids


def _announcement_index(data: Mapping[str, Any]) -> dict[tuple[str, str], dict[str, Any]]:
    index: dict[tuple[str, str], dict[str, Any]] = {}
    for warning in data.get("deprecated_warnings") or []:
        if not isinstance(warning, dict):
            continue
        provider_id = str(warning.get("provider_id") or "")
        for model in warning.get("deprecated_items") or []:
            index[(provider_id, str(model))] = warning
    return index


def scan(
    data: Mapping[str, Any],
    *,
    day: date,
    compare: str = "",
    timeout: float = 20.0,
) -> dict[str, Any]:
    report = validate(data, today=day)
    scanned_at = iso(datetime.now(timezone.utc))
    index = _announcement_index(data)

    expired_in_recommendations: list[dict[str, Any]] = []
    d14: list[dict[str, Any]] = []
    d30: list[dict[str, Any]] = []
    for provider in data.get("providers") or []:
        if not isinstance(provider, dict):
            continue
        pid = str(provider.get("id") or "")
        for model in provider.get("default_models") or []:
            mid = str((model or {}).get("id") or "")
            warning = index.get((pid, mid))
            if not warning:
                continue
            moment = parse_time(warning.get("sunset_date"))
            if moment is None:
                text = str(warning.get("sunset_date") or "")[:10]
                try:
                    moment = datetime(
                        *map(int, text.split("-")), tzinfo=timezone.utc
                    )
                except (TypeError, ValueError):
                    continue
            days = (moment.date() - day).days
            entry = {
                "provider_id": pid,
                "model": mid,
                "sunset_date": moment.date().isoformat(),
                "days": days,
                "replacement": str(warning.get("replacement") or ""),
                "source_url": str(warning.get("source_url") or ""),
                "verified_at": str(warning.get("verified_at") or ""),
                "interface": str(warning.get("interface") or ""),
            }
            if days <= 0:
                expired_in_recommendations.append(entry)
            elif days <= 14:
                d14.append(entry)
            elif days <= 30:
                d30.append(entry)

    patch_required = bool(expired_in_recommendations) or bool(report.errors)
    result: dict[str, Any] = {
        "scanned_at": scanned_at,
        "date": day.isoformat(),
        "ok": report.ok,
        "errors": [item.to_dict() for item in report.errors],
        "warnings": [item.to_dict() for item in report.warnings],
        "expired_in_recommendations": expired_in_recommendations,
        "expiring_1_14": d14,
        "expiring_15_30": d30,
        "patch_required": patch_required,
        "stats": report.stats,
    }

    if compare and not expired_in_recommendations:
        url = MODELS_DEV_URL if compare == "modelsdev" else OPENROUTER_URL
        payload = _fetch_json(url, timeout=timeout)
        ids = _catalog_ids(compare, payload)
        missing: list[dict[str, str]] = []
        if ids:
            for provider in data.get("providers") or []:
                if not isinstance(provider, dict):
                    continue
                pid = str(provider.get("id") or "")
                for model in provider.get("default_models") or []:
                    mid = str((model or {}).get("id") or "")
                    if mid and mid not in ids:
                        missing.append({"provider_id": pid, "model": mid})
        result["catalog_diff"] = {
            "source": compare,
            "available": bool(ids),
            "error": (payload or {}).get("error") if isinstance(payload, dict) else None,
            "not_found": missing[:50],
            "note": "目录缺失仅为复核线索，写入停服公告必须有适用官方依据",
        }

    return result


def apply_removals(data: dict[str, Any], report: Mapping[str, Any]) -> dict[str, Any]:
    """把已到期模型从推荐里移除；返回变更清单（附出处/范围/核验时间）。"""

    changes: list[dict[str, Any]] = []
    victims = {
        (item["provider_id"], item["model"]): item
        for item in report.get("expired_in_recommendations") or []
    }
    for provider in data.get("providers") or []:
        if not isinstance(provider, dict):
            continue
        pid = str(provider.get("id") or "")
        kept: list[Any] = []
        for model in provider.get("default_models") or []:
            mid = str((model or {}).get("id") or "")
            if (pid, mid) in victims:
                meta = victims[(pid, mid)]
                changes.append({
                    "provider_id": pid,
                    "model": mid,
                    "reason": f"停服日 {meta['sunset_date']} 已过",
                    "source_url": meta.get("source_url", ""),
                    "verified_at": meta.get("verified_at", ""),
                    "replacement": meta.get("replacement", ""),
                })
                continue
            kept.append(model)
        provider["default_models"] = kept
    return {"changes": changes}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="预设巡检")
    parser.add_argument("--presets", default=str(ROOT / "presets" / "providers_presets.json"))
    parser.add_argument("--date", default="", help="判定日期 YYYY-MM-DD（默认今天 UTC）")
    parser.add_argument("--offline", action="store_true", help="不访问任何外部目录")
    parser.add_argument("--compare", choices=("modelsdev", "openrouter"), default="")
    parser.add_argument("--timeout", type=float, default=20.0)
    parser.add_argument("--json", default="", help="报告输出路径")
    parser.add_argument("--apply", action="store_true", help="把已到期模型移出推荐并写回基线")
    args = parser.parse_args(argv)

    path = Path(args.presets)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"[ABORT] 无法读取 {path}：{exc}", file=sys.stderr)
        return 1
    if not isinstance(data, dict):
        print("[ABORT] 基线根节点必须是对象", file=sys.stderr)
        return 1

    day = datetime.now(timezone.utc).date()
    if args.date:
        try:
            day = date.fromisoformat(args.date)
        except ValueError:
            print("--date 必须是 YYYY-MM-DD", file=sys.stderr)
            return 2

    compare = "" if args.offline else args.compare
    report = scan(data, day=day, compare=compare, timeout=args.timeout)

    if args.apply and report["expired_in_recommendations"]:
        applied = apply_removals(data, report)
        report["applied"] = applied
        path.write_bytes(
            (json.dumps(data, ensure_ascii=False, indent=1) + "\n").encode("utf-8")
        )
        report["patch_required"] = False

    if args.json:
        target = Path(args.json)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(
            (json.dumps(report, ensure_ascii=False, indent=1) + "\n").encode("utf-8")
        )

    print(json.dumps({
        "date": report["date"],
        "ok": report["ok"],
        "expired_in_recommendations": len(report["expired_in_recommendations"]),
        "expiring_1_14": len(report["expiring_1_14"]),
        "expiring_15_30": len(report["expiring_15_30"]),
        "errors": len(report["errors"]),
        "warnings": len(report["warnings"]),
        "patch_required": report["patch_required"],
        "applied": len((report.get("applied") or {}).get("changes") or []),
        "catalog_diff": (report.get("catalog_diff") or {}).get("not_found", [])[:5],
    }, ensure_ascii=False, indent=1))

    if not report["ok"] and not report["patch_required"]:
        return 1
    if report["patch_required"]:
        return 3
    if report["expiring_1_14"] or report["expiring_15_30"]:
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
