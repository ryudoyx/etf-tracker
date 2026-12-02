# ETF + IM 统一监控

跟踪国家队（汇金/国新）历轮增持的宽基 ETF 的成交量与成交额，日度 + 分时都落库，
带一个盘中实时监控的网页界面。现已整合IM放量隔夜的行情、信号、人工成交与研究；Windows计划任务部署见下文。ETF主体仍支持Mac / Windows。

## 日常使用（现在以 Windows 这台为准）

程序在 `D:\AI program\etf_tracker`。2026-09-11 从 `D:\下载` 搬过来，旧目录改名为
`D:\下载\etf_tracker_old` 留作备份，确认新位置没问题后可以删。

- **盯盘**：双击桌面「ETF监控」→ 浏览器打开界面 → 点「开始监控」。关掉黑窗口就停。
  已经开着的时候再双击，只会把网页再打开一次，不会起第二个服务。
- **每日抓取**：计划任务 `ETF_volume_daily_fetch`，工作日 15:30 自动跑，错过了开机后补跑。
  抓取失败会弹 Windows 通知（`notify.ps1`），日志末尾记退出码；网页顶上也会出红条，
  提示已经漏了几个工作日。
- **备份**：每次抓完自动把库压缩备份到 `data\backup`，保留最近 7 份（`config.yaml`
  的 `backup_keep`）。恢复：解压出 `etf.sqlite`，替换 `data\etf.sqlite`。
- **命令行**：在程序目录里用 `.venv\Scripts\python.exe -m etf_tracker <命令>`，
  比如 `status`、`daily`、`report --freq 5`。下文的 Mac 命令照这个换一下就行。

退出码约定：`0` 全部成功，`2` 有抓取失败，`1` 程序本身出错。

## 每日份额 / 融资 UNIQUE 冲突修复（2026-10-22）

`data_availability` 的旧触发器使用 `INSERT OR IGNORE`，在主表 UPSERT 更新时仍可能
报唯一键冲突，导致整批深市份额或融资记录回滚。现在在触发器中用 `WHERE NOT EXISTS`
先判断键是否存在。每次打开 `Store` 都在同一事务内替换四个触发器，旧库也会自动升级。
无需删表、删历史或清空 `data_availability`；已存在的 `first_seen` 保持原值。
尚无可用时间记录的旧历史不会在启动时批量补时间；实际重新抓到并写入时才记首次可见时间。
同日修正仍覆盖份额 / 融资余额，融资买入额为空时保留原值，来源和单位沿用原逻辑。

历史补齐（PowerShell，在项目目录运行）：

```powershell
.venv\Scripts\python.exe -m etf_tracker backfill-shares --since 2026-10-12
.venv\Scripts\python.exe -m etf_tracker backfill-market
```

份额日常只回看最近 20 个自然日；更早的失败日期必须显式指定 `--since`。
市场日常只取最近一段，旧缺口用 `backfill-market` 拉全历史；融资源失败时官网降级
只能补最近 15 个自然日，因此需检查实际覆盖，不能只看命令退出码。
份额 / 融资 T+1 披露，检查区间末日应选已披露的交易日，避免把当天尚未公布当成缺失。
原有 `daily` 的份额和共振失败只提示、不计入退出码的约定保持不变。

验证本次历史失败区间，可用以下只读查询（示例截至 2026-10-21，源已披露）：

```powershell
@'
import sqlite3
c = sqlite3.connect("file:data/etf.sqlite?mode=ro", uri=True)
q = """
WITH expected AS (
  SELECT 'etf_shares' AS dataset, code, date FROM etf_daily
  WHERE code IN ('sz159919','sz159915') AND date BETWEEN ?1 AND ?2
  UNION
  SELECT 'market_margin', '', date FROM etf_daily WHERE date BETWEEN ?1 AND ?2
)
SELECT e.dataset,e.code,e.date,
  CASE WHEN a.date IS NULL THEN 'missing availability' ELSE 'missing data' END AS problem
FROM expected e LEFT JOIN data_availability a
  ON a.dataset=e.dataset AND a.code=e.code AND a.date=e.date
WHERE a.date IS NULL
  OR (e.dataset='etf_shares' AND NOT EXISTS (
      SELECT 1 FROM etf_shares s WHERE s.code=e.code AND s.date=e.date))
  OR (e.dataset='market_margin' AND NOT EXISTS (
      SELECT 1 FROM market_margin m WHERE m.date=e.date))
ORDER BY e.dataset,e.code,e.date
"""
missing = c.execute(q, ('2026-10-13','2026-10-21')).fetchall()
print('missing:', missing)
print('integrity:', c.execute('PRAGMA quick_check').fetchone()[0])
c.close()
raise SystemExit(bool(missing))
'@ | .venv\Scripts\python.exe -
```

预期 `missing: []`、`integrity: ok`；这里的交易日来自已存在的 ETF 日线，若日线本身缺失，
须先补日线再查。可再次执行两条回补命令并重复查询，确认无唯一键错误、无新增缺口；
重跑前后按 `(dataset,code,date)` 对比 `data_availability.first_seen`，已有键的值应完全一致。
指数和两市成交额还应按 `config.yaml` 中的跟踪指数 / 同区间交易日核对
`index_daily`、`market_turnover` 的覆盖；不要把份额或融资可用时间扩展到这两类数据。

离线回归：`.venv\Scripts\python.exe -m unittest discover -s tests -v`，覆盖两只深市 ETF
重叠抓取、同日更正、重复批次、共振市场数据及融资源降级、旧库升级、首次可用时间保留、
写入回滚和触发器安装失败时的原子回滚。

## 装到一台新的 Windows 上

1. 把整个 `etf_tracker` 文件夹拷到 Windows 上（**连 `data\etf.sqlite` 一起拷** ——
   分钟历史是一天天攒出来的，源上只留最近几天，不拷就得从头攒）。
2. 双击 **安装依赖.bat** —— 检查 Python、建虚拟环境、装依赖；
   要是没带数据库过来，它会自动建一个。
3. 双击 **启动监控.bat** —— 浏览器自动打开界面。关掉黑窗口就停。
4. 双击 **设置每日自动抓取.bat** —— 注册工作日 15:30 的计划任务。
5. 没带数据库、或者中间断过一阵的话，在程序目录里跑这三条把历史补齐
   （通达信的分钟线、交易所的份额、共振要的指数/两市成交额/融资，见下文）：

   ```bash
   .venv\Scripts\python.exe -m etf_tracker backfill-tdx
   .venv\Scripts\python.exe -m etf_tracker backfill-shares
   .venv\Scripts\python.exe -m etf_tracker backfill-market
   ```

没装 Python 的话先去 [python.org](https://www.python.org/downloads/) 装，
安装时**务必勾选 "Add Python to PATH"**，否则 bat 找不到它。

**别两台机器同时跑。** 各自跑会分叉，分钟数据合并起来很麻烦。
迁过去之后就以 Windows 那台为准，Mac 这边的定时任务记得卸掉：

```bash
launchctl unload ~/Library/LaunchAgents/com.ryudo.etftracker.plist
```

几个 bat 文件内部全是英文，这是故意的：cmd 执行 `chcp 65001` 之后会用新代码页
重新解析后面的行，bat 里写中文会乱码。界面和 Python 输出的中文不受影响。

## 网页界面

### 累计申赎对照图（2026-10-16）

「篮子累计估算净申购 × 沪深300」复用现有每日份额与指数库，随 `daily` 更新，页面每分钟刷新。
红线为每日估算申赎的累计（亿元，左轴），蓝线为沪深300收盘点位（右轴），粉色带为异常净申购。
支持全部配置启用的 ETF / 沪深300组，以及半年、1年、全部历史；切换区间会从区间首日重新累计。
界面临时关闭某只的盘中监控不改变篮子；修改配置启用名单会改变历史篮子口径。

- 估算使用 `shares.py` 的份额变化 × 当日成交均价，缺均价时用收盘价，已核实的拆分/合并日按零流量。
- 只累计所有成员都有相邻指数交易日份额和价格的完整日。首个完整日开始，之后任何缺数会中断累计，
  不把缺数视为零，也不把隔几日的份额差当成单日流量；补齐库后重算。鼠标悬停可看缺失代码。
- 异常净申购阈值取 `share_alert.min_yi` 与此前60个完整交易日申赎绝对值中位数 × `mult` 的较大者；
  前60个交易日存在缺数则不标记，阈值不包含当天。仅标记正向申购。
- 这是**跟踪篮子所有投资者的估算申赎**，没有核实为汇金持仓前十大，也不能认定为汇金买卖。
  本地历史不足2018年，首日和最新完整日均按实际覆盖显示，不能与截图的累计绝对值直接比较。

接口：`GET /api/flow-chart?basket=all&days=0`（`basket=HS300` 切沪深300组，`days=120/250` 改区间）。
实现为 `flow_chart.py`，只读现有库，无新增抓取或计划任务。已运行的旧服务需要重新启动才能加载新接口。

```bash
cd ~/Desktop/etf_tracker && ~/.venvs/fin/bin/python -m etf_tracker serve
```

浏览器打开 `http://127.0.0.1:8765`，能做这些事：

- **开始/停止监控** —— 右上角大按钮
- **调阈值和轮询间隔** —— 右侧设置区，改完立刻生效
- **开关单个标的** —— 下方点一下就切，关掉的不再监控
- **手动抓数据** —— 「抓最新数据」按钮，等于跑一次 `daily`
- **看告警** —— 右侧列表，超阈值的行在表格里高亮
- **浏览器通知** —— 点一下「未开启」授权，之后新告警会弹系统通知

设置存在数据库的 `settings` 表里，不写回 `config.yaml`（那样会冲掉里面的注释）。
标的清单仍然以 `config.yaml` 为准，界面上的开关只是在它基础上临时关掉几个。

只监听 `127.0.0.1`，同一台机器才能访问，不会暴露到局域网。

### ETF + IM 统一项目（2026-10-16）

IM放量隔夜已从桌面 `opencode` 脚本迁入本项目，网页 `http://127.0.0.1:8765/#fqCard` 可完整管理。
代码在 `etf_tracker/im.py`，行情供应商在限时子进程 `im_source.py`，验证在 `im_research.py`。
配置统一在 `config.yaml` 的 `im_strategy`，日志 `logs/im_strategy.log`，通知 `im_notify.ps1`。

- 同一个 `data/etf.sqlite` 保存 `im_minutes`、`im_checks`、`im_state`、`im_events`、`im_trades`。
  保持独立资产表，ETF日线/共振/申赎查询不混入期货。原有数据库备份也覆盖这些表。
- 首次迁移保留旧持仓/待确认信号、合约缓存和历史日志；旧版没有成交账本的持仓保留并标为待核实。
  不会把旧信号或回测成交冒充实际成交。旧脚本和旧隔夜GUI仅作为兼容入口，转到本项目。
- 网页「检查信号」在14:25–15:00按原规则记录新信号，窗口外仅观察。信号不代表成交。
  「确认实际买入」填写实际成交价、手数；「确认实际平仓」填写实际卖价。
  入场、平仓有原子账本/状态更新，跨进程锁防止重复；旧日未成交信号只能忽略，不能补成今天买入。
- 暂停新入场不清空持仓，出场提醒继续。网页关闭不影响计划任务，顶部启停仅控制ETF盘中监控。
  多合一控制台已合并为「ETF + IM统一监控」一行，计划任务启停会一起作用于ETF与IM。
- IM入场：14:25起每5分钟，截止15:00前；出场检查：09:32起每5分钟重试，计划09:35出场，成功提醒后去重。
  行情异常仍提示核对已有隔夜仓位，实际持仓从不因提醒自动清空。
- 每天15:31拉取并持久化主力合约分钟窗口，再更新策略研究结果，避免仅依赖供应商短窗口。
  只有本合约前5个指数日历交易日同期分钟覆盖均达95%才计算信号；缺整个交易日不能往更早跳过去凑数。
  切换合约不混合不同合约成交量；主力解析失败只允许3天内已验证且未到期的缓存，已有持仓沿用原合约。

Windows计划任务：`ETF_IM_entry`、`ETF_IM_exit`、`ETF_IM_archive`，工作目录都是本项目。
原 `opencode_fangliang_entry/exit` 已停用，防止两套同时报警。重装机器时执行：

```powershell
powershell -NoProfile -File .\setup_im_tasks.ps1
```

命令行（项目目录下）：

```powershell
.venv\Scripts\python.exe -m etf_tracker im status
.venv\Scripts\python.exe -m etf_tracker im check
.venv\Scripts\python.exe -m etf_tracker im entry
.venv\Scripts\python.exe -m etf_tracker im exit
.venv\Scripts\python.exe -m etf_tracker im archive
.venv\Scripts\python.exe -m etf_tracker im research
.venv\Scripts\python.exe -m unittest discover -s tests -v
```

策略审查见 [IM策略审查与整合说明](IM策略审查与整合说明.md)。研究结果 `data/im_research.json` 用同一个同期量比函数，
按当时数据、下一分钟成交代理、交易成本与滑点重算；有方向对照、阈值敏感性、延迟/成本敏感性。
所有旧样本已被用于筛选参数，不能称为样本外，也没有证据说明加MACD/RSI后更好。
旧Wind原始文件作为证据归档在 `data/im_research_sources`；时间戳语义尚未独立核实，结果仅作研究。
回撤表同时区分平仓序列回撤与持仓期浮亏，不将1手现金盈亏包装成保证金收益率。

备份在 `data/im_migration_backup_20261016`（旧脚本、状态/日志、原任务XML、配置和迁移前数据库压缩包）。
旧目录中的研究文件保留；运行不依赖旧目录。

## 为什么必须每天跑

分钟线数据源只保留**最近一段窗口**，过期就再也取不到：

| 粒度 | 源上能回溯 | 含成交额 |
|---|---|---|
| 1 分钟 | 约 5 个交易日 | ✅ |
| 5 分钟 | 约 21 个交易日 | ✅ |
| 15 / 30 / 60 分钟 | 约 3 月 / 半年 / 1 年 | ✅ |
| 日线 | 2022-05 至今（1023 根上限） | ❌ 由 60 分钟聚合补 |

所以长历史只能靠自己攒：每个交易日收盘后跑一次 `daily`，写进 SQLite。定时任务见下。

**漏跑了还有一道补救：通达信。** 券商的通达信行情服务器给得长得多（2026-09 实测
1 分钟线约 95 个交易日、5 分钟线约 2 年），漏掉的日子跑一次就能补回来：

```bash
.venv\Scripts\python.exe -m etf_tracker backfill-tdx
```

只补库里没有的 bar，已有的新浪数据一根不动；写入前拿重叠的 bar 跟新浪比成交量和
成交额，中位比偏离超过 10% 就拒绝写入（2026-09 实测两边的中位比都是 1.000）。
8 月那一个月丢的 1 分钟线（8/7–9/2）和 5 分钟线就是这么补回来的，5 分钟线顺手扩到了
2024-08。服务器是非官方的，时好时坏（100 多台里只有几台能用），所以只拿来补数据。

## 份额（申赎）

国家队主要靠**申购**宽基 ETF 入市，申赎直接体现在交易所公布的份额上。这比成交量更直接：
成交量里混着套利盘和大户换手，份额只在申购/赎回时才变。GitHub 上的同类项目
（Resonance、etf-national-tracker、national-team-position 等）都把它当核心信号。

- 数据：上交所 `query.sse.com.cn`（按日期取，历史随便翻）、深交所 `fund.szse.cn`
  的 `fund_jjgm` 报表（按代码 + 日期段取）。都是 **T+1**：D 日的份额 D+1 才公布，
  所以网页上的份额总是上一个交易日的。
- 估算申赎 = 份额变化 × 当日成交均价（成交额 / 成交量）。不是官方申赎数据，只比方向和力度。
- 拆分/合并：份额跳变 30% 以上、价格在当天或下一个交易日反向跳同样比例，就不算申赎
  （510310 在 2024-09-20 做过 2 合 1，份额减半、价格 9/23 才翻倍）。
- 每天 `daily` 顺手抓最近 20 天缺的份额；`backfill-shares` 回补两年（`--since` 可改）。
- **告警**：某组当天申赎超过常态（近 60 日每日申赎绝对值的中位数）× 4 倍、且不少于
  20 亿元，就在「今日告警」里记一条（`config.yaml` 的 `share_alert`）。两年回测里，
  2025-04-07/08 沪深300 组 +399 亿、+536 亿，2026-01-28 -974 亿这些都能报出来。

```bash
.venv\Scripts\python.exe -m etf_tracker backfill-shares --since 2024-01-01
```

## 外盘占比（主动买卖方向）

盘中每轮除了新浪快照，再从腾讯行情拉一次外盘/内盘：外盘 = 按卖价成交 = 主动买。
放量时看外盘占比，能分出是有人在主动扫货，还是在主动抛。告警文字里会带上，
比如"外盘 63%·主动买为主（逆势）"—— 逆势 = 当天在跌、却是主动买为主。

**只看一边倒**：外盘/内盘是各家行情商按 3 秒快照估算的，口径不统一。2026-09-11 同一时刻，
510300 腾讯 49%、通达信 55%，科创50 腾讯 51%、通达信 59%。所以 ≥60% 才算主动买为主、
≤40% 才算主动卖为主，中间的不下结论。每天收盘时的值记在 `etf_direction` 表里，攒够了
可以改成按每只 ETF 自己的常态来判断。腾讯拉不到就不显示，放量监控照常。

## 共振 · 五盏灯（借鉴 Resonance）

算法借鉴 GitHub 上的 [OrangesHuang/Resonance](https://github.com/OrangesHuang/Resonance)（同频）。
它没有开源许可证，所以没拷代码，是照它公开的算法文档和阈值、按本项目的数据重新实现的
（`resonance.py`、`strategy.py`、`market.py`）。每只 ETF 每天五盏灯：

| 灯 | 看什么 | 红（风险） | 绿（机会） |
|---|---|---|---|
| 价格位置 | 收盘在近 60 日高低区间的位置 | ≥70 | ≤40 |
| 份额流向 | 份额日变化映射成 0–100（跟 10 日均值比取高的） | ≤30；高位（≥70）申购也红 | ≥65；低位（≤50）赎回也绿 |
| 吸筹/出货 | 综合概率（量能 × 方向 × 份额、价格位置的分层门控） | ≤35 | ≥45 |
| 成交额热度 | 两市成交额 5 日均值的 60 日分位 | ≥80 | ≤20 |
| 融资杠杆 | 两市融资余额的 60 日分位 | ≥80 | ≤20 |

同色 ≥3 盏 = 共振（红 = 危险共振，绿 = 机会共振）。**市场情绪分区**：成交额、融资两个分位，
≥80 记 +1、≤20 记 −1，加起来 ≥1 危险区、≤−1 安全区。份额和融资是 T+1 公布的，最新一天
这两盏常是灰的。

跟 Resonance 不一样的地方：方向因子（逆市护盘、5 日超额收益、指数趋势）拿 ETF **自己跟踪
的指数**当参照（`config.yaml` 的 `indexes`），它是全部拿沪深300 比；涨跌幅按前收盘算；
盘中量能用本项目自己的同一时点中位数基准。用它公布的 510300 买点核对过：它 5 个买点里
能对得上的 4 个（2025-04-07、2025-11-21、2026-03-23、2026-07-17），我们的信号日一天不差。

- **网页**：「共振 · 五盏灯」表（鼠标移到灯上看判定依据），点一行在下面看这只 ETF 的走势图：
  收盘价 + 买卖点、五盏灯的历史色带、份额申赎、策略净值 vs 一直拿着。右边「市场情绪」卡片。
- **盘中**：实时表多了位置、综合、溢价（实时价 vs「前收 × 跟踪指数涨幅」）三列，放量告警
  文字会带上位置和吸筹/出货。
- **每天 15:30**：顺手更新指数日线、两市成交额（通达信）、融资余额（东财，不通退回交易所官网），
  某只 ETF 新进入机会/危险共振、或策略出了信号，就记一条告警。
- **数据**：第一次用要跑 `backfill-market`（指数 4 年、两市成交额 10 年、融资 2012 年起，十几秒）。

```bash
.venv\Scripts\python.exe -m etf_tracker backfill-market
.venv\Scripts\python.exe -m etf_tracker resonance                 # 全部标的的五盏灯
.venv\Scripts\python.exe -m etf_tracker resonance --code sh510300 # 单只 + 每盏灯的依据
.venv\Scripts\python.exe -m etf_tracker resonance --json          # 给别的程序用
```

## 买卖点策略 + 回测

规则来自 Resonance 文档里的「V1 量价记忆」（`strategy.py` 顶部有完整说明）：

- **买**（前提是当天「吸筹」= 低位放量）：位置 ≤40 + 份额概率 ≥65；或位置 ≤40 + 两市成交额
  分位 ≤10（极冷）；或位置 ≤10 + 综合概率 >60
- **卖**：出货确认日 = 高位放量出货 + 位置 ≥80 + 融资分位 ≥90；持有满 10 天、当天出货、确认
  次数够「卖出门槛」就卖。门槛按买入那天的量比定（放量买入要更多确认才走），极冷市买入 1 次就走
- 中证1000 按文档里 512100 那套改了参数（位置 25、看量比不看融资、多两条暴跌/恐慌买入）。
  文档里「集群右侧确认」「巨量流出卖出」两条写得不够具体，没实现

**成交价**：Resonance 按信号当天收盘价成交，但份额、融资是 T+1 公布的，收盘时拿不到，那样
等于偷看了第二天的数据。这里默认按**信号后第二个交易日开盘价**成交，额外延迟一天，扣单边 2bp 成本（`--fill close` 改为该日收盘）。这是保守敏感性检验；历史首次公布时点缺失，不能保证严格时点验证。网页详情有 T+1/T+2 和 0/2/5bp 对照。

**别太当真**：规则是照 2024-10 之后这段历史校准的，回测是样本内的，数字偏乐观；每只只有
几笔交易，统计上说明不了多少。仅供参考，不构成投资建议。

```bash
.venv\Scripts\python.exe -m etf_tracker backtest                   # 全部标的 + 等权组合
.venv\Scripts\python.exe -m etf_tracker backtest --code sh510300 --since 2025-01-01
```

## 快速开始

```bash
cd ~/Desktop/etf_tracker && ~/.venvs/fin/bin/python -m etf_tracker bootstrap
```

之后日常：

```bash
cd ~/Desktop/etf_tracker && ~/.venvs/fin/bin/python -m etf_tracker daily
```

看攒了多少数据：

```bash
cd ~/Desktop/etf_tracker && ~/.venvs/fin/bin/python -m etf_tracker status
```

出分析：

```bash
cd ~/Desktop/etf_tracker && ~/.venvs/fin/bin/python -m etf_tracker report --freq 5
```

盘中实时盯：

```bash
cd ~/Desktop/etf_tracker && ~/.venvs/fin/bin/python -m etf_tracker watch --table
```

## watch：盘中实时监控

每 60 秒拉一次实时快照，异动弹 macOS 通知并写进库。Ctrl-C 停。

```
--interval 60      几秒一轮
--threshold 1.8    放量告警阈值
--table            每轮打印全表（不加只滚动一行摘要）
--once             只查一轮，用来试跑
--no-notify        不弹通知，只打印
```

三类告警，强度递增：

| 标记 | 类型 | 含义 |
|---|---|---|
| 🟡 | surge | 单只放量。可能只是某个大户或套利盘 |
| 🟠 | tail | 14:30 后放量。汇金类资金习惯尾盘扫 |
| 🔴 | basket | 同组 ≥2 只齐放量（阈值放宽一档）。最像一篮子扫货 |

**倍数怎么算的**：不是拿当前累计成交额跟全天均额比 —— 那样 10 点钟永远显示缩量。
基准是**历史同一时点的累计成交额中位数**，从库里的 5 分钟数据算出每只标的的日内
累计曲线，再按"第几个交易分钟"插值取值。用中位数而非均值，是因为历史里只要有
一天巨量，均值就会被拉高、基准失真。

午休时段折算成第 120 分钟，插值不会在 11:30–13:00 之间凭空长出成交量。

**基准只取最近 60 个完整交易日**（`config.yaml` 的 `baseline_days`）：库会一直攒下去，
全量取中位数的话，一年后的基准就是去年的成交量水平。"完整"要求当天开盘第一根和
15:00 收盘那根都在 —— 盘中抓取留下的半天（比如 8/6 那天停在 14:50）光看 bar 数能过
95%，但缺的恰恰是成交最集中的几根。网页开着过夜的话，换日后第一轮会自动重算基准。

**休市日不告警**：实时行情的日期不是今天（周末、节假日），就不拿它比基准 —— 否则
休市日整天都会拿上个交易日的收盘全天量去比，每 30 分钟播一次"尾盘放量"。

**冷却**：同一个告警 30 分钟内不重复播报，且重启 watch 后会从库里恢复冷却状态，
不会把上午播过的再播一遍。

**基准依赖历史**：watch 用的是库里的分钟数据，所以 `daily` 断了几天，基准就会变差。
告警历史在 `alerts` 表：

```bash
sqlite3 ~/Desktop/etf_tracker/data/etf.sqlite "SELECT time,kind,code,round(ratio,2),message FROM alerts ORDER BY fired_at DESC LIMIT 20"
```

## 定时（launchd，工作日 15:30）

装上：

```bash
cp ~/Desktop/etf_tracker/com.ryudo.etftracker.plist ~/Library/LaunchAgents/ && launchctl load ~/Library/LaunchAgents/com.ryudo.etftracker.plist
```

确认已生效：

```bash
launchctl list | grep etftracker
```

卸掉：

```bash
launchctl unload ~/Library/LaunchAgents/com.ryudo.etftracker.plist
```

`run_daily.sh` 自己会跳过周末，节假日抓不到新数据也不会写脏行（幂等 upsert）。
日志在 `logs/daily_YYYYMM.log`。

注意：launchd 在电脑睡眠时到点不会补跑。长期挂机建议让机器在 15:30 醒着，
或隔几天手动看一眼 `status` 的"止"日期有没有断。

## report 看什么

三块，分别对应国家队进场的三种痕迹：

1. **日线放量** —— 当日成交额 / 前 20 个交易日均额。基准不含当日，避免自己抬自己。
2. **组内同步放量** —— 同指数的几只 ETF 一起放量。单只放量常常只是某个大户或
   套利盘，一篮子齐放量才更像系统性买盘。
3. **分时结构** —— 尾盘（14:30 后）成交额占比，以及当日成交最集中的时点。
   汇金类资金习惯早盘和尾盘集中扫，占比相对自身历史抬升是信号。

## 改跟踪清单

编辑 `config.yaml`，把 `enabled` 改成 `true`/`false`。代码格式是 `sh`/`sz` + 6 位数字。
`group` 只用于同步性分析，同组要有 ≥2 只才会参与统计。
新加的标的下次 `bootstrap` 会把历史拉满（对已有标的是幂等的，重复跑安全）。

## 数据口径

- `volume` 单位一律**股**，`amount` 单位一律**元**。
  东财的成交量是"手"，入库时已 ×100 对齐。
- 日线成交量比分钟线聚合值多 0.1–0.6%（仅深市标的）：日线含盘后固定价格交易，
  分钟线不含。成交额两者完全一致。
- 分钟线的时间戳是 **bar 的收盘时刻**（如 `09:35:00` 代表 09:30–09:35）。
- 报告会自动剔除 bar 数不足的交易日 —— 源返回"最近 N 根"，窗口头一天常常是从
  盘中截断的半天，不剔掉会把尾盘占比算高一倍。

## 日线成交额的缺口

日线接口不给成交额，程序用 60 分钟线聚合回填，**只覆盖最近约 1 年**。
更早的日线（`status` 里显示"缺成交额"的那些）要用东财补：

```bash
cd ~/Desktop/etf_tracker && ~/.venvs/fin/bin/python -m etf_tracker backfill-em
```

东财 `push2his` 的 kline 端点**对密集请求会按端点封 IP，恢复要数小时**。
这条命令已经放慢到 3 秒一个标的，但仍然只该在建库时跑一次，失败了隔几小时再试。
日常增量完全不碰东财。

写入前有一道单位自检：东财成交量单位是"手"，代码 ×100 转成股，自检会拿重叠日期
跟库里已有的新浪数据比中位比值，偏离 1.0 超过 3% 就拒绝写入并打印提示
（比值 0.01 说明源那边改了口径）。宁可不补，也不要静默污染 100 倍。

缺成交额不影响 report —— 库里成交额覆盖不足一半时，它会自动退回用成交量算放量倍数
（成交量会受份额变动影响，可比性差一些，所以能补还是补上）。实际上 60 分钟线回填
覆盖最近约 1 年，report 默认只看最近约 160 天，所以缺的只是更早的老数据。

2026-09-11 补过一次：510300（补到 2012 年）、512050、588000 成功，其余 7 只被东财
断开连接（限流）。隔几小时或周末只补剩下的（重跑已补过的也安全，只是多几次请求）：

```bash
.venv\Scripts\python.exe -m etf_tracker backfill-em --codes sh510310 sz159919 sh510330 sh510050 sh510500 sh512100 sz159915
```

盘中跑不会写进今天那根没走完的日线。

代理：`backfill-em` 走 akshare，它会读系统代理。代码里会临时摘掉代理环境变量并设
`NO_PROXY=*`，Clash 开着"系统代理"也照样直连。

## 自己查库

```bash
sqlite3 ~/Desktop/etf_tracker/data/etf.sqlite
```

两张表：`etf_daily(code, date, ohlc, volume, amount, turnover_rate)`、
`etf_intraday(code, freq, dt, date, ohlc, volume, amount)`。
`fetch_log` 记录每次抓取成败，怀疑漏数据时先查它。

用 pandas：

```python
from etf_tracker import config, store
cfg = config.load(); s = store.Store(cfg.db_path)
df = s.daily_df(codes=["sh510300"], since="2025-01-01")
m  = s.intraday_df(freq=5, since="2026-07-01")
```

## 网络

代码里 `session.trust_env = False`，绕开 Clash 代理直连 —— 新浪/东财都是国内站点，
走代理会被重置连接。所以开不开梯子都不影响。
