"""LED ring colours for each state. Run: python3 tests/test_ring.py"""
import ast
import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
tree = ast.parse(open(os.path.join(ROOT, "app.py")).read())
keep = [n for n in tree.body if (isinstance(n, ast.FunctionDef) and n.name in ("ring", "port_led")) or
        (isinstance(n, ast.Assign) and n.targets[0].id in
         ("DIM_GREEN", "GREEN", "BLUE", "ORANGE", "AMBER", "RED", "DONE_MS"))]
ns = {}
exec(compile(ast.Module(keep, []), "app.py", "exec"), ns)
ring = ns["ring"]

assert ring("sharing") == [ns["DIM_GREEN"]] * 12                      # idle
r = ring("sharing", activity=200, step=5)
assert r[5] == ns["BLUE"] and r[4][2] == ns["BLUE"][2] >> 1 and r[6] == ns["DIM_GREEN"]
r = ring("sharing", activity=200, writing=True, step=0)
assert r[0] == ns["ORANGE"] and r[11][0] == ns["ORANGE"][0] >> 1     # wraps round
assert ring("sharing", confirm=True) == [ns["AMBER"]] * 12
assert ring("sharing", bad=True) == [ns["RED"]] * 12
assert ring("nocard") == [ns["RED"]] * 12
assert ring("done", done_ms=500) == [ns["GREEN"]] * 12
assert ring("done", done_ms=ns["DONE_MS"]) is None                    # pattern back
assert ring("done", bad=True, done_ms=9999) == [ns["RED"]] * 12
assert ring("start") is None

port = ns["port_led"]
assert port("sharing") == (0, 0, 0)                                   # idle: off
assert port("sharing", activity=200, step=4) == ns["BLUE"]            # reading: flashes
assert port("sharing", activity=200, step=5) == (0, 0, 0)
assert port("sharing", activity=200, writing=True, step=0) == ns["ORANGE"]
assert port("done") is None and port("nocard") is None                # the badge's own

# LEDs off (Settings > Pattern: off) means the ring goes on the screen
import sys
import types
fn = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "leds_off"][0]
exec(compile(ast.Module([fn], []), "app.py", "exec"), ns)
store = {}
sys.modules["settings"] = types.SimpleNamespace(get=lambda k, d=None: store.get(k, d))
assert ns["leds_off"]() is False                                      # default rainbow
store["pattern"] = ["off", None]
assert ns["leds_off"]() is True
store["pattern"] = ("cylon", None)
assert ns["leds_off"]() is False
store["pattern_generator_enabled"] = False
assert ns["leds_off"]() is True
print("ok ring")
