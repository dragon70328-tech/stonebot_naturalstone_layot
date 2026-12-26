from __future__ import annotations

import argparse
import json

from naturestone.application.bridge_delivery import generate_bridge_delivery


def main() -> None:
    parser = argparse.ArgumentParser(description="按桥切5mm刀路排板，并生成原位、取纹回贴、大板排板三栏 DXF")
    parser.add_argument("--numbered-dxf", required=True)
    parser.add_argument("--measurement-json", required=True)
    parser.add_argument("--scan-image", required=True)
    parser.add_argument("--output-dir", required=True)
    parser.add_argument("--mode", choices=["centered", "economic"], default="centered", help="centered=居中均分方案；economic=左下起排、逐排错位的节约版")
    args = parser.parse_args()
    result = generate_bridge_delivery(numbered_dxf=args.numbered_dxf, measurement_json=args.measurement_json, scan_image=args.scan_image, output_dir=args.output_dir, mode=args.mode)
    print(json.dumps({"layout": result["layout"], "dxf": result["dxf"], "outputs": result["outputs"]}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

