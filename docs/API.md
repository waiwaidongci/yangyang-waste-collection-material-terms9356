# HTTP 接口

| 方法 | 路径 | 响应 |
| --- | --- | --- |
| GET /health | 数据库就绪状态与 WAL 模式 |
| GET /v1/actions | 可执行的业务动作名 |
| POST /v1/actions/{action} | 执行 JSON 对象并返回 result 及 replayed |
| GET /v1/audit?limit=25 | 最近已提交动作，limit 可取 1–100 |

POST 请求使用 application/json 和固定 Content-Length，最多 256 KiB。错误返回
`{"error":{"code":"…","message":"…"}}`。400 表示请求格式错误，404 表示路由或动作
不存在，409 表示状态冲突，422 表示业务参数非法，503 表示暂时不可用。

只有明确声明可重放的动作才使用 Idempotency-Key。业务读取始终重新读取状态或权限。
审计接口只返回动作、时间和输入摘要。

## 交接与裁决

`publish-collection-vocabulary` 除单包发布（`packet`）外，还接受一次交接组：

- `handoff`：交接标识，同代次来稿共用；`packets`：1–50 个已暂存包标识，按数组顺序处理。
- 同主体（规范化短语 + 街区）的规则相互竞争，严格度更高者生效。严格度依次比较
  短语词长、街区具体度（专属街区优先于 `all`）、条件数量，同严格度时禁投优先于接受；
  完全同严格度时保留当前生效规则，后到稿落选并留 `equal_strictness_kept_current` 回执。
- 落选稿不会被静默改写：其原文保留在暂存变更中，并追加一条不可变裁决回执
  （`adjudication_event`），记录赢家、输家、裁决依据、落选原文、纳入时点和
  `resident_refresh`（发布前后该主体对居民的查询结果是否变化）。
- 同一 `handoff` 重试返回原版本与原回执，不新增激活版本；同标识绑定不同包列表返回
  409 `handoff_reused`。组内同一记录标识出现多次返回 409
  `duplicate_record_in_handoff`，整笔事务回滚。
- 落选稿可换新包标识另起外发版本，或并入后续交接；已生效（赢家）包不能再次发布，
  返回 409 `already_published`。

| 动作 | 说明 |
| --- | --- |
| `list-adjudications` | 分页列出裁决回执，可按 `handoff`、`packet`、`subject_phrase`、`region` 过滤 |
| `trace-source-packet` | 回看一个来稿包的原始条目、各交接的纳入状态和相关裁决回执 |

发布响应中的 `resident_refresh`/`refresh_subjects` 汇总本版本是否改变居民指引；
单条回执的同名字段给出逐主体结论。2000 条规则的单交接发布与后续检索在参考环境下
均远低于 800 毫秒（见 `tests/test_adjudications.py` 的性能用例）。
