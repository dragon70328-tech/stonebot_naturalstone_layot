"""在已经启动的本地服务中创建一份可浏览的演示数据。

运行：$env:PYTHONPATH='src'; .\.venv\Scripts\python.exe examples\seed_demo.py
"""
from __future__ import annotations

import io
import os

import ezdxf
import httpx


BASE = os.getenv("NATURESTONE_URL", "http://127.0.0.1:8000").rstrip("/")
HEADERS = {"X-User-Id": "demo-seed", "X-User-Role": "admin"}


def sample_dxf() -> bytes:
    doc = ezdxf.new("R2010")
    doc.units = ezdxf.units.MM
    msp = doc.modelspace()
    shapes = [
        ("OUTER", [(0, 0), (1200, 0), (1200, 650), (0, 650)]),
        ("OUTER", [(0, 0), (860, 0), (860, 520), (460, 520), (460, 260), (0, 260)]),
        ("PARTS", [(0, 0), (620, 0), (620, 430), (0, 430)]),
        ("PARTS", [(0, 0), (540, 0), (540, 540), (270, 650), (0, 540)]),
        ("PARTS", [(0, 0), (780, 0), (780, 180), (0, 180)]),
        ("PARTS", [(0, 0), (440, 0), (440, 200), (0, 200)]),
    ]
    for layer, points in shapes:
        msp.add_lwpolyline(points, close=True, dxfattribs={"layer": layer})
    stream = io.StringIO()
    doc.write(stream)
    return stream.getvalue().encode("utf-8")


def call(method: str, path: str, **kwargs):
    headers = {**HEADERS, **kwargs.pop("headers", {})}
    response = httpx.request(method, BASE + path, headers=headers, timeout=30, **kwargs)
    if response.is_error:
        raise RuntimeError(f"{method} {path}: {response.status_code} {response.text}")
    return response.json()


def main() -> None:
    projects = call("GET", "/api/projects")
    project = next((p for p in projects if p["name"].startswith("演示项目")), None)
    if project is None:
        project = call("POST", "/api/projects", json={"name": "演示项目 · 云纹白公共区", "description": "五种直边规格件 · 两张独立天然大板 · 避让与跨板色系"})
    workspace = call("GET", f"/api/projects/{project['id']}")
    if workspace["parts"]:
        print(f"演示数据已存在：{project['id']}")
        return
    uploaded = call("POST", f"/api/projects/{project['id']}/artifacts", params={"kind": "drawing", "filename": "云纹白公共区_规格件.dxf"}, content=sample_dxf(), headers={**HEADERS, "Content-Type": "application/octet-stream"})
    for part in uploaded["parts"]:
        call("POST", f"/api/parts/{part['id']}/confirm")
    slabs = [
        ("A01 · 主纹偏暖", 3000, 1600, [66, 4.5, 7], 23, 0.86, 0.13),
        ("A02 · 备用同矿", 2800, 1500, [62, 2.0, 1.5], 19, 0.78, 0.16),
    ]
    created = []
    for label, width, height, lab, angle, strength, variation in slabs:
        slab = call("POST", f"/api/projects/{project['id']}/slabs", json={"label": label, "width_mm": width, "height_mm": height, "calibration": {"method": "fiducial", "pixels_per_mm_x": 2.5, "pixels_per_mm_y": 2.5, "origin_px": [12, 12], "residual_px": 0.4}, "surface": {"mean_lab": lab, "vein_angle_deg": angle, "vein_strength": strength, "color_variation": variation, "source": "measured"}})
        created.append(slab)
    crack = call("POST", f"/api/slabs/{created[0]['id']}/restrictions", json={"kind": "crack", "outline_mm": [[2780, 1340], [2980, 1340], [2980, 1580], [2780, 1580]], "note": "右后角贯穿细裂"})
    call("POST", f"/api/slabs/{created[0]['id']}/restrictions/{crack['id']}/confirm")
    for slab in created:
        call("POST", f"/api/slabs/{slab['id']}/confirm")
    effect = call("POST", f"/api/projects/{project['id']}/effects", json={"name": "公共区 · 同矿色系与连纹优先", "weights": {"color": 0.28, "vein": 0.27, "continuity": 0.25, "yield_focus": 0.2}, "all_same_direction": True, "notes": ["优先使用同一矿口色系", "纹理方向作为硬约束", "允许跨板衔接，分别统计各板出材"]})
    call("POST", f"/api/effects/{effect['id']}/confirm")
    plans = []
    for strategy in ("balanced", "yield", "effect"):
        plans.append(call("POST", f"/api/projects/{project['id']}/plans", json={"strategy": strategy, "effect_id": effect['id']}))
    finalized = call("POST", f"/api/plans/{plans[0]['id']}/finalize")
    print(f"演示数据已建立：{project['id']}；定稿方案 {finalized['plan']['id']}")


if __name__ == "__main__":
    main()

