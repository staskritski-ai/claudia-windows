"""Rebuilds the translation block in index.html from i18n_data.py and i18n_engine.js."""
import json, pathlib, sys
HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from i18n_data import ENTRIES

START, END = "/*I18N-START*/", "/*I18N-END*/"
data = "const I18N_DATA=" + json.dumps([list(e) for e in ENTRIES], ensure_ascii=False) + ";\n"
engine = (HERE / "i18n_engine.js").read_text(encoding="utf-8")
block = START + "\n" + data + engine + END
html_path = HERE / "index.html"
html = html_path.read_text(encoding="utf-8")
if START in html:
    a = html.index(START); b = html.index(END) + len(END)
    html = html[:a] + block + html[b:]
else:
    anchor = "const bridge=req=>post('bridge',req);\n"
    assert html.count(anchor) == 1
    html = html.replace(anchor, anchor + block + "\n")
html_path.write_text(html, encoding="utf-8")
print("i18n block:", len(ENTRIES), "entries")
