# 期权到期轧差试算 API

离线试算单只股票的期权到期交收。按柜台最新累计回报，求：

1. 最少期初补款；
2. 各档追加行权手数（空头指派 / 已受理手数必须交收，被拒手数不可再选）；
3. 两个交收批次结束后的现金、持股余额。

金额一律整数分，每手 100 股。

## 业务规则

- 一单一只股票；期初可用现金、期初持股均非负。
- 至多 12 档期权，每档是 `short_assignment`（空头已被指派）或 `long`（可行权多头）。
- 每档标注看涨 / 看跌、行权价（分）、手数、交收批次（1 或 2）。
- 多头合计手数 ≤ 20。
- 两个批次按 1 → 2 依次轧差；每批结束时现金和持股都必须 ≥ 0。批内顺序不影响结果。
- 柜台按档上报“累计受理手数 / 累计拒绝手数”：
  - 两个计数都只增不减；
  - 两者之和 ≤ 该档手数；
  - 空头指派档不接受多头回报；
  - 一次提交多档时整批原子生效，任一档非法则全部不落库。
- 已受理手数必须交收；被拒手数不能再选；其余手数可整手部分行权。
- 补款只补现金，无法补券。若任何行权选择都无法让每批期末持股非负，返回无解
  （`minimum_top_up_cents = null`，`reason = "share_shortfall"`，并给出
  `best_case_ending_shares` 说明各批最好能到多少股）。此时柜台回报历史仍可查询。

求解目标按优先级：补款最少 → 追加行权手数最少 → 期末现金最多 → 按输入档位顺序的
字典序最小方案。求解按批次先做 Pareto 剪枝再合并，输入上限（12 档 / 20 手多头）下
实测约 2 ms，且与穷举结果做了 6000 组随机对拍。

## 运行

### Docker Compose

```bash
docker compose up --build
```

服务监听 `http://localhost:8000`（可用 `PORT` 环境变量改宿主端口）。

### 本地

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
uvicorn app.main:app --reload
pytest -q
```

## 在 /docs 演示

打开 `http://localhost:8000/docs`：

1. `POST /demo/scenarios`（**ops** 分组）→ Try it out → Execute，建一张演示单，
   响应里的 `scenario_id` 可用。
2. `POST /scenarios/{scenario_id}/reports` → Try it out，填入：

   ```json
   {"reports": [
     {"leg_id": "L1", "accepted_lots": 1, "rejected_lots": 1},
     {"leg_id": "L2", "rejected_lots": 1}
   ]}
   ```

   执行后响应里的 `evaluation` 即为重算结果：`minimum_top_up_cents`、
   `leg_plans`（各档追加行权手数）、`batches`（逐批余额）。
3. 再把 `L1` 的累计拒绝改成 3 执行一次，即可看到“补钱也缺券”的无解结果；
   `GET /scenarios/{scenario_id}/reports` 仍返回完整回报历史。

也可以直接 `POST /scenarios` 录入自定义场景（请求体示例已内置在 Swagger UI）。

## 接口一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/scenarios` | 建单并首次试算 |
| GET | `/scenarios` | 列出试算单 |
| GET | `/scenarios/{id}` | 按最新回报重算 |
| POST | `/scenarios/{id}/reports` | 提交累计受理/拒绝回报并重算 |
| GET | `/scenarios/{id}/reports` | 回报历史（含每次回报后的试算摘要） |
| DELETE | `/scenarios/{id}` | 删除试算单（演示用） |
| POST | `/demo/scenarios` | 建演示单 |
| GET | `/health` | 健康检查 |

错误约定：`422` 输入结构/业务上限不合法；`403` 对空头档回报；`404` 单号或档位不存在；
`409` 累计计数减少、合计超手数、同批重复档位。

## 存储

内存存储、进程内线程安全，重启即清空；适合离线试算与演示，不用于生产持久化。
