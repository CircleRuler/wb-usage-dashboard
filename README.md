# WorkBuddy 用量看板

WorkBuddy 官方客户端（含国际版）的本机数据里有会话元信息、逐请求 Token 记录、上下文快照和积分记录。
这个 Skill 只读取本地数据，生成一份离线 HTML 看板——不联网、不上传、不写库。

## 能看什么

- **已记录 Token / 积分消耗**，以及按请求时间计算的今日、近 7 天用量
- **每日消耗柱状图**（按逐请求 usage 记录时间归日）
- **按模型分布**：输入、缓存命中、输出、总 Token、占比、请求数、会话数
- **会话明细**：已记录 Token、请求数、积分，以及上下文窗口占用率快照；有子代理用量时，Token 分开显示主会话、子代理和合计
- **数据覆盖提示**：明确标出哪些会话没有逐请求 Token 记录

## 统计口径

- Token 只来自 `projects/**/*.jsonl` 中携带 `providerData.usage` 的逐请求记录：
  既支持 `type="model-usage"` 独立事件，也支持 `message` / `function_call` 记录里内嵌的 usage
  （国际版 5.12.x 与国内版 5.13.x 的本地格式均已验证）。
  没有逐请求记录的会话不会拿 `session_usage.used` 去估算，看板中显示 `—`。
- 同一 `providerData.messageId` 的用量只计一次（缺失 messageId 时按记录 id 去重）；子代理会话的用量归到父会话，
  会话明细的 Token 列会分别显示主会话、子代理和合计（JSON 的会话行也提供 `main` / `subagent` 分项）。
- 总 Token = 输入 + 输出；输入包含缓存命中（`prompt_cache_hit_tokens` / `cached_tokens`），
  缓存命中单列展示，不再重复相加。
- 每日、今日、近 7 天全部按记录 `timestamp` 的本地日期归日；近 7 天含今天，共 7 个自然日。
- `session_usage.used / size` 只是最近一次上报的上下文占用快照，不是累计 Token，也不计入累计。
- 积分取 `session_usage.credit_json` 的会话级汇总，不按日期或模型拆分。
- 请求数 = 去重后的逐请求 usage 记录数（模型调用次数），不等同于计费请求数。

## 安装

把 `SKILL.md` 和 `scripts/` 放到 WorkBuddy 的技能目录：

```
~/.workbuddy-ai/skills/wb-usage/     # 国际版
~/.workbuddy/skills/wb-usage/        # 国内版
```

或者直接在客户端里用「导入技能」选择 `SKILL.md`。

## 使用

对 AI 说「查一下我的用量」即可触发。也可以手动运行：

```bash
python scripts/usage_report.py                      # 摘要 + 生成看板到当前目录
python scripts/usage_report.py -o report.html       # 指定输出路径
python scripts/usage_report.py --json               # 机器可读输出
```

Windows 下如果 `python` 不在 PATH，用 WorkBuddy 自带的托管 Python：

```bash
"C:/Users/<用户名>/.workbuddy-ai/binaries/python/versions/3.13.12/python.exe" scripts/usage_report.py
```

国内版默认数据目录是 `~/.workbuddy`，需要指定环境变量后运行：

```powershell
$env:WB_DATA_DIR = "$env:USERPROFILE\.workbuddy"
python scripts\usage_report.py
```

## 数据来源

默认读取 `~/.workbuddy-ai`（国际版；国内版为 `~/.workbuddy`），可用环境变量 `WB_DATA_DIR` 覆盖。

| 来源 | 字段 | 用途 |
| --- | --- | --- |
| `workbuddy.db` → `sessions` | `id` `title` `custom_title` `model` `created_at` `deleted_at` | 会话元信息 |
| `workbuddy.db` → `session_usage` | `used` `size` `updated_at` | **上下文占用快照**（`used / size` = 占用率） |
| `workbuddy.db` → `session_usage` | `credit_json` | 会话级积分：`{请求ID: 积分}` 映射，求和即该会话积分消耗 |
| `projects/**/*.jsonl` → 逐请求 usage | `timestamp`、`providerData.model`、`providerData.usage`、`providerData.rawUsage` | **逐请求 Token**、每日与模型分布、请求数（兼容 `type="model-usage"` 独立事件及 `message` / `function_call` 内嵌 usage） |

- 免费模型（如 `deepseek-v4.1-flash`）的 `credit_json` 为空，表示**确实不扣积分**，属正常现象。
- 读取数据库时仍会先复制一份快照，不锁原库。逐请求记录直接从本地 JSONL 流式读取，不修改任何文件。
- `--json` 从 schema v2 起结构有变化：`totals.tokens` 只统计逐请求 usage（不再只认 `model-usage` 事件类型），
  新增 `input_tokens` / `output_tokens` / `cached_tokens` / `uncached_input_tokens` / `requests` / `usage_sessions` /
  `context_sessions`，会话行新增 `has_usage_events`、`usage_models`、`main` / `subagent` 分项指标等字段，顶层新增 `coverage`
  （含 `usage_record_types` 记录类型计数、`subagent_usage_events` 等）。旧版的 `totals.sessions` 与 `totals.avg_tokens` 已移除。

## 测试

```bash
python -B -m unittest discover -s tests -v
```

回归测试在临时目录里构造合成数据库与 JSONL，不会读取真实用量。

## 设计取舍

- **零依赖**：只用 Python 标准库，不需要 pip 装任何东西
- **只读**：数据库先复制快照再打开；JSONL 只读；不写库、不联网
- **离线**：看板是单文件 HTML，无外部 CDN，断网可看
- **不伪造**：缺少逐请求记录的会话显示 `—`，并给出数据覆盖提示，不拿上下文快照冒充累计消耗

## 已知限制

- **Token 覆盖取决于本地留存**：只有本地会话 JSONL 中保留了逐请求 usage 的请求才能被统计；兼容
  `type="model-usage"` 独立事件及 `message` / `function_call` 内嵌 usage。被清理的旧记录无法还原，
  看板会在“数据覆盖”中显示识别到的文件/记录与未覆盖的会话，不拿上下文快照补数。
  因此看板的“已记录 Token”只代表本地可追溯的值，不是全部历史消耗，更不是官方账单。
- 看不到「剩余额度」——本地只有消耗记录，没有总额。
- 上下文占用快照会随对话继续变化；有新的逐请求 usage 记录后，重跑即可更新数字。
- 积分只能做会话级汇总：本地 `credit_json` 缺少可靠的逐请求时间与模型归属，因此不按日期或模型拆分。

## License

MIT
