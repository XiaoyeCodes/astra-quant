# ASTRA 2.0 设计决策与依据

2026-12-12 · 面向个人用户、Windows 或单机 Linux、Bitget 现货。基线 main 338bcb4。目标是可追溯的研究和持续模拟交易。研究结果不构成收益承诺。实盘需要独立授权和验证。

## 决策前发现

原驾驶舱通过单一 OctoBot 配置切换策略。全现金启动的网格与旧回测的半仓启动不同，插件以每笔价格绑定 DCA 退出，旧回测按整仓均价卖出。原配置使用固定价差，回测根据起价计算价差。旧模型可以比较假设，不能据此证明 OctoBot 的收益。每次换策略还要重启引擎，无法给并行策略保存独立的现金和持仓。

以下基于 2026-12-12 检查的上游实现。链接中的开发分支会继续变化，关键文件另列 Git blob 短哈希。许可证来自仓库元数据与许可文件，复用前要按具体版本复核。这里借鉴设计，没有引入这些项目的源代码或二进制。

| 候选及参考实现 | 观察与适用范围 | 限制及取舍 |
|---|---|---|
| [Freqtrade](https://github.com/freqtrade/freqtrade/blob/develop/freqtrade/optimize/backtesting.py#L554) GPL-3.0，791d9173 | 交易信号移位、单独处理止损价格；[测试](https://github.com/freqtrade/freqtrade/blob/develop/tests/optimize/test_backtesting.py#L688)覆盖退出和细周期 | 适合单策略现货；多策略各跑一套需要额外协调账户。采用下一事件成交和前缀检查。 |
| [Hummingbot](https://github.com/hummingbot/hummingbot/blob/master/hummingbot/connector/client_order_tracker.py#L91) Apache-2.0，735d13c0 | 活动、缓存及失联订单需要共同追踪。[测试](https://github.com/hummingbot/hummingbot/blob/master/test/hummingbot/connector/test_client_order_tracker.py#L959)验证失联单仍能接收成交 | 适合订单密集场景，整套连接器维护成本高。采纳订单与成交分离、失联不判成功。 |
| [NautilusTrader](https://github.com/nautechsystems/nautilus_trader/blob/develop/crates/live/src/execution/manager.rs#L761) LGPL-3.0，bee3bc48 | [启动对账](https://nautilustrader.io/docs/latest/concepts/execution/reconciliation/)先于策略运行，[测试规范](https://github.com/nautechsystems/nautilus_trader/blob/develop/docs/developer_guide/spec_exec_testing.md)覆盖重启、挂单、头寸 | 精细事件与多市场模型成熟，完整替换涉及适配、原生运行时和维护。借鉴启动校验、故障冻结。 |
| [LEAN](https://github.com/QuantConnect/Lean/blob/master/Algorithm/QCAlgorithm.Framework.cs#L179) Apache-2.0，b919a707 | 先形成目标仓位，再经独立风险模型调整，最后执行 | 采用职责边界。个人小时级现货暂不引入完整 .NET 引擎及其数据格式。 |
| [OctoBot 2.1.1](https://github.com/Drakkar-Software/OctoBot/blob/2.1.1/octobot/octobot.py) GPL-3.0，a34b78db | 交易插件与初始化过程已在 v1 使用。保留旧配置和驾驶舱作兼容观察 | 账户恢复依赖上游，项目使用的插件与当前源码版本要分别验证。不能假定新版接口兼容。 |
| [vn.py](https://github.com/vnpy/vnpy/blob/master/vnpy/trader/engine.py#L375) MIT | OMS 将订单与成交分别消费 | 参考事件语义。为当前 Web 产品引入完整桌面网关代价大。 |
| [Qlib](https://github.com/microsoft/qlib/blob/main/qlib/backtest/exchange.py#L176) MIT | 买卖方向可分别限制参与成交量 | 采用保守成交量限制。现阶段训练和特征服务缺少样本支持。 |
| [Jesse](https://github.com/jesse-ai/jesse/blob/master/jesse/modes/backtest_mode.py#L1569) MIT | 专门处理跳空和 K 线内价格变化 | 参考跳空处理。换框架需要迁移策略与部署。 |
| [vectorbt](https://github.com/polakowo/vectorbt/blob/master/vectorbt/portfolio/base.py) [附 Commons Clause 条款](https://github.com/polakowo/vectorbt/blob/master/LICENSE.md) | 适合批量研究信号及参数 | 先保证逐事件可审计，暂不引入向量化和许可依赖。 |
| [Backtrader](https://github.com/mementum/backtrader/blob/master/backtrader/brokers/bbroker.py#L687) GPL-3.0 | 经纪商模拟器把成交与滑点分开 | GitHub 元数据中最近推送为 2024 年，兼容性要额外验证。 |

除 Backtrader，其他候选的 GitHub 元数据表明 2026 年 11 月以来存在推送。这只表示活动情况。实际选型依据是用例、适配与回归成本。

### 三个影响决策的故障案例

- [Freqtrade #7502](https://github.com/freqtrade/freqtrade/issues/7502) 报告历史和前向结果不一致。参考[前视偏差检测](https://www.freqtrade.io/en/latest/lookahead-analysis/)，在相同前缀上核对决策和成交，另用真实时间前向样本验证。
- [Hummingbot #8457](https://github.com/hummingbot/hummingbot/issues/8457) 报告网络中断后订单仍在交易所。超时后状态应为待核实。Bitget 的[订单指南](https://www.bitget.com/docs/uta/best-practices-guide)说明只在开放订单范围检查 clientOid 唯一性，本地必须另行保存完整生命周期。
- [NautilusTrader #5000](https://github.com/nautechsystems/nautilus_trader/issues/5000) 报告成交记录与头寸不能互相重建时可能丢失工作订单。回放账本、持仓、在途单与现金都要核对，不能仅比较总权益。

这些是已关闭过的用户报告，用于设计故障测试，不能据此判断上游当前版本仍有这些缺陷。

## 方案选择

| 路径 | 开发和维护 | 可靠性、恢复与扩展 |
|---|---|---|
| A 继续仅使用 OctoBot | 短期最省改动，继续维护插件补丁和 HTML 适配 | 单账户轮换仍需重启，难以复现逐策略持仓，回测继续存在两套规则 |
| B 整体迁移到 Freqtrade 或 NautilusTrader | 引入成熟组件，迁移 UI、插件、存档、交易所适配和策略成本最高 | 更适合未来重度实盘执行。当前没有经过实测的 Bitget 账户适配和人员维护预算 |
| C 保留旧驾驶舱，新增同仓库内独立的现货组合引擎 | 复用 Python、Starlette、浏览器和 Docker。自行负责确定性模拟、风险、账本和测试 | 单进程、单写者、SQLite 事务和一致性备份。无需外部数据库。小时级小账户可测。不能外推到逐笔高频或多机容灾 |

选择 C。旧模式和新账户明确隔离，禁止两个执行器管理同一资金。旧插件收益不继承到新组合。先把目标限制在单用户低频现货的可验证范围。合约、跨所做市与高频撮合需要独立验证保证金、资金费率、盘口和延迟后再扩展。

## 模块与边界

```text
公开 K 线 / 经过校验的本地历史
  → 对齐、去重、过滤未收盘数据
  → 只用可见前缀生成策略目标
  → 各策略预算 → 组合约束 → 订单与预留资金
  → 下一事件撮合 → 成交、费用和持仓 → 风控复核
  → 同一事务写入进度、账户快照、事件与权益
  → 研究报告 / 模拟账户 / Web 终端 / 备份
公开现货推送 / 备用报价 → 进程内按交易对保留最新一条 → 市场页现价与时间
AI 观察记录 → 事后检验。无下单权限。
旧驾驶舱 ↔ OctoBot 兼容路径，单独的账户和存档
```

停机或数据不完整时不得猜测成交。限制服务在回环地址，默认无需任何私有密钥。数据库只包含使用者的本地模拟数据。新研究和模拟结果必须带参数、行情区间及来源。实盘路径须另行验证交易所状态、最小量、精度、限频、超时、部分成交与重连，并完成独立授权。相关字段见 [Bitget 公共行情与品种](https://www.bitget.com/docs/catalog/market/market-data) 和 [订单明细](https://www.bitget.com/legacy-docs/uta/trade/Get-Order-Details)。

### 市场页的秒级报价

浏览器只访问本机。对同一个交易对逐秒直连 REST 在网络较慢时容易积压，浏览器直连交易所则会让每个标签页建立独立的外部连接。工作台按需共享一条 [Bitget 现货 ticker 连接](https://www.bitget.com/docs/uta/websocket/public/Tickers-Channel)，只订阅三个已开放的交易对。连接保持、心跳、退避重连和备用 REST 请求由 `quotes.py` 处理。备用请求按标的合并，旧消息无法覆盖时间更新的报价。报价只存在内存中，重启后重新订阅。

前端每秒读取本机 `GET /api/v2/quote?symbol=BTCUSDT`，直接更新现价标记。K 线周期和现价刷新频率彼此独立。此接口不等待外部网络，不写入账本或回测行情。时间判断依赖本机时钟。浏览器和服务分别拒绝过期报价，延迟过大时显示已收盘价格及状态。

## 研究假设和实验约束

时序动量和波动调整分别参考 [Moskowitz 等](https://www.sciencedirect.com/science/article/pii/S0304405X11002613)、[Moreira 和 Muir](https://www.nber.org/papers/w22208)。加密货币市场曾有动量研究，见 [Liu 与 Tsyvinski](https://www.nber.org/papers/w24877)。这些样本不证明三个币种的小时级规则有效。回归和网格只作为分散假设，不承诺盈利。

验证顺序为固定参数、同一输入回测与模拟逐事件对账、时间切分与滚动测试、成本及延迟压力、独立前向记录。任何之前已经查看过的历史切片均不算全新盲测。拒绝以累计收益最高为由自动切换策略。先验收正确性和可恢复性，再报告经济性。性能基准和剩余风险见交付验证记录。

## 补充决策 · 单次持仓止损后是否还允许计算新信号

固定参数的 10 个独立起点实验全部最终停机。造成停机的一条路径是单笔持仓触发成本止损，随后其所在策略永久停用。这个现象可能解释低暴露，不能据此推断允许再入场会改善收益。

对照 [Freqtrade 的保护机制](https://github.com/freqtrade/freqtrade/blob/develop/docs/includes/protections.md)，[CooldownPeriod](https://github.com/freqtrade/freqtrade/blob/develop/freqtrade/plugins/protections/cooldown_period.py#L24)（88be3a58）从已结束交易计算锁定时间，[StoplossGuard](https://github.com/freqtrade/freqtrade/blob/develop/freqtrade/plugins/protections/stoploss_guard.py#L75)（4a7271cf）可以按多次止损限制后续交易，[测试](https://github.com/freqtrade/freqtrade/blob/develop/tests/plugins/test_protections.py#L441)（2c8ef2c2）覆盖冷却期。对应的 [LEAN 单证券风险模型](https://github.com/QuantConnect/Lean/blob/master/Algorithm.Framework/Risk/MaximumDrawdownPercentPerSecurity.py#L38)（0504e949）在退出时取消相关预测。两个项目都提示需要区分退出执行、信号有效性和后续准入。不复制上游代码。

保留默认永久停用。另提供可选的固定等待期，只影响单次持仓相对成本止损。与立即重启并重置账户相比，等待至整份策略分账完全卖清、没有挂单，再等待 N 根并从空目标重新决策，可保留组合高水位、日初基线和连续亏损计数。成本是需要持久化冷却状态，以及新增对部分卖出、残仓、重启和人工停止的回归。单次持仓保护、策略回撤、连续亏损及账户硬保护并发时，永久停机优先。任何余额未清时都不能开始计时。手动停止永远不自动解除。

固定实验方案为一小时周期的 24 根冷却，与原始零冷却设置（永久停用）比较。用相同输入和原有的十个 180 天区间，只改变这一项，报告配对收益、回撤、成交和停机差异，不按收益挑选等待期。因为已查看对照组，属于探索性实验。不会替换默认组合或触发外部交易。

## 补充决策 · 检查收盘之间的风险

[Freqtrade 的细周期回测说明](https://www.freqtrade.io/en/stable/backtesting/#improved-backtest-accuracy)描述了用更细周期模拟主周期内交易的成本及对结果的影响。核查其 [get_detail_data 实现](https://github.com/freqtrade/freqtrade/blob/develop/freqtrade/optimize/backtesting.py#L1563)（文件 791d9173）和[日期边界测试](https://github.com/freqtrade/freqtrade/blob/develop/tests/optimize/test_backtesting.py#L763)（文件 61d932cf），每一主周期只使用从本根开盘至下一根开盘前的细周期数据。当前工作台存有连续小时线，足以细看四小时和日线持仓。

只报告策略收盘回撤最省资源，但会遗漏期间的变化。将全部交易逻辑改为细周期会改变订单时序及止损假设，旧报告、回放和前向模拟都要重新建立可比基线。当前采用第三种方式，在交易结束后对已确定的持仓逐小时估值。判断是否值得改动撮合规则时，先看这一检查的结果。

具体前提是本版只在开盘模拟成交。用原始权益记录里的现金和各币收盘市值算出这一根内的数量。逐小时重估后，每根主周期最后的权益必须与原始记录相符，原收盘最大回撤也要一致。只有本机现货、无负仓、无盘中额外交易时适用。持仓期间的小时高低点无法推断跨币种同步关系与先后次序，单独给出所有币同一小时先高后低的假设路径。该结果不进入策略信号和资金控制。新四小时和日线报告另存整个正式区间的逐小时摘要，旧报告仅有聚合摘要时在检查中明确标记。

跨周期实验使用七套固定方案。各周期保留各策略原有观察根数，避免查看结果后挑选参数。各起点从相同本金重置，预热最多 168 天。命令行与页面共用同一计算，结果内含各组逐根重放与对账记录。运行耗时随周期数量、交易活动及历史长度增加。任务通过本机后台运行，不批量写入研究库，关闭服务前可导出核验文件。

## 补充决策 · 研究任务与模拟入账同时执行

在闭合行情和账户动作并发时，批量研究与模拟入账原本共享 Python 线程资源。一次混合负载实验中，12 个账户最慢一次推进耗时 12.16 秒。继续完全并发最简单，但这一延迟影响状态读取。把研究拆到新进程可以隔离 CPU 开销，同时要处理 Windows 子进程启动、传参、异常和退出。单机每小时才收一次行情，先采用成本更低的等待机制。

前向自动检查和手动同步共用一把入账锁。页面发起的研究、复现、分段、跨周期对照每 256 根检查一次，有入账在执行时先等待。研究等待期间不占用行情锁、账户锁或数据库事务。入账结束后从已经冻结的输入上继续计算。行情下载与可选的盘口观察都在入账锁之外。人工动作与历史回放仍走原有的账户串行校验。若实测耗时突破轮询间隔，先降低同机活动账户和并行研究数量，再考虑把只读计算进程独立部署。
