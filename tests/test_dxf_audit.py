from __future__ import annotations

from pathlib import Path

import ezdxf

from naturestone.application.dxf_audit import audit_and_generate, flatten_entities


def nested_grid(path: Path):
    doc = ezdxf.new("R2018")
    doc.units = ezdxf.units.MM
    cell = doc.blocks.new("CELL")
    cell.add_lwpolyline([(0, 0), (600, 0), (600, 600), (0, 600)], close=True)
    grid = doc.blocks.new("GRID")
    grid.add_blockref("CELL", (0, 0))
    grid.add_blockref("CELL", (600, 0))
    grid.add_blockref("CELL", (0, 600))
    doc.modelspace().add_blockref("GRID", (0, 0))
    doc.saveas(path)


def test_nested_blocks_are_flattened_and_numbered_in_reading_order(tmp_path):
    source = tmp_path / "nested.dxf"
    nested_grid(source)
    doc = ezdxf.readfile(source)
    assert len(doc.modelspace()) == 1
    assert len(flatten_entities(doc.modelspace())) == 3
    output = tmp_path / "out"
    report = audit_and_generate(source, output, start_code="Calacatta-01")
    assert report["audit"]["part_count"] == 3
    assert report["numbering"]["start"] == "Calacatta-01"
    assert report["numbering"]["end"] == "Calacatta-03"
    # 阅读顺序先上排：y=600..1200 在左，再向下到 y=0..600。
    assert report["numbering"]["assignment"][0]["center_mm"] == [300.0, 900.0]
    assert report["numbering"]["assignment"][1]["center_mm"] == [300.0, 300.0]
    assert report["numbering"]["assignment"][2]["center_mm"] == [900.0, 300.0]
    assert report["output"]["readback_verification"]["part_count"] == 3
    result = ezdxf.readfile(report["output"]["dxf"])
    assert {t.dxf.text for t in result.modelspace().query("TEXT")} == {"Calacatta-01", "Calacatta-02", "Calacatta-03"}
