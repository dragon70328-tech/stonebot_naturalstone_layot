from __future__ import annotations

import argparse
import json

from naturestone.application.dxf_audit import audit_and_generate


def main() -> None:
    parser = argparse.ArgumentParser(description="展开块参照，审查闭合轮廓并生成原位编号 DXF")
    parser.add_argument("source", help="输入 DXF")
    parser.add_argument("--output-dir", default="output/dxf", help="输出目录")
    parser.add_argument("--start-code", default="Calacatta-01", help="起始编号，默认 Calacatta-01")
    args = parser.parse_args()
    report = audit_and_generate(args.source, args.output_dir, start_code=args.start_code)
    print(json.dumps({"audit": report["audit"], "geometry": report["geometry"], "numbering": report["numbering"]["start"] + " .. " + report["numbering"]["end"], "output": report["output"]}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

