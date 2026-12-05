# yangyang-grant-alert-digest

订阅推荐与撤回。服务接收公益拨款公告订阅相关操作，输出可更正和撤回的个性化公告清单。业务规则、数据对象及变化见 [业务说明](DOMAIN.md)。

## 本地运行

```sh
python3 --version
python3 -m unittest
python3 -m service actions
python3 -m service --db state/demo.sqlite3 demo
python3 -m service --db state/demo.sqlite3 audit
python3 -m service --db state/merge.sqlite3 demo --scenario fixtures/merge-demo.json
python3 -m service --db state/demo.sqlite3 serve
```

使用 Python 3.11.2。CLI、HTTP 服务和测试仅依赖标准库。已有 pytest 的环境可直接执行 `pytest -q`。

同一拨款的多个公告入口可用 `merge_grant_entries` 确认合并、`split_grant_merge` 拆开；
合并后每订阅只推荐合格入口中得分最高者，撤回按“沿用已收合格入口 → 补发最高分合格入口
→ 发撤回”处理，详见 [业务说明](DOMAIN.md) 与[业务演示](docs/SCENARIO.md)。

## 容器

```sh
docker compose up -d --build --wait
docker compose exec api python3 -m service demo
docker compose exec api python3 -m service audit
docker compose down
```

Compose 默认绑定本机端口 19415，命名卷保留数据库。查看 [HTTP 接口](docs/API.md)、[运维说明](docs/OPERATIONS.md)与[业务演示](docs/SCENARIO.md)。
