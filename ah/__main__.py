"""CLI:  python -m ah <command>

  poll          按 config [data].source 拉一次数据（TSM 建议每 15 分钟一次，暴雪 API 每小时一次）
  tsm-import D  从存档目录 D（realm/<slug>/<epoch>.csv.gz, region/<region>/...）回填 TSM 历史
  tsm-find Q    在 TSM 数据里按名称搜物品 ID 和日均成交量
  rebuild       修改 watchlist 后，用已存的 TSM 数据重建分析表
  record        把今天的建议存档到 data/predictions/（run 会自动做，每天一次）
  validate      验证已到期的历史预测，打印准确度和偏差校正
  leadlag       美服领先信号（时间差）：打印模型和当前信号
  probe         （暴雪 API）列出 Forever 拍卖行和规则集，确认 config 里的路径/命名空间
  check-items   检查 watchlist 里每个物品 ID 在 Forever 中是否存在，并缓存名称
  report        生成 HTML 仪表盘
  run           poll + report（cron 里用这个）
  opps          在终端打印投资机会
  demo          用模拟数据生成演示数据库和仪表盘（不需要 API key）
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import sys
import time
from pathlib import Path

from . import analysis, report
from .config import load_settings
from .db import connect


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python -m ah", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=["probe", "check-items", "poll", "report", "run", "opps", "demo",
                                        "tsm-import", "tsm-find", "rebuild", "record", "validate", "leadlag", "migrate-raw"])
    ap.add_argument("args", nargs="*")
    ap.add_argument("--region", help="tsm-import 时存档的区域（默认取 config [tsm].region）")
    ap.add_argument("--now", help="分析的“当前时间”，ISO 格式；默认为现在（回放历史数据时用）")
    ap.add_argument("--db", help="覆盖 config 中的数据库路径")
    ap.add_argument("--house", type=int, help="拍卖行 ID（默认取数据最多的那个）")
    ap.add_argument("--out", help="仪表盘输出路径")
    a = ap.parse_args(argv)

    s = load_settings()
    db_path = Path(a.db) if a.db else s.path("storage", "db_path")
    out = Path(a.out) if a.out else s.path("report", "out_path")

    if a.command == "demo":
        from . import simulate
        db_path = Path(a.db) if a.db else db_path.with_name("demo.sqlite")
        db_path.unlink(missing_ok=True)
        con = connect(db_path)
        end = dt.datetime(2026, 11, 30, 10, tzinfo=dt.timezone.utc)
        simulate.run(s, con, dt.datetime(2026, 11, 5, tzinfo=dt.timezone.utc), end)
        p = report.render(con, s, int(end.timestamp()), out.with_name("demo_dashboard.html") if not a.out else out)
        print(f"演示仪表盘: {p}")
        return

    if a.command in ("probe", "check-items"):
        from .blizzard import Client
        from .ingest import list_houses
        api = s.api
        c = Client(api["region"], api["locale"])
        if a.command == "probe":
            st, body, _ = c.get("/data/wow/ruleset/index", c.ns(api["dynamic_namespace"]))
            print("rulesets:", st, json.dumps(body, ensure_ascii=False)[:800] if body else "")
            for h in list_houses(c, s):
                print(f"  house id={h['id']}  name={h.get('name')}")
            return
        con = connect(db_path)
        for w in s.watchlist:
            st, body, _ = c.get(f"/data/wow/item/{w.id}", c.ns(api["static_namespace"]))
            name = (body or {}).get("name")
            ok = st == 200
            con.execute("INSERT OR REPLACE INTO item_names VALUES (?,?,?)", (w.id, name, int(ok)))
            flag = "OK " if ok else "404"
            warn = "" if not ok or not name or name.lower() == w.name.lower() else f"  <- 名称不一致: {name}"
            print(f"{flag} {w.id:>6} {w.name}{warn}")
            time.sleep(0.05)
        con.commit()
        return

    con = connect(db_path)
    now = int(dt.datetime.fromisoformat(a.now).replace(tzinfo=dt.timezone.utc).timestamp()) if a.now else int(time.time())
    from . import tsm
    if a.command == "tsm-import":
        tsm.import_archive(s, con, Path(a.args[0]), a.region or s.raw.get("tsm", {}).get("region", "eu"))
        return
    if a.command == "tsm-find":
        for iid, name, mv, spd in tsm.find_items(con, " ".join(a.args)):
            print(f"{iid:>7}  {name:<40} 市场价 {((mv or 0)/1e4):>8.2f}g  全区日售 {spd if spd is not None else '–'}")
        return
    if a.command == "rebuild":
        con.execute("DELETE FROM item_hourly WHERE house_id IN (SELECT house_id FROM houses WHERE name LIKE '%(TSM)')")
        tsm.rematerialize(con, s)
        print("已重建")
        return
    if a.command in ("poll", "run"):
        src = s.raw.get("data", {}).get("source", "tsm")
        print(time.strftime("%Y-%m-%d %H:%M:%S"), f"开始轮询（{src}）")
        if src in ("tsm", "both"):
            tsm.poll(s, con)
        if src in ("blizzard", "both"):
            from .ingest import poll
            poll(s, con)
    if a.command in ("record", "run"):
        from . import validate
        validate.record(con, s, now)
    if a.command == "migrate-raw":
        # one-off: the first day stored US and EU realm snapshots of the same slug in one folder.
        # Known US ones (TSM updatedAt 2026-11-30T09:26:15/17Z) go to us/, everything else to eu/.
        import shutil
        root = Path(a.args[0] if a.args else "data/raw/tsm")
        us_ts = {"1796030775", "1796030777"}
        for p in list(root.glob("realm/*/*.csv*")):
            reg = "us" if p.name.split(".")[0] in us_ts else "eu"
            dst = root / reg / "realm" / p.parent.name / p.name
            dst.parent.mkdir(parents=True, exist_ok=True); shutil.move(p, dst)
        for p in list(root.glob("region/*/*.csv*")):
            dst = root / p.parent.name / "region" / p.name
            dst.parent.mkdir(parents=True, exist_ok=True); shutil.move(p, dst)
        for d in ("realm", "region"):
            shutil.rmtree(root / d, ignore_errors=True)
        print("migrated:", sorted(str(p.relative_to(root)) for p in root.rglob("*.csv.gz")))
        return
    if a.command == "leadlag":
        from . import leadlag
        sig = leadlag.signals(con, s, now)
        m = sig["model"]
        print(f"a(美服领先)={m['a']:.3f} 实测 {m['a_hat']} 区间 {m['a_ci']} 显著={m['us_lead_significant']} | "
              f"b(欧服回调)={m['b']:.3f} | 反向对照 {m['placebo_a']} | 样本 {m['n']} / {m['days']} 天 | 回测 {m['backtest']}")
        for hid, h in sig["houses"].items():
            print(f"== {h['slug']}  信号 {h['n_signals']} 个")
            for r in h["rows"][:20]:
                print(f"  {r['name'][:30]:30s} 美 {r['us_change']:+6.1%} 欧 {r['eu_change']:+6.1%} → 预测 {r['pred']:+6.1%}（{r['driver']}）扣费后 {r['net']:+6.1%}  {r['action']}")
        return
    if a.command == "validate":
        from . import validate
        v = validate.summary(con, s, now)
        print(f"已记录 {v['n_predictions']} 条，待验证 {v['n_pending']} 条，已验证 {v['n_groups']} 组")
        if v["buy_hit_rate"] is not None:
            print(f"买入建议命中率 {v['buy_hit_rate']:.0%}，预测平均收益 {v['buy_pred_return']:+.1%}，实际 {v['buy_real_return']:+.1%}，平均绝对误差 {v['mae']:.1%}")
        for k in v["keys"]:
            print(f"  {k['key']:32s} n={k['n']:3d} 预测 {k['pred_return']:+.1%} 实际 {k['real_return']:+.1%} "
                  f"偏差 {math.exp(k['bias']) - 1:+.1%} → 校正 {math.exp(k['correction']) - 1:+.1%}")
        return
    if a.command in ("report", "run"):
        print("仪表盘:", report.render(con, s, now, out))
    if a.command == "opps":
        h = a.house or analysis.default_house(con)
        if h is None:
            sys.exit("数据库里还没有数据，先运行 poll")
        for o in analysis.opportunities(con, s, h, now):
            if o["action"] == "不划算":
                continue
            print(f"[{o['action']}] {o['item']} ← {o['event']} | 现价 {o['price_now']/1e4:.2f}g 目标 {o['target']/1e4:.2f}g "
                  f"净收益 {o['net_return']:+.0%} | 买入截止 {o['buy_by']} 卖出 {o['sell_window'][0]}→{o['sell_window'][1]} | "
                  f"日均成交 {o['daily_volume']} 建议 ≤{o['suggested_qty']} 件 | {o['expected_src']} 置信 {o['confidence']}")


if __name__ == "__main__":
    main()
