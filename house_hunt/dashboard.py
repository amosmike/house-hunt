"""Build the dashboard as one self-contained HTML file from the latest CSVs."""
from __future__ import annotations

import json
import re
from datetime import date
from pathlib import Path

SOURCE = Path(__file__).resolve().parent.parent / "dashboard"
DATASETS = ["buy", "land", "rent", "sold", "market", "market_series", "map"]


def build(data_dir: Path, out_path: Path, today: date) -> Path:
    """Wrap dashboard/index.html in the standalone shell, with the data and d3 inlined."""
    page = (SOURCE / "index.html").read_text()
    # The page is written for a Claude dashboard artifact, where each script has its own scope.
    page = re.sub(r"<script>(.*?)</script>", lambda m: "<script>(function () {" + m.group(1) + "})();</script>",
                  page, flags=re.S)
    files = {name: data_dir / f"{name}.csv" for name in DATASETS}
    data = {name: path.read_text() if path.exists() else "" for name, path in files.items()}  # some are newer
    html = (SOURCE / "standalone.html").read_text()
    for marker, value in (
        ('"__DATA__"', json.dumps(data).replace("</", "<\\/")),
        ("/*__D3__*/", (SOURCE / "vendor" / "d3.min.js").read_text()),
        ("<!--__PAGE__-->", page),
        ("__BUILT__", f"{today:%-d %B %Y}"),
    ):
        html = html.replace(marker, value, 1)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(html)
    return out_path
