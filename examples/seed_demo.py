"""在已经启动的本地服务中创建一份可浏览的演示数据。

运行：$env:PYTHONPATH='src'; .\.venv\Scripts\python.exe examples\seed_demo.py
"""
from __future__ import annotations

import io
import os

import ezdxf
import httpx
from PIL import Image, ImageDraw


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


def sample_scan(base: tuple[int, int, int], accent: tuple[int, int, int]) -> bytes:
    """生成用于浏览流程的黑底人造扫描；只用于演示，不代表真实石材。"""
    image = Image.new("RGB", (1919, 1280), (8, 9, 10))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((112, 76, 1808, 1122), radius=34, fill=base)
    draw.polygon([(150, 760), (620, 330), (790, 420), (340, 915), (180, 1080)], fill=accent)
    draw.ellipse((1240, 240, 1680, 470), fill=tuple(int(b * 0.92) for b in base))
    draw.ellipse((610, 520, 1010, 760), fill=tuple(min(255, int(b * 1.06)) for b in base))
    buffer = io.BytesIO()
    image.save(buffer, format="PNG", optimize=True)
    return buffer.getvalue()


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
    # 新排板流程必须先有已确认的扫描清理资料；演示脚本按同样人工门生成两张。
    scans = [
        ("A01 · 主纹偏暖", (226, 218, 201), (140, 124, 108), True),
        ("A02 · 备用同矿", (215, 218, 209), (119, 135, 128), False),
    ]
    for label, base, accent, with_defect in scans:
        uploaded_scan = call("POST", f"/api/projects/{project['id']}/scan-cleanups", params={"filename": f"{label[:3]}_演示扫描.png", "label": label}, content=sample_scan(base, accent), headers={**HEADERS, "Content-Type": "application/octet-stream"})
        cleanup_id = uploaded_scan["cleanup"]["id"]
        call("POST", f"/api/scan-cleanups/{cleanup_id}/lab/confirm")
        call("POST", f"/api/scan-cleanups/{cleanup_id}/color-judgment", json={"decision": "not_color_difference", "note": "演示数据：板内底色自然变化可接受"})
        if with_defect:
            call("PUT", f"/api/scan-cleanups/{cleanup_id}/defects", json={"strokes": [{"kind": "crack", "width_px": 18, "points": [[1480, 910], [1535, 890], [1590, 875], [1640, 885]], "note": "演示：人工标记细裂"}]})
        scanned = call("POST", f"/api/scan-cleanups/{cleanup_id}/confirm")
        # 系统已自动填入实测尺寸和表面参数，演示脚本模拟人工审核通过。
        call("POST", f"/api/slabs/{scanned['slab_revision_id']}/confirm")
    effect = call("POST", f"/api/projects/{project['id']}/effects", json={"name": "公共区 · 同矿色系与连纹优先", "weights": {"color": 0.28, "vein": 0.27, "continuity": 0.25, "yield_focus": 0.2}, "all_same_direction": True, "notes": ["优先使用同一矿口色系", "纹理方向作为硬约束", "允许跨板衔接，分别统计各板出材"]})
    call("POST", f"/api/effects/{effect['id']}/confirm")
    plans = []
    for strategy in ("balanced", "yield", "effect"):
        plans.append(call("POST", f"/api/projects/{project['id']}/plans", json={"strategy": strategy, "effect_id": effect['id']}))
    finalized = call("POST", f"/api/plans/{plans[0]['id']}/finalize")
    print(f"演示数据已建立：{project['id']}；定稿方案 {finalized['plan']['id']}")


if __name__ == "__main__":
    main()

