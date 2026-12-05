# 业务演示

CLI、HTTP 与测试共用同一套领域动作和 SQLite 状态。以下命令在仓库根目录执行，
仅依赖 Python 3.11 标准库。

## 基础订阅清单演示

```sh
python3 -m service --db state/demo.sqlite3 demo
python3 -m service --db state/demo.sqlite3 audit
```

`fixtures/demo.json` 按顺序演示：

1. 保存 `workshop-coop` 订阅（北区、合作社、工作坊/无障碍议题、`max_items=1`）。
2. 发布 `tool-share`（北区、工作坊、12 月 8 日截止，得分 19）与 `public-ramp`
   （全国、无障碍、12 月 14 日截止，得分 5）两个公告。
3. `preview_digest` 得到 2 个合格新机会、只选 1 个；`deliver_digest` 发出
   `tool-share` 卡片，相同 `digest` 重试返回 `replayed:true`。
4. `tool-share` 推进 v2：截止延到 12 月 14 日、受理区改为南区。历史读者仍收到
   更正（`pending_updates` / 新清单中 `corrections:1`，即使新区域已不匹配）。
5. `tool-share` v3 撤回；`audit_digest_sources` 显示初版回执（v1）对照当前 v3
   为 `withdrawn`；最终清单发出 1 条撤回。
6. `subscription_ledger` 汇总 3 张回执：新条目 2、更正 1、撤回 1。

可以用 `--run-id <标识>` 让每个步骤带上确定性的幂等键，重复运行同一 run 会回放
已提交结果。

## 公告入口合并演示

```sh
python3 -m service --db state/merge.sqlite3 demo --scenario fixtures/merge-demo.json
```

`fixtures/merge-demo.json` 演示同一笔拨款的两个公告入口 `entry-a`（北区、仅
工作坊、截止较远，16 分）与 `entry-c`（北区、工作坊+无障碍、7 天内截止，24 分）：

1. `merge_grant_entries` 把两个入口确认为重复，合并组 `same-fund`。
2. 合并后 `preview_digest` 的 `eligible_new` 为 1：只推荐得分最高的 `entry-c`，
   另一个合格入口计入 `excluded.merged-duplicate`。
3. `deliver_digest merge-first` 实际送达 `entry-c`。
4. `entry-c` 被撤回（v2）。由于组内没有其他**已送达**且合格的入口，清单
   `reissue` 不发撤回，而是补发当前得分最高的合格入口 `entry-a`
   （卡片带 `merge_role:"replacement"`、`replacement_for:["entry-c"]`）。
5. `split_grant_merge` 拆开误合（本例为演示拆分）；`list_grant_merges` 归零。
6. 旧回执 `merge-first` 仍可经 `digest_receipt` / `audit_digest_sources` 原样
   查询（送达的是 `entry-c` v1）。
7. 拆分后 `post-split` 清单按真实送达记录判重：`entry-c` 的撤回按其实际入口
   正常发出（`withdrawals:1`）。台账为 3 张回执：新条目 2、撤回 1。

其他关键路径由 `tests/test_grant_merges.py` 覆盖：

- 高分但不合格（受理区不符）的入口不会在合并组中胜出；
- 合并前已送达组内任一入口，合并后整组不再推荐新机会；
- 两个入口都已送达后撤回其中一个，且另一个仍合格时，`current_inbox` 只保留
  沿用的入口，清单为空、不发撤回；
- 组内入口全部不可用时才发出已收入口的撤回；
- 4 线程并发重复合并只产生一个组；3 线程并发同一清单只发送一次；
  合并/拆分/发清单并发时结果可线性化，重试不重复发送；
- HTTP 上合并动作可被 `/v1/actions` 发现，`Idempotency-Key` 重试返回同一结果。

运行全部测试：

```sh
python3 -m unittest
# 或
pytest -q
```

## HTTP 手动验证

```sh
python3 -m service --db state/manual.sqlite3 serve --host 127.0.0.1 --port 19415
curl -s http://127.0.0.1:19415/health
curl -s http://127.0.0.1:19415/v1/actions | python3 -m json.tool
```

接口契约见 [API.md](API.md)，运维与备份见 [OPERATIONS.md](OPERATIONS.md)。
