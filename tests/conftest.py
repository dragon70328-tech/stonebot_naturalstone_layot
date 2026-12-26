from __future__ import annotations

import io
from pathlib import Path

import ezdxf
import pytest

from naturestone.application.runtime import Runtime
from naturestone.config import Settings
from naturestone.domain.models import Point, Project, new_id


@pytest.fixture
def runtime(tmp_path: Path) -> Runtime:
    rt = Runtime.create(Settings(data_dir=tmp_path))
    yield rt
    rt.close()


@pytest.fixture
def project(runtime: Runtime) -> Project:
    item = Project(name="测试项目", created_by="tester")
    runtime.repo.put("project", item)
    return item


def dxf_bytes(*, include_bad: bool = False) -> bytes:
    doc = ezdxf.new("R2010")
    doc.units = ezdxf.units.MM
    msp = doc.modelspace()
    msp.add_lwpolyline([(0, 0), (600, 0), (600, 400), (260, 400), (260, 180), (0, 180)], close=True, dxfattribs={"layer": "OUTER"})
    msp.add_lwpolyline([(0, 0), (500, 0), (500, 500), (0, 500)], close=True, dxfattribs={"layer": "PARTS"})
    if include_bad:
        msp.add_arc((0, 0), 100, 0, 90, dxfattribs={"layer": "OUTER"})
        msp.add_lwpolyline([(0, 0), (100, 0), (100, 100)], close=False, dxfattribs={"layer": "PARTS"})
    stream = io.StringIO()
    doc.write(stream)
    return stream.getvalue().encode("utf-8")

