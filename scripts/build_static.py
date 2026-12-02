"""Пересчитывает оценки в static/data/suppliers.json и собирает dist/index.html —
автономную демо-версию (данные встроены в страницу), которую можно выложить
на любой статический хостинг: GitHub Pages, Netlify, Claude Artifact."""
import json
from datetime import date
from pathlib import Path

import sys
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from app import categories, scoring  # noqa: E402

TODAY = date(2026, 12, 2)  # дата сбора — чтобы «возраст компании» не плыл
data_path = ROOT / "static" / "data" / "suppliers.json"
data = json.loads(data_path.read_text("utf-8"))
data["categories"] = categories.ALL
data["suppliers"] = [scoring.apply(categories.normalize({**s, "collected_at": s.get("collected_at") or data["collected_at"]}), TODAY)
                     for s in data["suppliers"]]
data_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", "utf-8")

html = (ROOT / "static" / "index.html").read_text("utf-8")
seed = "window.SEED = " + json.dumps(data, ensure_ascii=False).replace("</", "<\\/") + ";"
out = ROOT / "dist" / "index.html"
out.parent.mkdir(exist_ok=True)
out.write_text(html.replace("/*__SEED__*/", seed), "utf-8")
print(f"{len(data['suppliers'])} suppliers -> {out}")
