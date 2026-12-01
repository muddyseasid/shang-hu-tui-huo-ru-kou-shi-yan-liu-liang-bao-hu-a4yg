# 商户退货入口实验流量保护数据与决策约定

业务回执含 `route-entry` 的结果、各阶段来源版本及隔离计数。

## 请求与状态

查询由 `POST /api/route-entry` 或 CLI 的 `route-entry` 命令接收。请求示例位于 `sample_data/request.json`。`at` 是观察时刻，接受带时区 ISO 8601。省略时采用服务器 UTC 当前时间。

每个来源版本为不可变快照。`replace` 全量替换，`delta` 依据 `expected` 指定的上一版本应用记录级修改。`operation=remove` 仅用于增量发布。`effective` 指定生效时间，多次操作同一时点时按提交顺序。撤销将旧版本重新激活，旧的发布活动和回执仍可查询。

`starts`（含）和 `ends`（不含）在版本内部限制单条记录的可见区间。无效区间、错误类型和重复 ID 会隔离。未明确允许部分发布时，存在隔离行会终止整个发布。

请求在同一个 SQLite 读快照内选取所有生效版本。各阶段回执记录直接上游的指纹，指纹由渠道、发布流水、来源内容、上游和当次阶段结果计算。

## 来源与业务规则

| 来源 | 字段（必填，问号为可选） | 使用方式 |
|---|---|---|
| `merchant_identity` | `shop` text, `merchant` text, `cohort` text, `enabled` flag | 将门店映射到主账户，屏蔽禁用或冲突归属。 |
| `launch_enrollment` | `surface` text, `cohort` text, `layer` text, `priority` integer, `weight` integer, `salt` text, `enabled` flag | 基于账户队列和页面查找可实验版本，拒绝超范围权重和配置。 |
| `mutex_buckets` | `layer` text, `active` flag, `salt_prefix` text | 按层选择唯一实验之后，以账户和固定盐分到组；维护单独的层暂停配置。 |
| `entry_exposures` | `exposure` text, `experiment` text, `group` text, `observed` instant, `shown` flag | 仅统计已展示、观察窗口内且组别一致的稳定曝光 ID。 |
| `imbalance_breaker` | `experiment` text, `minimum` integer, `threshold` decimal, `kill` flag | 达到最小样本后以二项方差标准化偏差，空样本或重复污染则保守回落。 |
| `return_route` | `experiment` text, `arm` text, `route` text, `enabled` flag | 在已通过保护的实验组内签发可用路由，否则返回原退货入口。 |

## 输出

`status=served` 表示已完成裁决。业务空集仍返回一份回执。`result.items` 为按业务顺序选出的对象，`result.reasons` 逐项说明排除或降级。缺失生效版本时返回 `unavailable`，写入遇到过期的 `expected` 返回 HTTP 409。

样例中混入缺字段、空区间和同 ID 上下游冲突。查询使用干净的有效行，隔离内容可通过来源历史回查。

## 退货入口扩量闸门

扩量（调整 `launch_enrollment` 中某实验的分流比例）不等待全量来源重核，而是先做一次预审并固化结论，到生效时点凭该预审发布。预审通过 `POST /api/ramp/review`（CLI `ramp-review`）提交，发布通过 `POST /api/ramp/publish`（CLI `ramp-publish`）。两者共用同一命令体：

| 字段 | 含义 |
|---|---|
| `channel` | 固定为 `launch_enrollment` |
| `experiment` | 本次扩量的实验 ID，必须出现在信封的变更行中 |
| `surface` | 业务页面，分组与健康都按它过滤 |
| `effective` | 计划生效时点；不得早于当前发布头 |
| `at` | 观察时刻，省略取服务器当前 UTC |
| `envelope` | 拟发布的版本信封，`expected` 必须等于当前头 |
| `verification_request` | 可选，发布前原入口核对所用请求；缺省用首个启用门店构造 |

预审在当时的生效快照上固化：基线/计划分流比例、本实验健康结论与偏差信号、本实验曝光计数，以及对全部已归属主账户的分组预测。预审写入 `ramp_reviews` 表（按渠道+实验唯一，重复预审覆盖旧记录），不移动发布头。

发布在同一事务内依次执行下列闸门，任一阻断即整体回滚、不写入任何发布，并以 HTTP 409 返回全部命中原因与逐项检查：

1. `plan_targets_experiment`：信封变更行确实触达该实验，否则 `experiment_not_in_plan`。
2. `split_ratio_matches_prereview`：计划权重必须等于预审记录的权重；改过分流比例的方案不能沿用原预审（`split_ratio_changed`，信封物化结果与预审指纹不符时为 `plan_changed_after_prereview`）。
3. `experiment_still_configured`：该实验在生效快照中仍启用配置。
4. `prereview_health_healthy` 与 `health_conclusion_holds`：预审时点与发布时点，本实验的熔断健康结论都必须是 `healthy`。健康只看本实验自己的曝光与污染；其他实验晚到的曝光不改变本实验结论，因此不阻断按期生效。
5. `group_prediction_holds` / `no_new_store_regrouping`：发布时点对全部主账户重算分组，与预审预测比对。已有主账户组别翻转（上游队列、层、盐分、权重等分组规则变化导致预测失效）判 `group_prediction_invalidated`；预审之后新进、被分进该实验的主账户（含同批新进门店改组）判 `new_store_regrouped`。撤出门店只在 `withdrawn_stores_recorded` 记录，不阻断。

分组与健康重算直接复用 `launch_enrollment`、`mutex_buckets`、`entry_exposures`、`imbalance_breaker` 的裁决函数，因此预审与发布用的是同一套规则。全部检查通过后，先以原入口流水线（`Registry.decide` 同构）在“计划行替换后的 `launch_enrollment` + 其余当前来源”上跑一次核对并随结果返回，再提交发布、消费并删除该预审记录。

