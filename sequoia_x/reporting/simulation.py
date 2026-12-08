"""Daily paper orders, weekly reviews and a restartable in-environment scheduler.

python -m sequoia_x.reporting.simulation daily
python -m sequoia_x.reporting.simulation weekly
python -m sequoia_x.reporting.simulation daemon --send
"""

import argparse
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import os
from pathlib import Path
import sqlite3
import sys
import time
from zoneinfo import ZoneInfo

from dotenv import load_dotenv, dotenv_values

from .delivery import send_cards, validate_webhook, with_dashboard
from .dashboard import export_dashboard
from .market import MarketData, latest_session
from .fundamentals import Fundamentals
from .paper import PaperBook, weekly_cards, weekly_markdown
from .portfolios import LABELS, ensure_portfolios
from .report import DEFAULT_UNIVERSE, build_report, render_cards, render_markdown


def write_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(obj, ensure_ascii=False, indent=2, allow_nan=False))
    temp.replace(path)


class Simulation:
    def __init__(self, root: Path, valuations: Path | None = None, send: bool = False,
                 slippage_bps: str = "5", fee_per_order: str = "0", checkpoint=None):
        self.root = root
        marker = root / "_state" / "github-migration.json"
        if marker.exists() and not os.environ.get("GITHUB_ACTIONS") == "true":
            if json.loads(marker.read_text()).get("phase") == "github_active":
                raise RuntimeError("后台已由GitHub接管，禁止写入过期云端账本；预览请使用reporting入口")
        self.valuations_path = valuations
        self.send = send
        self.checkpoint = checkpoint
        self.book = PaperBook(root / "_state" / "paper.sqlite", slippage_bps, fee_per_order)
        self.provider = MarketData(root / "_state" / "cache")

    def portfolios(self, now):
        config = ensure_portfolios(self.root, now, str((self.book.slippage * 10000).normalize()), str(self.book.fee))
        technical = PaperBook(self.root / "_state/paper-technical.sqlite", str((self.book.slippage * 10000).normalize()),
                              str(self.book.fee), portfolio="technical")
        return config, {"strict_value": self.book, "technical": technical}

    def deliver(self, cards: list[dict]) -> dict:
        if not self.send:
            return {"status": "preview_only"}
        # Read local configuration fresh: load_dotenv(override=False) would keep stale
        # values previously loaded into the long-running daemon's environment.
        local = dotenv_values(".env")
        def setting(name):
            return local[name] if name in local else os.environ.get(name)
        webhook = setting("FEISHU_REPORT_WEBHOOK_URL") or setting("FEISHU_WEBHOOK_URL") or ""
        if not webhook:
            return {"status": "blocked_missing_webhook"}
        validate_webhook(webhook)
        cards = with_dashboard(cards, setting("FEISHU_DASHBOARD_URL"))
        return {"status": "attempted", **send_cards(
            cards, webhook, self.root / "_state" / "delivery.sqlite", setting("FEISHU_REPORT_SECRET"),
            checkpoint=self.checkpoint)}

    def daily(self, market: str = "both", now: datetime | None = None) -> dict:
        live_clock = now is None
        now = now or datetime.now(timezone.utc)
        valuations = (json.loads(self.valuations_path.read_text())
                      if self.valuations_path and self.valuations_path.exists() else {})
        markets = ["A", "US"] if market == "both" else [market]
        config, books = self.portfolios(now)
        output = []
        for code in markets:
            as_of = latest_session(code, now)
            automatic = Fundamentals(self.root / '_state/fundamentals.json').refresh(code, DEFAULT_UNIVERSE[code], as_of)
            inputs = {**automatic, **valuations}  # Explicit manual inputs take precedence.
            report = build_report({code: DEFAULT_UNIVERSE[code]}, self.provider, inputs, now=now)
            cards = render_cards(report)
            summaries, notes = {}, []
            for identity, book in books.items():
                label = LABELS[identity]
                if identity == "technical" and as_of < config["technical_first_signal"][code]:
                    summaries[identity] = {"not_started": True, "new_orders": 0, "complete": True}
                    notes.append(f"{label}：首个可登记信号日 {config['technical_first_signal'][code]}，不补建历史持仓。")
                    continue
                account = book.settle(code, as_of, self.provider)
                account["new_orders"] = book.register(report, now=datetime.now(timezone.utc) if live_clock else now)
                summaries[identity] = account
                with book.connect() as conn:
                    signals = conn.execute("SELECT symbol,execution_date,state FROM orders WHERE market=? AND signal_date=? ORDER BY symbol",
                                           (code, as_of)).fetchall()
                    account['orders'] = {r[0]: r[1] for r in conn.execute(
                        "SELECT state,COUNT(*) FROM orders WHERE market=? GROUP BY state", (code,))}
                state_names = {'filled': '已模拟成交', 'pending': '待成交',
                               'expired': '历史过期', 'unfilled': '未成交'}
                order_text = '，'.join(f"{state_names.get(state, state)} {count} 笔"
                                      for state, count in sorted(account['orders'].items())) or '暂无订单'
                note = (f"**{label}｜仅模拟**\n当日信号 {len(signals)} 笔，每只100股，下个交易日开盘模拟成交。\n"
                        f"累计订单：{order_text}；"
                        f"累计虚拟投入 {Decimal(account['contributed']):,.2f} {'CNY' if code=='A' else 'USD'}。\n"
                        f"滑点{book.slippage*10000:g}bp，手续费{book.fee:g}/笔；不含股息税费；同日去重，持有不卖。")
                if account['orders'].get('expired'):
                    note += '\n历史过期订单因错过预计成交日而保留，不追溯补买；累计数量不代表今日新增异常。'
                if account['errors']:
                    note += f"\n本次结算取数异常 {len(account['errors'])} 项，相关价格或成交待核验，详情见模拟账本报告。"
                if identity == "technical":
                    note += "\n依据量价确认信号；估值待核验不阻止登记，不代表基本面估值通过。"
                else:
                    note += "\n同时要求量价确认与估值安全边际通过。"
                if signals:
                    note += "\n" + "；".join(f"{r['symbol']} 100股，预计{r['execution_date']}（{r['state']}）" for r in signals)
                notes.append(note)
            summary = {**summaries["strict_value"], "portfolios": summaries,
                       "complete": all(x.get("complete") is True for x in summaries.values())}
            if report['markets'][0].get('execution_blocked_reason'):
                notes.append(report['markets'][0]['execution_blocked_reason'])
            note = "\n\n".join(notes)
            # Separate elements keep the additional independent portfolio note readable.
            for text in notes:
                cards[-1]["card"]["elements"].append({"tag": "div", "text": {"tag": "lark_md", "content": text}})
            directory = self.root / "paper" / "daily" / f"{as_of}-{code}"
            directory.mkdir(parents=True, exist_ok=True)
            write_json(directory / "report.json", report)
            write_json(directory / "paper.json", summary)
            write_json(directory / "cards.json", cards)
            (directory / "report.md").write_text(render_markdown(report) + "\n\n## 模拟记账\n\n" + note)
            summary["delivery"] = self.deliver(cards)
            write_json(directory / "paper.json", summary)
            output.append({"market": code, "as_of": as_of, "new_orders": summary["new_orders"],
                           "new_orders_by_portfolio": {key: value["new_orders"] for key, value in summaries.items()},
                           "report": str(directory / "report.md"), "delivery": summary["delivery"]})
        export_dashboard(self.root, self.root / "dashboard")
        return {"daily": output}

    def weekly(self, week_end: str | None = None, now: datetime | None = None) -> dict:
        now = now or datetime.now(timezone.utc)
        if week_end is None:
            local = now.astimezone(ZoneInfo("Asia/Shanghai")).date()
            week_end = str(local - timedelta(days=(local.weekday() - 4) % 7))
        config, books = self.portfolios(now)
        reviews = {}
        for identity, book in books.items():
            active = [market for market in ("A", "US") if identity == "strict_value" or
                      latest_session(market, now) >= config["technical_first_signal"][market]]
            for market in active:
                book.settle(market, latest_session(market, now), self.provider)
            review = book.weekly(week_end, provider=self.provider)
            review["portfolio"] = identity
            review["cost_policy"] = {"slippage_bps": str(book.slippage * 10000), "fee_per_order": str(book.fee)}
            if identity == "technical":
                review["markets"] = [g for g in review["markets"] if week_end >= config["technical_first_signal"][g["market"]]]
                review["not_started"] = not review["markets"]
            reviews[identity] = review
        report = {**reviews["strict_value"], "portfolios": reviews}
        cards = weekly_cards(report)
        directory = self.root / "paper" / "weekly" / week_end
        directory.mkdir(parents=True, exist_ok=True)
        write_json(directory / "review.json", report)
        write_json(directory / "cards.json", cards)
        (directory / "review.md").write_text(weekly_markdown(report))
        result = {"weekly": str(directory / "review.md"), "delivery": self.deliver(cards)}
        export_dashboard(self.root, self.root / "dashboard")
        return result


def due_jobs(now: datetime) -> list[tuple[str, str]]:
    """All times Shanghai: US Tue-Sat 07:30, A Mon-Fri 17:00, weekly Sat 09:00."""
    local = now.astimezone(ZoneInfo("Asia/Shanghai"))
    clock = (local.hour, local.minute)
    day = str(local.date())
    jobs = []
    if 1 <= local.weekday() <= 5 and clock >= (7, 30):
        jobs.append((day + ":daily_US", "US"))
    if local.weekday() <= 4 and clock >= (17, 0):
        jobs.append((day + ":daily_A", "A"))
    if local.weekday() == 5 and clock >= (9, 0):
        jobs.append((day + ":weekly", "weekly"))
    return jobs


def run_due(simulation: Simulation, now: datetime | None = None) -> list[dict]:
    now = now or datetime.now(timezone.utc)
    state = simulation.root / "_state"
    with sqlite3.connect(state / "schedule.sqlite", timeout=30) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS jobs (id TEXT PRIMARY KEY, state TEXT, started TEXT, outcome TEXT)")
        results = []
        for identity, kind in due_jobs(now):
            conn.execute("BEGIN IMMEDIATE")
            record = conn.execute("SELECT state,started FROM jobs WHERE id=?", (identity,)).fetchone()
            if record and (record[0] in {"done", "failed"} or (record[0] == "running" and
                    now - datetime.fromisoformat(record[1]) < timedelta(hours=6))):
                conn.commit()
                continue
            conn.execute("INSERT OR REPLACE INTO jobs VALUES (?, 'running', ?, '')", (identity, now.isoformat()))
            conn.commit()
            try:
                result = simulation.weekly(now=now) if kind == "weekly" else simulation.daily(kind, now=now)
                conn.execute("UPDATE jobs SET state='done',outcome=? WHERE id=?", (json.dumps(result), identity))
                results.append({"job": identity, **result})
            except Exception as exc:
                conn.execute("UPDATE jobs SET state='failed',outcome=? WHERE id=?", (type(exc).__name__, identity))
                results.append({"job": identity, "error": type(exc).__name__})
            conn.commit()
    return results


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="A股+美股每只100股模拟记账；绝不连接实盘账户")
    parser.add_argument("command", choices=["daily", "weekly", "run-due", "daemon"])
    parser.add_argument("--market", choices=["both", "A", "US"], default="both")
    parser.add_argument("--root", type=Path, default=Path("reports"))
    parser.add_argument("--valuations", type=Path, default=Path("valuations.local.json"),
                        help="默认读取本地估值文件；文件不存在时估值待核验，不登记买单")
    parser.add_argument("--week-end", help="周复盘截止日 YYYY-MM-DD；默认最近周五")
    parser.add_argument("--send", action="store_true", help="配置Webhook后尝试发送，否则记录缺失并保留本地报告")
    parser.add_argument("--slippage-bps", default="5")
    parser.add_argument("--fee-per-order", default="0")
    parser.add_argument("--poll-seconds", type=int, default=60)
    args = parser.parse_args(argv)
    load_dotenv()
    try:
        sim = Simulation(args.root, args.valuations, args.send, args.slippage_bps, args.fee_per_order)
        if args.command == "daily":
            result = sim.daily(args.market)
        elif args.command == "weekly":
            result = sim.weekly(args.week_end)
        elif args.command == "run-due":
            result = run_due(sim)
        else:
            if args.poll_seconds < 15:
                raise ValueError("定时轮询不得少于15秒")
            while True:
                now = datetime.now(timezone.utc)
                result = run_due(sim, now)
                write_json(args.root / "_state" / "scheduler-status.json", {
                    "heartbeat": now.isoformat(), "pid": os.getpid(),
                    "timezone": "Asia/Shanghai", "results": result,
                    "lifetime": "仅在当前云环境保持运行时有效，休眠或停止后不会自动唤醒"})
                if result:
                    print(json.dumps(result, ensure_ascii=False), flush=True)
                time.sleep(args.poll_seconds)
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except KeyboardInterrupt:
        return 0
    except Exception as exc:
        print(f"模拟任务失败（{type(exc).__name__}），敏感异常正文已隐藏", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
