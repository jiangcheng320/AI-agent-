"""Render a saved management snapshot as an offline, read-only HTML report."""
import argparse
from datetime import date
from html import escape
import json
from pathlib import Path
import sys

from .management_media import media_view
from .management_interruption import EVENT_LABELS, interruption_view

MAX_BYTES = 4 * 1024 * 1024
TYPES = {"article": "文章", "micro_post": "微头条", "video": "视频"}
ALERTS = {"PRODUCTION_UNAVAILABLE": "生产数据不可用", "FINANCE_UNAVAILABLE": "财务数据不可用",
          "BUDGET_UNAVAILABLE": "预算数据不可用", "STRATEGY_UNAVAILABLE": "策略数据不可用",
          "ACTIVE_RELEASE_HOLDS": "存在发布风险记录", "QUEUE_DATA_ISSUES": "队列数据异常",
          "FINANCE_INCOMPLETE": "财务期间或金额不完整", "BUDGET_ADMISSION_BLOCKED": "预算准入已冻结",
          "BILL_EVIDENCE_INCOMPLETE": "账单证据不完整", "STRATEGY_HISTORY_INCOMPLETE": "策略历史有缺口",
          "EXPERIMENT_REVIEW_UNAVAILABLE": "策略观察数据不可用",
          "EXPERIMENT_STOP_REVIEW": "存在需要停止复核的策略",
          "EXPERIMENT_OBSERVATION_INCOMPLETE": "策略观察数据不足",
          "MEDIA_HEALTH_UNAVAILABLE": "素材健康数据不可用", "MEDIA_PAYLOAD_INVALID": "素材台账存在损坏记录",
          "MEDIA_PAYLOAD_LEGACY_NULL": "素材台账存在历史缺失记录",
          "INTERRUPTION_AUDIT_UNAVAILABLE": "中断审计数据不可用",
          "INTERRUPTION_EVENTS_RECORDED": "存在历史中断事件记录",
          "INTERRUPTION_RECORD_INVALID": "中断审计存在无效记录",
          "INTERRUPTION_RECORD_INCOMPLETE": "中断审计存在未完成记录"}
SIGNALS = {"REVIEW_PERSISTENT_NEGATIVE_BALANCE": "持续负余额：复核投入",
           "REVIEW_POSITIVE_IMPROVING_BALANCE": "正余额改善：进一步验证",
           "REVIEW_DECLINING_BALANCE": "余额下降：复核策略", "OBSERVE_NO_CLEAR_TREND": "继续观察",
           "INSUFFICIENT_COMPARABLE_DATA": "可比数据不足"}


def _obj(value):
    return value if isinstance(value, dict) else {}


def _number(value, money=False):
    if type(value) is not int or abs(value) > 10**15 or (not money and value < 0):
        return "未知"
    if money:
        whole, fraction = divmod(abs(value), 100)
        return ("−" if value < 0 else "") + f"¥{whole:,}.{fraction:02d}"
    return f"{value:,}"


def _rows(items):
    return '<dl>' + ''.join(f'<div><dt>{escape(label)}</dt><dd>{escape(value)}</dd></div>' for label, value in items) + '</dl>'


def _panel(title, data, items, note):
    body = _rows(items) if data is not None else '<p class="warn">数据不可用或无效</p>'
    return f'<section><h2>{title}</h2>{body}<p class="note">{note}</p></section>'


def _day(value):
    if not isinstance(value, str) or date.fromisoformat(value).isoformat() != value:
        raise ValueError("invalid report date")
    return value


def render(report, runtime=None):
    if not isinstance(report, dict) or report.get("schema") != "management-snapshot-v1" or report.get("read_only") is not True:
        raise ValueError("read-only management snapshot required")
    if any(report.get(k) is not False for k in ("publish_authorized", "payment_authorized", "action_authorized")):
        raise ValueError("unexpected permission flags")
    day, start, end = (_day(report.get(k)) for k in ("generation_day", "start_date", "end_date"))
    if start > end or not isinstance(report.get("sections"), dict) or not isinstance(report.get("alerts"), list):
        raise ValueError("invalid snapshot structure")
    def data(name):
        section = _obj(report["sections"].get(name))
        value = section.get("data")
        return value if section.get("status") == "READ_OK" and isinstance(value, dict) else None
    p, f, b, s = (data(name) for name in ("production", "finance", "budget", "strategy"))
    pp, ff, bb, ss = map(_obj, (p, f, b, s))
    gen, ready, video = (_obj(pp.get(k)) for k in ("generated_scripts_by_type", "local_ready_candidates_by_type", "video_production"))
    totals = _obj(ff.get("declared_finance_subtotals"))
    budget = _obj(bb.get("budget_snapshot"))
    alerts = [ALERTS.get(x, "未识别告警") if isinstance(x, str) else "未识别告警" for x in report["alerts"][:100]]
    if len(report["alerts"]) > 100:
        alerts.append("还有未展示告警")
    for name, value in zip(("生产", "财务", "预算", "策略"), (p, f, b, s)):
        if value is None:
            alerts.append(name + "区块不可用")
    if runtime is not None and _obj(runtime).get("state") != "HEARTBEAT_FRESH":
        alerts.append("调度状态需复核")
    media = None
    if "media_health" in report:
        media, media_alerts = media_view(report["media_health"])
        alerts.extend(ALERTS[key] for key in media_alerts)
    interruption = None
    if "interruption_audit" in report:
        interruption, interruption_alerts = interruption_view(report["interruption_audit"])
        alerts.extend(ALERTS[key] for key in interruption_alerts)
    alert_html = '<ul>' + ''.join('<li>' + escape(x) + '</li>' for x in dict.fromkeys(alerts)) + '</ul>' if alerts else '<p>快照未列出告警；不代表系统健康。</p>'
    panels = [
        _panel("内容生产", p, [("队列任务", _number(pp.get("task_count")))] +
               [(label + "文案", _number(gen.get(kind))) for kind, label in TYPES.items()] +
               [(label + "本地候选", _number(ready.get(kind))) for kind, label in list(TYPES.items())[:2]] +
               [("视频回执已登记", _number(video.get("receipt_registered"))), ("发布风险记录", _number(pp.get("held_release_count")))],
               "文案按生成日；候选为全库当前状态。视频回执不代表终审。队列账户未核实。"),
        _panel("经营财务", f, [("归档声明收益小计", _number(_obj(totals.get("revenue")).get("actual_fen"), True)),
               ("归档声明成本小计", _number(_obj(totals.get("cost")).get("actual_fen"), True)),
               ("声明净额", _number(ff.get("declared_reconciled_net_fen"), True)),
               ("期间覆盖", "完整（本地归档）" if ff.get("archived_period_coverage_complete") is True else "不完整或未知")],
               "来源真实性未验证；小计可能不完整，不是已验收利润。"),
        _panel("预算控制", b, [("固定额度", _number(budget.get("cap_fen"), True)),
               ("已预留", _number(budget.get("reserved_fen"), True)), ("声明已结算", _number(budget.get("declared_settled_fen"), True)),
               ("剩余准入额度", _number(budget.get("remaining_admission_fen"), True)),
               ("未知费用笔数", _number(budget.get("unknown_count"))), ("超预留笔数", _number(budget.get("overrun_count"))),
               ("完整证据匹配成本", _number(bb.get("complete_locally_matched_cost_fen"), True))],
               "供应商账单未独立认证，预算与财务未对账，不能重复相加。"),
    ]
    if "media_health" in report:
        counts = _obj(media)
        panels.append(_panel("素材库结构健康", media, [
            ("扫描素材总数", _number(counts.get("row_count"))),
            ("结构正常", _number(counts.get("structurally_valid_count"))),
            ("损坏记录", _number(counts.get("invalid_count"))),
            ("历史缺失记录", _number(counts.get("legacy_null_count")))],
            "仅检查台账数据结构，不代表版权有效、文件完整或可发布，不执行修复。"))
    if "interruption_audit" in report:
        counts = _obj(interruption)
        events = _obj(counts.get("event_counts"))
        panels.append(_panel("中断审计", interruption, [
            ("扫描条目总数", _number(counts.get("entry_count"))),
            ("结构有效事件", _number(counts.get("valid_count"))),
            ("无效事件记录", _number(counts.get("invalid_count"))),
            ("未完成事件记录", _number(counts.get("incomplete_count")))] +
            [(label, _number(events.get(key))) for key, label in EVENT_LABELS.items()],
            "统计全部已扫描历史事件，不按财务期间过滤；事件可能属于同一次运行。未完成可能正在写入。仅结构检查，不认证真实性或运行健康，不执行修复。"))
    if "work_review" in ff:
        review = _obj(ff.get("work_review"))
        verified_shape = review.get("status") == "READ_OK" and review.get("action_authorized") is False
        counts = _obj(review.get("work_period_counts")) if verified_shape else {}
        panels.append(_panel("作品经营复核", review if verified_shape else None, [
            ("已复核归档期间", _number(review.get("period_count"))),
            ("负归属余额记录", _number(counts.get("REVIEW_NEGATIVE_ATTRIBUTED_BALANCE"))),
            ("零归属余额记录", _number(counts.get("REVIEW_ZERO_ATTRIBUTED_BALANCE"))),
            ("正归属余额记录", _number(counts.get("OBSERVE_POSITIVE_ATTRIBUTED_BALANCE"))),
            ("账目不足记录", _number(counts.get("INSUFFICIENT_ACCOUNTING"))),
            ("期间覆盖", "完整（本地归档）" if review.get("archived_period_coverage_complete") is True else "不完整或未知")],
            "按作品与期间的组合计数，同一作品可重复出现；仅复核声明归属余额，不代表净利润或长期亏损，不执行调整。"))
    signals = ss.get("review_signals_by_type")
    strategy = []
    if isinstance(signals, list):
        for row in signals[:100]:
            item = _obj(row)
            kind, signal = item.get("content_type"), item.get("signal")
            strategy.append((TYPES.get(kind, "未知体裁") if isinstance(kind, str) else "未知体裁",
                             SIGNALS.get(signal, "未知信号") if isinstance(signal, str) else "未知信号"))
    panels.append(_panel("策略复核", s, strategy or [("经营趋势", "未知或无可比记录")], "仅复核建议，不执行调整，不证明增收效果。"))
    if "review_signals_by_category" in ss:
        usable = ss.get("action_authorized") is False
        groups = ss.get("review_signals_by_category") if usable else None
        domains = []
        if isinstance(groups, list):
            for row in groups[:100]:
                item = _obj(row)
                label, signal = item.get("category"), item.get("signal")
                name = "未分类" if label is None else label if isinstance(label, str) and 0 < len(label) <= 80 and label.strip() == label else "未知领域"
                domains.append((name, SIGNALS.get(signal, "未知信号") if isinstance(signal, str) else "未知信号"))
            if len(groups) > 100:
                domains.append(("另有未展示领域", _number(len(groups) - 100)))
        panels.append(_panel("领域经营复核", s if usable else None,
                             domains or [("领域趋势", "未知或无可比记录")],
                             "按已提供作品分类比较声明归属余额；不是领域净利润，分类真实性与实际增收未验证，不自动调整选题。"))
    if "experiment_review" in report:
        section = _obj(report.get("experiment_review"))
        experiment = _obj(section.get("data"))
        usable = (section.get("status") == "READ_OK" and experiment.get("action_authorized") is False)
        counts = _obj(experiment.get("signal_counts")) if usable else {}
        costs = _obj(experiment.get("declared_cost_change_counts")) if usable else {}
        panels.append(_panel("经营策略观察", experiment if usable else None, [
            ("登记方案数", _number(experiment.get("proposal_count"))),
            ("建议停止复核", _number(counts.get("REVIEW_STOP"))),
            ("观察余额未下降", _number(counts.get("REVIEW_NONDECLINING_BALANCE"))),
            ("观察数据不足", _number(counts.get("INSUFFICIENT_OBSERVATION"))),
            ("声明成本下降方案", _number(costs.get("DECREASED"))),
            ("声明成本不变方案", _number(costs.get("UNCHANGED"))),
            ("声明成本上升方案", _number(costs.get("INCREASED"))),
            ("成本变化未知方案", _number(costs.get("UNKNOWN")))],
            "统计与所选日期相交的完整观察窗口；登记不证明实施，声明变化不证明策略效果，不执行启停。"))
    if runtime is not None:
        states = {"UNAVAILABLE": "状态库不可用", "STATE_UNKNOWN": "状态无法确认",
                  "STOPPED_RECORDED": "记录为已停止", "HEARTBEAT_STALE": "心跳过期",
                  "CLOCK_INCONSISTENT": "心跳时间异常", "STOP_REQUESTED": "已请求停止",
                  "HEARTBEAT_FRESH": "心跳新鲜（进程身份未核验）"}
        state = _obj(runtime).get("state")
        runtime_data = _obj(runtime)
        panels.append(_panel("调度状态", runtime_data, [
            ("状态", states.get(state, "状态无法确认") if isinstance(state, str) else "状态无法确认"),
            ("心跳年龄（秒）", _number(runtime_data.get("heartbeat_age_seconds"))),
            ("超时阈值（秒）", _number(runtime_data.get("stale_seconds")))],
            "仅为导出时读取的状态记录，不确认进程身份、任务执行或实时健康，不会重启调度。"))
    return '''<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<title>今日头条 V2 · 管理快照</title><style>
*{box-sizing:border-box}body{margin:0;background:#f1f5f9;color:#172b42;font:16px/1.6 system-ui,sans-serif}main{max-width:1100px;margin:auto;padding:24px}h1{font-size:26px;margin:0}h2{font-size:18px;margin:0 0 12px}header p{margin:8px 0;color:#46566b}.grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:16px}section,.alerts{background:white;border:1px solid #d6dee8;border-radius:12px;padding:18px;min-width:0}.alerts{margin:18px 0;border-left:5px solid #a65c13}.warn{color:#914b0c}dl{margin:0}dl div{display:flex;justify-content:space-between;gap:12px;border-bottom:1px solid #e6ebf1;padding:8px 0;flex-wrap:wrap}dt,dd{margin:0;overflow-wrap:anywhere}dd{font-weight:650;font-variant-numeric:tabular-nums}.note,footer{color:#46566b;font-size:14px}footer{padding:16px 0}@media(max-width:650px){main{padding:12px}.grid{grid-template-columns:minmax(0,1fr)}h1{font-size:22px}}
</style></head><body><main><header><h1>今日头条 V2 · 管理快照</h1><p>离线只读 · 非实时监控 · 无执行权限</p><p>''' + f'文案生成日：{day}；财务期间：{start} 至 {end}' + '''</p></header><div class="alerts"><h2>风险与数据提示</h2>''' + alert_html + '</div><div class="grid">' + ''.join(panels) + '''</div><footer>各数据源独立读取，非原子快照；系统健康、真实发布及真实盈利均未独立验证。请妥善保管本地报告。</footer></main></body></html>\n'''


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _invalid(value):
    raise ValueError("nonfinite JSON constant")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path)
    parser.add_argument("--scheduler-db", type=Path)
    parser.add_argument("--stale-seconds", type=int, default=180)
    args = parser.parse_args(argv)
    try:
        with args.snapshot.open("rb") as stream:
            raw = stream.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise ValueError("oversized snapshot")
        runtime = None
        if args.scheduler_db is not None:
            from .runtime_health import runtime_snapshot
            runtime = runtime_snapshot(args.scheduler_db, stale_seconds=args.stale_seconds)
        output = render(json.loads(raw.decode("utf-8"), object_pairs_hook=_unique, parse_constant=_invalid), runtime)
    except (OSError, ValueError, TypeError, OverflowError, RecursionError):
        print("invalid management snapshot", file=sys.stderr)
        return 2
    print(output, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
