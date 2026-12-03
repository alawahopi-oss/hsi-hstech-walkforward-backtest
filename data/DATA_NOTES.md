# 回测数据说明 DATA_NOTES.md

采集日期：2026-12-02（北京时间 21:00 左右，2026-12-02 已收盘）
采集人：数据采集员（backtest 子任务）
环境：Python 3.12.3；yfinance 1.8.0；akshare 1.20.73；pandas 3.1.2（`--user` 安装，
系统 Python 默认不加载 user site，需自行把 user site 加入 PYTHONPATH）。
本目录文件已生成后不再覆盖；如需更新请另存新版本。

## 产出文件

| 文件 | 行数 | 日期范围 | 说明 |
|---|---|---|---|
| `hsi_hstech_daily.csv` | 1231 | 2021-12-01 – 2026-12-02 | 主数据：恒指 / 恒科日收盘 + 当日涨跌幅 % |
| `features_daily.csv` | 1231 | 2021-12-01 – 2026-12-02 | 15:45 可用特征（日收盘近似，见“局限”） |
| `raw/` | — | — | 全部原始下载（见下表） |

`hsi_hstech_daily.csv` 列：`date`（YYYY-MM-DD）、`hsi_close`、`hstech_close`、
`hsi_ret_pct`、`hstech_ret_pct`（当日相对前一交易日收盘涨跌幅，单位 %；
首行 2021-12-01 无前一日，涨跌幅为空）。

## 主数据源：腾讯行情 fqkline（`ifzq.gtimg.cn/appstock/app/fqkline/get`）

- 为什么不用 yfinance 做主源：`yfinance` 的 `yf.download("^HSI")` 在本机多次超时
  （curl_cffi 经共享出口代理 10s/30s 超时）；直接 curl Yahoo chart API 则可通。
  `^HSTECH` 经实测在 Yahoo 上不存在（chart API 返回 404），研究报告的提醒属实。
- 为什么不用 AKShare 做主源：本机出口 IP 被东方财富 push2 临时限流
  （`Push2RateLimitError`，首次约 5 分钟、反复触发可延长至 40 分钟以上），
  `index_hk_daily_em`（走 `push2his.eastmoney.com`）全程不可用；
  另 `index_hk_hist_em` 在 akshare 1.20.73 中根本不存在（任务书中的接口名已失效，
  现为 `index_hk_daily_em`）。
- 腾讯 fqkline 返回 `[日期, 开, 收, 高, 低, 成交额]`，取收盘价。参数示例：
  `param=hkHSI,day,2021-12-01,2026-12-02,1300,qfq`（qfq 为前复权；指数无分红除权，
  与不复权一致）。恒指与恒科均为 1231 个交易日，日期完全对齐，无缺失。

## 核对结果（与实盘记录（只读核对））

| 日期 | 指数 | 实盘记录 | 本数据 | 结论 |
|---|---|---|---|---|
| 2026-12-02 | 恒指 | 22663.35 / -0.60% | 22663.35 / -0.603% | 一致 |
| 2026-12-02 | 恒科 | 3540.35 / -1.30% | 3540.35 / -1.302% | 一致 |
| 2026-12-01 | 恒指 | 22800.89 / -0.44% | 22800.89 / -0.443% | 一致 |
| 2026-12-01 | 恒科 | 3587.07 / -2.31% | 3587.07 / -2.307% | 一致 |

实盘记录注明的官方口径（恒生指数公司官网 hsi.com.hk 16:08 更新值，
12-02 晚间经新华社等官方收盘稿确认）与本数据完全一致。另有两处独立佐证：
腾讯实时行情 `qt.gtimg.cn/q=hkHSI,hkHSTECH` 当晚返回的收盘价与上表一致；
AKShare 南向资金文件附带的恒指收盘列（见下）在 12-01/12-02 亦为 22800.89/22663.35。

## 第二源交叉核对（Yahoo ^HSI）

- Yahoo chart API（直接 curl `query1.finance.yahoo.com`，`range=5y`）取到 ^HSI
  1229 条，2021-12-02 – 2026-12-02，末日收盘 22663.35，与腾讯一致。
- 1229 个重叠日期中，1227 个两源差异 < 0.001（仅为小数位舍入）；**2 个异常日
  Yahoo 数据错误，以腾讯为准**（另有东财数据源佐证腾讯）：
  - 2023-08-25：腾讯 17956.38（-1.40%），Yahoo 18119.39（+163.01 偏差）
  - 2024-07-25：腾讯 17004.97（-1.77%），Yahoo 17021.91（+16.94 偏差）
- 腾讯独有日期：2021-12-01、2023-07-17（均为港股交易日，Yahoo 漏记）；
  Yahoo 无腾讯缺失的日期。

## 特征文件 `features_daily.csv` 列含义

以 `date`（港股交易日）为键；非港股交易日无行。空值 = 该源当日无数据
（假期、发布滞后或源缺失），**未做任何填充或编造**。

| 列 | 来源 | 有效值 | 说明 |
|---|---|---|---|
| `es_futures_close` | yfinance `ES=F` | 1199 | E-mini 标普 500 期货日收盘 |
| `nq_futures_close` | yfinance `NQ=F` | 1199 | E-mini 纳指 100 期货日收盘 |
| `csi300_close` | 腾讯 fqkline `sh000300` | 1178 | 沪深 300 日收盘（A 股假期为空） |
| `vhsi_close` | 腾讯 fqkline `hkVHSI` | 1231 | 恒生指数波动率指数 VHSI 日收盘，末值 19.09 |
| `usd_cny_onshore_fred` | FRED `DEXCHUS` | 1180 | 美元/在岸人民币（**在岸价，非离岸 CNH**；FRED 发布滞后，末值日期 2026-11-23，6.6643） |
| `sp500_index_fred` | FRED `SP500` | 1194 | 标普 500 指数日收盘（FRED 滞后，末值 2026-11-30，7344.73） |
| `nasdaq_composite_fred` | FRED `NASDAQCOM` | 1195 | 纳指综合指数日收盘（FRED 滞后，末值 2026-12-01，24800.05） |
| `southbound_net_buy_cn_bn` | AKShare `stock_hsgt_hist_em("南向资金")` | 1164 | 南向资金当日成交净买额（亿元）；2026-12-02 为 75.02 亿 |
| `southbound_cum_net_buy_cn_10k_bn` | 同上 | 1165 | 南向资金历史累计净买额（万亿元）；2026-12-02 为 5.535223 万亿 |
| `southbound_cum_prev_day` | 同上 shift(1) | 1164 | **回测用列**：前一交易日累计净买额（15:45 时点可用的值） |

### 特征局限（重要）

1. **日收盘只是 15:45 快照的近似**：实盘预测在 15:45（港股收盘前）用日内盘中价、
   A 股收盘、美股期货盘中价等；本文件提供的 ES/NQ 期货、沪深 300、VHSI、汇率均为
   **当日日收盘**（美股期货收盘在北京时间次日清晨），与 15:45 可用信息存在
   前视偏差。Walk-forward 回测使用这些列时必须按“前一日收盘”滞后一期，
   或明确标注为近似；严谨做法是后续补采 15:45 时点快照。
2. 南向资金当日最终数约 18:00 才公布，15:45 时只能用前一日累计——
   回测请用 `southbound_cum_prev_day`（及前一日 `southbound_net_buy_cn_bn` 的滞后值），
   不要用当日值。
3. FRED 序列（DEXCHUS / SP500 / NASDAQCOM）免费免 key，但发布滞后 1–7 天，
   末值日期分别为 2026-11-23 / 2026-11-30 / 2026-12-01；回测末端需注意右端截断。
4. `usd_cny_onshore_fred` 是**在岸人民币**中间价，非离岸 CNH；Yahoo `USDCNH=X`
   当日现价 6.6626（2026-12-02，Yahoo 只给现价、无历史序列），两者口径不同，
   回测如需 CNH 历史需另找源。

## 取到的 / 未取到的

**成功**：恒指 + 恒科 5 年日收盘（腾讯主源、Yahoo ^HSI 核对、东财南向文件附带恒指列
三方印证）；ES=F、NQ=F 期货（yfinance，1259 行原始文件各一份）；沪深 300（腾讯）；
VHSI（腾讯 `hkVHSI`，1231 行——免费源有 VHSI 历史，任务书的悲观预期未应验）；
南向资金（AKShare `datacenter-web.eastmoney.com` 接口，未被限流，2764 行原始文件，
2014-11-17 起）；美元/人民币与美股指数（FRED 免费 CSV）。

**失败 / 缺失**：
- Yahoo `^HSTECH`：不存在（404），无法用作恒科源。
- yfinance 库调用 `^HSI` / `^HSTECH`：经共享出口代理超时（curl_cffi 10s/30s），
  但同一 Yahoo chart API 用系统 curl 可通——属本机 yfinance 客户端问题，
  非 Yahoo 数据缺失；`^HSI` 已用 curl 补采并核对。
- AKShare 东方财富 push2 系接口（`index_hk_daily_em`、`index_hk_spot_em`）：
  IP 临时限流，全程不可用；`index_hk_hist_em` 在 akshare 1.20.73 中不存在。
- Yahoo `000300.SS` / `USDCNH=X` 长历史：chart API 返回空序列（仅 meta 现价），
  yfinance 同样只拿到 2026-12-02 单日；已分别用腾讯 / FRED 替代。
- 腾讯 fqkline 不支持美股指数代码（`usSPX` 0 条、`usIXIC` 仅 1 条）与期货/外汇代码
  （`ES`、`NQ`、`USDCNH` 均 0 条）；美股指数改用 FRED 指数收盘代理，期货用 yfinance。
- Stooq（`stooq.com`）全程连不上（出口代理 000）；Nasdaq 官网历史 API 同样连不上。
- 南向资金序列缺 67 个港股交易日（散在，如 2021-12-29–31、2022-01-27–28 等），
  原始文件如此，未填充。

## 恒科成分扩容断点说明

恒生科技指数将于 **2026-12-07** 由 30 只成分股扩容至 50 只。本数据截至 2026-12-02，
**全部为扩容前（30 只成分）口径**。回测时注意：2026-12-07 之后若续采数据，
指数口径发生变化，波动率/相关性可能出现结构性断点；建议在回测中把 2026-12-07
标记为断点，前后分段检验，或至少在报告中注明。

## 原始文件清单（`raw/`）

- `tencent_fqkline_hkHSI.json`、`tencent_fqkline_hkHSTECH.json`（主源，1231 条）
- `tencent_fqkline_sh000300.json`、`tencent_fqkline_hkVHSI.json`
- `tencent_fqkline_usSPX.json`、`tencent_fqkline_usIXIC.json`（失败留证：0/1 条）
- `yahoo_chart_HSI_5y.json`（^HSI 1229 条核对源）、`yahoo_chart_HSTECH_404.json`（404 留证）
- `yahoo_chart_5EHSI.json`、`yahoo_chart_00000.SS.json`、`yahoo_chart_USCNHX.json`
  （period1/period2 查询；后两者为空序列留证）
- `yf_ES_F.csv`、`yf_NQ_F.csv`（1259 行）、`yf_000300_SS.csv`、`yf_USDCNH_X.csv`（各 1 行）
- `fred_SP500.csv`、`fred_NASDAQCOM.csv`、`fred_DEXCHUS.csv`
- `akshare_stock_hsgt_hist_em_南向资金.csv`（2764 行，2014-11-17 起）
- `download_log.txt`（首次 yfinance/AKShare 尝试日志）
