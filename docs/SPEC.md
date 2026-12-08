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
