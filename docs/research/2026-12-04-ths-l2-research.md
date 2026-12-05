# T1 调研报告：同花顺 iFinD 历史 Level-2 数据接入

> 调研日期：2026-12-05 · 执行：data-engineer（worktree agent-acc6a7acc88f36db5，纯调研，未触碰生产 catalog）
> 任务卡：`docs/plans/2026-12-04-t1-ths-l2-research.md`
> 证据基线：官方《iFinD HTTP API 用户手册》v2.1（2025-08-25，43 页 PDF，镜像于 github.com/nnquant/ifindpy `docs/ifind_http_manual.pdf`）
> 交叉源：github.com/vnpy/vnpy_ifind（VeighNa 官方本地 SDK 网关）、github.com/georgegaohong-maker/ifind-local-sdk-skill（本地 SDK 实测约束）、github.com/10e9928a/ifind-data（HTTP API 社区 skill）
> 注：本机无 WebSearch/WebFetch 工具，web 调研经 curl（GitHub API + PyPI probe）完成；搜索引擎（DDG/Bing）被网络策略拦截。

---

## 0. 结论速览（TL;DR）

1. **逐笔成交/逐笔委托在 iFinD API 面上不存在**——43 页官方 HTTP 手册 0 次出现「逐笔」，本地 SDK（vnpy_ifind 全量封装）同样只有 `THS_HF`（分钟 K 线，最细 1 分钟）与 `THS_SS`（十档盘口快照）。**任务卡所列「逐笔成交、逐笔委托」两个目标在 iFinD API 通道不可达成**，可达成的是「L2 十档快照 + 1 分钟线」；若必须要逐笔需换源（QMT/迅投、通联 DataYes、Wind、东财 Choice，或同花顺线下定制交付），建议作为独立调研卡。
2. **接入通道判定：macOS 只能走 HTTP API**（`quantapi.51ifind.com/api/v1`）。本地 `iFinDPy` SDK 绑定 Windows 桌面终端（`C:\同花顺金融\` + site-packages `.pth` 注册），且有 MAC 绑定限制（手册错误码 -5103/-5104）。HTTP API 免 SDK、跨平台、功能面等价（THS_BD/DS/HQ/HF/RQ/SS/EDB/DataPool/问财全都有）。
3. **配额模型**（官方手册错误码表）：行情类周配额 **1.5 亿条**（-4302）、单命令 ≤200 万条（HF/SS，-4304/-4306）、**600 请求/分钟**（-4400）、快照**起止必须同一天**（-4209）、试用账号回看 1 个月/1 年/5 年三档（-4310/-4309/-4311）。
4. **体量结论（对接 DB 评估路线 B）**：3 秒快照全市场 2 年 ≈ 156 亿行，无论存储还是周配额都不可行；**可行落点是「自选股票池（≤50 股）或指数成分（沪深300）× 3s 快照」+「全市场 1 分钟线」双层数据集**——1 分钟线全市场 2 年 7.8 亿行/约 5.2 周配额，恰好落在路线 B 的设计容量内。
5. **原型已就绪、待凭证**：`scripts/spike/ths_ifind_l2_spike.py` 双模式——`--mock`（离线合成数据验证落湖 schema，本日已跑通行数对账全绿）与 `--real`（完整 HTTP 客户端：token 管理/配额监控/THS_HF/THS_SS/落湖/采样频率推断，设 `IFIND_REFRESH_TOKEN` 即可运行）。**需用户提供付费凭证。**

---

## 1. iFinD SDK 关键信息

### 1.1 两条接入通道对比

| 维度 | 本地 SDK `iFinDPy` | HTTP API（推荐） |
|---|---|---|
| 分发 | **不在公共 PyPI**（PyPI probe `iFinDPy`/`ifind` 等全部 404），随 Windows 桌面终端分发，site-packages `.pth` 注册 | 无 SDK，直接 POST `https://quantapi.51ifind.com/api/v1/*`（手册 §一：「摆脱设备、语言、环境的限制」） |
| 平台 | Windows + 桌面终端（`C:\同花顺金融\`）；MAC 绑定限制 -5103/-5104 | 任意（macOS 可用）；access_token 绑定 ≤20 IP（-1303） |
| 认证 | `THS_iFinDLogin(user, pass)`（vnpy_ifind/ifind_datafeed.py:67） | refresh_token → access_token 两级（见 §1.2） |
| L2 相关函数 | `THS_HF`（高频序列=分钟 K 线）、`THS_RQ`（实时，bid1-5/ask1-5） | `/high_frequency`、`/snap_shot`（十档历史快照，仅 HTTP 手册完整文档化） |
| 返回 | `THSData{errorcode, errmsg, data: DataFrame}` | JSON `{errorcode, errmsg, tables, datatype, inputParams, perf, dataVol}`（**每响应自带 dataVol 消耗量**，配额可精确对账） |

### 1.2 HTTP API 认证（手册 p2）

- `refresh_token`：长期，**与账号到期日一致**；在 Windows 超级命令客户端「工具-refresh_token查询/更新」或网页版超级命令获取。更新后所有旧 token 全失效（相当于改密码）。
- `access_token`：取数用，**初次生成 7 天后失效**；单 token ≤20 IP（-1303）；**每日获取次数有限制**（-1305，次数未文档化 → 客户端必须缓存复用）。
- 端点：`POST /get_access_token`（取当前有效）/ `POST /update_access_token`（强制换新，旧全失效）。header 传 `refresh_token` 或 `access_token`。

### 1.3 L2 相关数据接口（手册 p8-20）

| 接口 | URL | 关键参数 | 粒度/内容 |
|---|---|---|---|
| `THS_HF` 高频序列 | `/high_frequency` | `codes`（逗号分隔多代码）、`indicators`、`starttime`/`endtime`（`YYYY-MM-DD HH:mm:ss`）、`functionpara.Interval`（**1/3/5/10/15/30/60 分钟**）、`Limitstart/Limitend`（日内时段裁剪） | 分钟 K 线：OHLC/均价/量/额/换手/内外盘 + 主动买卖特大/大/中单量额（分档资金流）+ 全套技术指标（服务端计算） |
| `THS_SS` 日内快照 | `/snap_shot` | `codes`、`indicators`、`starttime`/`endtime`（**必须同一天**，-4209） | **十档盘口历史快照**：bid1-10/ask1-10 价量（40 列）+ preClose/OHLC/latest/vol/amt/volume/amount/tradeNum + 均买/均卖价 + 总买/总卖量（共 57 列）。**采样频率手册未写明**（见 §4.1 推断） |
| `THS_RQ` 实时行情 | `/realtime_quotes` | `codes`、`indicators` | 最新 tick：**五档** bid/ask（社区 skill 实测 `bid1..bid5`） |
| `THS_HQ` 历史行情 | `/history_quotes` | `Interval: D/W/M/Q/S/Y` | 日/周/月 K 线（复权 CPS 1-7 档） |
| 配额查询 | `/get_data_volume` | 仅 token | 数据量余量（回灌调度的依据） |
| 错误查询 | `/get_error_message` | `errorcode` | 错误码释义 |

代码格式：`600519.SH` / `000001.SZ`（与 cQuant 现有 asset_id 可直接映射，仅后缀大小写差异）。

### 1.4 配额与限流（手册 p41-42 错误码表，全量摘录）

| 约束 | 错误码 | 值 |
|---|---|---|
| 请求频率 | -4400 | **600 请求/分钟** |
| 行情类周配额 | -4302 | **1.5 亿条/周**（"quote data"） |
| 基础数据周配额 | -4301 | 500 万条/周 |
| EDB 周配额 | -4303 | 500 万条/周 |
| THS_HF 单命令 | -4304 | ≤200 万条 |
| THS_SS 单命令 | -4306 | ≤200 万条 |
| THS_BD 单命令 | -4305 | ≤20 万条 |
| THS_SS 日期跨度 | -4209 | **起止必须同一天** |
| 某些函数区间跨度 | -4308/-4313~-4316 | 1 个月/3 年/6 个月/3 个月/1 年不等 |
| 试用账号回看深度 | -4310/-4309/-4311 | **1 个月/1 年/5 年**三档（权限分级） |
| 免费账号单命令 | -4319/-4321/-4322 | 5 万/10 万/1 万条 |
| 超时过多 | -4103 | **账号被锁，需联系销售解锁**（回灌任务必须有退避+pacing） |
| token 日获取次数 | -1305 | 超限（次数未文档化） |

**注意**：手册未写明「历史快照最深可回看多少年」——这是决定回灌窗口的关键未知数，需凭证实测（§7 风险 R2）。

---

## 2. L2 数据可得性判定（重要负结论）

| 任务卡目标 | iFinD 可得性 | 证据 |
|---|---|---|
| 逐笔成交（tick trade） | **❌ API 无此端点** | 手册 43 页目录+全文 0 次「逐笔」；THS_HF 最细 1 分钟；THS_SS 是快照不是逐笔 |
| 逐笔委托（order by order） | **❌ 同上** | 同上；委托队列（order queue）推导所需的逐笔委托不存在 |
| 十档盘口快照 | ✅ `THS_SS`（57 列，历史可回溯，深度待实测） | 手册 p18-20 |
| L2 分钟线 | ✅ `THS_HF Interval=1`（含主动/被动买卖分档资金流指标——这是 L2 意义最大的衍生面） | 手册 p8-12 |
| 实时五档 | ✅ `THS_RQ`（实时十档待验证） | 社区 skill `http_api_examples.md` |

**对 cQuant 的含义**：R 系列撮合内核若需要「逐 bar 参与率 + 十档深度滑点」（DB 评估 §3.4 的分钟级语义），iFinD 的 THS_HF + THS_SS 组合**足够**；若未来要做订单簿微观结构研究（order book dynamics、委托流失效），iFinD 不可行，需换源。建议把「逐笔数据源调研（QMT/通联/Wind）」列为独立调研卡，不阻塞本线。

---

## 3. 体量估算（对接 DB 评估路线 B）

### 3.1 行数推算

基础参数：全市场 6675 股 · 244 交易日/年 · 连续竞价 4h=14400s=240 min。快照采样频率手册未写明，按同花顺终端 L2 惯例取 **3s/笔**（每股每日 4800 笔），另给 1s 敏感性。

| 数据集 | 单股单日 | 全市场 1 年 | 全市场 2 年 | vs 1min 全市场 |
|---|---|---|---|---|
| 1min K 线（11 列） | 240 | 3.91 亿 | 7.81 亿 | 1× |
| **3s 十档快照（57 列）** | 4800 | **78.2 亿** | **156 亿** | 20×（行数）· ~114×（字节） |
| 1s 快照（敏感性） | 14400 | 234.5 亿 | 469 亿 | 60×（行数） |
| （缩池）3s 快照 沪深300 × 2 年 | — | — | 7.03 亿 | 0.9× |
| （缩池）3s 快照 自选 50 股 × 2 年 | — | — | 1.17 亿 | 0.15× |

### 3.2 存储体积（parquet zstd 分区湖）

校准点：mock 实测 1 分钟线（11 列）= **26.8 B/row**（zstd），落在 DB 评估 §3.1 假设的 25-45 B/row 区间内，佐证其推算方法可延用。快照 mock 实测 16 B/row 是**合成数据下界**（价格阶梯规律性过高）；真实十档数据估 **40-120 B/row**（十档价格列相邻快照重复率高、字典+RLE 压得动，但真实盘口抖动远大于 mock）。

| 数据集 | 行数 | zstd 体积（40-120B/row） | 可行性（单用户本地） |
|---|---|---|---|
| 1min 全市场 2 年 | 7.81 亿 | **20-35GB**（DB 评估口径 12-25GB，取宽区间） | ✅ 路线 B 设计容量内 |
| 3s 快照 沪深300 2 年 | 7.03 亿 | 28-84GB | ⚠️ 勉强（与 1min 全市场同量级，看磁盘） |
| 3s 快照 自选 50 股 2 年 | 1.17 亿 | 4.7-14GB | ✅ 轻松 |
| 3s 快照 全市场 2 年 | 156 亿 | 624GB-1.9TB | ❌ 不可行 |

### 3.3 配额-耗时推算（-4302 行情类 1.5 亿条/周为约束）

| 回灌任务 | 总条数 | 纯配额耗时（周） | 备注 |
|---|---|---|---|
| 1min 全市场 2 年 | 7.81 亿 | **5.2 周** | 600 req/min 非瓶颈（67 命令/日 × 488 日，分钟级墙钟） |
| 3s 快照 沪深300 2 年 | 7.03 亿 | 4.7 周 | 快照还需逐日循环（-4209）：300 股 × 488 日，50 股/命令 → 6 命令/日 |
| 3s 快照 自选 50 股 2 年 | 1.17 亿 | 0.8 周 | 最优先试点规模 |
| 3s 快照 全市场 2 年 | 156 亿 | **104 周（2 年）** | ❌ 配额面直接判死 |

**结论**：iFinD 周配额把「全市场 L2 快照回灌」判死刑，但「自选池/指数成分快照 + 全市场分钟线」的双层数据集完全可行，且与 DB 评估路线 B 的推荐实施顺序（先 5min 试点 → 1min）天然衔接：**THS_HF 的 Interval 参数就是 5min 试点 → 1min 的调节旋钮**。

---

## 4. 原型结果

### 4.1 `--mock` 离线模式（本日已跑通，exit=0）

```
python scripts/spike/ths_ifind_l2_spike.py --mock
```

- 生成 600519.SH × 2026-11-27 合成数据：1min K 线 240 行 + 3s 快照 4800 行（57 列）
- 走完整落湖路径：hive 分区 parquet（zstd + 统计信息 + 按 (asset_id, ts) 排序）→ `.tmp` 原子 rename → DuckDB `read_parquet(..., hive_partitioning=true)` 外部视图
- **行数对账全绿**：minute 240/240 · snapshot 4800/4800 · 谓词下推窗口探针 2400（=上午 2h × 20 笔/min，精确匹配）
- 实测压缩：快照 16 B/row（合成下界，见 §3.2 caveat）· 分钟 26.8 B/row（校准 DB 评估假设）
- 产物落 `/tmp/cquant-ifind-spike/`，全程未触碰 `data/catalog.duckdb`

### 4.2 `--real` 真实模式（**需凭证**，代码就绪）

```
IFIND_REFRESH_TOKEN=xxx python scripts/spike/ths_ifind_l2_spike.py --real --code 600519.SH --date 2026-11-28
```

已实现：token 两级管理（缓存复用避开 -1305 日限）→ `get_data_volume` 前后配额对账 → THS_HF 拉 1 股 × 1 日 1min → THS_SS 拉 1 股 × 1 日十档快照（单日约束内建）→ **采样间隔众数推断**（直接回答「快照频率是 3s 还是别的」这一手册未写明的问题）→ 同一落湖路径。

**凭证获取路径**（供用户决策）：付费 iFinD 账号 → Windows 超级命令客户端「工具-refresh_token查询/更新」或网页版超级命令 → 设为 `IFIND_REFRESH_TOKEN` 环境变量。无凭证时脚本显式报错退出（exit=2，不吞错——G5）。

---

## 5. Schema 建议（对齐 DB 评估路线 B）

### 5.1 分钟线（复用路线 B 布局，零新概念）

```
data/lake/silver/prices/freq=1m/year=YYYY/month=MM.parquet   # 月分区，(asset_id, ts) 排序, zstd
```

列（对齐 silver_prices_1d 精度纪律）：

```
asset_id VARCHAR (字典编码) · ts TIMESTAMP ·
open/high/low/close DECIMAL(18,6) · volume BIGINT · amount DECIMAL(24,2) ·
limit_up/limit_down DECIMAL(18,6)   # 派生列：rules 层按 session prev_close 预计算，
                                    # 撮合内核只做比较（DB 评估 §3.4.3 的既定结论）
```

可选加列：`sell_volume/buy_volume`（内/外盘）、`active_buy_large_volume` 等 L2 分档资金流（THS_HF 原生指标，因子侧高价值）。

### 5.2 十档快照（新数据集，按日分区）

```
data/lake/silver/l2/snapshots3s/year=YYYY/month=MM/day=DD.parquet   # (asset_id, ts) 排序, zstd
```

- **按日分区**（比分钟线的月分区细一档）：与 THS_SS 单日拉取约束（-4209）对齐——分区级幂等重写单位 = 拉取单位 = 日；快照行数大（50 股 × 4800 = 24 万行/日量级），日分区文件 10-30MB 恰好在 parquet sweet spot。
- 列：57 列直接映射 THS_SS 指标（`bid1..bid10/ask1..ask10/bid_size1..10/ask_size1..10` + 行情杂项），价格 DECIMAL(18,6)、量 BIGINT；**同样预计算 limit_up/limit_down**。
- DuckDB 外部视图（原型已验证）：`CREATE VIEW silver_l2_snapshots AS SELECT * FROM read_parquet('.../snapshots3s/*/*/*.parquet', hive_partitioning=true)`。

### 5.3 bronze 血缘 + manifest

- 原始响应按命令分块落 `data/lake/bronze/ifind/{hf,ss}/...`（沿用 bronze_writer 只存 parquet+血缘的惯例），`bronze_ingestions` 登记 source='ifind_http'、content_hash。
- 新增 `silver_lake_manifest`（partition_path/rows/min_ts/max_ts/content_hash/written_at）承接月/日分区的封版不可变纪律（DB 评估 §3.3 路线 B 已规划，快照数据集一并纳入）。

### 5.4 与 R 系列多粒度 API 的衔接点

- 撮合内核按 `(daily, minute, snapshot)` 三粒度 + 分块喂料设计（DB 评估 §3.4.4 的 (daily, minute) 双粒度再加一档）：分钟 bar 给逐 bar 参与率 cap（bar_volume × max_pct），快照十档给滑点模型的**真实可成交深度**（对 sqrt 冲击模型的升级路径），日频语义保持 parity oracle 不动。
- T+1 判定：快照/分钟 ts 归一 `ts.date()` 后走既有 buy_dates 逻辑（DB 评估 §3.4.2）。
- 涨跌停：预计算列方案使三粒度共用同一比较逻辑，rules 层仍是唯一语义源（R0-G1）。

---

## 6. 后续接入卡设计输入

**建议拆两张卡（串行）**：

**T1-A「iFinD HTTP connector + 全市场 1min 回灌」**（先行，不依赖快照决策）
- owned_files：`python/cquant/datahub/connectors/ifind_http_connector.py`（新）、`python/cquant/datahub/lake/`（新：parquet 分区写入器+manifest）、`python/cquant/datahub/ingest.py`（注册 connector）、`configs/defaults/`（ifind 凭证/开关）、`python/tests/unit/datahub/`（新测试）
- 要点：HTTP 客户端（token 缓存/过期自动刷新/-4103 退避 pacing ≤600 req/min）、`get_data_volume` 配额对账入 health check、回灌任务按「周配额预算」分片（scheduler 新 job，走 data_scheduler 体系）、5min 先行试点→1min
- 验收：行数对账（API dataVol vs 落湖 rows vs 视图 COUNT 三方一致）+ 质量评分

**T1-B「L2 快照数据集 + 股票池回灌」**（依赖 T1-A 的 lake 地基 + 用户确定股票池）
- owned_files：同上扩展 + `silver_l2_snapshots` 视图 DDL + 快照专用回灌 job
- 要点：日分区幂等重写、采样频率实测确认（原型 --real 的间隔推断输出）、缩池策略（自选/指数成分，配额推算见 §3.3）

**凭证决策点（需用户输入）**：是否有/愿购 iFinD 账号；账号档位决定回看深度（试用 1 个月/1 年/5 年三档）与周配额是否可商务扩容。

---

## 7. 风险点

| # | 风险 | 影响 | 缓解 |
|---|---|---|---|
| R1 | **需付费凭证**——原型 real 模式无法验证 | 调研结论中「采样频率、快照回看深度、dataVol 口径」均为文档推断 | 用户提供 refresh_token 后跑 `--real` 1 股 × 1 日即可全部落定（脚本已内置推断逻辑） |
| R2 | 快照历史回看深度未文档化（试用档 1 个月-5 年三档） | 回灌窗口可能远小于 2 年目标 | 购买前向销售确认「正式账号 Snapshot 历史起点」；T1-B 卡加实测前置检查 |
| R3 | 采样频率假设 3s 未经证实 | 体量估算偏差 ±3×（1s 情形全市场周配额 1.6 日/周） | 同 R1，一次实测落定；schema 与分区布局对频率不敏感 |
| R4 | -4103 超时锁号（需销售解锁） | 回灌中途锁号中断数日 | connector 内建：单命令超时预算 + 指数退避 + 每日请求量硬帽 |
| R5 | 周配额 1.5 亿条与现有调研用量共享 | 回灌挤占日常增量取数 | 回灌任务显式带 quota_budget 参数，scheduler 错峰（周末集中跑） |
| R6 | mock 压缩率偏乐观（16 B/row vs 真实估 40-120） | 磁盘规划偏差 | 已按 40-120 B/row 做真实估算（§3.2）；首批真实数据落湖后重校准 |
| R7 | access_token 7 天过期 + 日获取次数限制（-1305） | scheduler 长任务中断 | token 持久化缓存 + 过期错误码（-1010/-1003/-1300/-1302）自动刷新一次（原型已实现） |
| R8 | 逐笔需求若未来立项，iFinD 通道死路 | 微观结构研究换源成本 | 独立调研卡（QMT/通联/Wind），不阻塞本线 |

---

## 附：证据索引

| 断言 | 证据 |
|---|---|
| iFinDPy 不在 PyPI | PyPI probe：`iFinDPy`/`ifind`/`ths` 等 simple 索引全 404（2026-12-05） |
| HTTP API 基址/认证/token 规则 | 官方手册 p2（nnquant/ifindpy `docs/ifind_http_manual.pdf`） |
| THS_HF 参数与 Interval 档位 | 手册 p8-12（formData + functionpara 控件说明） |
| THS_SS 十档指标全集 | 手册 p18-20（indicators 参数说明逐列） |
| 配额/限流/单命令上限/单日约束/试用回看 | 手册 p41-42 错误码表（-4301~-4322、-4400 等） |
| 本地 SDK 函数名与登录方式 | vnpy/vnpy_ifind `ifind_datafeed.py:7-12,67,103-122` |
| 本地 SDK 多股票/多指标经验约束 | ifind-local-sdk-skill `SKILL.md`（THS_BD/THS_DS 单指标限制等实测表） |
| mock 落湖/视图/对账数字 | `scripts/spike/ths_ifind_l2_spike.py --mock` 运行输出（§4.1，2026-12-05） |
| 体量/配额推算过程 | §3 表内联公式（行数 = 股数 × 笔数/日 × 交易日；配额周数 = 总条数 ÷ 1.5 亿） |
