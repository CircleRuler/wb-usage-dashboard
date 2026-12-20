---
name: wb-usage
slug: wb-usage-dashboard
displayName: WorkBuddy 用量看板
version: 1.1.2
summary: 读取本机 WorkBuddy 数据库与会话逐请求用量记录，统计 Token 与积分消耗，生成离线 HTML 看板
description: 统计本机 WorkBuddy 已记录的逐请求 Token 用量与积分消耗，生成离线用量看板。当用户问"我用了多少 token""额度还剩多少""用量统计""哪个模型烧得多""这周花了多少积分"时使用。
description_zh: "查看本机 WorkBuddy 逐请求 Token 用量与积分消耗，生成离线看板"
description_en: "Inspect local WorkBuddy per-request token usage and credit consumption"
license: MIT
tags:
  - usage
  - token
  - dashboard
  - cost
---

# WorkBuddy 用量看板

官方客户端（含国际版）的本机数据库里存着会话元信息、积分和最近一次上下文快照；会话 JSONL 里还可能有逐请求 usage（`model-usage` 独立事件，或 `message` / `function_call` 内嵌的 `providerData.usage`）。
本技能只读取本地数据，生成一份离线看板，不联网、不上传、不写库。

## 数据来源

默认数据目录为 `~/.workbuddy-ai`（国内版为 `~/.workbuddy`），可用环境变量 `WB_DATA_DIR` 指定。

| 来源 | 字段 | 含义 |
| --- | --- | --- |
| `workbuddy.db` → `sessions` | `id` `title` `model` `created_at` `deleted_at` | 会话元信息 |
| `workbuddy.db` → `session_usage` | `used` `size` `updated_at` | **最近一次上下文占用快照**（`used / size` = 占用率），不是累计 Token |
| `workbuddy.db` → `session_usage` | `credit_json` | `{请求ID: 积分}` 映射，求和为该会话积分消耗；免费模型为空表示确实不扣积分 |
| `projects/**/*.jsonl` → 逐请求 usage | `timestamp`、`providerData.model`、`providerData.usage`、`providerData.rawUsage` | **逐请求 Token**、每日与模型分布、请求数；兼容 `type="model-usage"` 独立事件和 `message` / `function_call` 内嵌 usage |

## Token 口径（v1.1+ / JSON schema v2）

- 累计 Token、今日/近 7 天、每日柱状图、按模型分布和请求数**只取逐请求 usage 记录**：
  `type="model-usage"` 独立事件，或 `message` / `function_call` 记录里的 `providerData.usage`。
  国内版 5.13.x 使用后一种内嵌格式，不能只搜 `model-usage` 类型。
- 同一 `providerData.messageId` 的用量只计一次（缺失时按记录 id 去重）；子代理记录归到父会话。
  会话明细的 Token 列对有子代理的会话分别显示「主会话」「子代理」「合计」，JSON 会话行提供 `main` / `subagent` 分项。
- 总 Token = 输入 + 输出；输入包含缓存命中，缓存命中只作为细分指标展示，不重复相加。
- 归日使用记录 `timestamp` 的本地日期；近 7 天包含今天，共 7 个自然日。
- 没有逐请求 usage 的会话在 Token/请求列显示 `—`，不拿 `session_usage.used` 估算，也不计入累计。
- 积分只在会话级汇总，不按日期或模型拆分。请求数 = 去重后的逐请求 usage 记录数，不等同于计费请求数。
- 本地留存并不完整：只有保留逐请求 usage 的请求才可统计，看板会给出数据覆盖提示与记录类型计数。

## 使用方法

```bash
python <skill_dir>/scripts/usage_report.py                     # 摘要 + 生成看板
python <skill_dir>/scripts/usage_report.py -o <输出路径>.html   # 指定输出位置
python <skill_dir>/scripts/usage_report.py --json              # 机器可读输出（schema v2）
```

Windows 下用托管 Python：

```bash
"C:/Users/<用户名>/.workbuddy-ai/binaries/python/versions/3.13.12/python.exe" \
  "<skill_dir>/scripts/usage_report.py" -o "<工作区>/wb-usage-dashboard.html"
```

## 输出

1. **终端摘要**：已记录 Token（输入 / 输出 / 缓存命中）、模型调用数、积分、上下文快照会话数、今日 / 近 7 天，以及逐会话明细
2. **HTML 看板**：数据覆盖提示 + 指标卡 + 每日柱状图 + 按模型分布 + 会话明细（含上下文占用快照进度条；有子代理时 Token 按主会话/子代理/合计分开显示）

生成后用 `present_files` 把 HTML 打开给用户看。

## 注意事项

- 脚本会先把 `workbuddy.db` 及 `-wal` / `-shm` 复制到临时目录再只读打开，不会锁库，可在客户端运行时安全执行
- 逐请求记录从 `projects/**/*.jsonl` 只读流式解析；兼容独立 `model-usage` 事件和内嵌在 `message` / `function_call` 的 usage，按 `providerData.messageId`（缺失时用记录 id）去重
- **不是官方账单**：本地没有逐请求记录的会话不参与 Token 统计，也不做估算；不要拿看板数字声称是完整历史消耗
- 有逐请求 usage 的会话有新记录后，重跑即可更新数字；没有记录的历史会话无法从 `used` 还原
- 若数据目录不在默认位置，用环境变量 `WB_DATA_DIR` 指定；目录下没有逐请求记录时，Token 会显示为 0 并给出覆盖提示
- 若用户要跨账号/跨版本（国内版 `~/.workbuddy` 与国际版 `~/.workbuddy-ai`）对比或迁移，可建议社区工具 `Harvey-Will/workbuddy-tools`（第三方，需自行评估）
