# Slide fonts

All are SIL Open Font License 1.1 (the `-OFL.txt` beside each). Only Lato declares a Reserved Font Name.

- `BaskervvilleSC-Variable.ttf`: the upstream Baskervville SC, kept as it came.
- `BaskervvilleSC-Lining-Variable.ttf`: the same font with its digits 0-9 mapped to its lining figures
  (`zero.lf` … `nine.lf`) and renamed "Baskervville SC Lining". Upstream maps them to short old-style
  figures and only reaches the lining ones through the `lnum` feature. Pillow here is built without raqm,
  so it can't ask for features, and "101" in a title drew as "ıoı" (QC, 2026-12-11). Titles use this copy.

Rebuild it (fontTools, not a plfog dependency):

```sh
python3 -m venv /tmp/ft && /tmp/ft/bin/pip install fonttools
/tmp/ft/bin/python - <<'PY'
from fontTools.ttLib import TTFont
f = TTFont("BaskervvilleSC-Variable.ttf")
digits = ["zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine"]
for table in f["cmap"].tables:
    if table.isUnicode():
        for i, name in enumerate(digits):
            if 0x30 + i in table.cmap:
                table.cmap[0x30 + i] = f"{name}.lf"
for record in f["name"].names:
    if record.nameID in (1, 3, 4, 6, 16):
        text = record.toUnicode()
        record.string = text.replace("Baskervville SC", "Baskervville SC Lining").replace("BaskervvilleSC", "BaskervvilleSCLining")
f.save("BaskervvilleSC-Lining-Variable.ttf")
PY
```

- `Lato-Regular.ttf`, `Lato-Bold.ttf`, `Lato-Italic.ttf`: Lato 2.015, unmodified (its OFL reserves the name "Lato", so
  these files are never altered). The class post cover's CLASS label, teacher and dates lines
  (`social.render.class_cover`, ported from plm org/marketing/channels/instagram/posts-2027-01).
