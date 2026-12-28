"""Reproduce the two offline acceptance artifacts from local, immutable recordings."""
import json

from PIL import Image, ImageDraw, ImageFont

from . import deck_registration as deck, field_vision as vision, first_run_plan as fp
from .camera_sync import feedback
from .first_run_io import OUT
from .env_config import SITE, evidence_path

ARCHIVE = OUT / "live" / SITE["sub1_run_id"]
SAMPLE = SITE["sub1_sample"]
REGISTRATION = SITE["sub1_registration"]
SPEC = SITE["sub1_spec"]


def overlay(photo, obs, path):
    """Use detector centres and the original perspective, no synthesized holes."""
    img = Image.open(photo).convert("RGB")
    rack = obs["A2"]["observations"]
    pick = obs["A2"]["selected_well"]
    page = Image.new("RGB", (1800, 1180), "#101e2d")
    draw = ImageDraw.Draw(page)
    text = "#f3f8fd"
    mint, coral, orange, yellow = "#42f4bc", "#ff716d", "#ffa62f", "#ffe43d"
    muted = "#afc6dd"

    def label(xy, content, size, color=text, anchor="lm", bold=False):
        font = (SITE["font_bold"] if bold
                else SITE["font_regular"])
        draw.text(xy, content, font=ImageFont.truetype(font, size), fill=color, anchor=anchor)

    label((42, 56), "A2    PE200   /   96 孔顶视核对", 46)
    label((1756, 55), "2026-12-24     ·     1280 × 960    /    PICK BEFORE", 25, muted, "rm")
    origin = (36, 114)
    x0, y0, scale = 505, 199, 5
    crop = img.crop((x0, y0, x0+219, y0+203))
    page.paste(crop.resize((1095, 1015), Image.Resampling.LANCZOS), origin)

    def pixel(xy):
        return tuple(round(start+(coord-base+.5)*scale-.5) for start,coord,base in zip(origin,xy,(x0,y0)))

    def at(c, r):
        return pixel(vision.native_grid([(c, r)], obs["registration"]["reference_to_frame"])[0])

    def circle(x, y, radius, fill, width=3):
        draw.ellipse((x-radius, y-radius, x+radius, y+radius), outline="#071523", width=width+3)
        draw.ellipse((x-radius+1, y-radius+1, x+radius-1, y+radius-1), outline=fill, width=width)

    for i in range(13):
        line = (at(i-.5, -.5), at(i-.5, 7.5))
        draw.line(line, "#0c1b25", 3)
        draw.line(line, "#b6d7e4", 1)
    for i in range(9):
        line = (at(-.5, i-.5), at(11.5, i-.5))
        draw.line(line, "#0c1b25", 3)
        draw.line(line, "#b6d7e4", 1)
    for i in range(12):
        x, y = at(i, -.96)
        draw.rounded_rectangle((x-23,y-20,x+23,y+20), 8, "#0d1f33")
        label((x,y), str(i+1), 26, text, "mm", True)
    for i, row in enumerate(vision.ROWS):
        x, y = at(-1.08, i)
        draw.rounded_rectangle((x-21,y-20,x+21,y+20), 8, "#0d1f33")
        label((x,y), row, 26, text, "mm", True)
    for name, well in rack["wells"].items():
        x, y = pixel(well["center_px"])
        if name == pick:
            circle(x,y,26,yellow,6)
            label((x,y), name, 22, yellow, "mm", True)
        elif name in rack["conflicts"]:
            circle(x,y,21,orange,5)
            label((x,y), "!", 24, orange, "mm", True)
        elif well["status"] == "full":
            circle(x,y,15,mint,3)
        elif well["status"] == "empty":
            for direction in (-1,1):
                line = [(x-11,y-11*direction),(x+11,y+11*direction)]
                draw.line(line, "#140e19", 9)
                draw.line(line, coral, 5)
        else:
            label((x,y), "?", 27, text, "mm", True)
    for name, dx, dy in (("A1",-125,-39), ("H12",95,52)):
        x,y = pixel(rack["wells"][name]["center_px"])
        a,b = x+dx, y+dy
        draw.line([(x+dx*.15, y+dy*.15),(a,b)],text,3)
        draw.rounded_rectangle((a-46,b-23,a+46,b+23),8,"#0d1f33")
        label((a,b),name,30,text,"mm",True)

    label((1180,155), "自动候选", 34, muted)
    label((1420,154), pick, 65, yellow, bold=True)
    label((1180,226), "周围八孔均有亮环，未用状态待现场确认", 26)
    for i, (color, desc, count) in enumerate([
        (mint, "与清单一致的有头孔", len(rack["confirmed_present"])),
        (coral, "图像判空", len(rack["empty_wells"])),
        (orange, "亮环与清单冲突", len(rack["conflicts"]))]):
        y = 312+i*62
        draw.rounded_rectangle((1181,y-12,1205,y+12),5,color)
        label((1226,y),desc,30)
        label((1715,y),str(count),35,color,"rm",True)
    draw.line((1180,492,1755,492),"#46586c",2)
    label((1180,538), "实拍局部  /  未标注", 30, muted)
    page.paste(img.crop((534,222,702,392)).resize((504,510),Image.Resampling.LANCZOS), (1181,580))
    label((1180,1134), "A11、B11 可见亮环，第 11、12 列禁选", 26, orange)
    label((38,1154),"列号从左到右，行号从上到下。网格保留原始透视。",23,muted)
    page.save(path, quality=96, subsampling=0)


def route_figure(route, path):
    """Same mm coordinates as the command preview, without camera perspective."""
    from math import hypot
    scale = 2
    page = Image.new("RGB", (1560*scale, 1100*scale), "#f0f4f8")
    draw = ImageDraw.Draw(page)
    ink, muted, blue, green = "#132b42", "#435b72", "#075fbe", "#007763"
    slots = route["slots"]

    def xy(x,y):
        return (round((71+2.06*(x-130))*scale), round((1005-2.06*y)*scale))

    def label(x,y,content,size,color=ink,anchor="lm",num=False):
        font = (SITE["font_bold"] if num
                else SITE["font_regular"])
        draw.text((x*scale,y*scale),content,font=ImageFont.truetype(font,size*scale),fill=color,anchor=anchor)

    def pill(box,color,outline=None,radius=14):
        draw.rounded_rectangle([v*scale for v in box],radius*scale,color,outline,width=2*scale)

    def spot(point,radius,fill,outline=None,width=2):
        x,y=point
        r=radius*scale
        draw.ellipse((x-r,y-r,x+r,y+r),fill,outline,width=width*scale)

    label(44,54,"Flex  /  清水首跑绕行图",44)
    label(1504,55,"本地模拟     ·     单通道 PE200     ·     单位 mm",26,muted,"rm")
    pill((35,115,975,1056),"white",radius=25)
    pill((1000,115,1520,1056),"#12283d",radius=25)
    # Occupied area is the union of all 24 possible lid sweeps, not a bounding rectangle.
    for a in slots["C2"]["possible_axes_mm"].values():
        spot(xy(*a), slots["C2"]["cap_axis_radius_mm"]*2.06, "#ffe3da")
    for k,s in slots.items():
        x0,y0,x1,y1=s["xy_mm"]
        color = {"C2":"#ffcbbb","D3":"#ffe3da","A2":"#daf2eb","A3":"#daf2eb",
                 "D2":"#daf2eb"}.get(k,"#f1f5f9")
        border = "#be6347" if k in ("C2","D3") else "#b5c9d2"
        draw.rounded_rectangle([xy(x0,y1),xy(x1,y0)],10*scale,color,border,width=2*scale)
    for k,x,y in [("A2",185,389),("A3",513,383),("B2",190,280),("B3",425,277),
                  ("C3",423,168),("D2",188,69),("C2",228,169),("D3",395,59)]:
        ax,ay=xy(x,y)
        label(ax/scale,ay/scale,k,31,ink,"mm",True)
    for x,y,content in [(229,144,"开盖管架"),(229,124,"115 mm"),(395,35,"磁力架 45 mm"),
                        (512,360,"废料箱"),(191,341,"PE200"),(235,20,"清水储液槽"),(249,69,"A1 → A2")]:
        ax,ay=xy(x,y)
        label(ax/scale,ay/scale,content,24,ink,"mm")
    nodes = [xy(*p["xy_mm"]) for p in route["waypoints"]]
    for i,j,col in [(0,6,blue),(6,9,blue),(9,10,green)]:
        draw.line(nodes[i:j+1],fill=col,width=5*scale,joint="curve")
    for point in nodes:
        spot(point,7,"white",blue)
    spot(nodes[10],9,"white",green,3)

    def arrow(i,j,t,col):
        a,b = nodes[i],nodes[j]
        x,y = [u+t*(v-u) for u,v in zip(a,b)]
        dx,dy = b[0]-a[0],b[1]-a[1]
        length = hypot(dx,dy)
        dx,dy = dx/length*scale,dy/length*scale
        draw.polygon([(x+12*dx,y+12*dy),(x-10*dx+8*dy,y-10*dy-8*dx),
                      (x-10*dx-8*dy,y-10*dy+8*dx)],col)
    for i in (0,1,2,3,4):
        arrow(i,i+1,.32 if i>=2 else .6,blue)
    for i in (6,7,8,9):
        arrow(i,i+1,.28 if i<9 else .42,green)
    x,y=nodes[0]
    label(x/scale+18,y/scale,route["waypoints"][0]["name"].split("/")[1]+"  取头",24,blue)
    x,y=xy(317.1,95.4)
    spot((x,y),25,None,"#bf521c",3)
    draw.line([(x+21*scale,y+14*scale),(x+51*scale,y+45*scale),
               (x+78*scale,y+45*scale)],"#bf521c",width=2*scale)
    label(x/scale+85,y/scale+45,"最窄处",21,"#90340e")
    label(1040,179,"横移时的枪尖高度",28,"#c3d5e7")
    label(1038,257,f'{route["pe200"]["tip_bottom_z_mm"]:g} mm',65,"#f5fbff",num=True)
    label(1040,335,f'C2 开盖管包络为 {slots["C2"]["height_mm"]} mm',28,"#f5fbff")
    label(1040,387,"垂直余量",27,"#c3d5e7")
    label(1472,385,f'{route["minimum_z_clearance_mm"]:g} mm',42,"#66e0c1","rm",True)
    draw.line([(1040*scale,445*scale),(1475*scale,445*scale)],"#466078",width=2*scale)
    label(1040,495,"最窄处的水平距离",28,"#c3d5e7")
    label(1040,564,f'{route["min_xy_gap_mm"]:.2f} mm',53,"#f5fbff",num=True)
    label(1040,635,f'扣除 {route["xy_allowance_mm"]:g} mm 预留后剩 {route["remaining_xy_mm"]:.2f} mm',26,"#f5fbff")
    label(1040,690,"浅红区域覆盖全部可能的翻盖方向",24,"#fac9b9")
    draw.line([(1040*scale,742*scale),(1475*scale,742*scale)],"#466078",width=2*scale)
    label(1040,791,"蓝箭头去 D2，绿箭头回 A3",26,"#e9f4fd")
    label(1040,846,"往返共用 C3 与 D2 之间的通道",25,"#e9f4fd")
    label(1040,940,"仅核验左枪枪尖轨迹",26,"#f5cf83")
    label(1040,990,"夹爪、右枪和实际高度尚未实测",24,"#f5cf83")
    page.resize((1560,1100),Image.Resampling.LANCZOS).save(path,quality=96,subsampling=0)


def validate_http(route, payload):
    """Validate each candidate body against the local, saved 9.0.0 request schemas."""
    from jsonschema import Draft202012Validator
    spec = json.loads(SPEC.read_text())
    fp.require(spec["info"]["version"] == "9.0.0", "wrong OpenAPI revision")

    def validator(path, method):
        schema = spec["paths"][path][method]["requestBody"]["content"]["application/json"]["schema"]
        return Draft202012Validator(dict(schema, components=spec["components"]))

    post = validator("/runs/{runId}/commands", "post")
    for i, row in enumerate(route["commands"]):
        cmd = {k:v for k, v in row.items() if k != "step"}
        post.validate({"data": dict(cmd, key=f"offline-preview-{i}")})
    validator("/deck_configuration", "put").validate(payload)
    return dict(version=spec["info"]["version"], local_spec=evidence_path(SPEC),
                post_bodies_validated=len(route["commands"]),
                deck_put_validated=True)


def run(destination=OUT/"sub1-check"):
    destination.mkdir(parents=True, exist_ok=True)
    meta = json.loads((SAMPLE/"frames.json").read_text())
    timing = feedback(meta)
    fp.require(fp.complete_batch(meta) and timing["latency_ok"] and
               all((SAMPLE/(r["view"]+".jpg")).is_file() for r in meta["frames"]),
               "invalid three-view recording")
    view = vision.inspect_d3(SAMPLE/"top.jpg")
    fp.require(view["pose_ok"] and view["A2"].get("grid_locked") and view["D3"]["high_confidence"]
               and all(view[k]["empty"] for k in ("B2", "B3", "C3")), "ambiguous view")
    rack = view["A2"]["observations"]
    reference = vision.inspect_d3(vision.D3_REFERENCE)["A2"]["observations"]
    fp.require(all(rack[k] == reference[k] for k in ("full_wells", "empty_wells", "unknown_wells")),
               "inconsistent replay inventory")
    plan = json.loads((ARCHIVE/"plan.json").read_text())
    fp.require(view["A2"]["selected_well"] == plan["tip_well"], "inconsistent replay")
    sim = fp.simulated_plan(plan)
    route = sim["route"]
    rows = {k: json.loads((REGISTRATION/"before"/(k+".json")).read_text())
            for k in ("deck_configuration", "modules")}
    payload = deck.candidate(rows, "D3")
    fp.require(payload is not None, "no D3 change in source snapshot")
    api = validate_http(route, payload)
    registration = dict(source=evidence_path(REGISTRATION/"before"),
                        snapshot=rows["deck_configuration"]["ended"]["local"],
                        method="PUT", path="/deck_configuration", body=payload,
                        change=dict(cutoutId="cutoutD3", old="singleRightSlot", new=deck.BLOCK),
                        unchanged_cutouts=11, serials_preserved=True, sent=False, readback=None)
    report = dict(source_mode="offline_replay_and_simulation", live_requests=0, motion_count=0,
                  summary=dict(tip=plan["tip_well"], image_full=len(rack["full_wells"]),
                               image_empty=len(rack["empty_wells"]), conflicts=rack["conflicts"],
                               consistent_full=len(rack["confirmed_present"]), D3=view["D3"]["fixture"],
                               C3=view["C3"]["fixture"], D3_min_correlation=view["D3"]["min_correlation"],
                               transit=[p["name"] for p in route["waypoints"]],
                               C2_envelope_mm=route["slots"]["C2"]["height_mm"],
                               working_tip_z_mm=route["pe200"]["tip_bottom_z_mm"],
                               min_z_margin_mm=route["minimum_z_clearance_mm"],
                               min_xy_gap_mm=route["min_xy_gap_mm"]),
                  safety="No live authorization. Heights are model bounds, not site measurements.",
                  pe200_sku_source="operator", tip_unused="unknown", selected_well=plan["tip_well"],
                  sample=evidence_path(SAMPLE/"top.jpg"), capture=timing, vision=view,
                  api=api, deck_registration=registration,
                  direct_baseline=fp.direct_transit_check(plan), **route,
                  simulator=sim["opentrons"], protocol_api=sim["api"],
                  verified_horizontal_legs=sim["verified_horizontal_legs"], engine_trace=sim["engine_trace"],
                  parameters_source=evidence_path(ARCHIVE/"plan.json"),
                  citation="Gao, Yuan et al. bioRxiv (2025), doi:10.1101/2025.09.30.679666")
    overlay(SAMPLE/"top.jpg", view, destination/"a2_overlay.jpg")
    route_figure(route, destination/"clearance_route.jpg")
    (destination/"clearance_plan.json").write_text(
        json.dumps(report, indent=2, ensure_ascii=False, allow_nan=False)+"\n", encoding="utf-8")
    return report


if __name__ == "__main__":
    result = run()
    print(result["selected_well"], result["minimum_z_clearance_mm"], result["api"])
