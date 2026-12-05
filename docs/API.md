# HTTP 接口

| 方法 | 路径 | 响应 |
| --- | --- | --- |
| GET | /health | 数据库就绪状态与 WAL 模式 |
| GET | /v1/actions | 可执行的业务动作名 |
| POST | /v1/actions/{action} | 执行 JSON 对象并返回 result 及 replayed |
| GET | /v1/audit?limit=25 | 最近已提交动作，limit 可取 1–100 |

POST 请求使用 application/json 和固定 Content-Length，最多 256 KiB。错误返回
`{"error":{"code":"…","message":"…"}}`。400 表示请求格式错误，404 表示路由或动作
不存在，409 表示状态冲突，422 表示业务参数非法，503 表示暂时不可用。

只有明确声明可重放的动作才使用 Idempotency-Key。业务读取始终重新读取状态或权限。
审计接口只返回动作、时间和输入摘要。

## 公告入口合并动作

所有动作同样通过 `POST /v1/actions/{action}` 调用，CLI 下也是同名子命令。

| 动作 | 主要输入 | 返回要点 |
| --- | --- | --- |
| `merge_grant_entries` | `entries`：2–12 个已发布的入口标识（也接受 `entry_ids`/`grants`）；可选 `merge_id`（也接受 `merge`/`group`/`group_id`/`grant`，缺省按成员确定性生成）、`note` | `merge_id`、`status:"merged"`、排序后的 `entries`、`already`（重复确认时为 true） |
| `split_grant_merge` | `merge_id` 或 `merge`/`group`；也可只给 `entries` 由成员反查分组；可选 `remove_entries` 只拆出部分成员 | `status:"split"`、`split:true`、拆开的 `entries` |
| `list_grant_merges` | 无 | `merges`/`groups`：每组的 `merge_id`、`entries`、`entry_count`、`created_at`；`count` |
| `read_grant_merge` | `merge_id` 与可选 `as_of` | 组信息加每个成员当前版次 `members` |

`merge_entries`、`merge_grants`、`merge_announcements`、`merge_duplicate_grants`、
`confirm_grant_duplicates` 等是合并的同义动作；`split_entries`、`split_grant_entries`、
`unmerge_grant_entries`、`undo_merge` 等是拆分的同义动作；`grant_merges`、
`list_merge_groups` 是列表别名。合并与拆分动作声明为可重放，带相同
`Idempotency-Key` 与载荷的重试返回首次结果；不带键的重复合并按同一组成员幂等返回。

合并覆盖层自动作用于 `preview_digest`、`deliver_digest`、`pending_updates` 与
`current_inbox`：报告新增 `merge_decisions`，推荐卡片与补发卡片带 `merge_id`、
`merge_role`（`recommended`/`replacement`/`continued`）等字段。`digest_receipt`、
`audit_digest_sources`、`delivered_grants` 始终按实际送达的入口标识工作，拆分后无需
迁移即可照旧回查旧回执。
