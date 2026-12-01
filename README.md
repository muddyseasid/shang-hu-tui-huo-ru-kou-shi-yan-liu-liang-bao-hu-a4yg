> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 商户退货入口实验流量保护

退货页面在读取归属、实验健康和入口配置后决定是否提供新流程。工程接收同商户多门店退货入口的请求和真实曝光回执，生成带健康证据的实验组放行或稳定入口回落决策。

## 启动与演示

```sh
docker compose up -d --build --wait
docker compose exec -T app python -m returnlane.cli demo
docker compose exec -T app python -m pytest -q
```

`demo` 顺序展示当前结果、发布变更、更新后的结果、撤销后的恢复以及脏数据退化。演示使用临时库，服务数据留在 Compose 卷。`docker compose down` 后可再次启动并查询已有回执。

## 查询及版本操作

```sh
curl -sS http://127.0.0.1:18425/health
curl -sS http://127.0.0.1:18425/api/route-entry -H 'Content-Type: application/json' --data-binary @sample_data/request.json
docker compose exec -T app python -m returnlane.cli route-entry --input sample_data/degraded.json
docker compose exec -T app python -m returnlane.cli history launch_enrollment
```

API 规格在 `/openapi.json`，交互文档在 `/docs`。版本发布和撤销文件位于 `sample_data/`，通过 `publish launch_enrollment sample_data/publish.json` 或 `rollback launch_enrollment sample_data/rollback.json` 提交。演示文件是固定日期的业务回放，查询换版后的情况要把请求的 `at` 改为相应生效时点。`review launch_enrollment sample_data/publish.json` 可在发布前查看实际变更行、隔离记录，以及每个属性的前后分布。`receipt <标识>` 按标识回查审计回执。

服务默认绑定到本机。接入共享环境时由调用方提供身份认证，并限制发布、撤销和回执读取权限。

`POST /api/channels/{channel}/browse` 可按当前有效版本、时间和字段检查来源记录。文本与布尔输入直接按字段名精确检索，数值和时间使用 `_minimum` 或 `_maximum`，列表用 `_has`。可配合 `limit`、`offset` 或上一页返回的 `next_after_id`。该接口面向维护者。

## 退货入口扩量闸门

扩量不等全量来源重核：先预审并固化本实验健康结论与全量分组预测，到生效时点凭该预审发布，错过窗口的风险由闸门而不是全量重核控制。

```sh
python -m returnlane.cli --brief ramp-review sample_data/ramp_review.json
python -m returnlane.cli --brief ramp-publish sample_data/ramp_review.json
```

HTTP 对应 `POST /api/ramp/review` 与 `POST /api/ramp/publish`。发布时若计划分流比例与预审不一致、本实验健康结论不再为 `healthy`、上游分组规则变化使分组预测失效，或出现同批新进门店改组，闸门返回 409 且不写入任何发布；其他实验晚到的曝光不影响本实验，健康结论照旧时扩量按期生效。全部检查通过后，返回里附带发布前用原入口流水线对计划行做的核对结果（`verification`）和逐项检查（`checks`）。规则细节见 [SPEC 的扩量闸门章节](docs/SPEC.md)。

[字段与版本约定](docs/SPEC.md)
