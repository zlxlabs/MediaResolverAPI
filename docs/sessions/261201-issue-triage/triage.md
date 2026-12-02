# MediaResolverAPI 缺陷分诊（2026-12-01，小仓合集 4）

- 风险等级：internal（用户 12-01 裁决；本 PR 新建 `AGENTS.md` 写入 `risk-tier: internal`）
- 部署：**合并即自动部署**（`.github/workflows/deploy.yml` → ci-templates build-deploy@v2，探针 `/health`）；**每次合并前须用户批准**
- 基线：`5f11bd3276d993dbf2c8721c11c50cc3ea8c4658`
- 范围：open 且带 `bug` 标签：#66 #67 #68（#63 文档声明、#39 backlog 非缺陷，不在范围）
- 核实：只读卡 `dlg-20261201-065211-95fb80`（cursor-pi），报告存于派发目录 `20261201-065221-big-cursor-pi-MediaResolverAPI/report.md`

## 1. 逐条核实结论（23 条全部仍成立，无修复提交）

| issue | 子条目 | 证据 | 根因组 |
|---|---|---|---|
| #66 | CE-1 过期缓存按主键盲删，会删掉刚刷新的新鲜行 | `app/services/cache.py:73-77` | 写入缺版本条件 |
| #66 | CE-2 stream 出站 4 处 `follow_redirects=True` 不校验目标，302 可达 169.254.169.254 | `app/api/stream.py:97,667,720,756`；同机制 `app/services/url_parser.py:401`、`app/utils/http_client.py:32` | 隐式跟随重定向 |
| #67 | 1a/1b/1c TikHub 请求头、动词、路径变异测试全绿 | 测试替身低于契约层 | 测试保真 |
| #67 | 2a 失败信封 `error` 为字符串，下游按 dict 取 | `app/api/resolve.py:127,314`；对端 video-understand-api-cloud | 跨仓契约 |
| #67 | 2b 流 URL 需 `X-API-Key`，下游下载器不带 | `app/api/stream.py:33`、`app/api/deps.py:19-23` | 跨仓契约 |
| #67 | 3a `.gitignore` 漏 `space-cache` | `docker/docker-compose.yml:15` | 部署契约 |
| #67 | 3b `/health` 恒 ok，缺 `TIKHUB_API_KEY` 照过探针 | `app/main.py:126-133` | 部署契约 |
| #67 | 3c `.env.example` 缺 7 键；空 `API_KEY` 静默放行全部请求 | `app/api/deps.py:19-20` | 部署契约 / 越权 |
| #68 | D1 X Space 提取排队超时后许可永久丢失 | `app/services/providers/ytdlp.py` | 获取与释放不同属主 |
| #68 | D2 译文按缓存键回填，新原文配旧译文 | `app/services/cache.py`、`app/api/resolve.py` | 写入缺版本条件 |
| #68 | D3 `finish_reason=length` 截断译文当成功落库 | `app/services/translation/openai.py` | 成功判据过弱 |
| #68 | D4 HLS 跟随重定向后相对地址按旧目录拼接 | `app/api/stream.py` | 隐式跟随重定向 |
| #68 | D5 YouTube 第一端有视频即短路，音频请求到不了纯音轨端 | `app/services/providers/tikhub.py` | 下载意图丢失 |
| #68 | S1/S2 四个校验函数、`has_limited_info` 无调用方 | — | 死代码 |
| #68 | S3 `_fetch_media_segments` 只剩测试调用 | `app/api/stream.py:702-705` | 死代码 |
| #68 | G1-G5 对应 D1-D5 测试缺口 | — | 随修复卡 |

## 2. 根因组与根治层

- **隐式跟随重定向**（CE-2 + D4，两家顾问建议合并）：HTTP 客户端自动跟随重定向，最终 URL 既未校验也未传回。根治：关闭自动跟随，仓内一个出站函数手动逐跳循环——每跳校验解析后的全部地址 `is_global`（IPv4-mapped IPv6 先解包），并把最终 URL 作为 HLS 相对地址基址。stream / url_parser / http_client 三个调用点共用此函数（三个消费者，非单消费者抽象）。残余风险：校验解析与连接解析分离（DNS 重绑定），卡内须写明是否钉 IP。
- **写入缺版本条件**（CE-1 + D2）：盲删与按键回填都基于旧读结果改当前行。顾问一致：这在单进程内也可达（读与写之间有 await / 慢异步翻译），不属于「双实例」问题。根治：删除时由数据库判断当前行仍过期（条件 DELETE + rowcount）；译文回填核对当前原文仍是送译那版。
- **成功判据过弱**（D3）：截断当成功。根治：解析边界只接受 `finish_reason=stop`。
- **获取与释放不同属主**（D1）：许可应由线程完成时释放，而不是由等待它的协程在超时时释放/丢失。
- **测试保真**（#67 1a-c）：在 HTTP transport 层断言真实方法、路径、请求头。顾问建议**前置**：排在触及 TikHub 的修复（D5）之前。
- **部署契约**（#67 3a/3b/3c）：3c「空 API_KEY 放行」属越权红线，但与跨仓 2b 互锁——若下游今天不带 key 也能用，生产可能正以空 key 运行，先修 3c 会打断下游。须先确认生产 API_KEY 是否为空。
- **跨仓契约**（#67 2a/2b）：对端在 video-understand-api-cloud（其 #38 open），两边须同批协调；本仓不单独开卡，留在跨仓处理。

## 3. 双顾问意见

| 意见 | 来源 | 采纳 | 理由 |
|---|---|---|---|
| CE-2 与 D4 合并，手动逐跳 + 最终 URL 作基址 | 两家 | 采纳 | 同一隐式跟随机制 |
| CE-1/D2 移出「双实例」桶，用版本条件写入 | 两家 | 采纳 | 单进程内可达 |
| 测试保真卡前置于 TikHub 修复 | fable | 采纳 | 否则修复验证无效 |
| 3c 排在 2b 之后，先确认生产 API_KEY | fable | 采纳 | 防止打断下游 |
| 不攒批合并，开卡即预约批准、小步逐个合并 | fable | 采纳 | 合并即部署，攒批放大影响面 |
| MRA 重定向卡提前到第一波（越权） | fable | 部分采纳：作为首个补位 | 冲线期名额先给已在途的三张；codex 认为需先确认出站可利用性 |

## 4. 分批计划

| 批 | 卡 | 覆盖 | 文件 | 依赖 | 验收判据 |
|---|---|---|---|---|---|
| 补位 1 | mra-k1 出站重定向 | #66 CE-2、#68 D4/G4/S3 | `app/utils/http_client.py`、`app/api/stream.py`、`app/services/url_parser.py`、`tests/test_twitter_space_stream.py` | 无 | 302→169.254.169.254 / CGNAT 被拒；HLS 重定向后相对段按最终 URL 解析 |
| 2 | mra-k2 缓存版本条件写入 | #66 CE-1、#68 D2/G2 | `app/services/cache.py`、`app/models/video_cache.py`、`app/api/resolve.py`、对应测试 | 无 | 刷新后盲删不删新行；新原文不配旧译文 |
| 2 | mra-k3 TikHub 契约测试 | #67 1a/1b/1c | 新测试文件 | 无 | 删 Authorization / POST 改 GET / 删路径任一变异使测试变红 |
| 3 | mra-k4 YouTube 下载意图 | #68 D5/G5 | `app/services/providers/tikhub.py`、`tests/test_tikhub_provider_youtube.py` | mra-k3 合并（契约测试先锁住请求形状） | 音频意图到达纯音轨端 |
| 3 | mra-k5 提取许可 | #68 D1/G1 | `app/services/providers/ytdlp.py`、`tests/test_twitter_space.py` | 无 | 排队取消归还许可；运行中取消不提前归还 |
| 3 | mra-k6 翻译截断 | #68 D3/G3 | `app/services/translation/openai.py`、`tests/test_translation_openai.py` | 无 | 同正文 `length` 判失败、`stop` 判成功 |
| 4 | mra-k7 部署契约与死代码 | #67 3a/3b、#68 S1/S2；3c 视待决项 | `.gitignore`、`.env.example`、`app/main.py`、死代码所在文件 | 3c 依赖待决项 | `.env.example` 与 Settings 对账；缺 TIKHUB key 启动告警 |
| 跨仓 | — | #67 2a/2b | 对端 video-understand-api-cloud #38 | 跨仓协调 | 不在本仓单独落卡 |

## 5. 待用户决定 / 批准

- 本仓为 `internal` + `deploy.yml` 自动部署仓，后续每张卡合并（触发自动部署）前均需用户批准（附 PR 号、head SHA、风险一句话）。
- #67 3c：生产 `API_KEY` 当前是否为空、下游如何访问流 URL——决定空 key 是否改为启动失败。
- #67 3b：`/health` 是否应因缺 TIKHUB key 变红（会让缺 key 环境部署失败）。
- **现状与后续排期**：#66/#67/#68 均为 P2/P3，P2/P3 改进项汇总已登记至 `zlxlabs/MediaResolverAPI#71`（`enhancement`）；本批未派发改动本仓业务代码的卡，待上述 #67 3b/3c 语义确认后按序排期。

## 6. 打回明细

| 卡号 | PR | 轮次 | 打回来源 | 问题类型 | 一句话原因 | 返修方式 |
|---|---|---|---|---|---|---|
| （本仓本批无代码 PR 打回） | | | | | | |

## 7. 流程摩擦记录

- 本批所有 8 仓共享在途上限（07:30 冲线后恢复 ≤ 2），结合本仓含 `deploy.yml` 自动部署且 #67 3b/3c 待产品语义拍板，本批优先收口手动部署仓与 P1 缺陷；跨仓重复 PR 摩擦已提上游 lesson `zlxlabs/agent-config#8765`。
