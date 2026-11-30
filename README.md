# forever-ah：WoW Forever 拍卖行行情与事件投资分析

定期拉取 Forever 拍卖行价格（默认用 TSM 的免费公开数据，也可以用暴雪 API），剔除异常值，画出日内、周、月走势和日内时段规律；再把价格和游戏事件日历（团本开放、暗月马戏团、节日、战场假日）做关联映射，给出买入/卖出建议。附带一个 MCP server，Claude 可以直接查询。

核心代码只依赖 Python 3.11+ 标准库；只有 MCP server 需要 `pip install mcp`。

## 两种数据源

| | **TSM 免费公开数据（默认）** | 暴雪 Battle.net API |
|---|---|---|
| 需要什么 | 什么都不需要，不用账号、key，也没有频率限制 | 开发者账号 + client id/secret |
| 价格粒度 | TSM 每 3–12 小时更新一次单个拍卖行的数据（实测多为 6–9 小时） | 每小时一份完整挂单快照 |
| 异常剔除 | TSM 的 `recent`/`marketValue` 已按数量加权去掉异常；本工具再加一道：`recent` 偏离市场价 2.5 倍以上视为尖刺 | 本工具自己做（MAD + 孤单低价单规则） |
| 成交量 | TSM 区域每日 soldPerDay / saleRate（基于玩家真实成交，较准，但是全区数据）| 用相邻快照推断（有误差）|

`config.toml` 里的 `[data].source` 设为 `tsm` / `blizzard` / `both`。

## 快速开始（TSM 模式）

```bash
cp config.example.toml config.toml      # 默认 source = "tsm", region = "eu", realms = ["pvp-alliance", "pvp-horde"]
python3 -m ah run                       # 拉一次 + 生成 out/dashboard.html
python3 -m ah opps                      # 在终端看投资机会
python3 -m ah tsm-find Lotus            # 按名称找物品 ID，用于补充 watchlist.toml
```

TSM 文件每几小时才变一次，所以**每 15 分钟检查一次**最稳，能抓到每一份新快照；没变化时什么也不写。

```
*/15 * * * * cd /path/to/forever-ah && /usr/bin/python3 -m ah run >> data/cron.log 2>&1
```

### 不想自己开机器：GitHub Actions

`.github/workflows/collect.yml` 已经写好：把项目推到一个 GitHub 仓库后，它会每 30 分钟拉一次数据，重建仪表盘并发布到 GitHub Pages，你用手机打开网页就能看。TSM 原始快照**不进仓库**，而是存在 Actions 缓存里，只有这个仓库的工作流能读取。另一个存档项目提到 TSM 的条款不允许批量转发这些数据；缓存只要每周有运行就不会过期，上限 10GB。只有我们自己的预测日志 `data/predictions/` 会提交进仓库。公开仓库的 Actions 分钟数不限；私有仓库每月免费 2000 分钟，按这个频率会超，可以把频率改成每小时一次。

### 回填历史

欧服没有现成的历史存档，只能从你开始运行时积累。如果想先拿美服历史练手，可以用社区存档（Normal-Alliance，约 2 周）：

```bash
git clone --depth 1 --branch data https://github.com/physixtential/wowforever-tsm-public /tmp/tsm-us
python3 -m ah tsm-import /tmp/tsm-us --region us --db data/us.sqlite
python3 -m ah report --db data/us.sqlite --out out/us.html
```

修改 watchlist 之后运行 `python3 -m ah rebuild`，用已经存下的数据重新计算。

## 暴雪 API 模式

```bash
# 在 https://develop.battle.net 创建一个 API client（账号需绑定验证器）
export BLIZZARD_CLIENT_ID=xxx BLIZZARD_CLIENT_SECRET=yyy
# config.toml: [data] source = "blizzard"（或 "both"）
python3 -m ah probe           # 列出规则集和拍卖行，确认路径和命名空间可用
python3 -m ah check-items     # 检查 watchlist 里的物品 ID 在 Forever 中是否存在
python3 -m ah run             # 用 cron 每小时运行
```

模拟数据演示（不需要任何 key）：`python3 -m ah demo`。

## 接入 Claude（MCP）

```bash
pip install mcp
```

Claude Desktop 的 `claude_desktop_config.json`：

```json
"mcpServers": {
  "forever-ah": {
    "command": "python3",
    "args": ["/path/to/forever-ah/mcp_server.py"],
    "env": {"BLIZZARD_CLIENT_ID": "xxx", "BLIZZARD_CLIENT_SECRET": "yyy"}
  }
}
```

提供的工具：`get_price`、`get_history`（24h/7d/30d）、`list_events`、`get_correlation_map`、`get_opportunities`、`poll_now`、`list_items`、`list_houses`。接好之后可以直接问 Claude 诸如“团本开放前该囤什么？”“Black Lotus 这周走势怎么样？”。想先用演示数据试，设置 `FOREVER_AH_DB=data/demo.sqlite`。

## 价格是怎么算的（暴雪 API 模式）

TSM 模式直接用 TSM 的 `recent`（最新一次扫描的市场价）作为价格，`marketValue` 作为平滑参考，`minBuyout`（原始最低一口价，含诱饵单）只画成灰点供参考。下表说明暴雪 API 模式下的算法。

暴雪 API 只给**当前挂单**，不给成交记录，所以“成交价”只能推断：

| 指标 | 含义 |
|---|---|
| `min_ask` | 原始最低挂单价，未过滤，仅作参考 |
| 异常剔除 | 对数价格偏离加权中位数超过 3×MAD 的挂单剔除（包括虚高的和极低的）；再把低于中位数 50% 的“孤单”低价单剔除（只有 1–2 条，或总量不到 2%）。如果极低价背后有真实的大量供给，它就是市场价，会保留 |
| `market_ask` | 剔除异常后，最便宜的 15% 存量的加权均价（类似 TSM 的 market value） |
| `trade_price` | 对比相邻两次快照：剩余时间还长（LONG / VERY_LONG）却消失的挂单视为被买走，可堆叠商品数量减少的部分也算成交；**比仍在售的挂单更贵的消失单视为卖家撤单重挂，不计入**（买家总是先买最便宜的）。对这些推断成交再做一次 MAD 去噪，取数量加权中位数 |
| `price`（主价格） | 当小时推断成交 ≥ 3 笔时用 `trade_price`，否则用 `market_ask` |

月线用每日 `price` 的中位数，阴影区是当日 10%–90% 的区间。

## 事件关联与投资建议

- `events.toml`：事件日历 + 先验映射，即“哪类事件会让带哪个标签的物品涨多少”。已预填 12/7 暗月马戏团（莫高雷）、12/9 团本开放（官方路线图日期，欧服可能晚一天，以游戏内为准）、冬幕节（按经典服惯例推算），以及 2027 年上半年按“每月第一个周六之后的周一”推算的暗月马戏团。**Forever 的战场假日日历还没公布**，文件里留了模板。
- `watchlist.toml`：关注的物品和它们的标签（raid_consumables、dmf_turnin、fire_resist……）。
- **关联映射**：每个事件结束后，自动计算每个物品在事件窗口内的中位价相对“常态价”的变化。有了实测值以后，同类事件的预期涨幅就改用实测值；没有预先映射却明显异动的组合会标为“数据发现”，需要你人工判断是不是巧合。
- **常态价与趋势**：先取最近 14 天（不够就用 30 天）里、去掉相关事件窗口之后的日中位价。Forever 刚开服，很多物品每周跌 10–60%，所以对**正在下跌**的物品，用稳健回归（Theil–Sen）把下跌趋势外推到卖出时点，趋势按 7 天衰减；对**正在上涨**的物品不外推，因为上涨可能已经是事件前的提前反应。
- **日内时段规律**：把每个价格点与它前后 24 小时的中位数比较，按当地时间每 3 小时一个时段求平均偏离，并扣除这个物品整体的偏离，让各时段之间可比。
- **投资建议**：净收益 = 目标价 ×（1 − 5% 手续费）÷ 现价 − 1，≥ 8% 且流动性够才给“买入”；同时给出买入截止日、限价、卖出窗口和建议数量（不超过日均成交 × 卖出天数 × 20%）。如果现价已经涨上去了，会显示“不划算”。

## 预测验证与偏差校正

- **记录**：每天第一次运行时（`python -m ah record`，`run` 和 GitHub Actions 会自动做），当天所有建议，包括“不划算”，都会追加到 `data/predictions/<日期>.jsonl`，内容就是当天仪表盘上看到的那些。
- **验证**：某条建议的卖出窗口结束后，用窗口内的真实中位价（你实际能卖到的价格）算出“如果当天照着做”的实际收益，再和当时预测的收益比较。买入建议实际赚钱算“对”；“不划算”的建议，买了确实赚不到 8% 也算“对”。同一物品针对同一事件、不同日期给出的建议会合并成一组再统计，避免重复计数。
- **校正**，分两层：
  1. 事件涨幅：每个事件结束后，用实测涨幅和先验做加权平均。先验相当于 2 次事件的分量，事件越多，越接近实测值。
  2. 系统偏差：按“事件类型:物品类别”统计实际卖价相对预测目标价的偏离，向 0 收缩（大约 5 组样本后才完全生效），然后乘到之后同类建议的目标价上。仪表盘的“依据”一栏会注明“已校正 ±x%”。
- 查看结果：仪表盘的“预测验证”部分；或者运行 `python -m ah validate`；或者用 MCP 工具 `get_validation`。

## 美服领先信号（时间差）——目前已关闭

> 回测结果（2026-11-30）：用 EU PvP 部落（11/20–30）对比美服存档（Normal 联盟，11/15–30），重叠 9 天，期间没有新内容发布。美服领先系数 a = +0.04（95% 区间 +0.01 到 +0.07），反向对照（欧服“领先”美服）同样是 +0.04，说明 a 只是两边一起波动，并不是谁领先谁。原来的“差距”模型之所以看起来能赚钱，全部来自欧服自身的回调（b = −0.43），只看欧服回调的对照组表现完全相同（平均 +10%，但赚钱的次数不到一半）。因此 `[leadlag] enabled = false`：美服数据照常采集，12/9 开团后用 `python -m ah leadlag` 重新检验，因为这才是这个假设真正该成立的场景。

新内容和每周重置在全球同时上线：欧洲是深夜 11 点左右，美国是下午。美服玩家先玩了一整晚，价格往往先动。假设两边玩家的行为相似，那么美服已经动了、欧服还没跟上的那部分涨跌，就是对欧服第二天的预测：

- 差距 = 美服过去 24 小时涨跌 − 欧服过去 24 小时涨跌，两边比较的是同一规则集、同一阵营的拍卖行，比如欧服 pvp-alliance 对美服 pvp-alliance。
- 预测欧服接下来 24 小时的涨跌 = β × 差距。β 是“欧服第二天平均补上差距的比例”，用历史数据拟合：每天以欧洲早上 8 点为基准点，所有物品合并做最小二乘。数据少时向先验 0.5 收缩，同时报告方向命中率、相关系数等回测结果。
- 扣掉手续费后预计还能赚 8% 以上的，标为“今天在欧服买，明天卖”；预计下跌 8% 以上的，标为“先卖/别买”。
- 每天欧洲早上 8 点后的第一次运行，会把买入信号写进预测日志（类型 `us_lead:daily`），第二天自动验证。系统偏差会像事件预测一样反馈回来做校正。
- 查看方式：仪表盘的“美服领先信号”部分；`python -m ah leadlag`；MCP 工具 `get_us_lead_signals`。
- 配置：`[tsm] reference_region = "us"`，`reference_realms` 留空则关闭。美服拍卖行也会出现在仪表盘的下拉框里，可以直接看美服走势。

**局限**：TSM 免费数据每 3–12 小时才更新一次，所以“美服刚刚动了”最多要几个小时后才能看到。两边的拍卖行是独立的经济体，价格水平本来就不同，所以比较的是涨跌幅，不是价格本身。至少积累一两周的成对数据后，β 和回测结果才有参考价值。

## 已知局限

- TSM 免费数据的粒度就是“每几个小时一个点”，日内图只能做到这么细。要每小时一个点，只能同时开启暴雪 API 模式（`source = "both"`）。
- TSM 的成交量是全区所有规则集和阵营的合计，乘以 `volume_share`（默认 0.25）只是粗略估计，建议数量请当作上限参考。
- 目前所有事件预期都来自 `events.toml` 里的先验假设：数据从 11 月 15 日才开始，没赶上 11 月暗月马戏团的前期上涨。等 12 月的暗月马戏团和团本开放过去以后，系统才有第一批实测值。
- TSM 公开数据页面没有写使用条款，自己用没问题；如果要做成对外的产品，先联系 TSM。
- Forever 的 API **没有官方文档**，命名空间和路径来自社区实测，全部放在 `config.toml` 里，暴雪改了只需改配置。拍卖行接口的更新频率也还没人确认。
- 社区实测 Forever 的物品数据里约 4 成经典旧世 ID 查不到，`check-items` 会把这些标出来。新物品（新团本掉落、新配方）的 ID 需要你自己补进 watchlist。
- 推断成交有系统误差：撤单重挂如果恰好是最低价，会被误算成成交；数量很少的物品（每天成交几件）信号很弱，所以分析会要求最低日均成交量。
- 每个规则集下的拍卖行完全相同，只轮询一个规则集即可，不要把多个规则集的数据加总。
- 所有建议都只是统计信号。API 是只读的，买卖需要你在游戏里手动操作（自动操作拍卖行违反服务条款）。

## 目录

```
ah/blizzard.py   Battle.net OAuth + 请求（304 / 重试）
ah/pricing.py    异常剔除、市场价、成交推断
ah/ingest.py     轮询、存档原始 JSON、写入 item_hourly
ah/events.py     事件日历 + 周期规则 + 先验映射
ah/analysis.py   日线聚合、事件研究、关联映射、投资机会
ah/report.py     单文件 HTML 仪表盘（无外部依赖，自动适配深色模式）
ah/tsm.py        TSM 公开 CSV：拉取、去重、存档、回填、物品搜索
ah/simulate.py   模拟市场（含诱饵单、虚高单、撤单、过期），用于测试和演示
mcp_server.py    MCP server
.github/workflows/collect.yml   GitHub Actions 定时采集 + 发布仪表盘
tests/           单元测试：python3 -m unittest discover -s tests
```
