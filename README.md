> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# cold_vending_feats

智能冷链售货柜补货推荐特征升版兼容与探头断连兜底引擎（Python 3.11 纯标准库实现）。

## 核心能力

- **实时特征流防穿越清洗（`cabinet_stream_guard`）**：强制 `event_ts <= cutoff_ts` 时间截断，剔除未来核销销量与退货反馈；保留 `"00419"` 等前导零柜号，识别 `"-"` / `"N/A"` / `"离线"` 等探头空值哨兵。
- **多代温区契约桥接（`probe_schema_bridge`）**：兼容 `v1` / `v2` / `v3` 特征结构，统一华氏度/开尔文/摄氏度与门磁频次单位，并提供离散分箱与 `config_hash` 绑定缓存。
- **单趟 Welford 货道稳健统计（`shelf_welford_stat`）**：以在线 Welford 算法计算货道动销与温漂均值方差，抵抗大常数偏移并安全处理零方差常数货道。
- **探头断连三级兜底与坏值拒判（`sensor_outage_mux`）**：对越界硬件故障 spike（如 `-99.9`°C、`185.0`°C）进行 OOD 拒判，并按「柜体主探头 -> 同片区同型柜均值 -> 门店静默基线」降级补全。
- **批不变性动态对齐打包（`restock_batch_pack`）**：采用行级有效货道掩码对变长货柜特征张量执行填充与权重归一化，确保单柜与混批推理数值一致。
- **开门后热应力补货排序（`thermal_stress_rank`）**：以门磁开门为锚点对柜温读数做梯形超温积分（柜温回落前持续超温照算，忙时及时返回），融合门磁频次生成热应力分并驱动门店补货先后；乱序事件、读数断档、覆盖率不足时返回应力快照但拒绝照常排序（`DATA_QUALITY_INSUFFICIENT`）。
- **版本仓库与缓存广播失效（`cabinet_feat_vault`）**：基于 SQLite WAL `BEGIN IMMEDIATE` 事务实现契约升版/回滚乐观锁与衍生特征 DAG 环检，变更时计算新 `config_hash` 并联动清理下游缓存（含热应力排序缓存）。
- **血缘台账与原子快照（`vending_feat_audit`）**：记录特征版本血缘与探头降级明细，支持哈希链完整性校验与同目录临时文件 `os.replace` 原子 JSON 导出。
- **漂移与穿越离线核验（`shelf_drift_eval`）**：计算特征分布 PSI、未来时间戳穿越率与探头降级占比，对空分组与全负样本分组返回明确状态码。

## 快速运行

```bash
# 运行全部单元测试（零第三方依赖）
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v

# 标准正常流演示
PYTHONPATH=src python3 -m cold_vending_feats.cli demo

# 脏数据与探头断连退化场景演示
PYTHONPATH=src python3 -m cold_vending_feats.cli degraded

# 按开门后热应力输出门店补货先后排序（含数据质量门结论）
PYTHONPATH=src python3 -m cold_vending_feats.cli rank --input sample_data/cabinet_telemetry_stream.json

# 启动标准库 HTTP API（默认 127.0.0.1:8000）
PYTHONPATH=src python3 -m cold_vending_feats.cli serve --host 127.0.0.1 --port 8000
```

## 目录结构

- `src/cold_vending_feats/`：8 个独立业务子包与顶层编排（`wal_db.py`、`pipeline.py`、`http_service.py`、`cli.py`）。
- `configs/`：特征版本策略基线与门店静默兜底配置。
- `sample_data/`：含时区混杂、未来事件、探头故障与空分组的示例数据。
- `docs/`：`SPEC.md` 数据契约规范与 `DESIGN.md` 系统设计说明。
- `tests/`：8 个模块单元测试与端到端联调测试。
