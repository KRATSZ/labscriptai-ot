# 现场标定 · 先量参照物，再量枪尖

**【确定】这些工具只读本地文件和坐标。现场精度还不知道。** 没有独立量过的参照物、原图或复核签字，就保留草稿。不要用机器人指令坐标、旧模型尺寸或历史录像给自己作证。

## 1. 准备和拍照

1. 在设备静止且按现场规程允许放置物品时操作。选一块能平放的棋盘格板、带直角的刻度尺或平整量块。用独立量具核对格距、水平尺寸、厚度和垫高，记下量具编号、单位、有效期及误差。单排尺刻度共线，不能单独解出平面单应。
2. 定好台面原点、X/Y 方向和高度零点。至少取 **3 个实测高度**，覆盖台面、耗材上沿和实际观察区域。高度取标记所在表面。每层在中心、边缘和工作区附近放参照物，不改变相机、分辨率、对焦或裁切。
3. 每处同步保留 **顶视 top、前视 front、侧视 side** 三张原图。拍清参照点，记录各路实际采样毫秒和时钟偏差。遮挡、反光或侧视几乎只剩一条线时换位置重拍。没有采样时刻就留空。
4. 每路、每层至少用 **4 个分散的非共线点**拟合，四点时任意三点都不能共线。建议多取点，提前留出另外至少 2 个相隔较远的点检查尺度，再留出不同位置或另一次拍摄作独立验证。不得把相同点重复登记成验证点。

每条原始记录留好运行、动作、帧和点的编号，相机编号与视角，原图路径、宽高、采样时间、镜头与去畸变配置，参照物和量具编号，像素 `[u,v]`、实测 `[X,Y,Z]` 毫米、是否留出、遮挡、记录人。像素从左上角起算。三路用同一个毫米坐标系。保留原始记录，拟合 JSON 只存其中一部分。

## 2. 每路单独求尺度

输入文件每路一份。下表是字段说明，未知数值不能填零代替。

| 字段 | 怎么填 |
|---|---|
| 外层 `view`、`timestamp_ms`、`samples` | 单个视角，标定记录时间或 `null`，该视角所有高度的点列表 |
| 每个点的 `height_mm`、`xy_mm` | 实测 Z 和平面坐标 `[X,Y]`，单位毫米 |
| 每个点的 `uv_px`、`holdout` | 同一成像配置下的像素坐标，留出点写 `true`，拟合点写 `false` |

平面换算请统一使用已校正畸变的像素。三维方法另按相机模型使用原生像素，避免重复去畸变。仓库根目录下用本机已有依赖运行，换成现场输入路径和一个新的输出名。

```bash
export UV_OFFLINE=1
v=scripts/flex-physical-agi/verify
uv run --with numpy python "$v/calibration_kit/scale.py" --samples top.points.json --out top.draft.json
```

每层单独输出像素到毫米的矩阵、中心位置沿两轴的局部毫米/像素、点数、拟合和留出残差。透视下不同位置的比例可不同，换算用完整矩阵。点不够、重复、共线或矩阵退化会报错。没有留出点时 `holdout` 为空，只有一个留出点时无法核对两点间尺度。

**以下是建议门槛，未经现场实测。** 每路、每层分别查看留出点的最大重投影误差 `max_reprojection_px`，建议小于 **1 像素**。留出点两两间距的最大相对误差 `max_scale_error_pct` 建议小于 **1%**。同时检查 `rmse_mm` 和 `max_error_mm` 是否满足任务所需精度。检查未通过、缺留出点或相机位置变化时重新采集。软件始终写 `status=draft`、`absolute_verified=false`，不会自动批准。

## 3. 量枪尖和目标点

先明确“目标点”是哪一点，例如瓶口中心。用独立量具或已知距离的检具，在不同位置、高度和重复拍摄中核对两端定位误差。把标注、标尺、镜头、视角、同步和重复性影响都计入每个端点的总误差上限 `point_error_mm`。没有可信上限就保持未知。拟合残差本身不足以证明这个上限。

- **有高度差时用三维。** 复用 [三摄标定](../../real2sim/deck_self_calibration.py) 的 `self_calibrate`。提供本次三路原生图、相机内外参和畸变、独立测量的非共面 `landmarks[view]`，每点含 `xyz_mm, uv_px, holdout`。每路至少 6 个有效拟合点、4 个跨高度留出点，实测核对后方可声明 `surveyed`。检查三路都已绝对标定。不要用仅相对定位的结果或仿真专用的 `exact_cameras`。
- **能确认两点同高时可用平面。** 只选已复核的相机、实测高度和拟合区域。保留草稿原件，复核人在签字副本中确认 `status=verified`、`absolute_verified=true`。工具不跨高度插值，不在标定区域外推。单张平面图无法判断离面高度。

在 `scripts/flex-physical-agi` 下导入。三维输入的两组像素均为按视角名索引的字典，至少两个共同视角清晰可见。使用同次标定返回的相机与复核记录。下面的变量都来自实际审核过的输入。

```python
from verify.calibration_kit.tip_distance import distance_from_views, distance_on_plane

spatial = distance_from_views(cameras, camera_report, tip_by_view, target_by_view,
                              point_error_mm=bound_mm, max_reprojection_px=limit_px)
planar = distance_on_plane(signed_scale, tip_px, target_px, view=view,
                           height_mm=z_mm, point_error_mm=bound_mm)
```

返回 `distance_mm` 和 `lower_mm, upper_mm`。若两个端点的定位误差各不超过 e，距离误差至多为 2e，下限截到零。区间依赖输入上限，不代表统计置信度。缺标定、视角不足、射线近乎平行或重投影不一致时保留 `unknown`。枪尖到目标点的直线距离不能证明整条路径无碰撞，也不能代替板位偏移或体积测量。

## 4. 给裁判准备一份草稿

对照 [六张卡](../criteria_cards.json) 抄写适用卡号、版本、证据来源和单位。先保留空量程、空阈值和未标定状态。例如下面仅展示搬板卡的草稿结构，**没有任何已批准的现场参数**。

```json
{
  "source_mode": "live", "card_id": "move_plate", "version": 1,
  "status": "draft", "approved_by": null, "timestamp_ms": null,
  "criteria": {
    "placement_error_mm": {
      "source_mode": "live", "source": "deck_metrology", "unit": "mm",
      "calibrated": false, "range": null, "threshold": null
    }
  }
}
```

1. 用松爪后独立测得的板位偏移验证可用量程 `range`，由负责人确认非负偏移上限 `threshold`。视觉尺度通过无法单独确定板位允差。
2. 吸入量和实收量分别由独立计量器校核，用“实测量减目标量”的有符号量程和双边允差。压力另用同配置、有标签的实测对照拟合，按 [压力分类说明](../README.md#压力与每板质控) 保存 `calibration_id`。装头、架孔等布尔信号也要验证来源和适用条件。
3. **必须由现场负责人复核并签字后才能用于 live。** 核对仪器和适用范围、原图和留出误差、标定版本、日期、有效期和复核人。签字版本与草稿分存，只为通过核对的条目填写实测参数并设 `calibrated=true`。每条观测另需显式标定状态、实际采样时间和区间。裁判核验字段一致性，不能鉴别签名真伪。禁止把仿真示例换个来源名投入使用。
