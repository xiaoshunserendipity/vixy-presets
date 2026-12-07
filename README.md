# vixy-presets

栖狐（Vixy）客户端的**预设数据与发布自动化**仓库。产物是签名清单 + 内容寻址正文，
供客户端远程热更新直接消费。

- 契约：`contract/contract.md`（版本化，两仓共用）
- 编辑基线：`presets/providers_presets.json`（人工维护，唯一数据入口）
- 分发存储：`storage/`（本地工作区，**不入 Git**）+ GitHub Pages 部署产物
- 客户端仓库：`F:\栖狐 · Vixy`（读取侧，`core/providers/preset_*`）

---

## 1. 目录结构

```
vixy-presets/
├─ presets/providers_presets.json     # 编辑基线（唯一人工维护的数据）
├─ contract/
│  ├─ contract.md                     # 发布契约 v1
│  ├─ protocol_drivers.json           # 协议 → 允许的驱动（防拼错）
│  └─ samples/                        # 固定测试钥 + 有效包 + 期望值
├─ scripts/
│  ├─ presetlib/{contract,state,storage}.py
│  ├─ validate_presets.py             # 结构 + 语义 + 发布阻断
│  ├─ build_manifest.py               # 构建并签名（显式版本/最低客户端/摘要）
│  ├─ publish.py                      # 先正文后清单、串行化、槽位登记
│  ├─ cleanup.py                      # 30 天到期清理与重试对账
│  ├─ patrol_check.py                 # 巡检（--offline / --date / --apply）
│  ├─ keygen.py                       # 生成 Ed25519 密钥对
│  ├─ make_samples.py                 # 生成共享样例（确定性）
│  └─ client_integration.py           # 两仓业务联调（真实回环 HTTP）
├─ tests/test_pipeline.py
├─ .github/workflows/{validate,publish,patrol,cleanup}.yml
└─ storage/                           # 本机工作区：manifest + objects + state（git 忽略）
```

## 2. 环境

- Python 3.12
- 依赖：`cryptography`（Ed25519）、`pytest`（测试）
- 本机联调另需客户端仓库的虚拟环境（含 FastAPI/httpx）：

```bash
python -m pip install "cryptography==51.0.1" "pytest==9.2.0"
```

## 3. 本机联调（不接触正式渠道）

```bash
# 1) 校验基线
python scripts/validate_presets.py

# 2) 取出测试私钥种子（仅联调；正式钥绝不用于演练）
python -c "import json;print(json.load(open('contract/samples/test_keys.json'))['a']['seed_b64'])" > /tmp/test_key.txt

# 3) 构建签名清单
python scripts/build_manifest.py \
    --version 2026.12.07.9 --changelog "联调" \
    --key-id vixy-presets-test-a --key-file /tmp/test_key.txt \
    --out /tmp/manifest.json
```

```bash
# 4) 起本机分发服务
python -m http.server 18999 --bind 127.0.0.1 --directory contract/samples/valid

# 5) 客户端侧：设置页「预设数据 → 主地址」填 http://127.0.0.1:18999/manifest.json
#    并在启动前设 VIXY_PRESETS_ALLOW_UNSIGNED=1（仅当样例未签名时需要）
```

一键跑通两仓业务闭环（推荐）：

```bash
python scripts/client_integration.py \
    --client-root "F:/栖狐 · Vixy" \
    --key-id vixy-presets-test-a \
    --key-file /tmp/test_key.txt
```

## 4. 密钥与轮换

| 事项 | 做法 |
| --- | --- |
| 生成 | `python scripts/keygen.py --key-id vixy-presets-2026a --out "F:/vixy-secrets/preset_signing_key.txt"` |
| 保管 | 私钥只放受控路径（仓库外，建议全盘加密）；CI 用 GitHub Environment Secret |
| 公开钥 | 写入客户端 `core/providers/preset_contract.py` 的 `PRODUCTION_KEYS` 槽位 |
| 轮换 | 先生成下一把 → 客户端预置两个槽位发版 → 云端改用新 `key_id` 签名 → 旧钥标记撤销 |
| 禁用 | 客户端把对应 `TrustedKey.revoked` 置 `True`；云端立即停用该钥 |

**私钥绝不入库**：`keygen.py` 默认拒绝写入仓库目录；`.gitignore` 也忽略 `keys/`。

## 5. 正式发布

```bash
# 1) 改基线并递增 version（YYYY.MM.DD.N，同日序号 +1）
#    presets/providers_presets.json 的 version 就是本次要发布的版本
# 2) 本地预演（不写盘）
python scripts/publish.py --version 2026.12.08.1 --changelog "..." \
    --key-id vixy-presets-2026a --key-file "$KEY" --dry-run

# 3) 正式发布 + 生成站点产物
python scripts/publish.py --version 2026.12.08.1 --changelog "..." \
    --key-id vixy-presets-2026a --key-file "$KEY" --site-out dist
```

发布顺序（`publish.py` 内部固定）：

1. 取发布锁（`storage/state/publish.lock`，同刻只允许一个发布）；
2. 校验 → **一次构建**（正文与清单字节后续步骤复用，不再重算）；
3. 写不可变正文 `objects/<sha256>.json` → **回读校验**摘要；
4. 登记槽位状态（正式/备用 + 30 天计时 + 审核留痕）；
5. 原子切换 `manifest.json`；
6. 生成站点产物（正文 → 清单 → 状态）。

CI 里运行器是临时的：先用 `--pull https://<站点>` 从线上补齐本地存储，再发布。

### 部署（当前生效方式：本机手动）

正式站点：<https://xiaoshunserendipity.github.io/vixy-presets/>
清单地址：`https://xiaoshunserendipity.github.io/vixy-presets/manifest.json`

```bash
python scripts/publish.py --version ... --site-out dist     # 先正文后清单，生成站点
python scripts/deploy_pages.py --dist dist                   # 单提交强制推送 gh-pages
```

- Pages 源：`gh-pages` 分支（仓库 Settings → Pages）；
- `gh-pages` 永远只有**一个提交**，内容就是当前站点（≤2 个正文对象 + 清单 + 状态），
  不随发布次数膨胀；旧提交成为不可达对象，由 GitHub 常规 GC 回收；
- 私钥只在发布者本机，GitHub 上不保存任何密钥；
- 也可让 CI 发布：在 `production` Environment 添加 `VIXY_PRESET_SIGNING_KEY`，
  `publish.yml` 会自动接管（未配置时该工作流跳过而非报红）。

## 6. 撤回错误内容

**不允许**原地改摘要。正确做法：

1. 修正基线；
2. 递增到**更高版本**（同日序号 +1 或次日）；
3. 重新发布。

客户端收到更高版本即覆盖；旧版本按 30 天规则转为备用后清理。

## 7. 保留期限与清理

- 当前正式版：长期保留，**豁免**到期清理；
- 备用版：从退出正式位置起 30 天，到期撤销并从所有可控分发副本删除；
- 新版本接替时，更早的备用立即退出（进入待删队列）；
- 清理按日调度（`cleanup.yml`，即使长期没有新发布也执行）；
- 删除前重查活动引用；失败保留 `attempts` 记录，下次对账重试。

```bash
python scripts/cleanup.py --now 2027-01-06T00:00:00Z --site-out dist --dry-run
```

## 8. 镜像配置

客户端 `config.json`：

```json
{
  "presets_sync": {
    "auto_check": true,
    "check_interval_hours": 24,
    "manifest_url": "https://<主站>/presets/manifest.json",
    "mirror_urls": ["https://<镜像>/presets/manifest.json"],
    "timeout_sec": 4
  }
}
```

- 镜像必须分发**相同的签名产物**（同一 `manifest.json` 与 `objects/<sha>.json`）；
- `presets_url` 是相对路径，每个镜像按**自己的**清单地址解析，因此镜像可以是不同域名；
- 可变入口（`manifest.json`）设短缓存（建议 `max-age=60, must-revalidate`）并支持
  `ETag`/条件请求，避免代理长期滞留旧入口；`objects/` 是不可变路径，可长缓存
  （`max-age=31536000, immutable`）；
- 客户端对每个来源单独记 ETag；只有「该来源有匹配且有效的本地产物」时才接受 304。

GitHub Pages 默认缓存策略不可细调；如需严格缓存头，把 Pages 放在 CDN 后面并
按上面的规则配置（README 记录的是可控制范围，Pages 本身的边缘缓存不在我们控制内）。

## 9. 仓库权限与分支保护

| 项 | 设置 |
| --- | --- |
| `main` 保护 | 必需检查：`validate`；必需 1 名审批；禁止强推 |
| 发布身份 | `production` Environment + `VIXY_PRESET_SIGNING_KEY` Secret（仅该环境可读） |
| Pages | Source = GitHub Actions；只允许 `publish`/`cleanup` 两个工作流部署 |
| 巡检写权限 | `patrol` 工作流仅 `contents: write`（提 PR 分支）+ `issues: write` |
| 密钥访问 | 发布与清理工作流都需要 Pages 部署权限；巡检**不需要**任何密钥 |

发布任务**不向受保护 main 回写**清单：清单只存在于 Pages 部署产物里，仓库历史
只有源码与基线。

## 10. 巡检与审批

```bash
python scripts/patrol_check.py --offline --date 2026-12-20 --json reports/patrol.json
```

- 过期仍在推荐 → 补丁建议（`--apply` 才改基线，变更附出处/范围/核验时间）；
- 距到期 1–14 天、15–30 天分别提醒；
- `--compare modelsdev|openrouter` 只产出复核线索，**不能**作为停服依据；
- 工作流：有数据补丁 → 复用同一分支 `patrol/pending` 提 PR；纯提醒 → 固定标题 issue；
  无变化 → 结束。合并后才由 `publish` 发布。

## 11. 测试

```bash
python -m pytest -q tests/test_pipeline.py
python scripts/validate_presets.py
python scripts/make_samples.py      # 断言与客户端测试公钥一致
python scripts/client_integration.py --client-root "F:/栖狐 · Vixy" \
    --key-id vixy-presets-test-a --key-file /tmp/test_key.txt
```

覆盖：坏包、签名原始字节、密钥轮换、同版异摘要、摘要与上传字节一致、正文先于
清单可取、发布中止、恢复、到期清理（虚拟时钟 5 场景）、重复执行、巡检分桶。

## 12. 托管限制（重要）

GitHub Pages 对**私有仓库**需要付费计划（Pro/Team/Enterprise）；当前账号的私有仓库
无法启用 Pages（API 返回 422）。三条可选路径：

| 方案 | 说明 |
| --- | --- |
| A. 仓库转 public | Pages 免费可用；数据本身随客户端分发、公钥公开，私钥不入库 |
| B. 保持 private + 外部静态托管 | Cloudflare Pages / Netlify / 对象存储，产物就是 `dist/` |
| C. 保持 private + 手动 rsync | 自建/已有静态站点，按 `dist/` 目录同步 |

工作流本身不依赖具体托管：`publish.yml` 产出 `dist/` 并交给 Pages；换成 B/C 时
只需替换最后两步（上传/部署），发布与清理逻辑不变。

## 13. 已知边界（待真实验证）

- GitHub Pages 的真实边缘缓存与镜像一致性（本仓库只保证产物与顺序）；
- 正式 HTTPS 域名、证书与 CDN 配置；
- models.dev / OpenRouter 目录比对的实际命中率（仅线索用途）；
- 30 天清理在真实对象存储上的“版本/回收站”行为（Pages 部署产物不保留历史）。
