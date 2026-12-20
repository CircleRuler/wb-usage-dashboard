#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
WorkBuddy 本地用量统计（只读）。

数据来源：
  - ~/.workbuddy-ai/workbuddy.db（或用 WB_DATA_DIR 指定数据目录）
  - ~/.workbuddy-ai/projects/**/*.jsonl 中的逐请求 usage：
    兼容 type="model-usage" 事件，以及 message / function_call 记录里的 providerData.usage

口径（schema v2）：
  - Token 只来自逐请求 usage 记录，按记录 timestamp 的本地日期归日；
    不使用 session_usage.used 估算或冒充累计 Token。
  - 逐请求记录按 providerData.messageId（缺失时用记录 id）去重。
  - session_usage.used / size 仅表示最近一次上报的上下文占用快照。
  - credit_json 仅做会话级积分汇总，不按日期或模型拆分。
  - 没有逐请求 usage 记录的会话明确标记为缺失，不参与 Token 统计。

为了不在客户端运行时干扰数据库（WAL 模式），先把 db / -wal / -shm 复制到临时目录再只读打开。

用法：
  python usage_report.py                # 输出摘要 + 生成 HTML 看板
  python usage_report.py --json         # 只输出 JSON
  python usage_report.py -o out.html    # 指定 HTML 输出路径
"""

import argparse
import html
import json
import math
import os
import re
import shutil
import sqlite3
import tempfile
from datetime import datetime, timedelta

HOME = os.path.expanduser("~")
DATA_DIR = os.environ.get("WB_DATA_DIR") or os.path.join(HOME, ".workbuddy-ai")
DB_NAME = "workbuddy.db"
METRIC_FIELDS = (
    "tokens",
    "input_tokens",
    "output_tokens",
    "cached_tokens",
    "uncached_input_tokens",
    "requests",
)


# ---------------------------------------------------------------- 数据库读取
def open_readonly_snapshot():
    """复制数据库快照并只读打开，避免锁库。"""
    src = os.path.join(DATA_DIR, DB_NAME)
    if not os.path.exists(src):
        raise SystemExit(f"找不到数据库：{src}")

    tmpdir = tempfile.mkdtemp(prefix="wb-usage-")
    dst = os.path.join(tmpdir, DB_NAME)
    shutil.copy2(src, dst)
    for suffix in ("-wal", "-shm"):
        p = src + suffix
        if os.path.exists(p):
            try:
                shutil.copy2(p, dst + suffix)
            except OSError:
                pass
    return sqlite3.connect(dst), tmpdir


def ts_to_dt(value):
    """兼容秒 / 毫秒时间戳；无法解析时返回 None。"""
    if value is None:
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    if v > 1e11:  # 毫秒
        v /= 1000.0
    try:
        return datetime.fromtimestamp(v)
    except (OverflowError, OSError, ValueError):
        return None


def table_columns(conn, table):
    try:
        return [d[0] for d in conn.execute(f"select * from {table} limit 1").description]
    except sqlite3.Error:
        return []


def load_sessions(conn):
    cols = table_columns(conn, "sessions")
    if not cols:
        return {}
    wanted = [c for c in ("id", "title", "custom_title", "model", "created_at",
                          "updated_at", "last_activity_at", "context_window",
                          "deleted_at", "cwd") if c in cols]
    sql = "select " + ", ".join(wanted) + " from sessions"
    out = {}
    for row in conn.execute(sql):
        rec = dict(zip(wanted, row))
        out[rec["id"]] = rec
    return out


def load_usage(conn):
    """会话级数据库汇总：上下文快照（used / size）与积分明细。"""
    cols = table_columns(conn, "session_usage")
    if not cols:
        return []
    out = []
    for row in conn.execute(
        "select session_id, used, size, updated_at, credit_json from session_usage"
    ):
        sid, used, size, updated_at, credit_json = row
        credits = 0.0
        if credit_json:
            try:
                detail = json.loads(credit_json)
                if isinstance(detail, dict):
                    for v in detail.values():
                        if isinstance(v, (int, float)) and not isinstance(v, bool):
                            credits += float(v)
            except (ValueError, TypeError):
                pass
        out.append({
            "session_id": sid,
            "used": int(used or 0),
            "size": int(size or 0),
            "updated_at": updated_at,
            "credits": round(credits, 2),
        })
    return out


# ---------------------------------------------------------------- 逐请求用量
def _number(value):
    """只接受有限数值，拒绝 bool / 字符串。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(v):
        return None
    return v


def _first_number(*values):
    for value in values:
        n = _number(value)
        if n is not None:
            return n
    return None


def _metrics_from_provider(provider_data):
    """从一条逐请求 usage 记录提取本次模型调用的 Token 指标。"""
    usage = provider_data.get("usage")
    if not isinstance(usage, dict):
        usage = {}
    raw = provider_data.get("rawUsage")
    if not isinstance(raw, dict):
        raw = {}

    inp = _first_number(usage.get("inputTokens"), raw.get("prompt_tokens"))
    out = _first_number(usage.get("outputTokens"), raw.get("completion_tokens"))
    total = _first_number(usage.get("totalTokens"), raw.get("total_tokens"))
    reqs = _first_number(usage.get("requests"))

    if inp is None:
        inp = max((total or 0) - (out or 0), 0) if total is not None else 0
    if out is None:
        out = max((total or 0) - inp, 0) if total is not None else 0
    if total is None:
        total = inp + out

    inp = max(0, int(inp))
    out = max(0, int(out))
    total = max(0, int(total))

    # 缓存命中是输入 Token 的子集，这里只作为细分指标，不额外累加到总 Token。
    cached = _first_number(raw.get("prompt_cache_hit_tokens"))
    raw_details = raw.get("prompt_tokens_details")
    if cached is None and isinstance(raw_details, dict):
        cached = _first_number(raw_details.get("cached_tokens"))
    if cached is None:
        details = usage.get("inputTokensDetails")
        if isinstance(details, list):
            cached_sum = 0.0
            found = False
            for item in details:
                if isinstance(item, dict):
                    n = _number(item.get("cached_tokens"))
                    if n is not None:
                        cached_sum += n
                        found = True
            if found:
                cached = cached_sum
    cached = max(0, int(cached or 0))
    cached = min(cached, inp)

    requests = int(reqs) if reqs is not None and reqs >= 1 else 1
    return {
        "tokens": total,
        "input_tokens": inp,
        "output_tokens": out,
        "cached_tokens": cached,
        "uncached_input_tokens": max(inp - cached, 0),
        "requests": max(1, requests),
    }


def _usage_model(provider_data):
    for key in ("model", "requestModelId", "requestModelName"):
        value = provider_data.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return "unknown"


def _looks_like_uuid(value):
    return len(value) == 36 and value.count("-") == 4


def _event_session_id(path, record, stem):
    """推断会话 ID；子代理记录归到父会话，其余用记录 sessionId / baggage / 文件名。"""
    parent = os.path.basename(os.path.dirname(path))
    if parent.lower() == "subagents":
        grand = os.path.basename(os.path.dirname(os.path.dirname(path)))
        if grand:
            return grand
    sid = record.get("sessionId")
    if isinstance(sid, str) and sid.strip():
        return sid.strip()
    meta = record.get("_meta")
    if isinstance(meta, dict):
        baggage = meta.get("baggage")
        if isinstance(baggage, str):
            for part in baggage.replace(",", ";").split(";"):
                part = part.strip()
                if part.startswith("codebuddy.session_id="):
                    value = part.split("=", 1)[1].strip()
                    if value:
                        return value
    if _looks_like_uuid(stem):
        return stem
    if _looks_like_uuid(parent):
        return parent
    return stem


def _is_subagent_event(path, provider_data):
    """判断一条逐请求记录是子代理的用量：providerData.isSubAgent 或 subagents 路径。"""
    if provider_data.get("isSubAgent") is True:
        return True
    return "subagents" in [part.lower() for part in path.split(os.sep)]


def _new_metrics():
    return {field: 0 for field in METRIC_FIELDS}


def _add_metrics(acc, item):
    for field in METRIC_FIELDS:
        acc[field] = int(acc.get(field, 0) or 0) + int(item.get(field, 0) or 0)


def _usage_provider_data(record):
    """返回带逐请求 usage 的 providerData；不适用时返回 None。

    兼容两种本地格式：
      - type="model-usage" 的独立事件（providerData.usage，缺失时回退 rawUsage）
      - message / function_call 等记录内嵌的 providerData.usage
    """
    provider_data = record.get("providerData")
    if not isinstance(provider_data, dict):
        provider_data = {}
    usage = provider_data.get("usage")
    looks_like_usage = isinstance(usage, dict) and any(
        key in usage for key in ("inputTokens", "outputTokens", "totalTokens")
    )
    if looks_like_usage:
        return provider_data
    if record.get("type") == "model-usage":
        return provider_data
    return None


def _usage_identity(path, line_no, record, provider_data):
    """优先用 messageId（同一消息的用量可能重复挂在 message / function_call 上）。"""
    message_id = provider_data.get("messageId")
    if isinstance(message_id, str) and message_id.strip():
        return "m:" + message_id.strip()
    record_id = record.get("id")
    if isinstance(record_id, str) and record_id.strip():
        return "r:" + record_id.strip()
    return "l:" + path + ":" + str(line_no)


def load_request_usage():
    """扫描 DATA_DIR/projects 下所有 JSONL，读取逐请求 usage 记录。

    兼容 type="model-usage" 事件，以及 message / function_call 记录里的
    providerData.usage。逐请求记录按 messageId（缺失时用记录 id）去重。
    """
    projects_dir = os.path.join(DATA_DIR, "projects")
    stats = {
        "projects_dir_exists": os.path.isdir(projects_dir),
        "transcript_files": 0,
        "files_with_usage": 0,
        "usage_event_records": 0,
        "usage_events": 0,
        "duplicate_events": 0,
        "malformed_usage_lines": 0,
        "events_without_timestamp": 0,
        "transcript_scan_errors": 0,
        "usage_record_types": {},
    }
    events = []
    if not stats["projects_dir_exists"]:
        return events, stats

    seen_usage = {}
    for root, dirs, files in os.walk(projects_dir):
        dirs.sort()
        files.sort()
        for name in files:
            if not name.lower().endswith(".jsonl"):
                continue
            path = os.path.join(root, name)
            stats["transcript_files"] += 1
            stem = os.path.splitext(name)[0]
            used_in_file = False
            try:
                with open(path, "r", encoding="utf-8", errors="replace") as fh:
                    for line_no, line in enumerate(fh, 1):
                        # 快路径：绝大多数消息行不含 usage，无需 JSON 解析。
                        if "usage" not in line:
                            continue
                        try:
                            record = json.loads(line)
                        except (ValueError, TypeError):
                            stats["malformed_usage_lines"] += 1
                            continue
                        if not isinstance(record, dict):
                            continue
                        provider_data = _usage_provider_data(record)
                        if provider_data is None:
                            continue

                        record_type = str(record.get("type") or "unknown")
                        stats["usage_event_records"] += 1
                        record_types = stats["usage_record_types"]
                        record_types[record_type] = record_types.get(record_type, 0) + 1

                        timestamp = ts_to_dt(record.get("timestamp"))
                        if timestamp is None:
                            stats["events_without_timestamp"] += 1
                        event = {
                            "session_id": _event_session_id(path, record, stem),
                            "model": _usage_model(provider_data),
                            "timestamp": timestamp,
                            "date": timestamp.strftime("%Y-%m-%d") if timestamp else None,
                            "is_subagent": _is_subagent_event(path, provider_data),
                        }
                        event.update(_metrics_from_provider(provider_data))

                        identity = _usage_identity(path, line_no, record, provider_data)
                        previous_index = seen_usage.get(identity)
                        if previous_index is not None:
                            stats["duplicate_events"] += 1
                            # 同一 messageId 若出现多次，保留 Token 更多的完整快照。
                            if event["tokens"] > events[previous_index]["tokens"]:
                                events[previous_index] = event
                            used_in_file = True
                            continue
                        seen_usage[identity] = len(events)
                        events.append(event)
                        used_in_file = True
            except OSError:
                stats["transcript_scan_errors"] += 1
                continue
            if used_in_file:
                stats["files_with_usage"] += 1
    stats["usage_events"] = len(events)
    return events, stats


# ---------------------------------------------------------------- 聚合
def build_report():
    conn, tmpdir = open_readonly_snapshot()
    try:
        sessions = load_sessions(conn)
        usage = load_usage(conn)
    finally:
        conn.close()
        shutil.rmtree(tmpdir, ignore_errors=True)

    events, coverage = load_request_usage()

    totals_metrics = _new_metrics()
    per_session = {}
    by_day = {}
    by_model = {}

    for ev in events:
        sid = ev["session_id"]
        ps = per_session.setdefault(
            sid,
            {"metrics": _new_metrics(), "main": _new_metrics(),
             "subagent": _new_metrics(), "models": {}, "last_ts": None},
        )
        _add_metrics(ps["metrics"], ev)
        _add_metrics(ps["subagent" if ev.get("is_subagent") else "main"], ev)
        _add_metrics(totals_metrics, ev)
        model_stats = ps["models"].setdefault(ev["model"], {"tokens": 0, "requests": 0})
        model_stats["tokens"] += ev["tokens"]
        model_stats["requests"] += ev["requests"]
        if ev["timestamp"] is not None and (
            ps["last_ts"] is None or ev["timestamp"] > ps["last_ts"]
        ):
            ps["last_ts"] = ev["timestamp"]

        if ev["date"]:
            bucket = by_day.setdefault(
                ev["date"], {"date": ev["date"], **_new_metrics(), "sessions": set()}
            )
            _add_metrics(bucket, ev)
            bucket["sessions"].add(sid)

        mbucket = by_model.setdefault(
            ev["model"], {"model": ev["model"], **_new_metrics(), "sessions": set()}
        )
        _add_metrics(mbucket, ev)
        mbucket["sessions"].add(sid)

    now = datetime.now()
    today = now.strftime("%Y-%m-%d")
    # 近 7 天 = 含今天在内的 7 个自然日（today - 6 天 至 today）。
    week_start = (now - timedelta(days=6)).strftime("%Y-%m-%d")
    today_tokens = sum(ev["tokens"] for ev in events if ev["date"] == today)
    week_tokens = sum(
        ev["tokens"] for ev in events
        if ev["date"] and week_start <= ev["date"] <= today
    )

    usage_by_id = {u["session_id"]: u for u in usage}
    rows = []
    for sid in set(usage_by_id) | set(per_session):
        u = usage_by_id.get(sid)
        s = sessions.get(sid, {})
        created = ts_to_dt(s.get("created_at"))
        if created is None and u:
            created = ts_to_dt(u.get("updated_at"))
        context_updated = ts_to_dt(u.get("updated_at")) if u else None
        ps = per_session.get(sid)
        last_usage_dt = ps["last_ts"] if ps else None
        db_last = ts_to_dt(s.get("last_activity_at")) or context_updated
        candidates = [d for d in (db_last, last_usage_dt) if d is not None]
        last_dt = max(candidates) if candidates else created

        metrics = ps["metrics"] if ps else _new_metrics()
        main_metrics = ps["main"] if ps else _new_metrics()
        subagent_metrics = ps["subagent"] if ps else _new_metrics()
        usage_models = []
        if ps:
            ordered = sorted(
                ps["models"].items(),
                key=lambda kv: (-kv[1]["tokens"], kv[0]),
            )
            usage_models = [name for name, _ in ordered]

        used = int(u["used"]) if u else None
        size = int(u["size"]) if u else None
        if u and size:
            percent = round(used / size * 100, 1)
        elif u:
            percent = 0.0
        else:
            percent = None

        title = s.get("custom_title") or s.get("title") or "(未命名会话)"
        rows.append({
            "session_id": sid,
            "short_id": sid[:8],
            "title": str(title)[:40],
            "model": s.get("model") or "unknown",
            "usage_models": usage_models,
            "date": created.strftime("%Y-%m-%d") if created else "unknown",
            "created": created.isoformat(timespec="seconds") if created else None,
            "last_active": last_dt.isoformat(timespec="seconds") if last_dt else None,
            "context_updated_at": context_updated.isoformat(timespec="seconds") if context_updated else None,
            "last_usage_at": last_usage_dt.isoformat(timespec="seconds") if last_usage_dt else None,
            "used": used,
            "size": size,
            "percent": percent,
            "credits": u["credits"] if u else None,
            "deleted": bool(s.get("deleted_at")),
            "has_usage_events": bool(ps),
            "main": main_metrics,
            "subagent": subagent_metrics,
            **metrics,
        })
    rows.sort(key=lambda r: r["last_active"] or "", reverse=True)

    by_day_list = []
    for bucket in by_day.values():
        bucket["sessions"] = len(bucket["sessions"])
        by_day_list.append(bucket)
    by_day_list.sort(key=lambda x: x["date"])

    by_model_list = []
    for bucket in by_model.values():
        bucket["sessions"] = len(bucket["sessions"])
        by_model_list.append(bucket)
    by_model_list.sort(key=lambda x: (-x["tokens"], -x["requests"], x["model"]))

    coverage = dict(coverage)
    coverage.update({
        "sessions_with_usage_events": len(per_session),
        "sessions_with_context_snapshot": len(usage),
        "sessions_with_snapshot_but_no_usage_events": sum(
            1 for u in usage if u["session_id"] not in per_session
        ),
        "sessions_with_usage_events_but_no_snapshot": sum(
            1 for sid in per_session if sid not in usage_by_id
        ),
        "subagent_usage_events": sum(1 for ev in events if ev.get("is_subagent")),
        "sessions_with_subagent_usage": sum(
            1 for ps in per_session.values() if ps["subagent"]["requests"] > 0
        ),
    })

    totals = dict(totals_metrics)
    totals.update({
        "credits": round(sum(u["credits"] for u in usage), 2),
        "today_tokens": today_tokens,
        "week_tokens": week_tokens,
        "usage_sessions": len(per_session),
        "context_sessions": len(usage),
        "sessions_without_usage": sum(
            1 for u in usage if u["session_id"] not in per_session
        ),
    })

    return {
        "schema_version": 2,
        "generated_at": now.isoformat(timespec="seconds"),
        "data_dir": DATA_DIR,
        "projects_dir": os.path.join(DATA_DIR, "projects"),
        "totals": totals,
        "sessions": rows,
        "by_day": by_day_list,
        "by_model": by_model_list,
        "coverage": coverage,
    }


# ---------------------------------------------------------------- 输出
def fmt_num(n):
    if n >= 1_000_000_000:
        return f"{n / 1_000_000_000:.2f}B"
    if n >= 1_000_000:
        return f"{n / 1_000_000:.2f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}K"
    return str(n)


def print_summary(rep):
    t = rep["totals"]
    c = rep["coverage"]
    print(f"数据来源：{rep['data_dir']}  (生成于 {rep['generated_at']})")
    print(f"逐请求来源：{rep['projects_dir']}  (扫描 {c['transcript_files']} 个 JSONL，识别 {c['usage_events']} 条逐请求 usage 记录)")
    print("-" * 72)
    print(f"已记录 Token  : {t['tokens']:,}  (输入 {t['input_tokens']:,} / 输出 {t['output_tokens']:,}；其中缓存命中 {t['cached_tokens']:,})")
    print(f"已记录模型调用: {t['requests']:,}  (覆盖 {t['usage_sessions']} 个会话)")
    print(f"今日 / 近7天  : {t['today_tokens']:,} / {t['week_tokens']:,} tokens（按请求时间）")
    print(f"累计积分      : {t['credits']:,.2f}  (数据库会话级汇总)")
    print(f"上下文快照    : {t['context_sessions']} 个会话（其中 {t['sessions_without_usage']} 个没有逐请求 Token 记录）")
    if t["sessions_without_usage"]:
        print("提示：没有逐请求 usage 的会话不计入 Token 统计，也不用 used 估算。")
    print("-" * 72)
    print(f"{'会话':<26}{'模型':<22}{'Token':>12}{'请求':>6}{'上下文':>8}{'积分':>9}")
    for r in rep["sessions"]:
        if r["has_usage_events"]:
            token_text = f"{r['tokens']:,}"
            req_text = str(r["requests"])
        else:
            token_text = "—"
            req_text = "—"
        ctx_text = f"{r['percent']:.1f}%" if r["percent"] is not None else "—"
        cred_text = f"{r['credits']:.2f}" if r["credits"] is not None else "—"
        model_text = ", ".join(r["usage_models"]) if r["usage_models"] else r["model"]
        print(f"{r['title'][:24]:<26}{model_text[:20]:<22}"
              f"{token_text:>12}{req_text:>6}{ctx_text:>8}{cred_text:>9}")


HTML_TMPL = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>WorkBuddy 用量看板</title>
<style>
  *{box-sizing:border-box;margin:0;padding:0}
  body{
    font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif;
    background:#0d1117;color:#e6edf3;padding:28px 32px 48px;line-height:1.5;
  }
  .wrap{max-width:1220px;margin:0 auto}
  header{display:flex;align-items:flex-end;justify-content:space-between;
    border-bottom:1px solid #21262d;padding-bottom:16px;margin-bottom:20px;flex-wrap:wrap;gap:8px}
  h1{font-size:21px;font-weight:600;letter-spacing:.2px}
  .sub{font-size:12px;color:#8b949e;margin-top:4px}
  .badge{font-size:11px;padding:3px 9px;border-radius:999px;border:1px solid #30363d;
    color:#8b949e;background:#161b22}
  .notice{margin:0 0 18px;padding:12px 16px;border:1px solid #263449;border-radius:8px;
    background:#101a26;color:#9db4c9;font-size:12px;line-height:1.8}
  .notice b{color:#c9d1d9;font-weight:600}
  .notice code,footer code{font-family:ui-monospace,SFMono-Regular,Consolas,monospace;font-size:11px;
    color:#c9d1d9;background:#161b22;padding:1px 4px;border-radius:3px}
  .cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));gap:14px;margin-bottom:26px}
  .card{background:#161b22;border:1px solid #21262d;border-radius:10px;padding:16px 18px}
  .card .k{font-size:12px;color:#8b949e;margin-bottom:8px}
  .card .v{font-size:26px;font-weight:600;font-variant-numeric:tabular-nums;letter-spacing:-.5px}
  .card .u{font-size:12px;color:#6e7681;margin-left:4px;font-weight:400}
  .card .s{font-size:11px;color:#6e7681;margin-top:8px;line-height:1.5}
  h2{font-size:14px;font-weight:600;color:#c9d1d9;margin:26px 0 12px}
  .panel{background:#161b22;border:1px solid #21262d;border-radius:10px;padding:18px;overflow-x:auto}
  .bars{display:flex;align-items:flex-end;gap:10px;height:180px;padding-top:8px}
  .bar-col{flex:1;display:flex;flex-direction:column;justify-content:flex-end;align-items:center;gap:6px;min-width:0}
  .bar{width:100%;max-width:54px;border-radius:4px 4px 0 0;
    background:linear-gradient(180deg,#3b82f6,#1d4ed8);transition:filter .15s}
  .bar:hover{filter:brightness(1.25)}
  .bar-lb{font-size:10px;color:#6e7681;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;max-width:100%}
  .bar-v{font-size:10px;color:#8b949e;font-variant-numeric:tabular-nums}
  table{width:100%;border-collapse:collapse;font-size:13px}
  th{text-align:left;font-size:11px;font-weight:500;color:#8b949e;text-transform:uppercase;
    letter-spacing:.6px;padding:8px 10px;border-bottom:1px solid #21262d;white-space:nowrap}
  td{padding:11px 10px;border-bottom:1px solid #1b2129;vertical-align:middle}
  tr:last-child td{border-bottom:none}
  tr:hover td{background:#1a2029}
  .num{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
  .mono{font-family:ui-monospace,SFMono-Regular,Consolas,monospace;font-size:11px;color:#8b949e}
  .tag{display:inline-block;font-size:11px;padding:2px 7px;border-radius:5px;
    background:#1f2937;color:#93c5fd;border:1px solid #263449;white-space:nowrap}
  .tag.warn{background:#2b1d1d;color:#fca5a5;border-color:#5b2c2c}
  .tags{display:flex;flex-wrap:wrap;gap:4px}
  .tok-split{display:inline-flex;flex-direction:column;align-items:flex-end;gap:3px;line-height:1.35;white-space:nowrap}
  .tok-line{display:flex;align-items:center;justify-content:flex-end;gap:6px;font-variant-numeric:tabular-nums}
  .tok-label{font-size:10px;line-height:1.5;padding:0 5px;border-radius:4px;border:1px solid #30363d;background:#0d1117;color:#8b949e}
  .tok-line.subagent .tok-label{color:#93c5fd;border-color:#263449;background:#111a26}
  .tok-total{font-size:10px;color:#6e7681;font-variant-numeric:tabular-nums}
  .muted{color:#6e7681}
  .pbar{height:5px;background:#21262d;border-radius:3px;overflow:hidden;min-width:80px}
  .pbar i{display:block;height:100%;background:linear-gradient(90deg,#2563eb,#60a5fa);border-radius:3px}
  .pbar.warn i{background:linear-gradient(90deg,#b45309,#f59e0b)}
  .pbar.danger i{background:linear-gradient(90deg,#b91c1c,#ef4444)}
  .flex-cell{display:flex;align-items:center;gap:8px}
  .pct{font-size:11px;color:#8b949e;min-width:42px;text-align:right;font-variant-numeric:tabular-nums}
  footer{margin-top:30px;font-size:11px;color:#6e7681;line-height:1.9;border-top:1px solid #21262d;padding-top:14px}
  footer b{color:#8b949e;font-weight:600}
  .empty{color:#6e7681;font-size:13px;padding:20px 0;text-align:center}
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div>
      <h1>WorkBuddy 用量看板</h1>
      <div class="sub">Token 来源：本地会话逐请求 usage 记录 · 生成于 __GEN__</div>
    </div>
    <div class="badge">离线统计 · 非官方账单</div>
  </header>

  __NOTICE__

  <div class="cards">
    <div class="card"><div class="k">已记录 Token</div>
      <div class="v" title="精确值：__T_TOKENS_EXACT__ tokens">__T_TOKENS__<span class="u">tokens</span></div>
      <div class="s">共 __T_TOKENS_EXACT__ tokens · 输入 __T_INPUT__ · 输出 __T_OUTPUT__ · 缓存命中 __T_CACHED__</div></div>
    <div class="card"><div class="k">今日 Token（按请求时间）</div>
      <div class="v">__T_TODAY__<span class="u">tokens</span></div></div>
    <div class="card"><div class="k">近 7 天 Token（含今天）</div>
      <div class="v">__T_WEEK__<span class="u">tokens</span></div></div>
    <div class="card"><div class="k">已记录模型调用</div>
      <div class="v">__T_REQ__<span class="u">次</span></div>
      <div class="s">覆盖 __T_USAGE_SESSIONS__ 个会话</div></div>
    <div class="card"><div class="k">累计积分（数据库）</div>
      <div class="v">__T_CREDITS__<span class="u">credits</span></div>
      <div class="s">会话级汇总，不按日期或模型拆分</div></div>
  </div>

  <h2>每日 Token 消耗（按请求时间）</h2>
  <div class="panel"><div class="bars">__BARS__</div></div>

  <h2>按模型分布（逐请求 usage）</h2>
  <div class="panel">
    <table>
      <thead><tr><th>模型</th><th class="num">输入（含缓存）</th><th class="num">其中缓存命中</th>
        <th class="num">输出</th><th class="num">总 Token</th><th class="num">占比</th>
        <th class="num">请求</th><th class="num">会话</th></tr></thead>
      <tbody>__MODEL_ROWS__</tbody>
    </table>
  </div>

  <h2>会话明细</h2>
  <div class="panel">
    <table>
      <thead><tr><th>会话</th><th>模型</th><th>最后活动</th><th>上下文占用快照</th>
        <th class="num">已记录 Token</th><th class="num">请求</th><th class="num">积分</th></tr></thead>
      <tbody>__SESSION_ROWS__</tbody>
    </table>
  </div>

  <footer>
    <b>Token：</b>来自本地会话 JSONL 中 <code>providerData.usage</code> 的逐请求记录（兼容 <code>model-usage</code> 事件及 <code>message</code> / <code>function_call</code> 内嵌 usage），
    按 <code>providerData.messageId</code>（缺失时用记录 id）去重，按记录 timestamp 的本地日期归日；
    总 Token = 输入 + 输出，输入包含缓存命中（缓存命中已单列，不再重复相加），请求数为去重后的逐请求记录数。<br>
    <b>上下文快照：</b><code>session_usage.used / size</code> 只是最近一次上报的上下文占用，不属于累计消耗，也不计入累计 Token。<br>
    <b>积分：</b>取 <code>session_usage.credit_json</code> 的会话级汇总；本地缺少逐请求归属信息，因此不按日期或模型拆分。<br>
    <b>数据覆盖：</b>扫描 __C_FILES__ 个 JSONL，识别 __C_EVENTS__ 条逐请求 usage 记录；__C_SNAPSHOTS__ 个有上下文快照的会话中，
    __C_MISSING__ 个没有逐请求记录，未参与 Token 统计，也不做估算。本地留存并非完整账单，数值仅供参考。
  </footer>
</div>
</body>
</html>
"""


def _esc(value):
    return html.escape(str(value), quote=True)


def _replace_placeholders(template, values):
    def substitute(match):
        token = match.group(0)
        return values.get(token, token)
    return re.sub(r"__[A-Z_]+__", substitute, template)


def _display_dt(value):
    if not value:
        return "—"
    return str(value).replace("T", " ")[:16]


def render_html(rep):
    t = rep["totals"]
    c = rep["coverage"]
    total_tokens = t["tokens"] or 1

    record_types = c.get("usage_record_types") or {}
    type_text = ""
    if record_types:
        type_parts = [
            f'{_esc(name)} {count}'
            for name, count in sorted(record_types.items(), key=lambda kv: (-kv[1], kv[0]))
        ]
        type_text = "（" + "、".join(type_parts) + "）"
    notice = (
        '<div class="notice"><b>数据覆盖：</b>'
        'Token 统计本地会话 JSONL 中携带 <code>providerData.usage</code> 的逐请求记录。'
        f'共扫描 {c["transcript_files"]} 个文件，识别到 {c["usage_events"]} 条去重后的 usage 记录{type_text}；'
        f'覆盖 {t["usage_sessions"]} 个会话。{t["context_sessions"]} 个有上下文快照的会话中，'
        f'有 {t["sessions_without_usage"]} 个没有逐请求记录，未计入 Token 统计。'
        '上下文占用快照单独展示，不用于推算累计 Token。</div>'
    )

    bars = []
    days = rep["by_day"][-14:]
    peak = max([d["tokens"] for d in days], default=0) or 1
    for d in days:
        h = max(2, int(d["tokens"] / peak * 150))
        tip = _esc(
            f'{d["date"]}：{d["tokens"]:,} tokens / {d["requests"]} 次模型调用 / {d["sessions"]} 个会话'
        )
        bars.append(
            f'<div class="bar-col" title="{tip}">'
            f'<div class="bar-v">{fmt_num(d["tokens"])}</div>'
            f'<div class="bar" style="height:{h}px"></div>'
            f'<div class="bar-lb">{_esc(d["date"][5:])}</div></div>'
        )
    if not bars:
        bars = ['<div class="empty">暂无带时间戳的逐请求 Token 记录</div>']

    model_rows = []
    for m in rep["by_model"]:
        share = m["tokens"] / total_tokens * 100
        model_rows.append(
            f'<tr><td><span class="tag">{_esc(m["model"])}</span></td>'
            f'<td class="num">{m["input_tokens"]:,}</td>'
            f'<td class="num">{m["cached_tokens"]:,}</td>'
            f'<td class="num">{m["output_tokens"]:,}</td>'
            f'<td class="num">{m["tokens"]:,}</td>'
            f'<td class="num">{share:.1f}%</td>'
            f'<td class="num">{m["requests"]}</td>'
            f'<td class="num">{m["sessions"]}</td></tr>'
        )
    if not model_rows:
        model_rows = ['<tr><td colspan="8" class="empty">暂无逐请求 usage 记录</td></tr>']

    session_rows = []
    for r in rep["sessions"]:
        if r["percent"] is not None:
            p = r["percent"]
            cls = "danger" if p >= 80 else ("warn" if p >= 50 else "")
            ctx_html = (
                f'<div class="flex-cell"><div class="pbar {cls}">'
                f'<i style="width:{min(p, 100):.1f}%"></i></div>'
                f'<span class="pct">{p:.1f}%</span></div>'
            )
        else:
            ctx_html = '<span class="muted">—</span>'

        title_html = _esc(r["title"])
        if r["deleted"]:
            title_html += '<div><span class="tag warn">已删除</span></div>'
        title_html += f'<div class="mono">{_esc(r["short_id"])}</div>'

        models = r["usage_models"] or ([r["model"]] if r["model"] else [])
        if models:
            model_html = '<div class="tags">' + "".join(
                f'<span class="tag">{_esc(m)}</span>' for m in models
            ) + '</div>'
        else:
            model_html = '<span class="muted">—</span>'

        if r["has_usage_events"]:
            main = r.get("main", {})
            subagent = r.get("subagent", {})
            total_tip = (
                f'合计 {r["tokens"]:,} tokens；输入 {r["input_tokens"]:,} / 输出 {r["output_tokens"]:,} / '
                f'缓存命中 {r["cached_tokens"]:,}'
            )
            has_subagent = subagent.get("requests", 0) > 0
            if has_subagent:
                split_tip = (
                    f'主会话 {main.get("tokens", 0):,} tokens（{main.get("requests", 0)} 次） / '
                    f'子代理 {subagent.get("tokens", 0):,} tokens（{subagent.get("requests", 0)} 次）；'
                    + total_tip
                )
                token_html = (
                    f'<div class="tok-split" title="{_esc(split_tip)}">'
                    f'<div class="tok-line"><span class="tok-label">主会话</span>'
                    f'<span>{main.get("tokens", 0):,}</span></div>'
                    f'<div class="tok-line subagent"><span class="tok-label">子代理</span>'
                    f'<span>{subagent.get("tokens", 0):,}</span></div>'
                    f'<div class="tok-total">合计 {r["tokens"]:,} tokens</div>'
                    '</div>'
                )
            else:
                token_html = f'<span title="{_esc(total_tip)}">{r["tokens"]:,}</span>'
            if has_subagent:
                req_html = (
                    f'<span title="主会话 {main.get("requests", 0)} 次 / 子代理 {subagent.get("requests", 0)} 次">'
                    f'{r["requests"]}</span>'
                )
            else:
                req_html = str(r["requests"])
        else:
            token_html = '<span class="muted" title="本地会话 JSONL 中没有带 usage 的记录">—</span>'
            req_html = '<span class="muted">—</span>'

        cred_html = (
            f'{r["credits"]:,.2f}' if r["credits"] is not None
            else '<span class="muted">—</span>'
        )
        session_rows.append(
            f'<tr><td>{title_html}</td>'
            f'<td>{model_html}</td>'
            f'<td class="mono">{_display_dt(r["last_active"])}</td>'
            f'<td>{ctx_html}</td>'
            f'<td class="num">{token_html}</td>'
            f'<td class="num">{req_html}</td>'
            f'<td class="num">{cred_html}</td></tr>'
        )
    if not session_rows:
        session_rows = ['<tr><td colspan="7" class="empty">暂无数据</td></tr>']

    values = {
        "__GEN__": _esc(rep["generated_at"].replace("T", " ")),
        "__NOTICE__": notice,
        "__T_TOKENS__": fmt_num(t["tokens"]),
        "__T_TOKENS_EXACT__": f'{t["tokens"]:,}',
        "__T_INPUT__": fmt_num(t["input_tokens"]),
        "__T_OUTPUT__": fmt_num(t["output_tokens"]),
        "__T_CACHED__": fmt_num(t["cached_tokens"]),
        "__T_TODAY__": f'{t["today_tokens"]:,}',
        "__T_WEEK__": f'{t["week_tokens"]:,}',
        "__T_REQ__": f'{t["requests"]:,}',
        "__T_USAGE_SESSIONS__": str(t["usage_sessions"]),
        "__T_CREDITS__": f'{t["credits"]:,.2f}',
        "__BARS__": "".join(bars),
        "__MODEL_ROWS__": "".join(model_rows),
        "__SESSION_ROWS__": "".join(session_rows),
        "__C_FILES__": str(c["transcript_files"]),
        "__C_EVENTS__": str(c["usage_events"]),
        "__C_SNAPSHOTS__": str(t["context_sessions"]),
        "__C_MISSING__": str(t["sessions_without_usage"]),
    }
    return _replace_placeholders(HTML_TMPL, values)


def main():
    ap = argparse.ArgumentParser(description="WorkBuddy 本地用量统计")
    ap.add_argument("-o", "--output", default=None, help="HTML 输出路径")
    ap.add_argument("--json", action="store_true", help="只输出 JSON")
    args = ap.parse_args()

    rep = build_report()

    if args.json:
        print(json.dumps(rep, ensure_ascii=False, indent=2))
        return

    print_summary(rep)
    out = args.output or os.path.join(os.getcwd(), "wb-usage-dashboard.html")
    out = os.path.abspath(out)
    with open(out, "w", encoding="utf-8") as f:
        f.write(render_html(rep))
    print("")
    print(f"看板已生成：{out}")


if __name__ == "__main__":
    main()
