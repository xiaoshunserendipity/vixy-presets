#!/usr/bin/env python3
"""预设基线校验器（发布侧）。

与客户端 ``core/providers/preset_schema.py`` 共用同一份结构规则，另加**发布侧**
检查：

* 已到期（含停服日当天）的模型不得仍出现在推荐清单里 —— 发布阻断；
* 公告必须「范围 + 证据」齐全：补了范围却没有官方出处/核验时间 → 错误；
  完全没有证据 → 警告（该条不会生成面向用户的确定性提醒）；
* 协议 / 驱动组合必须在 ``contract/protocol_drivers.json`` 的允许表内，
  防止拼错驱动导致客户端无法调用；
* GSVI / GPT-SoVITS 不得允许 ``auto`` 语种透传。

用法::

    python scripts/validate_presets.py presets/providers_presets.json
    python scripts/validate_presets.py presets/providers_presets.json --date 2026-12-20
    python scripts/validate_presets.py presets/providers_presets.json --strict-evidence --json
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from presetlib.contract import SCHEMA_VERSIONS, parse_time, parse_version  # noqa: E402

SUPPORT_TIERS = ("builtin", "catalog")
CATEGORIES = ("llm", "tts", "stt", "gateway_cloud", "local")
AUTH_TYPES = (
    "bearer", "token", "raw_key", "bearer_semicolon", "x-api-key", "api_key_header",
    "tc3_hmac_sha256", "hmac_sha256_signature", "aws_sigv4", "oauth2_bearer",
    "custom_headers", "none",
)
INTERFACES = ("chat", "tts", "stt", "realtime", "image", "embedding", "video", "rerank")
PATH_OPTIONAL_PROTOCOLS = ("edge_tts",)
LANGUAGE_AUTO_FORBIDDEN = ("gsvi", "gptsovits_v1", "gptsovits_v2")
SCOPE_KEYS = ("vendor_id", "interface", "region", "applicable_endpoints", "preset_aliases")
TOP_KEYS = ("schema_version", "verified_at", "providers", "deprecated_warnings")

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


@dataclass
class Issue:
    level: str          # error / warning
    code: str
    message: str
    where: str = ""

    def to_dict(self) -> dict[str, str]:
        return {"level": self.level, "code": self.code, "where": self.where, "message": self.message}


@dataclass
class Report:
    issues: list[Issue] = field(default_factory=list)
    stats: dict[str, Any] = field(default_factory=dict)

    def error(self, code: str, message: str, where: str = "") -> None:
        self.issues.append(Issue("error", code, message, where))

    def warn(self, code: str, message: str, where: str = "") -> None:
        self.issues.append(Issue("warning", code, message, where))

    @property
    def errors(self) -> list[Issue]:
        return [item for item in self.issues if item.level == "error"]

    @property
    def warnings(self) -> list[Issue]:
        return [item for item in self.issues if item.level == "warning"]

    @property
    def ok(self) -> bool:
        return not self.errors

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "errors": [item.to_dict() for item in self.errors],
            "warnings": [item.to_dict() for item in self.warnings],
            "stats": self.stats,
        }


# ====================================================================
# 基础工具
# ====================================================================
def _load_protocol_drivers(path: Path | None = None) -> dict[str, list[str]]:
    target = path or (ROOT / "contract" / "protocol_drivers.json")
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    return {str(key): [str(item) for item in (value or [])] for key, value in raw.items()}


def _is_ascii(text: str) -> bool:
    return all(ord(char) < 128 for char in text)


def _url_ok(value: str, *, schemes: Iterable[str] = ("http", "https", "ws", "wss")) -> bool:
    try:
        parsed = urlsplit(value)
    except ValueError:
        return False
    return parsed.scheme in set(schemes) and bool(parsed.hostname)


def _sunset(value: Any) -> tuple[date | None, datetime | None]:
    """返回 (日期, 时刻)。纯日期按 UTC 当日零点；带时区时间戳按其时刻。"""

    stamp = parse_time(value)
    if stamp is not None:
        return stamp.date(), stamp
    text = str(value or "").strip()
    if _DATE_RE.match(text):
        try:
            moment = date.fromisoformat(text)
        except ValueError:
            return None, None
        return moment, datetime(moment.year, moment.month, moment.day, tzinfo=timezone.utc)
    return None, None


# ====================================================================
# 校验主体
# ====================================================================
#: 结构化替代项的置信状态（与客户端 §11 同一枚举）。
REPLACEMENT_CONFIDENCE = ("confirmed", "likely", "unknown")


def _check_replacement_candidates(warning, where, report) -> None:
    """结构化替代项：可选；给出时必须能支撑一次迁移（模型必填、置信枚举）。"""

    items = warning.get("replacement_candidates")
    if items is None:
        return
    if not isinstance(items, list) or not items:
        report.error("announcement", "replacement_candidates 必须是非空数组或省略", where)
        return
    for index, item in enumerate(items):
        spot = f"{where}.replacement_candidates[{index}]"
        if not isinstance(item, dict):
            report.error("announcement", "替代项必须是对象", spot)
            continue
        if not str(item.get("model") or "").strip():
            report.error("announcement", "替代项缺少 model", spot)
        confidence = str(item.get("confidence") or "unknown")
        if confidence not in REPLACEMENT_CONFIDENCE:
            report.error(
                "announcement",
                f"confidence 只能是 {'/'.join(REPLACEMENT_CONFIDENCE)}：{confidence!r}",
                spot,
            )
        params = item.get("params")
        if params is not None and not isinstance(params, dict):
            report.error("announcement", "params 必须是对象或省略", spot)
        source_url = str(item.get("source_url") or "").strip()
        if source_url and not _url_ok(source_url):
            report.error("announcement", f"source_url 非法：{source_url!r}", spot)


def validate(
    data: Any,
    *,
    today: date | None = None,
    strict_evidence: bool = False,
    protocol_drivers: Mapping[str, list[str]] | None = None,
) -> Report:
    report = Report()
    day = today or datetime.now(timezone.utc).date()
    allowed = dict(protocol_drivers) if protocol_drivers is not None else _load_protocol_drivers()

    if not isinstance(data, Mapping):
        report.error("shape", "顶层必须是 JSON 对象")
        return report
    for key in TOP_KEYS:
        if key not in data:
            report.error("shape", f"缺少顶层键 {key}")

    schema_version = str(data.get("schema_version") or "").strip()
    if schema_version not in SCHEMA_VERSIONS:
        report.error("schema", f"schema_version 不受支持：{schema_version!r}")

    version = str(data.get("version") or "").strip()
    if not version:
        report.warn("version", "缺少发行版本 version（YYYY.MM.DD.N），发布脚本会拒绝")
    elif parse_version(version) is None:
        report.error("version", f"version 必须是 YYYY.MM.DD.N 且日期合法：{version!r}")

    if "published_at" in data and parse_time(data.get("published_at")) is None:
        report.error("published_at", "published_at 必须是带时区的 ISO 时间戳")

    verified_at = str(data.get("verified_at") or "").strip()
    verified_date: date | None = None
    if _DATE_RE.match(verified_at):
        try:
            verified_date = date.fromisoformat(verified_at)
        except ValueError:
            verified_date = None
    if verified_date is None:
        report.error("verified_at", f"verified_at 不是合法 ISO 日期：{verified_at!r}")
    elif verified_date > day:
        report.error("verified_at", f"verified_at（{verified_at}）晚于校验日期 {day}")

    providers = data.get("providers")
    warnings = data.get("deprecated_warnings")
    if not isinstance(providers, list):
        report.error("shape", "providers 必须是数组")
        providers = []
    if not isinstance(warnings, list):
        report.error("shape", "deprecated_warnings 必须是数组")
        warnings = []

    seen: dict[str, int] = {}
    model_total = 0
    for index, provider in enumerate(providers):
        if not isinstance(provider, Mapping):
            report.error("provider", f"providers[{index}] 必须是对象")
            continue
        pid = str(provider.get("id") or "").strip()
        where = f"providers[{index}]({pid or '?'})"
        if not pid:
            report.error("provider", "id 不能为空", where)
        elif pid in seen:
            report.error("duplicate", f"id 重复（首次出现在 providers[{seen[pid]}]）", where)
        else:
            seen[pid] = index

        if not str(provider.get("name") or "").strip():
            report.error("provider", "name 不能为空", where)
        category = str(provider.get("category") or "")
        if category not in CATEGORIES:
            report.error("category", f"category 非法：{category!r}", where)
        tier = str(provider.get("support_tier") or "")
        if tier not in SUPPORT_TIERS:
            report.error("tier", f"support_tier 非法：{tier!r}", where)

        base_url = str(provider.get("base_url") or "").strip()
        if not base_url:
            report.error("base_url", "base_url 不能为空", where)
        elif not _url_ok(base_url):
            report.error("base_url", f"base_url 协议或主机非法：{base_url}", where)

        protocol = str(provider.get("protocol") or "").strip()
        if not protocol:
            report.error("protocol", "protocol 不能为空", where)
        driver = str(provider.get("driver") or "").strip()
        if tier == "builtin":
            if not driver:
                report.error("driver", "builtin 预设必须有 driver", where)
            elif protocol in allowed:
                if driver not in allowed[protocol]:
                    report.error(
                        "driver",
                        f"驱动 {driver!r} 未登记在协议 {protocol} 的允许表内",
                        where,
                    )
            elif protocol not in allowed:
                report.error(
                    "protocol", f"协议 {protocol!r} 未在 contract/protocol_drivers.json 登记", where
                )
        elif driver and protocol in allowed and driver not in allowed[protocol]:
            report.error("driver", f"驱动 {driver!r} 与协议 {protocol} 不匹配", where)

        path = provider.get("endpoint_path")
        if path is None:
            if protocol not in PATH_OPTIONAL_PROTOCOLS:
                report.error("endpoint_path", f"协议 {protocol} 必须给 endpoint_path", where)
        elif not str(path).strip():
            report.error("endpoint_path", "endpoint_path 不能是空字符串", where)
        elif not str(path).startswith("/"):
            report.error("endpoint_path", f"endpoint_path 必须以 / 开头：{path}", where)

        auth = provider.get("auth")
        if not isinstance(auth, Mapping):
            report.error("auth", "auth 必须是对象", where)
        else:
            if str(auth.get("type") or "") not in AUTH_TYPES:
                report.error("auth", f"auth.type 非法：{auth.get('type')!r}", where)
            required = auth.get("required_fields")
            optional = auth.get("optional_fields")
            if not isinstance(required, list) or not isinstance(optional, list):
                report.error("auth", "required_fields / optional_fields 必须是数组", where)
            else:
                overlap = set(map(str, required)) & set(map(str, optional))
                if overlap:
                    report.error("auth", f"字段不能同时必填与可选：{sorted(overlap)}", where)
            headers = auth.get("extra_headers")
            if headers is not None:
                if not isinstance(headers, Mapping):
                    report.error("auth", "extra_headers 必须是对象", where)
                else:
                    for name, value in headers.items():
                        text = "" if value is None else str(value)
                        if not _is_ascii(str(name)) or not _is_ascii(text):
                            report.error("headers", f"请求头含非 ASCII：{name}", where)
                        elif "<" in str(name) + text or ">" in str(name) + text:
                            report.error("headers", f"请求头含占位符：{name}={text}", where)
                        elif not str(name).strip() or not text.strip():
                            report.error("headers", f"请求头键值不得为空：{name!r}", where)

        models = provider.get("default_models")
        if not isinstance(models, list):
            report.error("models", "default_models 必须是数组", where)
            models = []
        model_ids: set[str] = set()
        for m_index, model in enumerate(models):
            if not isinstance(model, Mapping):
                report.error("models", f"default_models[{m_index}] 必须是对象", where)
                continue
            mid = str(model.get("id") or "").strip()
            if not mid:
                report.error("models", f"default_models[{m_index}].id 不能为空", where)
                continue
            if mid in model_ids:
                report.error("duplicate", f"模型 ID 重复：{mid}", where)
            model_ids.add(mid)
            model_total += 1
        if tier == "builtin" and not models:
            report.warn("models", "builtin 预设没有任何推荐模型（等于撤下该厂商）", where)

        options = provider.get("tts_options")
        if protocol in LANGUAGE_AUTO_FORBIDDEN:
            if not isinstance(options, Mapping) or options.get("language_auto_allowed") is not False:
                report.error(
                    "language",
                    f"{protocol} 必须声明 tts_options.language_auto_allowed=false（服务端不接受 auto）",
                    where,
                )
        elif options is not None and not isinstance(options, Mapping):
            report.error("tts_options", "tts_options 必须是对象或 null", where)

        if "vendor_id" in provider and not str(provider.get("vendor_id") or "").strip():
            report.error("vendor", "vendor_id 不能是空字符串", where)
        if "interface" in provider and str(provider.get("interface") or "") not in INTERFACES:
            report.error("interface", f"interface 非法：{provider.get('interface')!r}", where)

        sunset_date = str(provider.get("sunset_date") or "").strip()
        if sunset_date:
            parsed_date, _moment = _sunset(sunset_date)
            if parsed_date is None:
                report.error("sunset", f"sunset_date 非法：{sunset_date}", where)
            if not str(provider.get("sunset_replacement") or "").strip():
                report.error("sunset", "声明 sunset_date 时必须给 sunset_replacement", where)

    # ---- 公告 ----
    expired_models: dict[str, set[str]] = {}
    soon: list[dict[str, Any]] = []
    for index, warning in enumerate(warnings):
        if not isinstance(warning, Mapping):
            report.error("announcement", f"deprecated_warnings[{index}] 必须是对象")
            continue
        provider_id = str(warning.get("provider_id") or "").strip()
        where = f"deprecated_warnings[{index}]({provider_id or '?'})"
        if not provider_id:
            report.error("announcement", "provider_id 不能为空", where)
        items = warning.get("deprecated_items")
        if not isinstance(items, list) or not items:
            report.error("announcement", "deprecated_items 必须是非空数组", where)
            items = []
        elif any(not str(item or "").strip() for item in items):
            report.error("announcement", "deprecated_items 含空模型 ID", where)

        status = str(warning.get("evidence_status") or "").strip()
        if status not in ("", "unverified"):
            report.error(
                "announcement", f"evidence_status 只能是 unverified 或省略：{status!r}", where
            )
        if status == "unverified":
            # 资料备注：不得声明停服日；必须写 note。不计入到期/临期分桶，
            # 因此不会生成确定性公告、不会触发推荐撤下或巡检补丁。
            if str(warning.get("sunset_date") or "").strip():
                report.error(
                    "announcement",
                    "evidence_status=unverified 时不得声明 sunset_date"
                    "（未核实信息不能作为确定性停服事实）",
                    where,
                )
            if not str(warning.get("note") or "").strip():
                report.error(
                    "announcement", "evidence_status=unverified 时必须写 note 说明资料性质", where
                )
            report.warn(
                "announcement",
                "该条为未核实资料备注，不作为确定性公告、不参与推荐过滤与巡检补丁",
                where,
            )
            continue

        sunset_day, sunset_at = _sunset(warning.get("sunset_date"))
        if sunset_at is None:
            report.error("announcement", f"sunset_date 非法：{warning.get('sunset_date')!r}", where)
        else:
            delta = (sunset_at.date() - day).days
            if delta <= 0:
                expired_models.setdefault(provider_id, set()).update(
                    str(item) for item in items
                )
            elif delta <= 30:
                soon.append({
                    "provider_id": provider_id,
                    "days": delta,
                    "sunset_date": sunset_day.isoformat() if sunset_day else "",
                    "models": [str(item) for item in items],
                })

        if not str(warning.get("replacement") or "").strip() and not warning.get(
            "replacement_candidates"
        ):
            report.warn("announcement", "缺少替代项 replacement", where)
        _check_replacement_candidates(warning, where, report)
        mode = str(warning.get("replacement_mode") or "").strip()
        if mode and mode not in ("direct", "migration"):
            report.error("announcement", f"replacement_mode 只能是 direct/migration：{mode!r}", where)
        if str(warning.get("replacement_endpoint") or "").strip() and mode != "migration":
            report.error(
                "announcement", "给出 replacement_endpoint 时必须标 replacement_mode=migration", where
            )

        has_scope = any(key in warning for key in SCOPE_KEYS)
        interface = warning.get("interface")
        if interface is not None and str(interface) not in INTERFACES:
            report.error("announcement", f"interface 非法：{interface!r}", where)
        endpoints = warning.get("applicable_endpoints")
        if endpoints is not None:
            if not isinstance(endpoints, list) or not endpoints:
                report.error("announcement", "applicable_endpoints 必须是非空数组", where)
            else:
                for endpoint in endpoints:
                    if not _url_ok(str(endpoint or "")):
                        report.error("announcement", f"适用端点非法：{endpoint!r}", where)
        aliases = warning.get("preset_aliases")
        if aliases is not None and (
            not isinstance(aliases, list)
            or any(not str(item or "").strip() for item in aliases)
        ):
            report.error("announcement", "preset_aliases 必须是非空字符串数组", where)

        source_url = str(warning.get("source_url") or "").strip()
        verified = str(warning.get("verified_at") or "").strip()
        if source_url and not _url_ok(source_url):
            report.error("announcement", f"source_url 非法：{source_url}", where)
        if source_url and not _DATE_RE.match(verified):
            report.error("announcement", "给出 source_url 时必须同时给 verified_at（ISO 日期）", where)
        if has_scope and (not source_url or not _DATE_RE.match(verified)):
            report.error(
                "announcement",
                "补了适用范围就必须同时给出官方 source_url 与单条 verified_at",
                where,
            )
        if not has_scope and not source_url:
            message = "公告没有适用范围与证据，不会生成面向用户的确定性提醒"
            if strict_evidence:
                report.error("evidence", message, where)
            else:
                report.warn("evidence", message, where)
        if has_scope and provider_id not in seen:
            report.warn(
                "announcement",
                f"provider_id {provider_id!r} 不在 providers 里（可能是厂商 ID 与预设 ID 不同，"
                "请用 preset_aliases 显式关联）",
                where,
            )

    # ---- 发布阻断：已到期仍在推荐 ----
    for provider in providers:
        if not isinstance(provider, Mapping):
            continue
        pid = str(provider.get("id") or "")
        dead = expired_models.get(pid)
        if not dead:
            continue
        where = f"providers({pid})"
        for model in provider.get("default_models") or []:
            mid = str((model or {}).get("id") or "")
            if mid and mid in dead:
                report.error(
                    "expired",
                    f"推荐清单仍含已停服模型 {mid}（停服日 <= {day.isoformat()}）",
                    where,
                )

    report.stats = {
        "providers": len([item for item in providers if isinstance(item, Mapping)]),
        "builtin": sum(
            1 for item in providers
            if isinstance(item, Mapping) and item.get("support_tier") == "builtin"
        ),
        "catalog": sum(
            1 for item in providers
            if isinstance(item, Mapping) and item.get("support_tier") == "catalog"
        ),
        "models": model_total,
        "announcements": len([item for item in warnings if isinstance(item, Mapping)]),
        "expired_announcements": len(expired_models),
        "soon": sorted(soon, key=lambda item: item["days"]),
        "checked_on": day.isoformat(),
    }
    report.stats["catalog"] = report.stats["providers"] - report.stats["builtin"]
    return report


def validate_file(
    path: Path,
    *,
    today: date | None = None,
    strict_evidence: bool = False,
    protocol_drivers: Mapping[str, list[str]] | None = None,
) -> tuple[dict[str, Any] | None, Report]:
    report = Report()
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        report.error("io", f"文件不存在：{path}")
        return None, report
    except (OSError, ValueError) as exc:
        report.error("io", f"无法解析 {path}：{type(exc).__name__}: {exc}")
        return None, report
    result = validate(
        raw, today=today, strict_evidence=strict_evidence, protocol_drivers=protocol_drivers
    )
    return (raw if isinstance(raw, dict) else None), result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="校验预设基线")
    parser.add_argument("path", nargs="?", default=str(ROOT / "presets" / "providers_presets.json"))
    parser.add_argument("--date", help="以该 UTC 日期判定到期（YYYY-MM-DD），默认今天")
    parser.add_argument("--strict-evidence", action="store_true", help="公告缺证据按错误处理")
    parser.add_argument("--json", action="store_true", help="输出 JSON 报告")
    args = parser.parse_args(argv)

    day = None
    if args.date:
        try:
            day = date.fromisoformat(args.date)
        except ValueError:
            print(f"--date 非法：{args.date}", file=sys.stderr)
            return 2
    data, report = validate_file(
        Path(args.path), today=day, strict_evidence=args.strict_evidence
    )
    if args.json:
        print(json.dumps(report.to_dict(), ensure_ascii=False, indent=1))
    else:
        for item in report.errors:
            print(f"[ERROR] {item.where} {item.message}")
        for item in report.warnings:
            print(f"[WARN ] {item.where} {item.message}")
        stats = report.stats
        print(
            f"providers={stats.get('providers')} builtin={stats.get('builtin')} "
            f"catalog={stats.get('catalog')} models={stats.get('models')} "
            f"announcements={stats.get('announcements')}"
        )
        if report.ok:
            print("校验通过")
        else:
            print(f"校验失败：{len(report.errors)} 个错误，{len(report.warnings)} 个警告")
    return 0 if report.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
