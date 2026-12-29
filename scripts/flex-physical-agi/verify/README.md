# Flex 六个动作，怎么确认做对了

**【确定】六张卡都是草稿，只做旁路观察（`shadow`）。**
核验库本身只读本地记录、判结果、给建议、记账。只有显式启动下方独立入口才会连现场。
即使拿到 `PASS`，也没有启动下一步的权限。现场准备见 [24 小时到 72 小时清单](RUNBOOK-24H-72H.md)。

只想看台面变化时，可直接使用 [Flex 动态世界模型](../../../docs/flex-dynamic-world.md)。它只读取本地照片，支持逐帧回放和连续观察。

## 阶段 1 · 离线复验

在仓库根目录运行。需要 macOS 或 Linux、Python 3.11–3.13、uv 以及本机缓存的项目依赖。下层 SDK 使用根目录 `.venv`，测试进程单独加载指定版本的 NumPy 和 OpenCV。不要把这两套依赖合并安装。

```bash
export UV_OFFLINE=1 UV_PYTHON_DOWNLOADS=never
uv run --offline --with pytest --with numpy==2.5.5 --with opencv-python-headless==4.11.0.86 --with pillow python -m pytest -q scripts/flex-physical-agi/verify/tests/
```

追加 `-rs` 可分别查看私有现场档案缺失和可选 SDK 依赖缺失。测试不需要现场配置。不得通过调用现场入口来补档。

### 覆盖本机配置

[env_config.py](env_config.py) 启动时读取 [公开模板](site_config.example.json)。本机可复制为同目录已忽略的 `site_config.local.json`，仅填写变更字段。也可用 `FLEX_VERIFY_CONFIG` 指向仓库外的 JSON 替代本机文件。单项环境变量优先级最高，名称为 `FLEX_VERIFY_` 加大写字段名。更改后重启进程。

| 配置 | 用途 |
| --- | --- |
| `robot_host`、`robot_serial` | 机器人地址及预期身份，协调端和 Windows 内存工作进程共用 |
| `peer_ip`、`peer_name` | 对端状态匹配及报错标签。公开默认值均为文档示例 |
| `thermocycler_serial` | 固定热循环仪身份。其余模块仍按运行时台面记录交叉核对 |
| `archive_root`、`bundle_dir`、`camera_session` | 回放根目录、站点自备的连接和相机脚本目录、该目录下的相机配置子目录。相对路径从仓库根解析 |
| `m1_run_id`、`m2_run_id`、`m3_run_id`、`g2b_run_id` | 参考运行编号。模板中的同名占位符随编号更新，编号不能带目录分隔符 |
| `m1_plan`、`m3_reference`、`g2b_reference` | M1 计划、M3 归位图、G3 比对用的 G2b 归位图。可直接填文件路径，相对路径从 `archive_root` 解析 |
| `c3_reference`、`d3_reference`、`sub1_registration` | 两张参考图和注册记录目录，相对路径从 `archive_root` 解析 |
| `m1_profile`、`m2_profile`、`m3_calibration`、`general_pressure_model` | 标定文件路径相对仓库根解析。M1 计划及 M1、M2、M3 标定的 `run_id` 须匹配对应档案编号。通用压力模型的 `run_ids` 须含 M1、G1 和模型自身的标定编号 |
| `sub1_run_id`、`sub1_sample`、`sub1_spec` | Sub1 回放编号、采集目录和本地 API 规范。采集目录相对 `archive_root/live/<sub1_run_id>`，规范相对仓库根 |
| `font_regular`、`font_bold` | 生成图文复盘时由 Pillow 读取的字体名或文件 |

现场入口在连接前核对已有标定。协调端打包和 Windows 接收时用[同一套校验](calibration_identity.py)复核来源。编号错配会报错，当前任务编号不能代替标定来源。M1 留出样本单独核对 `m1_holdout_run_id`。M3 续跑保留首点对应的 `initial_run_id`。

标准目录只需替换档案根、相关运行编号和配套标定文件。非标准目录可直接用 `FLEX_VERIFY_M3_REFERENCE`、`FLEX_VERIFY_G2B_REFERENCE` 等覆盖单个文件。所有路径都接受本地绝对路径。G3 在归位前读取参考图，归位后使用同一份像素比对。报告保留仓库内相对路径，仓库外使用 `archive/<相对路径>` 或 `external/<文件名>`。历史报告中的其他编号见公开模板，替换时请使用对应的原场次，避免混用不同事件的证据。

例如 `FLEX_VERIFY_ROBOT_HOST=robot.example` 和 `FLEX_VERIFY_ROBOT_SERIAL=FLEX-EXAMPLE-2`。缺失的显式文件、未知 JSON 键、重复键及非法地址会报错。真实配置、SSH 凭据、原片及现场输出应留在版本控制之外。外部连接脚本自行管理登录账户和连接目标。配置不授予启动设备的权限。

### 证据边界

- [测试输入](tests/fixtures/)只保留算法使用的字段。压力目录含 26 条训练对照和 2 条独立恢复窗口。另存边界窗口及编排回放需要的数值和回执字段。压力值原样保留，时间换成相对毫秒，同一标识符在不同输入间使用一致的替代 UUID。历史 `source_mode` 描述输入来源。缺失的图像、动作和完成状态不从数值反推。
- [合成网格](tests/synthetic_grid.py)、模拟空台面和禁用采集的脚本模板用于视觉算法和进程通信测试。缺少成组原片、签收记录、原始账本或专有归档时，依赖它们的集成用例会说明跳过原因。安装了档案却缺少必要字段时应失败。不要修改原账本中的标识或重算历史链。
- 历史回放使用目录别名，例如 `gen-sub3-pressure` 和 `gen-sub4-mission`。原始站点的档案名、标定标识和未脱敏回执需在私有环境中配套使用。旧 C3 回放额外依赖完整项目中的 `deck_alignment.py`，部分完整任务仿真还需单独缓存 Opentrons 9.0.0。本分支保留相关检查，未带入旧三维项目或现场资料目录。
- 下文是完整项目的历史记录。历史通过数、现场状态和旧命令均有各自的时间及测试范围。私有报告链接已移除。这里的离线测试不对当前真机、相机或计量精度作结论。

## 2026-12-25　Sub 4 · 目标驱动编排与真机交接

**【确定】总验收大字版 · Sub 4 现场证据 · 归位后 12 格**

一根 B3/G8，清水空吸自救完成。夹爪将 PE200 盒搬回 A2（29 满、67 空），B3 空。B1 closed / idle，双枪无头，夹爪 homed_ready，已归位。末次读数为 0 活跃任务、0 内核、0 Windows 缓存文件，临时 tailscaled 退出。历史状态只用于审计，不能用来直接续发真机动作。

**没有达到无中断真机验收。** 开盖后前、后两格分别触发未知判定，均在取头前停机。现场照片经双视图开盖模板和模块序列号绑定复核。合盖首次判定 0.5474 ms，配对间隔 312.36 ms 超出 300 ms。停机后只重新取证，复核 0.5475 ms、配对 175.33 ms。原始停机和三次介入见 16 行主链，恢复记录 仅有一次自动切槽。最终版本增加延迟配对的只读取证重试，保留原门限，完整流程已离线回放，未再上机消耗新头。

### 声明任务

[通用编排器](general_orchestrator.py) 负责目标与状态转换，[值守适配器](mission_flex.py) 负责当前 Flex 的设备约束、回执和独立 setup run。构造目标不会连接设备。下面是本次验收输入，换布局时只改目标和已经确认的耗材身份。

```python
from verify.general_orchestrator import (
    LabMission, OpenLidStep, CloseLidStep, LiquidTransferStep, MoveLabwareStep,
)
from verify.g3_sim import RACK

mission = LabMission(steps=(
    OpenLidStep(module_slot="B1"),
    LiquidTransferStep(source="D2/A3", backup_sources=("D2/A1",),
                       target="D2/A2", volume_ul=50.0, tip_slot="auto"),
    CloseLidStep(module_slot="B1"),
    MoveLabwareStep(source_slot="B3", target_slot="A2"),
), confirmed_twins={"B3": RACK})
```

- `run_mission(mission, backend, folder)` 使用全新证据目录。每一步重读台面。PE50/200 身份不明、目标被占、未知障碍、压力不明、传感器冲突或回执丢失均停。M5 只对确诊空吸原位复位，最多依次切换两处已声明的备用清水源。每个转移只允许一次取头，不重发动作。
- 声明、几何规划和压力公式覆盖 10–200 µL。当前真机适配器只放行已标定的 20、30、50、100 µL 清水，左侧单通道、PE200、12 道储液槽。槽位必须符合实际几何与模块安装，当前热循环仪视觉模板绑定 B1。开盖区域全程禁飞，规划占位高度不当作实测尺寸。
- 先模拟各分支，再用现场新图复核路线。Opentrons 9.0.0 通过。完整轨迹的 LogicPass 不支持 moveToCoordinates，剔除非液体移动后两分支的液体账通过。实测到位后判空本地 44.809 ms、往返 54.102 ms，另计取头后移动 8.099 秒。空气 +24.766 Pa，原位复位 +24.807 Pa，重吸清水 −167.835 Pa。D2/A2 仅一次 50 µL 分液命令，独立称重 unknown。
- 原生搬运耗时 33.579 秒。940 帧连续检查在 A3 附近有两个变化区，松爪首帧有遮挡。归位后 12 格扫描 74.363 ms，含取图 539.69 ms，96 孔与搬前一致，周边无遮挡复核未见变化。未测绝对落位精度。
- [新增 33 项测试](tests/test_gen_sub4_orchestrator.py) 覆盖跨槽、不同体积、分支、红线、主链、真机数据与无网络整程回放。全量 753 通过，0 失败。存储体检 只估算，不压缩或删除原件。

在仓库根目录离线复验。报告脚本只读已落盘的实测数据，不启动真机。

```sh
uv run --with pytest --with numpy==2.5.5 --with opencv-python-headless==4.11.0.86 --with pillow python -m pytest -q scripts/flex-physical-agi/verify/tests/
PYTHONPATH=scripts/flex-physical-agi uv run --with numpy==2.5.5 --with opencv-python-headless==4.11.0.86 --with pillow python .agent-runs/flex-physical-agi/first-run-live/gen-sub4-mission-da9762bc-08bc-5e00-86b4-6e1f60492601/report.py
python3 scripts/flex-physical-agi/verify/storage_janitor.py --dry-run
```

## 2026-12-25　历史验收 · G1、G2、G3

**【确定】G1–G3 原总览　两次自救、夹爪往返均完成。最终双枪无头、夹爪就绪、枪头盒回 A2、B3 空，归位请求成功。0 活跃任务、0 内核、0 Windows 缓存文件，临时 tailscaled 退出。** 以下早期停机说明均为历史记录，禁止按旧状态续发动作。

- G1 连续 10/10　一次任务完成十轮，压力全部通过。40 次动作中 4 次往返超过 100 ms。
- G2 空孔换孔　D6 缺头后自动改取 F3，54.277 ms 判空。同次干头空吸当时 UNKNOWN，已隔离丢头。原记录不改。
- G2b 干头切槽　只用 F9 一根新头，C3 判空本地 68.495 ms、往返 109.449 ms。D2/A3 动态最低 / 提离保压 +23.572 / +24.975 Pa，FAIL。原位复位 +24.814 Pa，自动改用 D2/A1，−55.706 / −128.249 Pa，PASS。D2/A2 分液 30 µL 命令成功，A3 退头，7 行主账本验链通过。分液量未独立测量，账本保留 UNKNOWN。恢复记录中 raw 文件名以 relay/ 为基准。
- G3 夹爪往返　原定义 127.75 × 85.75 × 62 mm，16 N，抓取高度 20.5 mm，未提供 gripperOffsets 或 allowedRoles。9.0.0 原生模拟包含 C2 115 mm 包络。现场两次 moveLabware 均 HTTP 201 / succeeded，33.882 和 33.339 秒。松爪首帧遮挡，连续观察有变化报警。中间增加了一次模拟过的 home，让出视野。两次无遮挡复核均未见周边变化，C2 未见倾倒。两行 live.jsonl 的 PASS 对应搬运命令，独立精度未知。

[压力判据](m1_pressure.py) 沿用 M1 清水和湿头全部约束。在保压间隔与噪声检查通过后，额外允许空气保压范围内、动态最低与保压相差 ≤15 Pa 且动态最低高于清水动态上界的干头空吸。旧 G2 干头 1 条、M1 湿头 5 条、M1 及 G1 清水 15 条均按预期回放。堵头及半吸为异常构造用例，不能外推到所有实物故障。

[G2b](g2_trial.py) 复用清水监督器，跳过 D6，首次取头前连续两次新图须通过且首选孔一致。[G3](g3_trial.py) 使用专用空载任务和同步原图，执行者逐段看图放行。松爪和让出视野后的判定分别保存。[盒位检测](lid_and_gripper_vision.py) 对 PE200 采用搬前模板。B3 相对外推位置偏差 (+4.80, −4.57) 像素，A2 相对原位 (−0.09, −0.24) 像素。孔距折算未经绝对标定，不用于运动控制。未独立测量振动、绝对落位误差或实际分液量。

本次全量测试 **673 通过，0 失败**。仅离线重建本次汇总及两份详情页可在仓库根目录运行 `PYTHONPATH=scripts/flex-physical-agi uv run --with pytest --with numpy==2.5.5 --with opencv-python-headless==4.11.0.86 --with pillow python -m verify.acceptance_report`。实证目录和 ledger.py 主链规则保留。

## 2026-12-25 M6 · Flex 清水耐久（历史）

十小时计划总览 · [真机适配器](recovery_live_adapter.py) · [封闭路线](m6_route.py) · [离线核验](m6_report.py) · [回归用例](tests/test_m6_live_adapter.py)

### G1 历史实测 33da2581 · 1/10 轮，第 2 轮 A8 取头保护停机

**【确定】11:35 停机回读为左枪有头，未最终归位。第 2 轮未吸液。请现场接管，禁止重取或续发。** 大字报告 · 指标 · A8 回执 · 停机回读 · 全量测试

- E5 完成，顶视复算由满变空。清水波形 1/1 PASS，保压 −133.566 Pa，动态最低 −54.833 Pa。独立体积未知。A8 取头命令成功，传感器有头，8/8 个参照孔可见，目标环形覆盖率 20.83%，判空要求低于 15%。即时与补帧 JPEG 离线回放均未知。未修改视觉或压力判据。
- 25 条命令与回执一致，账本 5 行验链通过。停止后无活跃任务、无内核、无临时 tailscaled，Windows 缓存为空。已检查 38 份导出，其中 33 张照片。开跑前 631 项、停机后 632 项测试通过。历史 216.907 ms 间隙在当前 350 ms 门槛下离线通过，400 ms 断流仍被拦截。
- 【确定】另有离线规划风险。排除 E5、A8，以第 1 轮退头图和第 2 轮 C3 两图固定回放，初始 22 个候选，逐轮重算第 10 轮只剩 6 个各有 3 个参照的孔，全部不满足取头前的额外 1 个参照余量。仅在离线搜索中按至少 4 个参照规划可找到十轮路径。此问题与本次第 2 轮停机分开处理。下一次先核实现场已接管、左枪状态和归位，再以新图复核，不能沿用旧任务。

### 历史实测 0ea8d614 · 1/10 轮，吸液阶段缺采样

**【确定】第 2 轮保护停机。停机及第二次只读回查均为左枪有头、可能带水，未最终归位。禁止直接续发。** 大字报告 · 指标 · 第二次回读

- 第 1 轮 C10 完成。第 2 轮 D2 已取头，在 D2/A1 吸液并抬升后停止，未重吸、分液或退头。取头本地 48.548、28.967 ms，均即时判空。压力 1 PASS、1 UNKNOWN。独立体积 unknown。自救 0、硬停 1。29 条命令与回执一致，6 行账本验链通过，45 份导出完整。无活跃任务、内核、Windows 缓存文件或临时 tailscaled。全量回归 627 项通过。
- 保压窗改为 (0, 500] ms，保留至少 5 点和末点 ≥320 ms。旧 bbc1f554 第 8 轮离线回放 −129.373 Pa、normal_liquid，历史结论未改。本次第 2 轮保压 10 点、末点 476.456 ms，吸液阶段 3254.829 至 3471.737 ms 之间缺采样，间隔 216.907 ms 超过 200 ms，未插值、未放宽判据。下一步先核查 S0 采样停顿。
- 取头范围限 A–F 行第 2–10 列。第 11 列 A11、B11 仅参与光学比较，不可取头。按原始两图复核，限定范围内有 18 个候选，仅靠同范围参照最多连取 9 次。加入两个亮度参照后有 19 个候选，回放均看全参照。每轮按最新帧、已用孔和剩余轮数重新计算可行顺序。扣除 C10、D2 后，按第 1 轮退头图和第 2 轮 C3 图复核，最多再连取 8 次，不能直接新开十轮。

### 历史实测 bbc1f554 · 第 8 轮吸液压力未分类

**【确定】7/10 轮，未通过十轮耐久验收。左枪停机时仍有头，可能带液，未归位。请按现场规程接管。** 逐轮报告 · 全部指标 · 停机回读

- 同一任务完成 C8、C4、C7、C3、C9、C5、C6。第 8 轮 E9 取头判空成功，吸液并在 D2/A1 抬升后保护停机。未重吸、未分液、未退头，第 9、10 轮未启动。自救 0 次，硬停 1 次。131 条命令与回执相符，30 行账本验链通过。停机回读无活跃 run、无维护任务、0 个内核。Windows 缓存为空，临时连接退出，保留 `keep.lock`。禁止直接续发。
- 第 8 轮原始采样在抬升后的 400 ms 窗口内有 5 个点，末点 317.912 ms 未达到 320 ms，下一点 407.884 ms 已越界。两端都返回 `unknown`。报告保留空值，不补点、不改阈值。已完成轮次清水压力 7/7，全部吸液尝试 7/8（87.5%）。实际体积未知。
- 7 个完整轮次取头第一阶段本地中位 / P95 / 最大为 43.757 / 50.867 / 51.098 ms，往返 51.848 / 75.689 / 82.926 ms。8 次实际取头的本地和往返均 ≤100 ms。前后顶视复算确认 C3–C8 由满变空，C9 在第 5 轮退头图判空，第 7 轮退头图为未知。未用前一张图替换未知结果。
- 本次沿用固定背景金字塔光流与 RANSAC 配准、上下两行参照邻域及阴影参照环规则。旧 B9 当时未判空。新版离线回放在两帧都识别出 11 个参照环及空孔。遮挡对照中只剩 8 个时不再入选，只剩 7 个时拒绝判空。回放不改变历史现场结论。

本次全量回归 **623 通过，0 失败**，用时 110.31 秒。新增对吸液后压力未分类的回归检查。已核对导出的 204 份原件，含 174 张照片。只读存储体检占用 108.378 MiB，预计释放 0，两次硬停目录均已锁定。

### 历史实测 dc7c2c56 · 第 8 轮取头未确认

**【确定】当时完成 7/10 轮，第 8 轮 B9 取头后保护停机，左枪当时仍有头，未归位。** 历史原始记录和图表。此次运行编号为 `dc7c2c56-1a4d-5691-bc0d-c731e4d70d41`。

- B4、B7、B8、D5、B5、D7、B3 完成全程。前后顶视复算正好新增这 7 个空孔。取头反馈本地中位 / P95 / 最大 32.552 / 36.851 / 37.085 ms，往返 50.303 / 56.209 / 56.362 ms。清水压力 7/7，保压 −132.68 ± 3.64 Pa，动态最低 −34.35 ± 1.28 Pa。独立体积 unknown。未触发自动重吸或偏移退头。
- B9 取头后设备成功返回 C3 位点，左枪有头，视觉可见参照环不足，未确认空孔。第 8 轮未吸液。29 行账本链有效，127 条设备命令与反馈相符。停止后两次回读均为 0 个内核、无活跃任务。证据保留 `keep.lock`。需现场核对并依设备规程处理左枪，禁止直接续发或强制归位。
- 旧版停机后增加上一轮 C3 图像的参照环余量筛选，早期版本回放时能在取头前排除 B9。此后邻域与阴影规则已更新，见上方本次回放。Windows 当时已逐文件核对旧运行本地副本后清除 21 个缓存，剩余 0 个。

全量回归最终 **622 通过，0 失败**，其中 M6 新增 16 项。上次回归的万次循环中，模拟帧老化至 117.67 ms 被 100 ms 门限拒绝，重跑未改门限。

启动前另有三次预检中止，分别为压力连接握手超时、S0 未就绪、早期顶视参照与现场不匹配。三次各只有 3 条装载命令，无取头或移液。保留对应的 `keep.lock`、命令历史和停机回读。

- 只用左 P1000、A2 的 PE200 和 D2 清水。复用一个 setup run、一个三路相机进程和同一个 20 Hz S0 内核。分步发送已模拟的命令，读取从 0 开始的 250 条历史并核对总长、状态、ID 和顺序。每条子命令前再查门和急停。全程绕开 C2 的 115 mm 开盖管包络和 D3 磁力架。水平转运按 150 mm 枪尖高度模拟，A3 箱内退头位置单列，不当作高位。
- 已核对 M3 归位原图与本次静态双帧。仅转换顶视采样网格，保留原来的固定标志、枪头架边缘和通道阈值。A1–F1、第 11–12 列、B6、D4、D6、D8、F6 和本轮已尝试孔一律排除。A3 退头后复查满孔，取头后在 C3 观察阴影下的目标孔与周边圆环。第一阶段只记录即时结果，后续补帧不回填即时结果。
- M1 清水档案由 `m1_profile` 指定，默认是 `calibration_kit/live_pressure_profile_30ul.json`。30 µL、25 µL/s，吸液后同孔上提，Windows 和本机均按原始 S0 采样分类。只有两个结果一致且明确为空吸，才允许在同一位置排空空气，按 M5 限次加深。仅在 A3 退头命令明确成功且传感器持续报有头时，才允许评估 3 mm 偏移复试。设备报错、回执不明、压力未分类或失联均停机留证，不重放运动。
- `stage1_local_ms` 从 Windows 收到反馈请求起算，`stage1_e2e_ms` 从 Mac 收到动作回执起算。每轮主表取取头反馈，所有动作保留在 `actions`。P95 采用线性插值，压力标准差使用样本标准差。压力 PASS 限于波形，独立称重为 unknown，主账本的实际复核字段为 null。
- 默认导入无动作。M5 通用入口继续拒绝真机，M6 只在已获授权的值守场次显式调用。禁止复用已消耗的孔位清单或旧 run 自动续发。复核已保存数据用 `verify.m6_report.build(folder)`，不连接设备。

## 2026-12-25 M5 · 目标驱动自恢复大脑

**【确定】只做清水仿真和历史回放。** [监督器](recovery_supervisor.py) 按目标逐轮核对取头、吸液、分液、退头。下面的 [离线模型](recovery_sim.py) 需要本仓库的 Opentrons 共享数据和M4 命令中的视觉依赖。在仓库根目录用 `PYTHONPATH=scripts/flex-physical-agi` 运行，输出目录须为空。

```python
from verify.recovery_sim import WaterSimulation
from verify.recovery_supervisor import TransferGoal, run_supervised_rounds

sim = WaterSimulation()
sim.obstacles.update({"C2", "D3"})
goal = TransferGoal(rounds=10, backup_sources=("D2/A4",))
memory = run_supervised_rounds(sim, goal, ".agent-runs/m5-water-demo")
print(memory.guidance if memory.hard_stop else (memory.completed_rounds, sim.delivered))
```

- 默认每轮从 D2/A1 向 D2/A2 转移 30 µL。只用指定的备用清水槽。跨轮跳过坏孔和用过的孔，只在吸液成功后记住水槽与深度。新增障碍保留到本次运行结束，每次动作都重新检查原路线或绕行路线。可用 `module_steps=("open_lid", "move_plate", "close_lid")` 加入模块状态演练。
- 每步共用最多 2 次自救机会。空吸必须另有空头确认，复核并复位柱塞后才能再吸。最多加深一次 0.5 mm，距底至少 1 mm。仍空吸或已到下限才换槽。退头仅允许 A3 内偏移 3 mm 一次。连续第 3 轮出现故障就停，硬错首次即停。未确认运动绝不重发，不自动抬枪、归零或续跑。
- 自救或停机时查看 `recovery_trace.json`。账本沿用 `ledger.record_outcome`，来源为 `sim` 或 `replay`，未独立计量。自救完成写 `recovered`，硬停写 `keep.lock`，按 `memory.guidance` 人工接管。压力曲线和盖图分别调用 M1、M2 默认标定。压力分类不能证明交付体积。
- M6 需实现 `Backend` 的只读检查、观察通道恢复、逐动作模拟、单次执行与停止锁定。沿用 `fast_live_runner` 的 `observations`，还需独立确认命令、门、急停、高位、位置和持液状态。现有固定序列不能直接插入重试。M5 拒绝 `live`，未接入现场。离线模型只校验移液路径的名义几何与模拟状态，夹爪和盖仅模拟状态变化。

**[故障注入与耐久演练](tests/test_m5_recovery_soul.py)**

| 类别 | 覆盖内容 | 通过 |
| --- | --- | ---: |
| 自救 | 空孔、两连空、视觉未空 3，空吸加深和备用槽 4，粘头 1，C2 / D3 绕行 2 | 10/10 |
| 自救 | 陈旧帧、热漂、只读断连、压力流及动作后复拍 5，盖遮挡、未到位及延迟到位 3，夹爪走廊 2 | 10/10 |
| 硬停 | 动作前联锁 8，动作后失联、回执与硬件异常 8，持液或压力异常 7，吸前非空或未知 3，坏曲线 1 | 27/27 |
| 硬停 | 单步与连续故障预算 3，禁止叠取 1，路径或模拟不符 4，到底及复位失败 2，退头失败或越界 2，盖异常 3，走廊或暂停编号异常 2，连续断连 1 | 18/18 |
| 耐久 | 跨轮学习 1 组，随机种子 5、42、20261225 各 1 组，每组 10 轮。每组混沌注入 2 次空孔、1 次空吸、1 次陈旧帧、1 次粘头 | 4/4 |
| 接口与证据 | 参数边界、拒绝现场和旧目录、自救单独保护、损坏账本保全、M1 压力与 M2 盖图历史回放 | 8/8 |

**全量 606 项通过，0 失败，49.18 秒**（原有 529 项，M5 新增 77 项）。69 个自救、硬停和耐久用例均执行零等待、极低配额的实际清理，普通对照被压缩并淘汰，保护目录的原件字节、修改时间及账本链均保持完好。另测故意破坏的账本，拒绝追加并保留原件。复验命令见下方 M4。

本机留存种子 20261225 的 10 轮自救记录 和 50 行仿真账本。第 5 轮从 2.0 mm 调至 1.5 mm，随后沿用。第 7、9 轮分别跳过 D5、B5。

<a id="m4"></a>

## 2026-12-25 M4 · 离线存储与断联保护

**要保留高清原件，在该运行目录放一个 `keep.lock`。** 从仓库根目录运行以下只读体检。

```sh
uv run --with pillow python scripts/flex-physical-agi/verify/storage_janitor.py --dry-run
```

默认扫描 `.agent-runs/flex-physical-agi/first-run-live/`，也可用 `--root` 指定目录。只在采集结束后把 `--dry-run` 换成 `--apply` 才会改盘。后者会永久替换原图，并可能删除整次普通运行。此处未安装定时任务。正常 PASS 或明确归档的试跑按以下顺序处理。

1. 目录超过 24 小时，宽度大于 640 的 JPEG 等比缩到 640 像素宽，质量 72。超过 100 KiB 的压力 JSON 转为可无损读取的 `.json.gz`。只替换变小的文件，并在 `archived.json` 记录压缩。用 `--compress-after-hours` 调整时限。
2. 压缩后仍超过 2048 MiB，从旧到新淘汰，目标为配额的 85%。可调 `--max-total-mb` 和 `--target-ratio`。保护内容计入总量，无法达标时报告剩余占用。
3. `refs/`、`calibration_kit/`、锁定、异常、FAIL、自恢复、待复盘、未知或账本损坏的目录一律保留。工具复用 `live/.lock`，不改写 `live.jsonl`。

Windows 反馈服务启动时清理 `用户目录下的 flex-feedback/` 的旧临时缓存，默认 48 小时或 512 MiB。跳过当前运行、锁定目录、账本和没有 `exported.ok` 确认的原件。新采集使用有界内存，最多 512 个文件、256 MiB。三路各留最新一帧，S0 最多 2700 点，队列最多 32 条。预览丢弃会告警，压力无法保存会 HOLD。导出前意外退出可能丢失尚在内存的文件。

只读查询与反馈握手默认重试一次，退避 0.1 秒。环境变量 `FLEX_READ_RETRIES`、`FLEX_RETRY_BACKOFF`、`FLEX_QUERY_TIMEOUT`、`FLEX_FEEDBACK_TIMEOUT` 分别控制重试次数、退避秒数、查询和反馈默认超时秒数。运行中只继续等待原回执。断流后停止，禁止重放未确认运动。临时内核按本次 UUID 删除，最多三轮并回读确认。持续断网无法确认时须人工核对。

**本轮离线验收【确定】**　原有 475 项和 [M4 新增 54 项](tests/test_m4_robustness.py) 全部通过，共 529 项，53.07 秒。未连接 Flex 或 Windows 现场电脑。以下时延只含本机模拟输入到 Stage 1 回调。

| 检查 | 本轮记录 |
| --- | --- |
| 10,000 次完整两阶段反馈 | Stage 1 中位 0.3790 ms，P99 0.7981 ms。tracemalloc 从循环前开始，初始 / 峰值 / 结束为 0.0 / 613.4 / 366.7 KiB。第 3000、6000、10000 次回收后为 364.0、366.2、366.7 KiB。只统计追踪期间的分配，不代表进程总内存或七天实测。 |
| 50 个临时目录 | 53.854 → 14.835 MiB，减少 72.45%。40 张图及 40 条曲线压缩，40 条账本链都有效。按时间淘汰 25 个普通目录后剩 12.295 MiB，目标 12.358 MiB。10 个受保护目录的文件内容和修改时间不变。 |
| 故障注入 | SSH 断流与残行、反馈重连、单路与全路掉帧、GET 延迟 2 秒及 500/503/重置、CAN、内核断联、队列满、只读与盘满均通过。模拟内核删除前两次失败、第三次成功后回读无残留，持续失败时拒绝确认。 |
| 真实目录只读扫描 | 53,270,749 字节（50.803 MiB）。保护 7 个目录，其中异常标志 3 个。1 个普通目录未满 24 小时。预计可释放 0，未执行压缩或删除。 |

在仓库根目录复验，附加 `-s` 可见本轮压测输出。

```sh
uv run --with pytest --with numpy==2.5.5 --with opencv-python-headless==4.11.0.86 --with pillow python -m pytest -q scripts/flex-physical-agi/verify/tests/
```

## 2026-12-25 M3 · 空枪嘴手眼标定

大字报告及三路叠加图 · [标定 JSON](calibration_kit/live_camera_handeye_calib.json) · 回归结果

【确定】三个高度共 12 点、36 张原片。首轮 p01 后夹爪状态触发保护停止。核对 Opentrons 9.0.0 的闲置夹爪逻辑、命令历史、静止照片和设备状态后，从原位续采 p02 至 p12。两轮共 12 次移动，无装头，两轮均已停止，最终归位、无活跃 run、临时连接已释放。全量 475 项通过。

前视拟合 9 点平均 / 最大 0.658 / 1.486 px，留出 p03、p08、p10 为 2.849 / 4.109 px。p08 和 p10 在查看漏检图后补充了图像规则，未参与矩阵拟合。侧视及顶视无法可靠看见同一枪嘴。无 3D 毫米误差，状态保持 incomplete。顶视 CAD 检查仅适用于名义台面。建议先改变侧机位再采新留出点。禁止用于运动放行。

仅离线重放时，在仓库根目录设置 `D=.agent-runs/flex-physical-agi/first-run-live/m3-handeye-5734126d-2eeb-593e-9228-0d04df81e28a`，然后运行 `PYTHONPATH=scripts/flex-physical-agi uv run --with numpy==2.5.5 --with opencv-python-headless==4.11.0.86 --with pillow python -m verify.m3_report "$D" --run "$D"`。原件保存在本机，首轮的运行记录以 initial- 开头。

## 2026-12-25 M2 · 热循环仪与搬板观察

现场大字版和三视图 · [标定参数](calibration_kit/live_lid_vision_profile.json) · 现场账本

B1 两轮开合盖。首轮拟合，首张开盖图在首轮合盖后回放。第二轮固定参数，顶视加侧视现场识别 2/2。按采集时刻复核 4 PASS，未做独立第三方审计。结束时 closed、idle，专用 run 已停止，临时连接已退出。全量 463 项通过，包含 M2 新增 26 项。旧测试缺失的 holdout-commands.json 由原 run 的只读 GET 恢复，已核对两条命令与原压力窗口。

从仓库根目录运行 `PYTHONPATH=scripts/flex-physical-agi uv run --with numpy==2.5.5 --with opencv-python-headless==4.11.0.86 --with pillow python -m verify.m2_report` 可离线复核并重建 HTML，不重发动作。原始记录依赖本机 .agent-runs。夹爪仅用 `.venv/bin/python -IB scripts/flex-physical-agi/verify/m2_sim.py` 跑虚拟硬件。没有真实空板，未抓取。B2、B3、C3 轮廓为固定机位估计，2 mm 和 2° 只用于合成测试，不是实测公差。

Windows 观察通道用 `visual_start` 启动三路相机，不开压力采样。给 `fast_live_runner.bundle` 传入当前机位确认过的空槽图 `empty_reference`。以 `feedback` 请求 `thermocycler_lid` 或 `gripper_transfer_labware`。搬板从 `phase=start` 起传 source、target、corridor_boxes 和可选 shadow_boxes，至 `phase=release` 传松爪后的 after_qpc_ms。逐帧保留异常，间隔超过 100 ms 时不能报全程通过。每步使用不同 label。通过 `judge.evaluate_visual` 绑定独立松爪信号及时间戳，缺实物标定不可给搬板真机 PASS。最后 stop、export。监控不替代硬件安全联锁。

## 2026-12-24 快速反馈 · Sub 1

本次只读实测与模拟结果（大字版） · [Windows 反馈](win_fast_feedback.py) · [Mac 驱动](fast_live_runner.py)

本次没有运动或写台面。左枪 S0 一秒 29 点，28.96 Hz。现场五次长连接查询中位数 111.461 ms，完整判断未达到 100 ms。Windows 有 OpenCV，未装 Pillow。固件 v68 单读会重置回波缓冲，见 `physics/pressure_probe_tool.py`。本次只在空闲时试读，尚未验证运动时并发和 B2 退避后的可见性。不可与另一压力读取、液面探测或回波任务共用。

本地模拟用 `fast_live_runner.py PLAN.json [--include-air-control]`，复用原四动作计划，可写 `tip_well: auto`。只在另行获准的值守场次使用 `--live --operator-at-estop`。须有新建且已加载的空闲 setup，空气对照要求 D2/A3 确为空槽。自动选择当前 A2 满孔，选择变化则重新模拟。按原台面守卫核对门、急停、运行及工具状态。取头阶段含 B2 高位退避。缺帧、错头、取头孔不明或采集故障暂停。值守下无独立计量与标定的 UNKNOWN 只做记录，绝不计为成功。

Windows 通过标准输入逐行接收 JSON，顺序为 `ping`、`baseline`、各步 `feedback`、`stop`、`export`。例 `{"cmd":"feedback","action":"aspirate","window_ms":[1000,2200],"volume_ul":30}`。实际窗口用 Flex 末条命令的 UTC 毫秒，含孔内移动。相机用 Windows QPC，驱动另传 `after_qpc_ms` 排除回执之前的帧。`ok` 只表示值守流程未触发暂停。完整波形由后台补到动作后 400 ms，缺失不插值。`local_total_ms` 从 Windows 收到反馈请求算起，`since_http_ms` 从 Windows 收到动作 HTTP 回执算起，`e2e_ms` 从 Mac 收到动作回执算起。三者都不代表从电机实际停止起算的时延。

原图和压力暂存于 Windows 反馈进程的有界内存，实时只回小 JSON。结束后拉回 `first-run-live/fast/<run_id>/`，含 `live.jsonl`、图片、压力 JSON 和 `index.html`。空气对照按吸液卡记录，标为 `air_control` 并保留缺失预测。单次对照不能建立标定。

## 2026-12-24 真机成果

**四步首跑图文回放** · 原始输入计划 · 账本 · 观测 · 日报

取头、吸水、排水、退头共 15 条命令，全部返回 HTTP 201 和 succeeded。保存了 8 组三视图共 24 张原图。A2/D6 对照显示取头前有头、退头后孔已空。取头后即时画面受遮挡，首步曾暂停，后续在值守下完成。账本 4 次判决均为 `UNKNOWN`。30 µL 是指令量，缺少独立计量。

**D3 磁力架自动登记** · 更新前 · PUT 回执 · GET 回读 · 更新后

D3 从 `singleRightSlot` 改为 `magneticBlockV1`，PUT 和回读均为 HTTP 200，其余 11 槽及模块绑定不变。

首跑入口为 `live_first_run.py`，默认不执行。显式执行须带计划和 `--confirm-operator-at-estop`。每个动作前核对一次门、急停、工具、台面与运行状态，逐条检查命令回执和绕行坐标，动作后采集三视图并读取枪头传感器。默认遇到 `UNKNOWN` 暂停，显式 `--shadow-attended-run` 可在值守下继续，故障或 `FAIL` 仍停止。历史账本只读回放，不重写原件。

视觉参考图放在 refs，其中 `replay/` 仅供离线认孔、微移与遮挡回归。清理后离线复验通过 398 项，含上述四步存档回放。下文为原有离线验证链。

## 五件事

1. **判据卡**写清楚每个动作必须看到什么。动作前仍由原来的技能预检台面、路径和工具。卡片的 `preconditions` 是交接清单，动作后裁判不代做预检。
2. **独立证据**来自同一次动作的传感器、图像或独立计量。命令成功、计划体积和软件库存变化都不能当作实测。
3. **裁判**逐项看来源、时间、单位、标定和整个误差区间。只给 `PASS`、`FAIL`、`UNKNOWN`。
4. **短回执**告诉模型结果、中文摘要和至多三个选项。模型只能提议。探测函数只返回建议的 ID。
5. **账本**先记预测，再记判决、后续复核和差异原因。有人接手就另记一笔。原记录只追加，不覆盖。

## 六张卡

| 动作和卡 ID | 必须能确认 | 仍待实测的判据 |
|---|---|---|
| 取头 `pick_tip` | 每个启用通道有头，原架对应孔从有头变空 | 无数值允差，需验证各通道和逐孔检测 |
| 吸液 `aspirate` | 压力类别正常，另有独立计量的吸入量 | 压力分类带、吸入量误差范围 |
| 分液 `dispense` | 接收位置正确，另有接收端实收量 | 实收量误差范围 |
| 丢头 `drop_tip` | 各通道无头，对应枪头进入废弃区 | 无数值允差，需验证落头可见性 |
| 搬板 `move_plate` | 原槽空、板正确、松爪后就位、周围物品完好 | 松爪后的板位偏移上限 |
| 开合盖 `open_close_lid` | 模块状态和独立图像都符合本次开或关的请求 | 无数值允差，需验证开、关和遮挡三类回读 |

[现有技能](../skills/lab_skills.py)与卡的映射在 `verify.SKILL_CARDS`。其中 `dispense_and_drop` 要分别验分液和丢头。原槽纠偏不满足“原槽空”，不套用搬板卡。
[历史记录](../harness/physical_lessons.json)里的 50 µL 是设定量。±2 µL 只是示例，未作为现场允差。夹爪扫倒高瓶的错题要求核对沿途物品，即使板落在目标槽也要查。

## 端到端离线演练

**【确定】正常演练执行 6 次技能，覆盖 6 张卡，产生 7 次判决。默认和加载示例标定都得到 1 PASS、0 FAIL、6 UNKNOWN。**
取头通过。加载示例后，搬板的板位偏移单项也通过。缺少全程周边监控，搬板整卡仍为未知。

在仓库根目录运行。只用本机数据和依赖。若系统 Python 缺 OpenCV，脚本自动用本机 `uv --offline` 缓存运行架孔检测。首次使用须已有 NumPy 和 OpenCV 4.11.0.86 缓存。

```bash
export UV_OFFLINE=1
v=scripts/flex-physical-agi/verify
python3 "$v/e2e_sim.py" --ledger ./flex_sim_ledger.jsonl --out ./flex_sim_report.md
python3 "$v/e2e_sim.py" --ledger ./flex_sim_ledger_pass.jsonl --out ./flex_sim_report_pass.md --sim-profile "$v/fixtures/sim_profile.example.json"
python3 "$v/e2e_sim.py" --ledger ./flex_sim_missing_tip.jsonl --out ./flex_sim_missing_tip.md --inject missing_tip
python3 "$v/e2e_sim.py" --ledger ./flex_sim_stale_observation.jsonl --out ./flex_sim_stale_observation.md --inject stale_observation
python3 "$v/daily_report.py" --ledger ./flex_sim_ledger.jsonl --events ./flex_sim_report.events.json --out ./flex_sim_report_copy.md
```

每次演练写 JSONL 账本、Markdown 日报和同名 `.events.json` 事件文件。终端逐项显示判决和摘要。日报命令省略 `--out` 可直接查看。重复使用同一仿真账本时只追加，日报用 `ledger_run_id` 统计本次，行数和末条哈希覆盖整条链。要留存不同日报和事件文件，请使用不同的输出名。

| 顺序 | 仿真里核对了什么 | 默认 | 示例标定 | 真机需补的证据 |
|---|---|---|---|---|
| 取头 | C2/A1 单通道回读，按前后 `used_wells` 生成两张合成图，调用现有 PE50 检测器确认满→空 | PASS | PASS | 同步逐通道检测、独立的原架前后实拍，验证遮挡与误检 |
| 吸液 | D2/A1 模拟库存减少，持液估计增加 | UNKNOWN | UNKNOWN | 同次压力轨迹、匹配拟合版本、独立吸入量及误差区间 |
| 分液 | C3/B1 模拟库存增加 | UNKNOWN | UNKNOWN | 目标孔独立图像、接收端独立计量及误差区间 |
| 丢头 | 传感器回读无头 | UNKNOWN | UNKNOWN | 废弃区拍到对应枪头落入 |
| 搬板 | C3→D3，源槽、板身份、松爪、仿真坐标与 `vision_result` | UNKNOWN | UNKNOWN | 全程周边监控、松爪后独立测位及实测允差 |
| 开盖、合盖 | B1 模块先开后合，两次独立回读和判决 | 各 UNKNOWN | 各 UNKNOWN | 两次独立到位画面、停放状态和扫掠区复核 |

- 固定脚本复用 `FlexSkillLibrary`、`simulation_frame` 和 `SimBackend` 的预检及执行。分液丢头只执行一次，提前写两笔预测，之后分别裁判。原槽纠偏没有对应卡，不计搬板。移液后 `homed=False`，现有仿真没有归位技能。开盖前保留搬板后的台面和模块，另起已停放的仿真场景，未执行或核验归位。
- 演练采用旁路观察。缺仪器的判决保持未知，后续仅按固定离线脚本取证，不给控制许可。技能拒绝、明确失败或取头未确认就停止。注入 `missing_tip` 改动取头后的传感器副本，得到 FAIL。注入 `stale_observation` 让两项采样超时 1 ms，得到 UNKNOWN。两例都只写 1 次预测、1 次结果、1 次脚本模拟接管，均不再吸液。
- [示例标定](fixtures/sim_profile.example.json) **仅用于仿真演示、不是真机标定**。每张卡单独绑定 `sim`、卡号与版本。压力拟合来自原测试的五条合成对照。仿真没有本次压力记录，不会套用对照作为本次观测。板位误差取仿真实际坐标与槽位基准的距离，加载示例后由缺标定转为单项通过。完整合成证据的三张卡另有独立单元测试，不计入演练。
- 每笔预测固定为成功、置信度 0.8、版本 `sim-script-v0`，按 `action_id` 对应结果。仅 PASS 和 FAIL 可与预测比较。无独立复核的 `actual_ok` 保留空值。事件文件中的 `checks` 保存观测、原始状态摘要、短回执、判决原因、只读建议和账本行号。技术性退出码 0 只表示演练和报告生成成功。

**本轮验收 · 2026-12-23**　新增 45 项、原有 136 项和 70 个子测试全部通过，0 失败。原套件单独运行也有相同的 36 条矩阵运算警告。四份账本均通过链校验，16 份短回执重判一致，四份日报重新生成后逐字节一致。

```bash
export UV_OFFLINE=1
uv run --with pytest --with numpy --with opencv-python-headless==4.11.0.86 --with pillow python -m pytest -q scripts/flex-physical-agi/verify/tests scripts/flex-physical-agi/physics/test_physics_monitor.py scripts/flex-physical-agi/skills/test_skills_and_catalog.py
```

### 日报与只读导入

`daily_report.render_daily_report(metrics, events)` 不访问磁盘。命令行先用 `compute_metrics` 校验整条链，来源不一致、链损坏或账本比记录的行数短时拒绝出报。默认汇总整本账，跨天请按[运行清单](RUNBOOK-24H-72H.md)分账。未提供的数据、没有分母的比率显示“未知”。例子可直接看上面生成的 `./flex_sim_report.events.json`。

| 事件字段 | 约定 |
|---|---|
| `date, timezone, window_start, window_end, day_index, source_mode, device, card_version, calibration_version, reporter, run_id` | 起止时刻带时区，报告人缺省时显示任务 ID |
| `rounds_started, rounds_completed, rounds_failed, rounds_unknown, rounds_aborted, rounds_not_passed` | 完成表示脚本走完。未通过传去重总数或轮次 ID 列表，失败、未知与中止可重叠，不能直接相加 |
| `prediction_mismatches, mismatch_evidence, escape_evidence` | 不一致次数及复核证据索引。动作数、已复核数和逃逸率从账本取 |
| `sentinel` | `standard, blank, drift, isolated` 分别列异常、漂移和隔离板号。空列表表示已查无异常 |
| `interventions, unattended_hours, forced_watch_hours, unattended_start, unattended_end, gaps` | 接管列表中每项含 `start, end, by, reason, action`。不将脚本运行时间折算为无人时长 |
| `consumables` | `tips, plates, reagent, waste, covers_next_window`，余量要写单位 |
| `chain_ok, line_count, last_hash, backup_location, risks, next_step, reviewer` | 链校验与交接。已知校验失败不得写成通过 |

[只读适配器](live_observation_adapter.py) 仅处理传入字典或本地 JSONL。每行用 `run_id, action_id, action, source_mode, timestamp_ms, values`，`action` 用卡 ID。只有明确标记为 `live` 的记录可用。单项未重复写 `action_id` 时沿用同一行的绑定，已有冲突会保留给裁判。缺采样时间、来源、区间、单位或标定状态均不补值。坏行保留为一条不可判读的记录。现场配置要另行提供，适配器不接设备，不写账本。

```python
from verify.live_observation_adapter import load_observations, to_observation
from verify.judge import evaluate

def review_file(path):
    for obs in load_observations(path):
        yield evaluate(obs.get("action"), obs)
```

## 真机采证与标定

**【确定】两份历史报告各判 4 个动作，全是 UNKNOWN。** 记录器只接收调用方提供的数据，不读取仪器，也不会启动动作。先看[中文现场标定步骤](calibration_kit/procedure.md)，再按[值守与交接清单](RUNBOOK-24H-72H.md#真机采证与标定)准备。

**2026-12-23 离线验收**　按上方固定 OpenCV 4.11.0.86 的命令复跑，264 项及 70 个子测试通过，0 失败。新增 83 项，采证 29 项、几何 30 项、清单与训练预检 24 项。原有 36 条矩阵运算警告未增加。两份原报告的 SHA-256 前后相同，两个新账本各 8 行，链校验通过。

合成投影在 0、40、100 毫米三层分别恢复 0.625、0.575、0.500 毫米/像素。每层 4 点拟合、3 点留出。平面已知距离 5 毫米，恢复 5 毫米，区间 4.6–5.4。三维已知距离 13 毫米，恢复 13 毫米，区间 12.5–13.5。两组端点误差上限分别按测试输入 0.2、0.25 毫米计算。**这些数字只验证计算，现场精度未知。**

### 记录同一次动作

在 `scripts/flex-physical-agi` 下导入。每个读数明确提供 `metric, value, lower, upper, unit, source, timestamp_ms`。缺失的字段传 `None`，不确定的项目也可以整项不传。

```python
from verify.live_recorder import LiveEvidenceRecorder, judge_record

def collect(run_id, action_id, card_id, observation_ms, samples, raw_path, ledger_path, profile=None):
    recorder = LiveEvidenceRecorder()
    recorder.begin_action(run_id, action_id, card_id, observation_ms)
    for sample in samples:
        recorder.add_value(**sample)
    record = recorder.finish_action()
    recorder.write_jsonl(raw_path)
    verdict, receipt = judge_record(record, ledger_path, profile)
    return verdict.to_dict(), receipt
```

- 以卡 ID 区分动作，分液、丢头各一条。外层时间是本次观测核验时刻，各读数保留自己的采样时刻。默认 `status="observed"`、`calibrated=False`，只有显式布尔 `True` 才写为真。压力分类还可传 `calibration_id`。记录器不猜布尔区间，也不替调用方补时间。
- `write_jsonl` 只追加尚未写出的完整原始记录。原始文件和账本用不同路径。`judge_record` 调用只读适配器、现有裁判和回执，拒绝无绑定或非 live 的外层记录。可传一张卡的已签字配置，或外层为 `source_mode=live`、`profiles` 按卡 ID 索引的配置包。标为草稿或显式留空签字人的配置不参与标定。软件不能鉴别签字真伪，旧版无签字字段的配置也须人工复核。原始读数、标定和复核记录分存。
- 已有事前预测时，可把原记录的 `prediction` 对象传给 `judge_record`，含 `predicted_success, confidence, model_version`。没提供就写一行 `prediction_status=not_recorded`，三项均为 `null`。账本 `predictions` 统计预测行，`missing_predictions` 单列缺失数。有独立复核前 `actual_ok` 留空。不要把本次入账时间当作动作时间。

### 两份历史报告回放

仓库根目录运行。可加 `--profile 已签字配置.json`。每次回放都追加，复测请另选新账本。历史报告保留原始来源 `live`，复盘账本与未来现场窗口分开。每笔结果附源文件名、SHA-256 和从 1 开始的步骤号。没有原动作 ID 时按运行 ID、步骤号和卡号生成索引。

```bash
python3 scripts/flex-physical-agi/verify/live_recorder.py replay --report .agent-runs/flex-physical-agi/live-stage23/stage23_live_report.json --ledger ./flex_live_stage23.jsonl
python3 scripts/flex-physical-agi/verify/live_recorder.py replay --report .agent-runs/flex-physical-agi/live-small-bottle/blind_mission_report.json --ledger ./flex_live_smallbottle.jsonl
```

| 动作 | Stage23 | 小瓶盲测 | 仍缺什么 |
|---|---|---|---|
| 取头 `pick_tip` | UNKNOWN，A6 回读有头 | UNKNOWN，C2/D3 回读有头，事后检测孔空 | A6 缺原孔变空证据。D3 的事后结果无法确认取头时序。两份都缺同步、已标定的逐孔和传感器证据 |
| 吸液 `aspirate` | UNKNOWN | UNKNOWN | `pressure_class`、`aspirate_error_ul`，压力拟合版本、独立吸入量与误差区间、适用量程及允差 |
| 分液 `dispense` | UNKNOWN | UNKNOWN | `target_confirmed`、`dispense_error_ul`，目标独立图像、接收端独立计量与误差区间、适用量程及允差 |
| 丢头 `drop_tip` | UNKNOWN，回读无头 | UNKNOWN，回读无头 | `tip_in_waste` 落入废弃区的独立画面，以及可信的逐通道脱头回读 |

裁判对 8 个动作均先返回 `invalid_timestamp`。报告没有逐动作毫秒时刻，`timings_ms` 只有耗时。历史布尔读数保留原值，缺采样时刻、区间和标定，均列为 `unverified`。`missing_metrics` 只列完全没有的信号，小瓶取头该列表为空仍是未知。两处 50 µL 都是命令量。悬停检查无对应卡，事后查孔仅附到同孔取头记录。没有补判搬板或开合盖。

### 三视图登记和标注

一个目录对应一次动作。支持 `帧名-top.jpg`、`帧名_front.png`、`side_帧名.jpg`、`帧名/top.jpg` 或 `top/帧名.jpg` 等命名。目录登记把原图相对路径放在 `notes`，不读取文件修改时间。不同动作混放时先按原记录整理，或直接传逐帧字典给 `build_manifest(frames, out_path)`。手工录入可用[空白 CSV 表头](manifest_template.csv)。

```bash
v=scripts/flex-physical-agi/verify
python3 "$v/capture_kit.py" build --directory "$FRAME_DIR" --run-id "$RUN_ID" --action-id "$ACTION_ID" --out frames.csv
python3 "$v/capture_kit.py" validate frames.csv
python3 "$v/fast_eyes_train.py" frames.csv --task keypoints --export-format onnx
```

也可用 `.jsonl`。新建清单不会覆盖旧文件。每组按 `run_id, action_id, frame_id` 核对，顶、前、侧各一张。`valid` 代表结构和分组正确，`ready` 还要求补齐图像采样时间和四列人工标签。按 `missing_timestamps` 和 `pending_labels` 回查，遮挡看不清填 `unknown`，不可当成无头。登记程序不检查曝光、同步精度或标注正确性。训练命令只做预检，整帧标签还需配套框或关键点坐标、训练后端和独立验证集，未训练或导出模型。

## 先试一个例子

在仓库根目录运行。下面两条读数是手写的仿真例子，结果应为 `PASS`。删去其中一项就会得到 `UNKNOWN`。

```bash
python3 scripts/flex-physical-agi/verify cards
cat > pick-tip.example.json <<'JSON'
{
  "source_mode": "sim", "timestamp_ms": 1200,
  "values": {
    "tip_detected": {
      "value": true, "lower": true, "upper": true, "unit": "bool",
      "source": "tip_sensor", "timestamp_ms": 1180, "status": "observed", "calibrated": true
    },
    "rack_well_emptied": {
      "value": true, "lower": true, "upper": true, "unit": "bool",
      "source": "fast_tip_detector", "timestamp_ms": 1190, "status": "observed", "calibrated": true
    }
  }
}
JSON
python3 scripts/flex-physical-agi/verify judge --card pick_tip --obs pick-tip.example.json
```

也可以直接传文件。三个命令均向标准输出写 JSON。读文件出错或账本损坏时返回错误 JSON，退出码为 2。

```bash
python3 scripts/flex-physical-agi/verify judge --card dispense --obs obs.json --profile profile.json --now-ms 1200
python3 scripts/flex-physical-agi/verify ledger-metrics --ledger sim.jsonl
```

## 怎样认定证据有效

- `source_mode` 只能是仿真 `sim`、历史回放 `replay`、现场记录 `live`，三者分开统计。来源缺失或非法，整次判未知，不能猜来源补账。
- 按原合同（完整项目）区分直接观测 `observed`、带边界的推算 `inferred` 和未知 `unknown`。核对卡上指定的 `source` 和 `unit`。即使只是判断有无，证据也必须有 `calibrated: true`。这表示采集端已核验该信号是否可用。
- 每个值须给出 `lower ≤ value ≤ upper`。布尔或类别的三个字段须完全相同。遮挡、缺帧、未确认、区间非法、超出标定量程都判未知。不能把未知孔记为空孔，也不能把监控盲区记成周围安全。
- 时间统一用同一时钟的毫秒数。默认以外层 `timestamp_ms` 为判定时刻，可传 `now_ms`。单项时间不能晚于外层时间。300 ms 是沿用 MotionSentinel（完整项目） 的离线新鲜度预算，现场各信号时延仍需测量。重读文件不能刷新采集时间。
- 采集方负责确认**同次动作**、通道、目标孔和仪器配置。可在外层和每个值同时带 `action_id`，给出时必须一致。单项如带 `source_mode` 也必须与外层一致。现场接入需要可信采集方，裁判无法从一段自填 JSON 鉴别传感器真伪。
- 整个区间在允许范围内才算通过。区间与允许范围完全分离算失败，压线跨界算未知。任一可信必选项已明确失败就保留 `FAIL`，其他缺项同时列在 `unknown_criteria`。没有明确故障但有缺项就给 `UNKNOWN`。

### 标定文件

判据卡中 `pending_measurement` 项需要另传匹配卡号、版本和来源的可信 `profile`。下例只展示文件形状，数字仅供 `sim` 测试。正式标定文件由复核方管理，不能来自模型建议或观测里的自报阈值。

```json
{
  "source_mode": "sim", "card_id": "dispense", "version": 1,
  "criteria": {
    "dispense_error_ul": {
      "calibrated": true, "source": "destination_volume_meter", "unit": "uL",
      "range": [-8, 8], "threshold": [-1, 1]
    }
  }
}
```

`range` 是该测量能覆盖的量程，`threshold` 是动作合格线。先查量程，再看合格线。体积误差用“独立实测量减目标量”的有符号区间，板位偏移用非负距离和单个上限。未标定时，即使带有 `provisional_value` 也不能通过。

### 压力与每板质控

- `pressure_classifier.fit_from_records(records)` 复用 [PressureCalibrationProfile.fit](../physics/pressure_monitor.py)。同一配置、体积、来源下至少五次不同的带标签记录，液体和空气各至少两次。每条含 `label`、`readings`（毫秒与 Pa 数对）、`window_ms`、`volume_ul`、`source_mode`。这是算法的最低输入要求，现场还需独立验证。
- `classify(record, fitted)` 只判断压力，未拟合返回 `UNKNOWN / pressure_uncalibrated`。实际采集时间取分析窗口后有效样本的末时刻。用 `pressure_calibration(fitted)` 在可信配置中登记 `criteria.pressure_class`，裁判核对拟合版本。卡内 `normal_liquid` 是目标类别，具体压力分界待测。空吸或持续异常负压会报故障，不能据此断定具体堵塞原因。
- 将压力观测的 `values` 与同次独立的 `aspirate_error_ul` 合并，配置中也要有该项的量程和允差。沿用双模态验证（完整项目）的证据边界。仅有压力、液面图像或命令量，都不能证明实际体积。
- `sentinel_qc.evaluate_plate(readings, profile)` 分别检查标准孔和空白孔。两端须有相同的 `source_mode`、`unit`。读数按 `standard` 和 `blank` 分组，各组是孔号到读数的字典。标定文件须有 `calibrated: true`，每组给 `range`、`max_drift` 和逐孔 `baseline`。逐孔与固定基线比，缺孔、无基线或未标定就不能通过。范围和漂移上限均待现场确认。

## 怎样记一笔

在 `scripts/flex-physical-agi` 下导入 `verify`。以下示例使用前面保存的仿真观测。后续复核没有结果时，留作 `None`。

```python
from verify import get_card
from verify.judge import evaluate
from verify.ledger import record_prediction, record_outcome, record_intervention
from verify.probes import choose_probe
from verify.receipt import make_receipt

def check_pick(path, run_id, obs):
    card = get_card("pick_tip")
    record_prediction(path, run_id, "pick_tip", True, 0.8, "sim-example", source_mode="sim")
    v = evaluate("pick_tip", obs)
    receipt = make_receipt(v, card)
    if v.verdict == "UNKNOWN":
        receipt["next_options"] = [choose_probe(card, v, budget_ms=50)]
    record_outcome(path, run_id, "pick_tip", v, None, "未复核", v.evidence_refs)
    return receipt
```

- 探测只选当前判决允许且预算足够的项，按成本、ID 排序。成本是离线调度估值。取头会消耗新头，与吸液、分液、丢头一样按不可撤回处理，只准只读复核。其他动作最多允许可撤回探测。目前菜单全为只读。预算耗尽或没有合适选项返回 `stop_and_call`。明确失败时先停下，复核只用于查原因。
- 真有人接手才调用 `record_intervention(path, run_id, action, reason, by)`。裸判决字符串、预测和接管的来源默认 `sim`，回放或现场记录需显式传 `source_mode`。传入 `Verdict` 时沿用它的来源。每种来源单独一份账本。
- 每次尝试只记一条 `outcome`。复核结果已知时填布尔值，说明归因，保留证据索引。不要按裁判的结论倒填 `actual_ok`。总数只数结果行，预测和接管各自计数。`unknown_rate` 是未知数除以总数。`escape_failures` 是放行后被复核为错的条数，`escape_rate` 除以已复核的 PASS 数，`escape_rate_total` 除以所有结果数。分母为空时为 `null`。另列未复核 PASS 数与各动作分组。
- 账本用 POSIX 文件锁、逐条落盘和 SHA-256 前向链。`verify_chain(path)` 检查序号、内容和前一条哈希。链损坏时拒绝继续追加或统计。完整截去末尾若干行或整链重算，单靠本地链无法发现，日报另存行数和末条哈希。

## 加卡、改阈值、跑回归

1. 在 [criteria_cards.json](criteria_cards.json) 新增唯一 ID 或提高原卡版本，写明证据、单位、来源、时效、可撤回性和探测菜单。同步检查技能映射、中文回执和测试。
2. 逻辑判据用 `eq`，有符号误差用 `between`，非负偏移上限用 `le`。实测项先设 `calibration_required: true` 和 `threshold_source: "pending_measurement"`。独立复核前保留草稿与 `shadow`。
3. **改判据必须重跑历史错题。** 至少复查高瓶扫倒、台面配置错位、缺头、空吸、未独立计量、遮挡和过期。合成回归、历史回放和现场结果分开。缺原始证据的历史题保留未知，记录新旧判决差异，不能用新结果覆盖旧账。

以下为完整项目的历史命令，依赖未随本分支分发的其他测试。仅复验本分支请使用页首的固定版本命令。

```bash
export UV_OFFLINE=1
uv run --with pytest --with numpy --with opencv-python-headless --with pillow python -m pytest -q scripts/flex-physical-agi/verify/tests scripts/flex-physical-agi/physics/test_physics_monitor.py scripts/flex-physical-agi/skills/test_skills_and_catalog.py
uv run --with pytest --with numpy --with opencv-python-headless --with pillow python -m pytest -q scripts/flex-physical-agi
uv run --with pytest --with numpy==2.5.5 --with opencv-python-headless==4.11.0.86 --with pillow python -m pytest -q scripts/flex-physical-agi
```

### 2026-12-23 验证链 v0 离线核验记录（接入前）

| 范围 | 通过 | 失败 |
|---|---:|---:|
| 新增合成测试 | 67 | 0 |
| 指定验收（上面第一个测试命令） | 136，另有 70 个子测试通过 | 0 |
| 全目录，默认 OpenCV 5.1.0、NumPy 2.5.5 | 230，另有 126 个子测试通过 | 5 |
| 全目录，OpenCV 4.11.0、NumPy 2.5.5 | 235，另有 126 个子测试通过 | 0 |

默认环境另加 `--ignore=scripts/flex-physical-agi/verify` 后，原目录 163 项通过，同样 5 项失败。保留原代码和断言，上面最后一条命令用于当时的完整工作树。

| 既有测试 | 默认环境的失败位置和原因 |
|---|---|
| `DemoPipeline.test_receipts_and_model_responses_are_not_fabricated` | `demo/test_demo_pipeline.py:91`，历史瓶口高度复算 177.519 mm，存档 178.73 mm |
| `RealReplayTests.test_all_recorded_triplets_hand_clear_and_relocalization` | `vision/_offline.py:140`，直线检测返回二维数组，旧代码按三维索引 |
| `EngineTests.test_mode_switch_and_reordering` | 同一处数组维度错误 |
| `ArchiveTests.test_legacy_pass1_all_groups_are_stationary` | 同一处数组维度错误 |
| `ArchiveTests.test_top2_sampled_triplets_both_directions_and_contact` | 同一处数组维度错误 |

这轮旧版新增测试只用合成数据。既有套件另含本地历史记录回放。以上结果不代表真机精度、现场可用性或连续无人运行时长。

依照本仓库 LabscriptAI Research Citation License v1.0，公开使用请引用 Gao, Yuan et al. “Autonomous Liquid-handling Robotics Scripting for Accessible and Responsible Protein Engineering.” bioRxiv (2025). DOI 10.1101/2025.09.30.679666.
