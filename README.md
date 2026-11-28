# 期权到期轧差试算与离线交收确认 API

离线试算单只股票的期权到期交收。按柜台最新累计回报，求：

1. 最少期初补款；
2. 各档追加行权手数（空头指派 / 已受理手数必须交收，被拒手数不可再选）；
3. 两个交收批次结束后的现金、持股余额。

试算可行后，清算员可把当时的方案**锁定**为两批钱券净额，进入**离线交收确认**：
按批次送交银行（现金侧）与托管方（股票侧），凭双方回执一次过账，并支持单边
失败后的冲正流程。

金额一律整数分，每手 100 股。

## 试算业务规则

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
字典序最小方案。

## 离线交收确认规则

锁定、送交、回执、过账、释放全部在 `settlement` 分组的接口上完成：

1. **锁定**：`POST /scenarios/{id}/settlement/lock` 冻结当时可行方案的两批净额和
   逐档交收手数。清算员填写实缴补款 `actual_top_up_cents`，**允许低于试算建议额**
   `minimum_top_up_cents`；补款即时并入可用现金，锁定后柜台累计回报不再接受变更。
2. **按批送交**：只能按 1 → 2 的顺序，**首批在途时也可送次批**。每次送交立即占用
   该批的应付现金与应交股票；可用钱券不足则整批退回（状态不变）。
   **在途应收（现金/股票）不可动用**，可用余额 = 期初 + 已过账净额 − 在途占用。
3. **双方回报**：银行与托管分别上报成功 / 失败。某一侧批次净额为零时该方
   **免回报**（`required_parties` 中不出现），免回报方提交回执会被 422 退回。
4. **一次过账**：该批应回报的各方都成功后才把净额一次性计入余额（状态 `posted`）。
5. **单边失败与冲正**：
   - 一方报失败后，才受理另一方的冲正（`kind=reversal`）；冲正先于该方原成功
     回执到达时也会**留存**，等成功回执补齐后再对账。
   - 另一方本身失败或属于免回报方：失败回执到齐即释放占用（状态 `failed`）。
   - 另一方已成功：必须原成功回执与冲正回执**两证齐全**才释放占用。
6. **回执幂等**：同 `receipt_id` 同内容重报不重复处理（响应 `stored=false`）；
   同号改内容一律 409 退回。
7. **重启可恢复**：每次状态变更都原子写入 `SETTLEMENT_DATA_DIR` 下的 JSON 快照，
   进程重启后自动装载，仍可接收原批次的后续回执；
   `GET /scenarios/{id}/settlement` 查询两批状态、回执留存与可用/占用钱券。

## 运行

### Docker Compose

```bash
docker compose up --build
```

服务监听 `http://localhost:8000`（可用 `PORT` 环境变量改宿主端口）。交收快照写入
容器内 `/srv/data` 并挂载命名卷 `settlement-data`，`docker compose restart` 后
回执仍可继续提交；`docker compose down -v` 会连同快照一起清空。

### 本地

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
uvicorn app.main:app --reload
# 可选：指定快照目录启用重启恢复（不设置则纯内存，适合跑测试）
SETTLEMENT_DATA_DIR=./data uvicorn app.main:app --reload
pytest -q
```

## 在 /docs 演示「单边失败后冲正回执先到」

打开 `http://localhost:8000/docs`，在 `ops` 分组：

1. `POST /demo/settlement-scenarios` → Execute，建一张交收演示单，记下
   `scenario_id`。该单批 1 为已受理多头看涨 2 手（应付现金 900,000 分、应收
   200 股），银行与托管都必须回报；试算建议补款 800,000 分。
2. `POST /scenarios/{id}/settlement/lock`，请求体
   `{"actual_top_up_cents": 800000}`（也可以先填 `1`，再看送交时钱券不足退回）。
3. `POST .../settlement/batches/1/send` 送交首批，响应可见
   `reserved_cash_cents=900000`、`available_cash_cents=0`，在途应收的 200 股
   不进可用余额。
4. `POST .../settlement/batches/1/receipts` 先送托管失败：

   ```json
   {"receipt_id": "B1-CUST-FAIL", "party": "custodian",
    "kind": "outcome", "outcome": "failure", "note": "托管过户失败"}
   ```

5. 再送银行冲正（**先于**银行成功回执，也会被留存，批次仍是 `in_flight`）：

   ```json
   {"receipt_id": "B1-BANK-REV", "party": "bank",
    "kind": "reversal", "note": "冲正先到，等原成功回执"}
   ```

6. 最后补银行成功回执：

   ```json
   {"receipt_id": "B1-BANK-OK", "party": "bank",
    "kind": "outcome", "outcome": "success"}
   ```

   批次变为 `failed`，`reserved_cash_cents` 归零、`available_cash_cents` 恢复为
   900,000。把第 5 步原封不动再执行一次，会得到 `stored=false` 的幂等响应；
   换一个 `kind` 再用同一 `receipt_id` 则返回 409。
7. `GET /scenarios/{id}/settlement` 随时查看两批状态、全部留存回执与可用钱券。
   Docker Compose 部署下重启服务后该查询与回执接口仍然有效。

## 接口一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/scenarios` | 建单并首次试算 |
| GET | `/scenarios` | 列出试算单 |
| GET | `/scenarios/{id}` | 按最新回报重算 |
| POST | `/scenarios/{id}/reports` | 提交累计受理/拒绝回报并重算（锁定后 409） |
| GET | `/scenarios/{id}/reports` | 回报历史（含每次回报后的试算摘要） |
| POST | `/scenarios/{id}/settlement/lock` | 锁定两批净额，填实缴补款（可低于建议额） |
| GET | `/scenarios/{id}/settlement` | 两批状态、回执、可用与占用钱券总览 |
| POST | `/scenarios/{id}/settlement/batches/{1,2}/send` | 按序送交批次并占用钱券 |
| POST | `/scenarios/{id}/settlement/batches/{1,2}/receipts` | 银行/托管成功、失败、冲正回执 |
| DELETE | `/scenarios/{id}` | 删除试算单及快照（演示用） |
| POST | `/demo/scenarios` | 建试算演示单 |
| POST | `/demo/settlement-scenarios` | 建交收演示单 |
| GET | `/health` | 健康检查 |

错误约定：`422` 输入结构/业务上限不合法、免回报方提交回执；`403` 对空头档回报；
`404` 单号或档位不存在；`409` 累计计数减少、合计超手数、同批重复档位、未锁定/
重复送交、批次越序、钱券不足退回、同号改内容、冲正前置条件不满足、锁定后改回报。

## 存储

线程安全的进程内存储，每次变更原子重写 `<data_dir>/<scenario_id>.json` 快照
（临时文件 + `os.replace`），重启自动回放；未配置 `SETTLEMENT_DATA_DIR` 时退化为
纯内存模式（测试默认）。适合离线试算与演示，不用于多副本生产部署。
