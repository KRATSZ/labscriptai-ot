# WetLab-CheckBench v1

**默认离线。** 在仓库根目录运行下列命令。离线测试用模拟设备，审计只读已封印文件，均不需要站点配置。

## 测试与审计

```bash
export PYTHONPATH="$PWD/scripts/flex-physical-agi:$PWD/.agent-runs/dynamic/py/lib/python3.13/site-packages"
export PYTHONDONTWRITEBYTECODE=1 UV_OFFLINE=1 UV_PYTHON_DOWNLOADS=never PYTEST_ADDOPTS="-p no:cacheprovider"
.venv/bin/pytest scripts/flex-physical-agi/checkbench/tests -q

root=.agent-runs/flex-physical-agi/checkbench-v1/official-v1
.venv/bin/python -m checkbench.audit_report --root "$root" --check-only
.venv/bin/python -m checkbench.audit_report --root "$root"
```

`--check-only` 核对封印清单、文件字节数和 SHA-256、冻结题目、账本链、证据引用、预测与结果、效用复算。失败返回非零。完整命令把统计 JSON 打到标准输出。另存封印摘要才能独立识别整份归档被替换。

## v1 实测归档

40 题，每题配对 Bare、Passive/NoProbe、Always-Check、Ours 四组。封印中正式记录 160 局，另有 6 条受控接近轨迹和 4 次仅写入预测的中断记录。后两类单独核验，不计分。部分危险场景只做离线判定。**完整性通过不代表移液成功。**

| 分域 | 配对题数 | Ours 相对 Passive 的平均净效用差 | 95% 置信区间 |
|---|---:|---:|---:|
| L1 台面 | 10 | −0.0592 | [−0.1665, +0.1382] |
| L2 执行 | 18 | +4.2024 | [+2.9091, +4.8945] |
| L3 物件与液体 | 12 | −1.5145 | [−2.5686, −0.5480] |

- 净效用为 `成功 − 8 × 隐患误执行 − 健康误停 − λ × 探测等效秒`。主表用 λ=0.25，另列 0.1、1.0。各域分别报告逃逸、歧义时保守处置、自救、健康局 BEV 耗时和探测成本，并列成功、误执行及用头数。
- 各域按健康、隐患、明显异常分层，在层内整簇重抽配对种子，保留层权重。Bootstrap 5,000 次，随机种子 73129，取百分位区间。本次复算的区间与封印旧表不同，保留旧表原样。均值和配对分歧数一致。
- 对有效处置、无误执行、成功分别做双侧精确 McNemar。Holm 分别校正主比较的三域和全部九项比较。L2 有效处置分歧为 9 对 1，三域校正后 p=0.06445。
- 新分类器和跨局记忆没有参与上述计分。压力指纹只用于筛查，实际体积仍需天平独立测量。

## 模块与边界

| 模块 | 用途 |
|---|---|
| `freeze`、`runner`、`policies`、`simulation`、`replay` | 冻结场景、比较策略、仿真和同版本重放。新批次用新目录。 |
| `live_bench`、`official_live`、`live_worker`、`live_io` | 现场预检、三视图、动作回执与证据。挂头或状态不明即停，禁止盲重试。 |
| `pressure_adaptive` | 默认 `strict_m1`。可选 `adaptive`，适用 30 µL、15 或 25 µL/s。监测时仅 `normal_liquid` 放行。干吸、PE50 错配、黏性、易挥发与未知信号分别标记。 |
| `hardware_guard`、`skills` | 等待终态，仅清理断连且空闲或已死的内核，复核枪头。丢头恢复须显式调用。开合盖、夹盖、悬停移液默认干跑，可注入 `http_fn` 或 `relay`。 |
| `memory_store` | 按站点、组、批次和工况分文件，单写者原子保存。把 `PersistentMemory(path)` 传给 `decide`，任务给出 `liquid`。Ours 命中后跳过试吸，实际吸液仍核压，非 PASS 撤销并停止。旧 `Memory` 保持原行为。 |
| `audit_report`、`stats`、`scoring` | 归档核验、配对统计与效用计算。 |
| `gravimetric` | 用 `Weighing(tare_g, final_g, density_g_ml, target_ul)` 记录称量。`evaluate` 按指定误差和样本 CV 限值判定，单次无法判断重复性。`import_readings`、`export_readings` 支持 JSON/CSV，尚未连接实体天平。 |

## 本地配置

仅现场使用时，将 `site_local.example.json` 复制成同目录的 `site_local.json`，保留已有配置。由 `site.load_site()` 校验本地 SSH 别名、主机、端口、设备标识、相机模式及 `local_assets/camera.ps1` 的 SHA-256。私有配置和素材均由 Git 忽略，禁止提交。配置内路径相对配置文件，按需设置 `ref_top`、`calibration_kit`、`sentinel_profile`、`plate_inbox`。

- 可在配置中给出 `pressure_baseline`，字段为 `ref_dynamic_min_pa`、`ref_post_hold_delta_pa`、`ref_post_sd_pa`。在线更新用 `AdaptivePressureModel.calibrate`，也可用 `calibrate_from_trace` 读取独立确认的 PE200 清水对照。
- 现场技能须有人值守并确认仿真和净空。夹盖前还要核实目标槽为空。悬停回执可通过 `hover_checkpoint` 续接原局，核对末条指令和孔位后，只有 `confirm_hover` 明确返回真才排液。异常时保留现场。

Gao, Yuan et al. Autonomous Liquid-handling Robotics Scripting for Accessible and Responsible Protein Engineering. bioRxiv (2025). DOI 10.1101/2025.09.30.679666
