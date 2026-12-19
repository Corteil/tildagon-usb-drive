"""Message wrapping on the round screen. Run: python3 tests/test_wrap.py"""
import ast
import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
src = open(os.path.join(ROOT, "app.py")).read()
fn = [n for n in ast.parse(src).body if isinstance(n, ast.FunctionDef) and n.name == "wrap"][0]
ns = {}
exec(compile(ast.Module([fn], []), "app.py", "exec"), ns)
wrap = ns["wrap"]
w = lambda t: 9 * len(t)                  # about 9 px a letter at size 18

assert wrap("Ejected: card back on the badge", w, 170) == ["Ejected: card back", "on the badge"]
assert wrap("Card back on the badge", w, 170) == ["Card back on the", "badge"]
assert wrap("No SD card found", w, 170) == ["No SD card found"]
assert wrap("", w, 170) == [""]
assert wrap("Ejected\nCard back\non the badge", w, 170) == ["Ejected", "Card back", "on the badge"]
for msg in ("Ejected: card back on the badge", "Remount failed ([Errno 5] EIO)"):
    assert all(w(r) <= 170 for r in wrap(msg, w, 170))
print("ok wrap")
