# 2026-12-03 缺陷分诊与收口记录（zlxlabs/MediaResolverAPI）

- **风险等级**：`internal`（含 `.github/workflows/deploy.yml` 自动部署，**本轮严禁合并，全部待用户批准后网页合并**）
- **基线范围**：全部 open `bug` / `type:bug` / `类型:缺陷` issue（`#66`、`#67`、`#68`；`#71` 为 `enhancement` 非缺陷单）

## 一、全量缺陷核实与处置结果

| Issue | 条目 / 根因分组 | 处置与 PR 状态 |
|---|---|---|
| `#66` | `CE-1`（缓存过期删除竞态） | **已修复并进入待用户批准**：`mra-k2` → **PR #74**（`codex` 终审 PASS + `gate` SUCCESS） |
| `#68` | `D1/G1`（X Space 提取许可排队超时丢失） | **已修复并进入待用户批准**：`mra-k5c` → **PR #77**（`codex` 终审 PASS + `gate` SUCCESS） |
| `#68` | `D2/G2`（缓存刷新与译文回填交错） | **已修复并进入待用户批准**：`mra-k2` → **PR #74**（`codex` 终审 PASS + `gate` SUCCESS） |
| `#68` | `D3/G3`（截断译文 `finish_reason=length` 落库为成功） | **已修复并进入待用户批准**：`mra-k6b` → **PR #75**（`codex` 终审 PASS + `gate` SUCCESS） |
| `#68` | `S1/S2`（5 处无调用方死代码） | **已修复并进入待用户批准**：`mra-k7` → **PR #79**（`mra-r79` PASS + `gate` SUCCESS） |
| `#68` | `D5/G5`（YouTube 音频意图被首端视频短路） | 依赖 PR #78 合入后同源收口（`mra-k4` 排队待 PR #78 合并） |
| `#68` | `S3`（`_fetch_media_segments` 仅测试调用） | 保留后续测试迁移清理 |
| `#67` | `1a/1b/1c`（TikHub HTTP 请求契约测试锁定） | **已修复并进入待用户批准**：`mra-k3` → **PR #78**（`mra-r78` PASS + `gate` SUCCESS） |
| `#67` | `3a`（`.gitignore` 遗漏 `space-cache/`） | **已修复并进入待用户批准**：`mra-k7` → **PR #79**（`mra-r79` PASS + `gate` SUCCESS） |
| `#67` | `3b/3c`（`/health` `TIKHUB_API_KEY`、`.env.example` 与空 `API_KEY`）、`2a/2b`（跨仓契约） | 列入 `待用户批准` / 跨仓协调，不擅自改动运行期鉴权/探针语义 |

## 二、打回明细

| 轮次 | PR / 卡 | 审查结论 | 打回原因与修正方向 |
|---|---|---|---|
| 1 | PR #72（`mra-k5`） | FAIL | X Space 提取许可与排队取消边界仍有遗漏 → 关闭并开 `mra-k5b` |
| 2 | PR #76（`mra-k5b`） | FAIL | 运行中取消释放边界未闭环 → 关闭并开 `mra-k5c` → PR #77 PASS |
| 3 | PR #73（`mra-k6`） | FAIL | `finish_reason=length` 与缓存覆盖边界未闭环 → 关闭并开 `mra-k6b` → PR #75 PASS |

## 三、待用户批准

### 1. 已终审 PASS 且 CI 全绿、待网页合并（自动部署仓）

| PR | Head SHA | 覆盖条目 | 一句话风险提示 |
|---|---|---|---|
| PR #74 | `78d965af04ef59f697249e4250388d009c4631bf` | `#66-CE-1`、`#68-D2/G2` | 缓存过期删除与译文回填并发条件收紧，合并后随 `deploy.yml` 自动部署，风险低 |
| PR #75 | `6ac2cf25d6a11f8278a02342ec0b680a662f1901` | `#68-D3/G3` | `finish_reason=length` 显式判失败并覆盖旧译文缓存，不改变正常 `stop` 语义，风险低 |
| PR #77 | `28977383753c0b2a27a3c81871d1e0dc4aab08a6` | `#68-D1/G1` | 修正 X Space 提取信号量排队取消与线程异常归还，合并后生效，风险低 |
| PR #78 | `68732f60c0734642a7888b189da12e2abb0ffb00` | `#67-1a/1b/1c` | 纯测试契约锁定（TikHub HTTP 请求形状与真实传输），无生产代码改动，风险极低 |
| PR #79 | `72f21df4f2b4411bea9f2b511251810c99e54ec5` | `#67-3a`、`#68-S1/S2` | `.gitignore` 补 `space-cache/` + 删除 5 处零引用死代码，无运行时行为变化，风险极低 |

### 2. 待用户裁决 / 依赖合并后继续

- **`mra-k4`（`#68-D5/G5`）**：待 PR #78 网页合并后在同一基线继续派发修复。
- **`#67-3b/3c`**：涉及空 `API_KEY` 是否改为拒启以及 `/health` 缺 `TIKHUB_API_KEY` 时的探针行为，待用户明确生产环境变量配置后决策。
- **`#67-2a/2b`**：跨仓契约（对端 `video-understand-api-cloud`），需跨仓协调后修改。

## 四、流程摩擦记录

- PR #78 与 PR #79 在 `gh pr ready` 后 CI 未立即挂起 `gate / primary`，等待/重跑后均已转为 `gate` 全绿。


## 余项清零与最终收口（2026-12-03）
- **#68（全量落地关闭）**：[PR #81](https://github.com/zlxlabs/MediaResolverAPI/pull/81)（`mra-k4`，head `c652113844e1080df793dc7f874aa1e0a474f24f`，`mra-r81` 终审 `PASS` `729 passed`，`gate` SUCCESS）合并，merge commit `459e63832964bb60ab3f244530ec7955e68b4d20`，`deploy.yml` run `47036364051` SUCCESS；`#68` 已关闭。
- **#67（留待用户裁决 / 跨仓项）**：
  - `3b/3c`（空 `API_KEY` 与 `/health` `TIKHUB_API_KEY` 生产探针语义）：涉及生产环境语义变更，留待用户决定。
  - `2a/2b`：需跨仓协同 `video-understand-api-cloud` 处理。
