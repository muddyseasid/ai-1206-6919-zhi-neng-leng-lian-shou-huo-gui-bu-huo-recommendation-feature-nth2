# 特征数据契约与数值规范 (SPEC)

## 1. 输入事件与标识契约

- **柜号标识 (`cabinet_id`)**：必须始终以字符串存储和传输，禁止转换为整型；例如 `"00419"`、`"00082"` 保留完整前导零。
- **时间戳统一规则**：支持 ISO-8601（含 `Z`、显式时区偏移 `+08:00`）与 Unix 纪元秒数值，内部全部归一化为 UTC 浮点秒；严格以闭开截止关系 `event_ts <= cutoff_ts` 界定可用历史窗口。
- **空值哨兵集合**：`None`、`""`、`"-"`、`"N/A"`、`"NA"`、`"NULL"`、`"NONE"`、`"离线"`、`"未知"`、`NaN`、`Inf` 统一归类为缺失态，与真实物理值 `0.0` 严格区分。

## 2. 跨代特征结构与单位转换公式

| 字段 | v1 原始来源 | v2 原始来源 | v3 目标标准字段 | 换算公式 |
|---|---|---|---|---|
| 温区温度 | `temp_value` + `temp_unit="F"` | `temp_value` + `temp_unit="K"` | `zone_temp_c` (°C) | `(F - 32.0) * 5.0 / 9.0`；`K - 273.15` |
| 门磁开合频次 | `door_events_15m` | `door_open_count_1h` | `door_open_freq_hr` (次/小时) | `door_events_15m * 4.0`；`float(door_open_count_1h)` |
| 相对湿度 | 缺失默认哨兵 | `humidity_value` | `zone_humidity_pct` (%) | 保留原始浮点或进入探头兜底链 |

## 3. Welford 归一化与批对齐精度容限

- **单趟均值方差**：
  $$\delta_n = x_n - \mu_{n-1}, \quad \mu_n = \mu_{n-1} + \frac{\delta_n}{n}, \quad M_{2,n} = M_{2,n-1} + \delta_n (x_n - \mu_n)$$
  $$\sigma = \sqrt{\max(M_{2,N} / N, 0.0) + \varepsilon}, \quad \varepsilon = 10^{-8}$$
  当 $\max(M_{2,N}/N, 0.0) \le 10^{-12}$ 时输出标准化值 `0.0` 并附带 `ZERO_VARIANCE_CHANNEL` 诊断标识。
- **高精度参考容限**：与 50 位 `decimal.Decimal` 参考实现对比，标准差与归一化分值绝对误差 `< 1e-6`。
- **批不变性容限**：动态对齐打包（`restock_batch_pack`）单柜输入与混批输入对应有效货道输出误差 `< 1e-6`。

## 4. 探头三级兜底优先级与原因码表

1. **Tier 1 (`tier1_primary`)**：主探头数据非空、非陈旧（`cutoff_ts - event_ts <= max_probe_staleness_sec`）且通过温区物理范围与 Z-Score OOD 校验，置信度 `1.0`。
2. **Tier 2 (`tier2_zone_peer`)**：主探头故障或断连时，汇总同 `zone_key::cabinet_model` 正常同型柜有效读数均值，置信度 `0.78`。
3. **Tier 3 (`tier3_store_baseline`)**：同片区无有效同型柜时回退至门店静默基线（`configs/cabinet_baselines.json`），置信度 `0.52`。
4. **不可用拒判 (`unavailable`)**：三层均缺失或发生无基线 OOD 异常时返回降级拒判标识 `UNAVAILABLE_OOD_REJECT`，置信度 `0.0`。

### 原因码清单

| 原因码 | 触发条件 |
|---|---|
| `FUTURE_LEAK_TRUNCATED` | 事件时间晚于 `cutoff_ts` |
| `NULL_SENTINEL_DETECTED` | 探头读数命中空值哨兵 |
| `OOD_PROBE_SPIKE` | 温度或湿度超出温区物理极限或 Z-Score 阈值 |
| `STALE_PROBE_READING` | 主探头心跳超时 |
| `TIER2_PEER_FALLBACK` | 已降级至同片区同型柜均值 |
| `TIER3_STORE_BASELINE` | 已降级至门店静默基线 |
| `ZERO_VARIANCE_CHANNEL` | 货道特征方差低于零方差阈值 |
| `FEATURE_DAG_CYCLE` | 衍生特征依赖存在循环路径 |
| `STALE_VERSION_CONFLICT` | 版本提交携带陈旧 `expected_version` |
| `EMPTY_COHORT` / `NO_POSITIVE_SAMPLES` | 离线评测分桶为空或无正样本 |
| `OUT_OF_ORDER_EVENTS` | 开门后窗口内读数上报顺序与时间序不一致 |
| `READING_GAP_EXCEEDED` | 相邻有效读数间隔超过 `max_reading_gap_sec` 断档阈值 |
| `WINDOW_COVERAGE_INSUFFICIENT` | 有效读数覆盖率低于 `thermal_min_window_coverage` 或读点数不足 |
| `DOOR_OPEN_ANCHOR_MISSING` | 窗口内无门磁频次 > 0 的开门锚点 |
| `TEMP_READING_UNRESOLVED` | 窗口内存在经三级兜底仍无法解析的温度读数 |
| `DATA_QUALITY_INSUFFICIENT` | 乱序/断档/稀疏导致该柜不具备照常排序资格，仅返回应力快照 |

## 5. 开门后热应力与补货排序契约

- **开门锚点**：每柜取 cutoff 前时间序首个门磁频次严格大于 0 的读点作为窗口起点，窗口内全部读数参与热应力计算。
- **超温积分**：对相邻有效温度读数以梯形法累计超温面积（单位 °C·s），目标温度取自策略 `zone_target_temp_c`；柜温回落到目标温度之前的持续超温整段计入，忙时窗口在 cutoff 处及时截断返回但已观测超温不丢失。
- **热应力分**：`thermal_stress_score = overtemperature_weight * 超温积分 + door_freq_weight * 窗口最大门磁频次`；门磁频次变化必然引起热应力分与补货分变化。
- **补货分联动**：`restock_urgency_score` 在原有货道逻辑分、温偏惩罚之外叠加 `restock_thermal_stress_weight * thermal_stress_score`。
- **数据质量门**：乱序、断档、覆盖率不足或读点数低于 `thermal_min_valid_readings` 的柜子仍返回应力快照，但 `rankable=false` 并带 `DATA_QUALITY_INSUFFICIENT`，门店排序时置于末尾。
- **销量更正缓存语义**：桥接缓存键与热应力缓存键均包含完整货道销量/库存指纹；同一 `event_ts` 的销量更正自动 miss 旧缓存，销量特征（`total_sales_2h`、`mean_fill_ratio`）与补货分全部重算。
- **特征帧可核对性**：每帧内嵌 `thermal_stress` 对象（开门锚点、逐段超温明细、积分值、门磁分量、质量码、排序资格、缓存命中标记）及门店级 `restock_rankings` 排名。
