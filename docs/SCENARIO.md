# 跨街区的废物投放口语类别的操作演示

在工程根目录对新库运行 `python3 -m service --db state/demo.sqlite3 demo`。输出逐步列出结构化响应。使用 `python3 -m service actions` 获取其余操作，`find-disposal-container` 是一个可单独调用的业务入口。按下表准备前置状态后，再执行该动作。

| 步骤 | 动作 | 核对字段或状态 |
| --- | --- | --- |
| 1 | `stage-collection-vocabulary` | `packet`、`accepted`、`rejected` |
| 2 | `show-source-rejections` | `next_position`、`rejected` |
| 3 | `publish-collection-vocabulary` | `version` |
| 4 | `find-disposal-container` | `outcome`、`match_ids` |
| 5 | `capture-disposal-question` | `case`、`created` |
| 6 | `flag-evidence` | `incident_sequence` |
| 7 | `find-disposal-container` | `outcome` |
| 8 | `replay-observation` | `result_changed`、`live_outcome` |
| 9 | `review-observation` | HTTP 409 |
| 10 | `clear-evidence` | `incident_sequence` |
| 11 | `stage-collection-vocabulary` | `packet`、`accepted`、`rejected` |
| 12 | `publish-collection-vocabulary` | `version` |
| 13 | `find-disposal-container` | `outcome`、`match_ids` |
| 14 | `restore-collection-vocabulary` | `version`、`restored_from` |
| 15 | `find-disposal-container` | `outcome`、`match_ids` |
| 16 | `review-observation` | `verdict`、`ordinal` |
