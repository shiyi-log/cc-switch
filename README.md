# CC Switch 代理桥

基于 Django 6 + [uv](https://docs.astral.sh/uv/) 的 Claude Code 代理桥。它在多个账号与第三方供应商之间路由请求，并**保证每个账号额度的最后 5% 不被消耗**：账号到达保留线后自动切换到下一个账号；官方账号全部到线后切换到第三方供应商；全部不可用才返回 `429`。

> 2026-12-16 起本机已停用该代理桥（`127.0.0.1:8000` 及熔断看门狗不再常驻）：为在桌面端显示自己的 ChatGPT 账号与额度，Codex 使用官方 `openai` provider + `openai_base_url = "http://127.0.0.1:15799/v1"`，登录仍来自 `~/.codex/auth.json`；本地 15799 中继只负责把请求换成 sub2api 的 `sk-` key 并转发到本地 sub2api（`127.0.0.1:18088/v1`），模型请求不走官方额度。`scripts/codex_local_guard.py` 由 LaunchAgent `com.shiyi.codex-local-guard` 每 30 秒检查账号显示模式/中继/本地 sub2api，并在官方 credits 下降或周额度恢复时通知。下面的桥部署与运维内容保留作备用/历史参考。

## 功能

- 透明代理 Anthropic `POST /v1/messages`，支持 SSE 流式转发与用量解析
- 官方订阅账号：读取 `anthropic-ratelimit-unified-5h/7d-utilization` 响应头
- Anthropic API Key：按本地预算累计花费，月度自动重置
- 第三方供应商：可配置 HTTP 余额查询（DeepSeek/OpenRouter/自定义 JSON 路径），带 TTL 缓存
- 官方账号优先、第三方兜底的层级路由；`401/403/429/5xx` 自动降级到下一个账号
- 并发上限、失败冷却、请求日志、Django Admin、状态接口

## 快速开始

```bash
cp .env.example .env          # 至少修改 BRIDGE_TOKEN 与 DJANGO_SECRET_KEY
uv sync
uv run python manage.py migrate
uv run python manage.py createsuperuser
uv run uvicorn cc_switch.asgi:application --host 127.0.0.1 --port 8000
```

> 流式转发依赖 ASGI，请使用 `uvicorn`（`manage.py runserver` 为 WSGI，长连接 SSE 不可靠）。

打开 <http://127.0.0.1:8000/admin/> 添加上游账号。

## 账号配置

| 场景 | tier | auth_type | quota_mode | 说明 |
| --- | --- | --- | --- | --- |
| Claude Code 订阅 | `official` | `oauth` | `headers` | 填 access token，额度取自响应头 |
| Anthropic API Key | `official` | `api_key` | `budget` | 填预算 `budget_usd`，按 token 成本累计 |
| 官方 ChatGPT (Codex) | `official` | `oauth` | `official` | 从 `~/.codex/auth.json` 读 token，按 `wham/usage` 判定 95% |
| 第三方供应商 | `third_party` | `api_key` | `probe` | 填 `base_url` 与余额查询配置；`channel` 可填渠道标签；`reserve_ratio` 建议设 `0`；`preferred` 勾选后进入优先池 |

凭据在保存时用 Fernet 加密（密钥来自 `BRIDGE_ENCRYPTION_KEY`，未配置时回退到 `DJANGO_SECRET_KEY`）。

## 第三方供应商额度查询（本次修复）

CC Switch 旧的 usage script 只读取 `response.balance`：

```js
extractor: function(response) {
  return { isValid: response.is_active || true, remaining: response.balance, unit: "USD" };
}
```

而 DeepSeek 兼容中转返回的是：

```json
{"is_available": true, "balance_infos": [{"currency": "USD", "total_balance": "7.5"}]}
```

`response.balance` 为 `undefined`，余额因此始终查不到。本项目的 `quota_probe` 同时兼容两种结构：

```json
{
  "url": "{base_url}/user/balance",
  "method": "GET",
  "headers": {"Authorization": "Bearer {api_key}"},
  "remaining_paths": ["balance", "balance_infos[*].total_balance"],
  "total_path": null,
  "active_path": "is_available"
}
```

- `remaining_paths` 按顺序尝试，支持 `a.b.c` 与 `a[*].b`（数组求和）
- 利用率 `= 1 - remaining / total`；`total` 未提供时使用账号的 `budget_usd` 作为分母
- `active_path` 为 `false` 时直接判定额度耗尽
- 结果缓存 `BRIDGE_PROBE_TTL_SECONDS`（默认 300 秒），也可手动刷新：

```bash
uv run python manage.py refresh_quotas --force
curl -H "x-bridge-token: $BRIDGE_TOKEN" \
     http://127.0.0.1:8000/api/accounts/<account_id>/refresh -X POST
```

## 保留线规则

默认策略是**官方账号保护、第三方不保护**：

| tier | `reserve_ratio` | `safety_margin` | 行为 |
| --- | --- | --- | --- |
| `official` | `0.02`（硬） / `0.05`（软） | `0` | 95% 起不再主动调用，仅最后兜底；98% 起彻底禁用 |
| `third_party` | `0` | `0` | 不预留，余额耗尽（利用率 100%）才跳过 |

```
limit = 1 - reserve_ratio - safety_margin
```

- 官方账号有两道线：`soft_reserve_ratio=0.05` 时用到 95% 后不再主动选中，但第三方全部不可用时仍会兜底；`reserve_ratio=0.02` 时用到 98% 后彻底禁用
- 任一窗口（5h / 7d / 预算 / 余额）利用率 ≥ 硬 `limit`，账号即被跳过
- 第三方可设 `preferred=1` 组成优先池：健康时优先调用，且优先池内部仍按速度/价格动态排序；优先池变慢或被冷却时自动落到普通渠道
- 官方账号全部到线 → 使用第三方供应商；第三方余额也耗尽 → `429 rate_limit_error`
- `inflight` 达到 `max_inflight` 的账号暂时不再接新请求，减少并发越线
- `probe` 模式必须先成功查到一次余额（`BRIDGE_PROBE_REQUIRED=1`），否则不会路由，避免“额度未知却继续花”
- 新建账号的 `BRIDGE_RESERVE_RATIO` 只是默认值，第三方账号建议在后台显式改为 `0`

### 官方 ChatGPT 账号（Codex）

`protocol=codex` 的账号会代理到官方 `https://chatgpt.com/backend-api/codex`，额度取自
`https://chatgpt.com/backend-api/wham/usage` 的 `primary_window / secondary_window.used_percent`：

- 任一窗口 ≥ 94.5% 即跳过该账号，自动切到第三方供应商
- 未取得额度数据前默认**不可用**（fail-closed），避免误耗官方额度
- token 直接从 `~/.codex/auth.json` 读取，不复制进桥数据库；登录刷新后自动生效
- 建议把官方账号设为 `tier=official, priority=1`，第三方设为 `tier=third_party`
- 官方流为避免“截断的响应已经到达 Codex”的情况，会先整段缓冲到 `response.completed` 再一次性回传：容量错误/中途截断都能在回传前降级到其他渠道；代价是官方渠道的首字时间≈整段生成时间（这是用流式渲染换正确性的取舍）
- 官方明确返回过载（`server_is_overloaded` 等）时，该模型会短暂跳过 `BRIDGE_OFFICIAL_OVERLOAD_COOLDOWN_SECONDS`，避免每条请求都先白等一次降级

> 该策略按上游响应头/官方用量接口判定并预留 0.5% 安全余量；极端并发下仍可能因响应滞后出现轻微越线。

## 客户端接入

```bash
export ANTHROPIC_BASE_URL=http://127.0.0.1:8000
export ANTHROPIC_AUTH_TOKEN=<BRIDGE_TOKEN>
```

桥会忽略客户端带来的凭据并注入对应账号的凭据；`x-bridge-token`、`Authorization: Bearer`、`x-api-key` 任一方式携带 `BRIDGE_TOKEN` 都可通过桥的鉴权。

## 状态接口

```bash
curl -H "x-bridge-token: $BRIDGE_TOKEN" http://127.0.0.1:8000/api/status
curl -H "x-bridge-token: $BRIDGE_TOKEN" "http://127.0.0.1:8000/api/status?refresh=1"
curl "http://127.0.0.1:8000/api/logs?limit=50" -H "x-bridge-token: $BRIDGE_TOKEN"
curl "http://127.0.0.1:8000/api/logs?channel=pp.dog" -H "x-bridge-token: $BRIDGE_TOKEN"
curl http://127.0.0.1:8000/api/health
```

请求日志按 `channel`（渠道标签）、`account`、`tier`、`base_url` 分开记录，可通过 `channel` / `account` 参数过滤。

### 镜像到 CC Switch

设置 `BRIDGE_CC_SWITCH_MIRROR=1`（默认开启）后，桥会把 CC Switch 原生代理日志中那条“桥”的记录，改写成真实供应商的 `provider_id`：

- 保留 CC Switch 自己采集的 token、成本、速度、首字时间
- 按模型、token 数、时间窗口匹配原生记录，匹配失败时退化为写入一条桥侧日志
- `cc_provider_id` 在账号编辑页填写，对应 CC Switch 的 `providers.id`
- 需要把 CC Switch 里桥的 provider id 配到 `BRIDGE_CC_SWITCH_BRIDGE_PROVIDER_ID`
- 写入/改写是 best-effort，CC Switch 数据库不可用时不影响代理
渠道标签在账号编辑页填写；注意它只用于桥侧日志区分，中转站内部的渠道对客户端不可见。

返回每个账号的 tier、额度模式、各窗口利用率、剩余比例、保留线、冷却状态与最近错误。

## 动态路由

当 `BRIDGE_ROUTING_MODE=dynamic`（默认）时，桥会在同一 tier 内按以下指标打分选渠道，而不是固定优先级：

- **价格**：优先使用供应商 `/v1/usage` 里 `model_stats` 的真实成本折算每千 token 单价（`observed_cost_per_1k`），未采集到时才用 `price_multiplier` × 模型价格
- **首字延迟**：流式请求的首个内容事件耗时 EWMA
- **生成速度**：输出 token / 生成耗时 EWMA
- **错误率**：成功率的 EWMA
- **探索**：样本不足的渠道有 15% 分数加成，避免一开始就被冷落

速度优先、兼顾价格：默认权重 `TTFT 0.50 / 速度 0.25 / 价格 0.20 / 错误率 0.05`，优先级权重为 0。

- 首字超过 `BRIDGE_SLOW_TTFT_MS`（默认 10000ms）或生成速度低于 `BRIDGE_SLOW_MIN_TPS`（默认 15）会标记为慢请求，**下一请求立即跳过该渠道 600 秒**；到期后会重新参与，不会被永久拉黑
- 在评分接近的候选里按「最久未使用」轮换，并有 `BRIDGE_EXPLORE_RATE`（默认 0.3）概率随机探索
- 同一 tier 内才做动态比较；官方账号仍优先且受 95% 保留线约束
- 若某渠道返回「模型不可用」，该账号会被加入 `blocked_models`，本请求自动换下一个渠道
- 可用 `BRIDGE_PRIMARY_ACCOUNT_ID` 固定一个首选账号（例如本地 sub2api）：它可用时永远第一个被选中（排在官方账号和其他第三方之前）；只有额度耗尽、并发占满或失败冷却时才回落到普通池（慢请求惩罚不影响主账号）
- **会话粘滞**：按请求头 `session_id` / `conversation_id` 记住上一次成功的账号，同一对话优先继续用它（内存缓存 30 分钟，重启失效），避免对话中途换账号；若配置了 `BRIDGE_PRIMARY_ACCOUNT_ID` 且该账号可用，它仍固定排第一，会话粘滞只影响其后的候选
- **加密内容自愈**：Codex `store=false` 的对话会携带上游账号绑定的 `encrypted_content`（reasoning / 多 agent `agent_message` 里的加密块）。换账号后上游会报 `encrypted content could not be verified` / `hydration failed`。桥遇到这类 400/502 会自动剥离失效加密块后重试，并记住该会话后续主动剥离（内存缓存 1 小时）；代价是丢失隐藏推理/委派上下文，可见消息与工具调用保留

## 延迟与性能

请求延迟主要由**上游**决定（模型思考/推理强度、账号队列），桥负责路由与透传。可以用这些手段把耗时拆开：

- 响应头 `X-Bridge-Timing`：`prep`（鉴权/解析/额度刷新调度）、`reserve`（选号与并发计数）、`upstream`（请求发出到上游响应头返回）、`peek`（流式转发前的校验窗口）等分项，单位毫秒。
- `BRIDGE_TIMING_LOG=1` 时同样的分项写进桥日志。
- `/api/logs` 的 `ttft_ms` 是“上游首个内容事件”耗时；观测不到内容事件时为 `null`（不再用总时长冒充）。
- `duration_ms` 是桥视角的整条请求耗时。

### 已做的延迟优化

- **额度刷新不阻塞请求**：官方额度（默认 60s）与第三方余额（默认 120s）刷新改为后台任务，请求使用最近一次已知额度，不再为此最多等待 8s 的探测超时。
- **连接复用**：所有上游请求共用 keep-alive 连接池（`BRIDGE_HTTP_*`），不再每个请求、每次降级都重做 TCP+TLS 握手。
- **流式转发窗口**：`BRIDGE_STREAM_PEEK_SECONDS`（默认 2s）内只做“立即失败”校验，之后立即转发；不再等首个内容事件（旧实现最长 20s），推理模型的 reasoning/心跳事件能更早到达客户端。窗口超时时**不会取消在途的上游读取**，而是把该读取交给后续转发继续消费——旧实现会因此关闭上游字节流，把“响应头已到、内容稍后才来”的请求截断成窗口结束后的空流（实测曾占第三方请求的 37–41%）。
- **CC Switch 镜像异步化**：请求日志回写 CC Switch SQLite 改由后台 worker 完成，失败尝试不再走镜像；数据库锁/只读时快速熔断 300s，避免每次日志写入最多 4s 的重试占住代理线程。
- **降级预算**：`BRIDGE_MAX_FAILOVER_SECONDS`（默认 60s）限制单请求的失败重试总时长，避免坏渠道把一次请求拖到数分钟。
- **慢渠道让位（速度优先）**：`BRIDGE_PRIMARY_YIELD_ON_SLOW=1` 时，固定首选账号除了 EWMA 首字明显劣于最快健康渠道外，只要最近被标记为慢且存在更快健康备选，也会让位给动态路由；`BRIDGE_AFFINITY_YIELD_ON_SLOW=1`（默认）让会话粘滞不再把已经变慢的旧账号拖回第一位。实测：本地 sub2api EWMA 首字 107s 而官方 13.4s 时，请求会自动改走官方/更快的第三方。
- **首内容看门狗**：`BRIDGE_STREAM_FIRST_CONTENT_TIMEOUT_SECONDS`（默认 0=关闭，建议 30）开启后，若被选中的渠道已知明显慢于某个健康备选，桥最多等 `max(MIN, min(TIMEOUT, 最快备选 EWMA×FACTOR))` 秒首内容，等不到就取消该次上游请求、标记账号为慢并降级到下一个渠道，而不是像旧版本那样干等到上游超时（实测可把 90–280s 的等待压到预算+快渠道首字）。
- **启动时重置 inflight 计数**：`inflight` 存在 SQLite 里、由请求收尾时递减；进程被重启/杀掉会留下永远不减的计数，累积后会把健康账号误判成“并发已满”。`scripts/bridge_launcher.py` 启动时清零一次（单 worker 前提下安全），并把优雅关闭超时限制为 10s，避免长 SSE 拖住重启。

### 实测（2026-11-13，本机流量）

一次真实故障的优化前后对比（`本地 sub2api` 被上游限流、EWMA 首字 170s，另有 37–41% 请求被旧 peek 逻辑截断）：

| 指标 | 优化前 | 优化后 | 改善 |
| --- | --- | --- | --- |
| 同条件小流式探测 TTFB 中位 | 12039.9ms（3/3 截断空流） | 2141.3ms（3/3 完整完成） | 5.6× |
| 截断空流占比 | 41.2% | 5.3% | 7.8× |
| 有内容请求时长 p50 / p90 / max | 24.8s / 121.8s / 279.4s | 12.2s / 19.1s / 35.0s | 2.0× / 6.4× / 8.0× |
| 承载账号 | 本地 sub2api 69.9% | 快渠道 100%（sub2api 0%） | — |
| 桥自身开销（prep+reserve） | <6ms | <8ms | 仍非瓶颈 |

复盘：桥自身只占 <0.5%，真正的慢来自「钉在变慢渠道上干等」+「peek 超时截断上游流」。详细方法与数据见 `.run/speed/report.md`。

### 排查“桥变慢”的常见原因

| 现象 | 先看 | 说明 |
| --- | --- | --- |
| 首字慢，但 `X-Bridge-Timing` 的 `upstream` 很小 | 上游 `first_token_ms`、账号 tier | 模型思考/排队时间，桥无法优化；换渠道或降低 reasoning effort |
| 首字慢，`X-Bridge-Timing` 的 `upstream` 很大 | `/api/status` 的 `ttft_ms`、`last_error`、日志 `slow request` | 上游渠道排队/限流；开启 `BRIDGE_PRIMARY_YIELD_ON_SLOW` 与首内容看门狗后会自动让位给更快渠道，日志里会出现 `primary ... yields` / `no first content within ... budget` |
| 偶发多等 1–2s | 日志里的 `quota probe` / `official quota` | 旧版本在请求路径刷新额度，本版已异步化 |
| 失败请求整体特别久 | `blocked_reason`、上游重试次数 | 旧版本每次失败尝试可能被 CC Switch 镜像重试拖 4s，本版已移出请求路径 |

> `BRIDGE_TIMEOUT_SECONDS` 只限制单次上游请求；`BRIDGE_MAX_ATTEMPTS` 仍会放大总耗时，建议与降级预算一起使用。

## 会话看门狗

`scripts/codex_session_watchdog.py` 用于托管一个 Codex 任务会话，区分「任务完成」与「异常停止」：

```bash
.venv/bin/python scripts/codex_session_watchdog.py \
  --prompt "完成 xxx 任务" \
  --cwd /path/to/workspace \
  --max-restarts 3 \
  --log .run/watchdog.log --state .run/watchdog-state.json
```

- 退出码 `0` 且未出现失败标记 → `completed`，不再重启
- 非 0 退出、被信号终止、或输出出现 `exceeded retry limit` → `abnormal_stop`
- 异常时用 `codex exec resume <session_id>`（没有 id 时 `--last`）继续，指数退避，超过 `--max-restarts` 标记 `failed`
- 也支持 `--complete-marker TASK_COMPLETE`，由任务显式声明完成
- 状态文件记录 `attempts / status / exit_code / session_id`，日志为 JSON Lines

> 看门狗只能托管**由它启动**的会话；已经在跑的交互式会话无法中途接管。

## 路由看门狗（熔断 + 卡死自愈）

两个常见的"看起来像上游挂了"的故障会被自动处理，避免用户卡在
`exceeded retry limit, last status: 429`：

1. **CC Switch 熔断器**：连续失败后熔断（`所有供应商已熔断`），网络恢复后也要等 `circuit_timeout_seconds`（默认 60s）后的下一次请求才会半开探测。
2. **桥进程连接池卡死**：长跑进程（尤其是 macOS 睡眠唤醒/网络路由变化后）可能出现所有上游连接都报 `All connection attempts failed`，而主机网络其实正常。

`scripts/cc_breaker_watchdog.py` 常驻运行：

- 平时只轮询 CC Switch 日志，**零成本**；
- 看到 `FO-004` / `CB-001` / `CB-003` / `FWD-003`（含 `All connection attempts failed`）即进入修复模式，每 10s 用一次 `reasoning.effort=low` 小请求探测 `127.0.0.1:15721`；
- 只有 **HTTP 2xx 才算成功**（429/5xx 继续等）：熔断打开期间探测被直接拒绝（不花钱）；半开后第一次转发成功计 1 次，4s 后再成功一次即关闭熔断（`circuit_success_threshold=2`）；
- **不会中途放弃**：如果 15 分钟后仍未恢复（例如桥的上游还在 502），会切到每分钟一次的慢速探测，一直持续到熔断关闭为止。旧版在 15 分钟时就放弃并回到空闲，导致一次长时间上游故障（2026-11-08 10:19–13:05）后熔断一直开到下一个用户请求才恢复；
- 启动时如果日志尾部已看不到熔断事件，会读取 CC Switch 的 `provider_health` 作为兜底，避免历史熔断没被接管；
- 若探测持续返回 429 且错误里是 `All connection attempts failed`，同时桥 `/api/health` 与本地 sub2api 都可访问（说明是桥进程卡死而非断网），会自动用 `scripts/bridge_launcher.py` **重启桥进程**（30 分钟最多一次），再继续关闭熔断；
- 正常网络抖动下的恢复时间约为「熔断超时 + 20s」；上游长时间故障时也会一直自动重试，用户下一次请求不会被卡在 503。

```bash
nohup .venv/bin/python scripts/cc_breaker_watchdog.py >> .run/breaker-watchdog.out 2>&1 &
.venv/bin/python scripts/cc_breaker_watchdog.py --status     # 看门狗/熔断/桥/sub2api 状态
.venv/bin/python scripts/cc_breaker_watchdog.py --probe      # 手动探测一次（会真实调用一次模型）
.venv/bin/python scripts/cc_breaker_watchdog.py --no-restart-bridge  # 只修熔断，不自动重启桥
tail -f .run/breaker-watchdog.log                            # 事件日志
kill "$(cat .run/breaker-watchdog.pid)"                       # 停止看门狗
```

桥自身也有兜底：若连接池出现 `All connection attempts failed`，桥会自动重建共享 HTTP 客户端（`bridge/http_client.py` 的 `reset_async_client`），下一次请求即可恢复，无需重启进程。

### 登录自启（重启后链路自动恢复）

`scripts/boot_chain.sh` 是幂等的链路拉起脚本：OrbStack → 本地 sub2api，
只启动缺失的组件，不会重启健康进程。它由 LaunchAgent `com.shiyi.cc-switch-chain` 在登录时执行。

> 2026-12-16 起不再使用代理桥：`boot_chain.sh` 不再启动桥（`127.0.0.1:8000`）与熔断看门狗，
> 登录后只保证 OrbStack + 本地 sub2api（`127.0.0.1:18088`）；显示账号用的 15799 中继和 Codex 守护各有
> 独立 LaunchAgent。「CC Switch Bridge」已移出故障转移队列。桥相关脚本和 `.run` 日志保留，但不再常驻。

> 2026-11-11 事故：机器 11:35 重启后，桥 / 本地 sub2api / 看门狗都没有自动起来（CC Switch 会自启，
> 但它的 codex 代理路由只指向「CC Switch Bridge」）——连续 4 次连不上 `127.0.0.1:8000` 后熔断，
> Codex 报 `unexpected status 503 ... 所有供应商已熔断，无可用渠道`。

```bash
bash scripts/boot_chain.sh                     # 手动执行（幂等，链路正常时什么都不做）
tail -n 20 .run/boot-chain.log                 # 上次拉起结果
launchctl print gui/$(id -u)/com.shiyi.cc-switch-chain   # 查看登录项状态

# 安装 / 更新（plist 源文件在 scripts/ 下）
cp scripts/com.shiyi.cc-switch-chain.plist ~/Library/LaunchAgents/
launchctl bootout gui/$(id -u)/com.shiyi.cc-switch-chain 2>/dev/null
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.shiyi.cc-switch-chain.plist

# 卸载自启
launchctl bootout gui/$(id -u)/com.shiyi.cc-switch-chain
rm ~/Library/LaunchAgents/com.shiyi.cc-switch-chain.plist
```

> 说明：登录项不是直接用 `/bin/bash` 跑脚本——macOS 的「文档」文件夹 TCC 限制会拒绝未授权的
> bash 读取 `~/Documents`（报 `Operation not permitted`）。所以 plist 先用系统框架 Python 3.13
> （与中继 LaunchAgent 同一个解释器，已有文档访问权限）启动，再由此执行 `boot_chain.sh`。

## 保持 Codex 账号显示

CC Switch 每次代理接管都会把 `~/.codex/config.toml` 改写成自定义 provider，Codex 左下角就会显示 “CC Switch Bridge” 而不是 ChatGPT 账号。

`scripts/keep_codex_official.py` 每 10 秒检查一次配置，发现被改写就恢复为：

```toml
openai_base_url = "http://127.0.0.1:15721/v1"
```

同时保留 `model_provider` 为默认的 `openai`，这样 Codex 仍显示官方账号，请求继续经过 CC Switch 代理与桥。若 `auth.json` 丢失，会从最近的备份恢复。

```bash
nohup .venv/bin/python scripts/keep_codex_official.py >> .run/codex-config-watchdog.out 2>&1 &
```

> 该脚本对应旧的 15721（CC Switch 代理）方案；当前直连本地 sub2api 的方案见下一节，不要同时运行。

## ChatGPT 桌面端：自有账号登录 + 本地 sub2api 中转

目标：ChatGPT 桌面端（Codex）保持**自己的 ChatGPT 账号登录**，但模型请求实际走**本地 sub2api**（账号池/第三方渠道）。

> 2026-12-16：为在桌面端显示自己的 ChatGPT 账号与额度，15799 中继保持启用，Codex 使用 `official` 模式
> （默认 `openai` provider + `openai_base_url = "http://127.0.0.1:15799/v1"`）；`auth.json` 登录保留。
> 请求经中继换成 sub2api 的 `sk-` key 后转发到本地 sub2api `127.0.0.1:18088`，模型请求不走官方额度。
> 在 CC Switch 里重新切换/应用 Codex provider 可能把 config.toml 改回 custom 直连、丢掉账号显示；守护会提示。
>
> 本地 sub2api 的 OpenAI 账号池不支持 `gpt-6-luna`（上游会返回 `model_not_found`）；请使用
> `gpt-6.3-astra`、`gpt-5.6-sol` 等可用模型。周额度耗尽时官方登录仍可能把桌面端切到 Luna Reserve；
> 若出现相关失败请在模型菜单里选可用模型，或等官方额度恢复（守护会通知）。

链路由两部分组成：

```text
ChatGPT.app / codex  --(ChatGPT OAuth 或占位 token)-->  127.0.0.1:15799  --(sk- key)-->  sub2api 127.0.0.1:18088
                        scripts/codex_sub2api_relay.py                  sub2api 账号池
```

- `scripts/codex_sub2api_relay.py`：本机回环中继。它丢弃 Codex 带来的 ChatGPT 凭据，换成 sub2api 的 `sk-` key
  后转发（流式 SSE 原样透传）。密钥读 `~/.codex/sub2api_relay_key`（0600），上游默认 `http://127.0.0.1:18088`。
  通过 LaunchAgent `com.shiyi.codex-sub2api-relay` 常驻（`launchctl print gui/$(id -u)/com.shiyi.codex-sub2api-relay`）。
- `scripts/codex_account_mode.py`：在两种 Codex 配置间切换（`status` / `custom` / `official`），两种模式都保留
  `~/.codex/auth.json` 的账号登录与中继路由：

| 模式 | `~/.codex/config.toml` 形态 | 桌面端左下角 | 说明 |
| --- | --- | --- | --- |
| `custom` | `model_provider = "custom"` → `[model_providers.custom] base_url = "http://127.0.0.1:15799/v1"` | 显示 provider 名 `custom` | 不依赖 chatgpt.com，离线可用，发送不会被 workspace 策略拦截 |
| `official`（当前） | 默认 `openai` provider + `openai_base_url = "http://127.0.0.1:15799/v1"` | 显示账号（如 399@163.com） | 桌面端还会请求 `chatgpt.com` 的 workspace settings/policy；该域名不可达时会显示 “Couldn't load workspace settings” 并禁止发送 |

```bash
.venv/bin/python scripts/codex_account_mode.py status
.venv/bin/python scripts/codex_account_mode.py custom     # 或 official
# 切换后按 ⌘Q 退出并重开 ChatGPT.app
```

注意事项：

- sub2api 只认 `sk-` key，不认 ChatGPT OAuth，所以「桌面端显示自己的账号」与「流量走 sub2api」必须靠中继解耦；
  `official` 模式能否发送取决于 `chatgpt.com` 是否可达（VPN/tunnel 正常时可用）。
- CC Switch 里切换 provider 会重写 `~/.codex/config.toml`，切换后重新执行
  `codex_account_mode.py official`（显示账号）并重启 ChatGPT；守护会在模式漂移时提示。
  CC Switch 的「本地中转」provider key 也已同步为 sub2api 的同一把 key。
- 桌面端左下角的账号显示由 provider 决定：`custom` 模式显示 provider 名，但 `auth.json` 里的 ChatGPT 登录态仍然有效。

> 端口说明（2026-12-15）：本地 sub2api 网关现在只绑定 `127.0.0.1:18088`。
> 宿主机的 `:8080` 会被 OrbStack Linux 机器 `shop-release-roundtrip-20261129` 的 nginx 抢先占用，
> Docker 的 `8080:8080` 映射会被遮住：`/v1/models` 拿到管理页 HTML，POST 返回 405，大请求体返回 413。
> 不要再把本地 sub2api 改回宿主 `:8080`；管理页和 API 都从 `http://127.0.0.1:18088` 访问。

## 生产部署

### 直接运行

```bash
uv sync --frozen --no-dev
cp .env.example .env          # 设 DJANGO_DEBUG=0，并修改 SECRET_KEY / BRIDGE_TOKEN
uv run python manage.py migrate
uv run python manage.py collectstatic --noinput
uv run uvicorn cc_switch.asgi:application --host 127.0.0.1 --port 8000 --workers 1
```

- 内置 SQLite 与按进程的并发计数，建议 `--workers 1`；需要横向扩展时改用 PostgreSQL 并复核并发控制
- 生产环境必须设置 `DJANGO_ALLOWED_HOSTS`，HTTPS 域名还要设置 `DJANGO_CSRF_TRUSTED_ORIGINS`

### Nginx 反向代理（SSE 关键配置）

```nginx
location / {
    proxy_pass http://127.0.0.1:8000;
    proxy_http_version 1.1;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_buffering off;          # 必须关闭，否则流式响应会被缓冲
    proxy_read_timeout 600s;
}
```

### systemd

```ini
[Unit]
Description=CC Switch bridge
After=network.target

[Service]
WorkingDirectory=/opt/cc-switch
EnvironmentFile=/opt/cc-switch/.env
ExecStart=/opt/cc-switch/.venv/bin/uvicorn cc_switch.asgi:application --host 127.0.0.1 --port 8000 --workers 1
Restart=always

[Install]
WantedBy=multi-user.target
```

### Docker Compose

```bash
cp .env.example .env
docker compose up -d --build
docker compose logs -f
```

数据库持久化在 `bridge-data` 卷中；升级时重新 `docker compose up -d --build` 即可，容器启动会自动执行迁移。

## 环境变量

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `DJANGO_SECRET_KEY` | 开发占位值 | 生产必须修改 |
| `DJANGO_DEBUG` | `1` | 生产设为 `0` |
| `DJANGO_ALLOWED_HOSTS` | 空 | 逗号分隔 |
| `DJANGO_CSRF_TRUSTED_ORIGINS` | 空 | 部署 HTTPS 管理后台时填写 |
| `DJANGO_DB_PATH` | `db.sqlite3` | SQLite 文件路径，容器内为 `/data/db.sqlite3` |
| `BRIDGE_TOKEN` | 空 | **必填**，为空时拒绝所有代理请求 |
| `BRIDGE_ENCRYPTION_KEY` | 空 | 凭据加密口令 |
| `BRIDGE_RESERVE_RATIO` | `0.05` | 新建账号的默认保留比例（官方 0.05，第三方建议 0） |
| `BRIDGE_SAFETY_MARGIN` | `0.005` | 安全余量 |
| `BRIDGE_PROBE_TTL_SECONDS` | `300` | 余额查询缓存 |
| `BRIDGE_PROBE_REQUIRED` | `1` | 无余额数据时禁止路由 |
| `BRIDGE_CODEX_AUTH_PATH` | `~/.codex/auth.json` | 官方 ChatGPT 登录文件 |
| `BRIDGE_OFFICIAL_QUOTA_URL` | `https://chatgpt.com/backend-api/wham/usage` | 官方额度接口 |
| `BRIDGE_OFFICIAL_QUOTA_TTL_SECONDS` | `60` | 官方额度缓存时间 |
| `BRIDGE_PRIMARY_ACCOUNT_ID` | 空 | 固定首选账号的 uuid：可用时排在官方与所有第三方渠道之前；额度/并发/冷却不可用时才回落（慢请求惩罚不作用于它） |
| `BRIDGE_ROUTING_MODE` | `dynamic` | `dynamic` 动态评分 / `priority` 固定优先级 |
| `BRIDGE_WEIGHT_COST` / `WEIGHT_TTFT` / `WEIGHT_SPEED` / `WEIGHT_ERROR` | `0.20/0.50/0.25/0.05` | 动态评分权重（默认速度优先、价格为次） |
| `BRIDGE_WEIGHT_PRIORITY` | `0.05` | 优先级在评分中的权重 |
| `BRIDGE_STATS_MIN_SAMPLES` | `3` | 低于该样本数时给予探索加成 |
| `BRIDGE_SLOW_TTFT_MS` / `BRIDGE_SLOW_MIN_TPS` | `10000` / `15` | 慢请求判定阈值 |
| `BRIDGE_SLOW_PENALTY_SECONDS` | `600` | 慢请求后跳过该渠道的秒数 |
| `BRIDGE_OFFICIAL_PEEK_SECONDS` | `5` | 官方流转发前的校验窗口（秒） |
| `BRIDGE_OFFICIAL_OVERLOAD_COOLDOWN_SECONDS` | `30` | 官方明确过载后短暂跳过该模型的秒数（0 关闭） |
| `BRIDGE_ROTATION_MARGIN` | `0.5` | 相近候选的轮换范围 |
| `BRIDGE_EXPLORE_RATE` | `0.1` | 随机探索概率 |
| `BRIDGE_ROUTING_ALPHA` | `0.6` | 指标 EWMA 响应速度 |
| `BRIDGE_CC_SWITCH_MIRROR` | `1` | 把请求日志镜像到 CC Switch |
| `BRIDGE_CC_SWITCH_DB_PATH` | `~/.cc-switch/cc-switch.db` | CC Switch 数据库路径 |
| `BRIDGE_MAX_ATTEMPTS` | `100` | 单请求最多尝试次数（多轮循环，10 个账号约 10 轮） |
| `BRIDGE_RETRY_ROUND_DELAY` | `0.5` | 每轮之间的等待秒数 |
| `BRIDGE_POOL_MODE` | `1` | 上游为号池模式：失败只做秒级冷却，允许反复重试同渠道 |
| `BRIDGE_POOL_COOLDOWN_SECONDS` | `5` | 号池模式下单次失败的冷却秒数（429 翻倍） |
| `BRIDGE_TIMEOUT_SECONDS` | `600` | 上游超时 |
| `BRIDGE_CONNECT_TIMEOUT_SECONDS` | `20` | 建立上游连接超时 |
| `BRIDGE_STREAM_PEEK_SECONDS` | `2` | 流式请求转发前的校验窗口（秒），之后立即转发 |
| `BRIDGE_MAX_FAILOVER_SECONDS` | `60` | 单请求失败重试的总时间预算（0 不限） |
| `BRIDGE_QUOTA_REFRESH_IN_BACKGROUND` | `1` | 额度刷新放后台，不阻塞请求 |
| `BRIDGE_QUOTA_CHECK_INTERVAL_SECONDS` | `5` | 后台额度刷新任务的最小调度间隔 |
| `BRIDGE_HTTP_MAX_CONNECTIONS` / `BRIDGE_HTTP_MAX_KEEPALIVE` | `256` / `64` | 共享 keep-alive 连接池大小 |
| `BRIDGE_HTTP_KEEPALIVE_EXPIRY_SECONDS` | `90` | 空闲连接保持时间 |
| `BRIDGE_TIMING_LOG` | `0` | 把每请求的分段耗时写进日志（响应头 `X-Bridge-Timing` 始终返回） |
| `BRIDGE_PRIMARY_YIELD_ON_SLOW` | `0` | 固定首选账号明显慢（EWMA 首字超阈值，或最近被标记为慢且存在更快健康备选）时让回动态路由 |
| `BRIDGE_PRIMARY_YIELD_MIN_MS` / `BRIDGE_PRIMARY_YIELD_RATIO` | `15000` / `2.0` | 让路阈值：绝对首字延迟与相对最快渠道倍数 |
| `BRIDGE_AFFINITY_YIELD_ON_SLOW` | `1` | 会话粘滞账号变慢时不再被拖回第一位，交给动态路由（换号可能触发一次加密内容剥离/重试） |
| `BRIDGE_STREAM_FIRST_CONTENT_TIMEOUT_SECONDS` | `0` | 首内容看门狗开关/上限秒数（0 关闭，建议 30）：慢渠道等不到首内容就降级换号 |
| `BRIDGE_STREAM_FIRST_CONTENT_FACTOR` / `_MIN_SECONDS` | `2.0` / `15` | 看门狗预算 = `max(MIN, min(TIMEOUT, 最快备选 EWMA×FACTOR))` |
| `BRIDGE_CC_SWITCH_MIRROR_RETRIES` / `_RETRY_DELAY_SECONDS` | `4` / `0.25` | CC Switch 镜像回写重试次数/间隔（只读或锁死时自动熔断 300s） |

## 测试

```bash
uv run pytest
```

覆盖：响应头解析、保留线判定、官方/第三方路由顺序、预算累计、余额查询（DeepSeek 结构）、流式转发与用量记录。

## 许可证

本项目基于 [MIT License](LICENSE) 开源。
