"""Write the disease knowledge base to web/public/demo/disease_kb.json for the static demo site.

The demo build (VITE_DEMO=1, see web/src/demo.ts) runs the symptom checker in the browser,
so it needs the same data ml/disease/kb.py uses. Run from the repo root:
    python web/scripts/export_demo_kb.py
"""

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from ml.disease import kb  # noqa: E402

data = kb.load()
pack = {"likelihood": kb.LIKELIHOOD, "leak": kb.LEAK, "categories": data["categories"], "species": {}}
for sp in kb.SPECIES:
    pack["species"][sp] = {
        "symptoms": [{k: s[k] for k in ("id", "cat", "name", "short", "detail")} for s in kb.symptoms_for(sp)],
        "diseases": [
            {k: d[k] for k in ("id", "prevalence", "symptoms", "name", "about", "action", "prevent", "urgency", "contagious", "zoonotic")}
            for d in kb.diseases_for(sp)
        ],
    }
out = ROOT / "web" / "public" / "demo" / "disease_kb.json"
out.write_text(json.dumps(pack, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
print(f"wrote {out}")
