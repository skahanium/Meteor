"""校验 docs/20-design/*.svg：XML 合法、文字越界、文字互相重叠、文字压边框、箭头悬空。

用法（在仓库根目录）：pdm run python docs/30-guide/check_svg.py

手工写 SVG 时容易出现"文字压在边框上""箭头悬空"这类问题，它们不影响 XML 合法性，
只有渲染出来才看得见。这个脚本把这些检查自动化。

规则说明：

* **文字越界 / 文字重叠 / 文字压在边框上**：无条件检查；
* **箭头悬空**：只检查"连接线"。方向指示箭头（图例、侧边的"调用 / 事件"）
  用 ``data-role="indicator"`` 声明后跳过——它们本来就不连接任何框。
"""
from __future__ import annotations

import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

NS = "{http://www.w3.org/2000/svg}"


def text_width(s: str, size: float) -> float:
    """粗略估算文本宽度：中日韩字符按全宽，其余按 0.55 倍字号。"""
    return sum(size if ord(c) > 0x2E80 else size * 0.55 for c in s)


def check(path: Path) -> list[str]:
    problems: list[str] = []
    try:
        root = ET.parse(path).getroot()
    except ET.ParseError as exc:
        return [f"XML 不合法：{exc}"]

    vb = [float(x) for x in (root.get("viewBox") or "0 0 0 0").split()]
    W, H = vb[2], vb[3]

    boxes: list[tuple[float, float, float, float, str]] = []
    for t in root.iter(NS + "text"):
        s = "".join(t.itertext())
        size = float(t.get("font-size", 12))
        x, y = float(t.get("x", 0)), float(t.get("y", 0))
        w = text_width(s, size)
        anchor = t.get("text-anchor")
        x0 = x - w if anchor == "end" else (x - w / 2 if anchor == "middle" else x)
        if t.get("writing-mode") == "tb":  # 竖排：宽 = 字号，高 = 字数 × 字号
            boxes.append((x, y, x + size, y + len(s) * size, s))
        else:
            boxes.append((x0, y - size, x0 + w, y, s))

    rects: list[tuple[float, float, float, float]] = []
    for r in root.iter(NS + "rect"):
        x, y = r.get("x"), r.get("y")
        w, h = r.get("width"), r.get("height")
        if x is None or y is None or w is None or h is None:
            continue  # 外层的背景 <rect> 没有坐标，不参与检查
        rects.append((float(x), float(y), float(w), float(h)))

    for x0, y0, x1, y1, s in boxes:
        if x0 < 0 or x1 > W or y0 < 0 or y1 > H:
            problems.append(f"文字越界：{s!r}")

    for i in range(len(boxes)):
        for j in range(i + 1, len(boxes)):
            a, b = boxes[i], boxes[j]
            if a[0] < b[2] - 1 and b[0] < a[2] - 1 and a[1] < b[3] - 1 and b[1] < a[3] - 1:
                problems.append(f"文字重叠：{a[4]!r} × {b[4]!r}")

    for x0, y0, x1, y1, s in boxes:
        for rx, ry, rw, rh in rects:
            if rx < x1 and x0 < rx + rw and (abs(y1 - ry) < 3 or abs(y0 - (ry + rh)) < 3):
                problems.append(f"文字压在边框上：{s!r}")

    for e in root.iter():
        if e.tag not in (NS + "path", NS + "line") or e.get("marker-end") is None:
            continue
        # data-role="indicator"：方向指示或图例，不是连接线，本就不该贴着框
        if e.get("data-role") == "indicator":
            continue
        if e.tag == NS + "line":
            x2, y2 = e.get("x2"), e.get("y2")
            if x2 is None or y2 is None:
                continue
            pts = [(float(x2), float(y2))]
        else:
            nums = [float(n) for n in re.findall(r"-?\d+\.?\d*", e.get("d") or "")]
            pts = list(zip(nums[0::2], nums[1::2]))[-1:]
        for px, py in pts:
            touches = any(
                abs(px - rx) < 3 or abs(px - (rx + rw)) < 3
                or abs(py - ry) < 3 or abs(py - (ry + rh)) < 3
                for rx, ry, rw, rh in rects
            )
            if not touches:
                problems.append(f"箭头悬空：终点 ({px:.0f}, {py:.0f}) 不在任何矩形边上")

    return problems


def main() -> int:
    files = sorted(Path("docs/20-design").glob("*.svg"))
    if not files:
        print("没有找到 SVG 文件")
        return 1
    total = 0
    for f in files:
        problems = check(f)
        total += len(problems)
        mark = "✓" if not problems else "✗"
        print(f"{mark} {f.name}")
        for p in problems:
            print(f"    {p}")
    print("\n全部通过" if total == 0 else f"\n共 {total} 处问题")
    return 0 if total == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
