from __future__ import annotations

import argparse
import json

from naturestone.application.scan_measure import measure_scan


def main() -> None:
    parser = argparse.ArgumentParser(description="用扫描图标尺识别天然石板轮廓并计算尺寸、面积")
    parser.add_argument("source", help="带底部和左侧实物标尺的大板扫描图")
    parser.add_argument("--output-dir", default="output/scan", help="标注图与报告输出目录")
    parser.add_argument("--threshold", type=int, default=128, help="黑白分割灰度阈值，默认 128")
    parser.add_argument("--simplify-px", type=float, default=0.25, help="轮廓简化容差（像素），默认 0.25")
    parser.add_argument("--pixels-per-tick", type=float, default=10.5144, help="每个 20mm 刻度间隔的源图像像素数，默认 10.5144")
    parser.add_argument("--origin-x-px", type=float, default=36.69881994, help="水平标定零点像素，默认采用实测刻度拟合原点")
    parser.add_argument("--origin-y-px", type=float, default=1241.6519432, help="竖向标定零点像素，默认采用实测刻度拟合原点")
    args = parser.parse_args()
    report = measure_scan(args.source, args.output_dir, threshold=args.threshold, simplify_px=args.simplify_px, pixels_per_tick=args.pixels_per_tick, origin_x_px=args.origin_x_px, origin_y_px=args.origin_y_px)
    print(json.dumps({"measurement": report["measurement"], "uncertainty_check": report["uncertainty_check"], "outputs": report["outputs"]}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

