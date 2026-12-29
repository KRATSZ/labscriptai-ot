# Flex 动态世界模型 · 单机位观察版

**【确定】2026-12-29 已完成本地图片连续观察、逐帧回放和离线复测。** 识别格位、跟踪新变化、暂存被挡住的物体。只读文件，不打开相机，不连接设备，不写回台面状态。新机位、真实陌生物的表现待现场核对。

## 明天先看什么

1. 在这台 Mac 上双击仓库根目录的 [Flex动态观察.command](../Flex动态观察.command)。选一张与现有标定一致、清楚且无遮挡的 **1280 × 960** 顶视基准照片。已有物体会进入背景，想观察的陌生物应在基准之后才出现。
2. 保持终端打开。观察器只看同目录启动后新写完的 `*-top.jpg`，例如 `000001-top.jpg`。照片必须由已有图像来源送到本机，观察器本身不采集。页面自动刷新。点击照片里的格位，顶部会显示选中格位的状态。先目视确认四角和格线对齐。相机在基准之前就挪过，程序未必能发现。
3. **验收用一段未见过的录像或新照片序列。** 先核对静止画面没有漂移，再对照一个普通彩色物件的出现、跨格、遮挡、重新可见和离开。另测两个相似物；分不清时应保留不确定性。核对用人工记录，对不上就保留失败片段。中断图片更新后应显示过期。不要根据此页推断高度、碰撞间隙或设备可运行。
4. 点击事件按钮跳回变化时刻。回看时如暂停了自动刷新，点“恢复自动刷新”。按 Ctrl+C 退出。终端打印本轮报告位置，默认存在 `.agent-runs/dynamic/sessions/`。一个会话只写一份记录，不覆盖旧报告。

等待新图时，检查目录、文件名、分辨率和文件修改时间。默认 8 秒无新证据即过期，连续相同像素不会续期。新写入的文件以本机修改时间排序，时间戳不证明真实拍摄时间。若相机画面未到本机，以下回放命令仍能使用。

## 取舍和证据

**推荐先固定相机，沿用 Flex CAD 和标定的台面平面，在同一画面里维护格位与物体轨迹。** 未知物出现时先回答“哪里变了、还在不在”。外观不足以确认材质、型号或身份。单视角投影会受高度和遮挡影响，保留未知比猜高度更有用。

| 开源方案 | 可以学什么 | 本次取舍 |
| --- | --- | --- |
| [DynaMem 项目](https://dynamem.github.io/) · [实现](https://github.com/hello-robot/stretch_ai/blob/main/docs/dynamem.md) | 用新 RGB-D 观测插入和清除三维点，更新空间记忆 | 借鉴“新观测更新旧状态”。当前只有单路彩色顶视图，遮挡期间保留记忆 |
| [Norfair](https://github.com/tryolabs/norfair) · [ByteTrack](https://github.com/FoundationVision/ByteTrack) | 可定制目标匹配距离，利用弱检测维持轨迹 | 复用思想，用外观、位置、重叠和近似匹配的歧义来保留编号。没有引入额外跟踪框架 |
| [SAM 2](https://github.com/facebookresearch/sam2) · [Cutie](https://github.com/hkchengrex/Cutie) | 提示分割、视频中的掩膜传播与记忆 | 若新录像主要失误来自反光、黏连和边缘分割，可离线比较掩膜跟踪。仍需独立判断新物何时出现、何时离开 |
| [CoTracker](https://github.com/facebookresearch/co-tracker) | 多点视频跟踪 | 适合稠密视频的纹理点跟踪。现有输入可能是间隔较长的照片，无法保证点连续可见 |
| [Khronos](https://github.com/MIT-SPARK/Khronos) | 带时间信息的三维场景图和定位建图 | 有独立深度和位姿证据后再评估三维变化。当前已有固定 CAD，无需重建全部场景 |
| [OpenCV 背景建模](https://docs.opencv.org/4.x/d1/dc5/tutorial_background_subtraction.html) | 自适应 MOG2 与 KNN 前景分割 | 两种均实跑。正式观察使用固定基准，避免长期静止的陌生物被逐渐纳入背景 |

只实跑本项目和 OpenCV 对照。其余为原项目资料与代码路线调研，没有安装权重，也没有声称在本机复现论文结果。

## 实现和边界

- [原台面扫描器](../scripts/flex-physical-agi/verify/bev_deck_scanner.py) 与 [动态观察器](../scripts/flex-physical-agi/verify/dynamic/world.py) 共用一次透视配准、原 Flex CAD 的 12 格、相机漂移检查和已知物识别。保留旧 `rectify` 接口。没有修改原三维模型、硬件或现场配置。
- [前景](../scripts/flex-physical-agi/verify/dynamic/foreground.py) 区分全局照明、局部颜色与轮廓变化。校正白平衡后检查空间连续的微弱色差。微小碎片可能只有细节标记，没有独立编号。
- [轨迹](../scripts/flex-physical-agi/verify/dynamic/tracks.py) 允许多格和无格。陌生物连续两次清晰可见才确认，连续三次可见区域内缺失才移除。遮挡、坏帧和过期不计作离开。格位分类逐帧更新，和陌生物编号分开。相似物交叉、基准已有陌生物、强反光和无色透明物仍会错。局部遮挡与物体替换可能无法区分。
- `index.html` 可离线播放。观察时保留最近 12 条，归档回放包含首帧、有限的变化帧和最近 60 条；`latest.json` 为最新快照；`observations.jsonl` 为去图的逐条证据。文件夹观察优先最新已写完的帧，可能跳帧。历史回放按传入顺序逐张读取。相对时间只代表回放间隔。
- 输出 `flex.visual.v1`，包括来源、质量、格位、轨迹和事件。框坐标为 912 × 814 校正图上的像素，格式为左上角 x、y、宽、高。高度为 null。`observation_only=true`。只读照片和报告保留在本机，私有照片、环境、输出都不进 Git。

## 离线核对记录

| 证据 | 结果和限制 |
| --- | --- |
| 12 月 25 日顶视存档，11 张 | 黑色架对应格位由 A2 到 B3，再回 A2。依据两格分类变化关联，未区分同外观型号。A1/B1 另有局部变化，未证明是独立外来物 |
| 12 月 17 日旧机位，1,137 帧 | 正放第 893 帧候选 C2 → D2，倒放第 289 帧反向。正放 1,115 帧可读、21 帧遮挡、1 帧无效。用历史手工四角，仅比较成对轮廓。方向早已披露，倒放也是同一片段，不能计作盲测或新机位通过 |
| 冻结合成题，开发和留出各 7 段 58 帧 | 两组各命中 6/7 个事件，各有 2 帧误报。漏掉的是首次看到遮挡物时应表达的歧义。两个集合共用场景模板，位置、尺寸和随机种子分开。没有按留出题改评分 |
| 新形状补测 | 椭圆、圆环、三角形、L 形的弱色差用例从 0/12 调到 12/12，属于开发样本。另换五边形、十字、星形及四种颜色，新 24 组的出现、跨格、移除和编号均符合预期。全部为程序合成，不能推断透明物实拍准确率 |
| 浏览器与文件流 | Mac 本机无头 Chrome 验证了三种报告、点击格位、空或坏 JSON 后继续回放、断流过期和半张 JPEG 补写后恢复。桌面 1280 × 800 和窄屏 390 × 844 均无水平溢出。文件选择器仅检查脚本语法，未操作用户桌面 |
| 自动化测试 | 动态模块 55 项全过。核验目录共 850 项通过、54 项因默认路径缺少私有存档跳过。另指定本机有效图像档案，原扫描器 14 项通过。三组有重叠，不能相加 |

**同一留出集的检测对照**。共 45 个可见目标帧次，重叠率阈值 0.25，暂定框也计入。基线采用 OpenCV 默认参数，先用每段基准图预热 30 次，再取前景值 255、面积至少 1,500 像素的连通域。没有对基线做专门调参。仅比较可见目标框，不能解释为跟踪器排名。

| 方法 | 命中 | 漏检 | 有误报的帧 |
| --- | ---: | ---: | ---: |
| MOG2 | 41 | 4 | 7 |
| KNN | 45 | 0 | 7 |
| 本版 | 45 | 0 | 2 |

## 安装和复测

本机已经备好运行环境。新检出只需在仓库根目录创建独立环境。以下命令以 Python 3.13 为例。

```bash
uv venv --python 3.13 .agent-runs/dynamic/py
uv pip install --python .agent-runs/dynamic/py/bin/python numpy==2.5.5 opencv-python-headless==4.11.0.86
```

用新目录查看演示，或明确给出有序图片。默认按第一张建立基准。已有输出不会被覆盖。

```bash
./Flex动态观察.command demo --out .agent-runs/examples/demo-01
./Flex动态观察.command replay --out .agent-runs/examples/replay-01 ./before-top.jpg ./after-top.jpg
./Flex动态观察.command watch --reference ./images/ref.jpg --inbox ./images --out .agent-runs/examples/inbox-01 --open
export PYTHONPATH=scripts/flex-physical-agi
.agent-runs/dynamic/py/bin/python -m verify.dynamic.bench --compare --split holdout --out .agent-runs/examples/holdout.json
```

完整核验目录的开发依赖见 [核验说明](../scripts/flex-physical-agi/verify/README.md)。复核时先留存新的原始输入和人工标注，再核对时间线。先前已看过的片段只做回归。

Gao, Yuan et al. “Autonomous Liquid-handling Robotics Scripting for Accessible and Responsible Protein Engineering.” bioRxiv, 2025. DOI 10.1101/2025.09.30.679666
