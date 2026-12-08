# 智能冷链售货柜补货推荐特征升版兼容与探头断连兜底 设计文档

## 1. 项目定位与核心目标
- **应用领域**：AI/ML - 搜索与推荐（智能零售补货推荐线上与准在线特征服务）
- **工程定位**：围绕冷链鲜食售货柜特征生成链路，提供跨版本特征结构映射、时间截止防穿越过滤、硬件探头故障三级兜底、SQLite WAL 版本控制以及全链路审计追踪能力。
- **目标场景**：鲜食运营员与补货调度模型服务在处理多代冷柜硬件上报流、温湿度探头断连或策略版本灰度切换时，稳定产出字段对齐、带置信度标记与门店兜底基线的补货特征帧。

## 2. 系统模块划分与调用入口
| 子系统模块 | 核心职责 | 对外入口 | 核心实现 | 测试套件 |
|---|---|---|---|---|
| `cabinet_stream_guard` | 时间戳截断过滤、前导零柜号保形、空值哨兵区分 | `CLI demo` / `POST /api/frames/extract` | `src/cold_vending_feats/cabinet_stream_guard/` | `tests/test_cabinet_stream_guard.py` |
| `probe_schema_bridge` | 多代温度/门磁字段单位换算、分箱映射与版本缓存 | `POST /api/schema/bridge` | `src/cold_vending_feats/probe_schema_bridge/` | `tests/test_probe_schema_bridge.py` |
| `shelf_welford_stat` | 单趟 Welford 货道动销与温漂均值方差标准化 | `POST /api/features/welford` | `src/cold_vending_feats/shelf_welford_stat/` | `tests/test_shelf_welford_stat.py` |
| `sensor_outage_mux` | 故障坏值 OOD 拒判与三级探头断连兜底仲裁 | `CLI degraded` / `POST /api/probe/resolve` | `src/cold_vending_feats/sensor_outage_mux/` | `tests/test_sensor_outage_mux.py` |
| `restock_batch_pack` | 动态变长货道掩码对齐打包与单条/混批一致性校验 | `POST /api/batch/pack` | `src/cold_vending_feats/restock_batch_pack/` | `tests/test_restock_batch_pack.py` |
| `cabinet_feat_vault` | 契约升版/回滚 WAL 乐观锁、衍生 DAG 环检与缓存失效 | `CLI policy` / `POST /api/policy/publish` | `src/cold_vending_feats/cabinet_feat_vault/` | `tests/test_cabinet_feat_vault.py` |
| `thermal_stress_rank` | 开门锚点热应力梯形积分、忙时及时返回、乱序/断档质量门与门店补货排序 | `CLI rank` / `POST /api/restock/rank` | `src/cold_vending_feats/thermal_stress_rank/` | `tests/test_thermal_stress_rank.py` |
| `vending_feat_audit` | 特征血缘与兜底台账记录、哈希链校验及原子 JSON 落盘 | `POST /api/audit/export` | `src/cold_vending_feats/vending_feat_audit/` | `tests/test_vending_feat_audit.py` |
| `shelf_drift_eval` | PSI 分布漂移、穿越核验与空分组安全离线评测 | `CLI eval` / `POST /api/eval/drift` | `src/cold_vending_feats/shelf_drift_eval/` | `tests/test_shelf_drift_eval.py` |

## 3. 关键边界条件与防错设计
| 边界场景 | 潜在风险 | 本项目设计策略 | 代码实现 | 验证测试 |
|---|---|---|---|---|
| 未来核销销量或退货事件混入特征窗口 | 补货模型在训练或线上推理时偷看未来销量标签 | 统一将混合时区转换为 UTC 纪元秒，严格执行 `event_ts <= cutoff_ts` 截断并产出穿越拦截计数 | `src/cold_vending_feats/cabinet_stream_guard/service.py` | `tests/test_cabinet_stream_guard.py::TestCabinetStreamGuard::test_future_writeoff_events_strictly_truncated` |
| 温度开尔文大偏移或全零方差静默货道 | 平方期望相减产生负方差，或常数货道除零异常 | 采用单趟 Welford 累加 `M2`，方差下界截断并将零方差通道安全归零且标注诊断码 | `src/cold_vending_feats/shelf_welford_stat/service.py` | `tests/test_shelf_welford_stat.py::TestShelfWelfordStat::test_large_offset_and_zero_variance_stability` |
| 探头硬件断连输出 `-99.9` 或 `185.0` 极值 | 故障极值被误当真实低温或异常温升，误导补货优先级 | 执行温区物理边界与 Z-Score 联合 OOD 拒判，再按主探头/同片区同型柜/门店基线三级降级 | `src/cold_vending_feats/sensor_outage_mux/service.py` | `tests/test_sensor_outage_mux.py::TestSensorOutageMux::test_ood_spike_rejected_and_tiered_fallback` |
| 货道数量不一的冷柜混合拼批推理 | 补零填充位渗入组内统计量，造成拼批与单柜输出偏差 | 仅在每行有效货道掩码内执行权重归一化与矩阵打包，屏蔽填充位置贡献 | `src/cold_vending_feats/restock_batch_pack/service.py` | `tests/test_restock_batch_pack.py::TestRestockBatchPack::test_batch_invariance_single_vs_padded_batch` |
| 衍生特征 DAG 配置存在依赖环或并发改版 | 特征计算进入死循环，或旧版本提交覆盖当前生效策略 | 发布前执行三色 DFS 拓扑环检并返回环路路径；WAL `BEGIN IMMEDIATE` 内校验版本号 | `src/cold_vending_feats/cabinet_feat_vault/service.py` | `tests/test_cabinet_feat_vault.py::TestCabinetFeatVault::test_cycle_detection_and_wal_optimistic_lock` |
| 契约升版或回滚后下游继续命中旧配置缓存 | 跨模块特征分箱与探头阈值错位 | 变更生效时重新计算 `config_hash`，同步触发桥接、兜底与审计三模块缓存失效 | `src/cold_vending_feats/cabinet_feat_vault/service.py` | `tests/test_end_to_end.py::TestColdVendingEndToEnd::test_policy_upgrade_invalidates_downstream_caches` |
| 离线评估遇到空检修分组或零正样本切片 | 计算 PSI 或召回率时触发零除异常 | 对空分组显式返回 `EMPTY_COHORT`，全负样本切片返回 `NO_POSITIVE_SAMPLES` | `src/cold_vending_feats/shelf_drift_eval/service.py` | `tests/test_shelf_drift_eval.py::TestShelfDriftEval::test_empty_cohort_and_zero_positive_safe` |
| 忙时开门后柜温长时间超温且 cutoff 时未回落 | 若等柜温回落才返回，补货调度错过忙时窗口；若截断应力又低估热损伤 | 开门锚点后对全部读数做梯形超温积分，cutoff 处及时返回应力快照，回落前已观测超温整段保留 | `src/cold_vending_feats/thermal_stress_rank/service.py` | `tests/test_thermal_stress_rank.py::TestThermalStressRank::test_busy_hour_returns_promptly_while_unrecovered_overtemp_still_counts` |
| 读数乱序上报或探头断档造成时间序列不可信 | 直接照常排序会把数据质量问题传导给补货优先级 | 统计错位读点、最大间隔与覆盖率，质量不足仍返回应力但置 `rankable=false` 并打 `DATA_QUALITY_INSUFFICIENT`，排序时置于末尾 | `src/cold_vending_feats/thermal_stress_rank/service.py` | `tests/test_thermal_stress_rank.py::TestThermalStressRank::test_out_of_order_events_block_ranking_but_stress_still_returned` |
| 同一时刻货道销量被运营更正 | 桥接缓存只按时间戳命中，门店拿到更正前的销量特征与补货分 | 缓存键纳入完整货道销量/库存指纹，更正后旧键失效，销量特征与补货分强制重算 | `src/cold_vending_feats/probe_schema_bridge/service.py` | `tests/test_probe_schema_bridge.py::TestProbeSchemaBridge::test_sales_correction_same_timestamp_invalidates_cached_features` |

## 4. 核心一致性与工程不变式
- **时间因果一致性**：同一批事件流在任意修改 `event_ts > cutoff_ts` 未来记录后，产出的补货特征帧完全逐字段相等。
- **批处理不变式**：任意单柜推理结果与混长短拼批推理对应切片结果的最大绝对误差严格 `< 1e-6`。
- **版本单调与配置一致**：策略版本号在 SQLite WAL 事务下严格单调递增（包含回滚操作），所有下游特征计算记录绑定当前 `config_hash`。
- **落盘原子性与台账可追溯**：审计快照先写同目录临时文件并 `flush`/`fsync`，再通过 `os.replace` 原子替换；每条台账携带前序哈希形成校验链。

## 5. 当前范围与运行边界
- 仅使用 Python 3.11 标准库实现，不依赖外部消息队列、向量库或深度学习框架。
- 非目标范围：不直接下发冷柜硬件固件控制指令，不处理冷链干线物流车载 GPS 轨迹调度。
