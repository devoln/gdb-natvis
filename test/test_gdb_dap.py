import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


GDB = shutil.which("gdb")
CXX = shutil.which("c++")
ROOT = Path(__file__).resolve().parents[1]

NATVIS = """<AutoVisualizer xmlns="http://schemas.microsoft.com/vstudio/debugger/natvis/2010">
  <Type Name="Point">
    <DisplayString>[{x}, {y}]</DisplayString>
    <Expand><Item Name="x">x</Item><Item Name="y">y</Item></Expand>
  </Type>
  <Type Name="Box">
    <DisplayString>{point}</DisplayString>
    <Expand><ExpandedItem>point</ExpandedItem></Expand>
  </Type>
</AutoVisualizer>
"""

RENDER = """import gdb, json, traceback
try:
    rendered = {}
    for expression in ("box.point", "box"):
        printer = gdb.default_visualizer(gdb.parse_and_eval(expression))
        children = [(name, str(value)) for name, value in printer.children()]
        rendered[expression] = [printer.to_string(), children]
except Exception:
    rendered = {"error": traceback.format_exc()}
with open("rendered.json", "w") as output:
    json.dump(rendered, output)
"""


@unittest.skipUnless(GDB and CXX, "requires GDB and a C++ compiler")
class GdbDapTest(unittest.TestCase):
    def test_display_and_expansion_with_inferior_calls_disabled(self):
        interpreters = subprocess.check_output(
            [GDB, "-nx", "-batch", "-ex", "complete interpreter-exec "],
            universal_newlines=True, timeout=30)
        if "interpreter-exec dap" not in interpreters.splitlines():
            self.skipTest("requires GDB with DAP support")

        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            (work / "point.cpp").write_text(
                "struct Point { int x, y; };\n"
                "struct Box { Point point; };\n"
                "Box box = {{3, 4}};\n"
                "int main() { return box.point.x; }\n")
            (work / "point.natvis").write_text(NATVIS)
            (work / "render.py").write_text(RENDER)
            subprocess.check_call(
                [CXX, "-O0", "-g", "-gdwarf-4", "point.cpp", "-o", "point"],
                cwd=directory, timeout=30)
            subprocess.check_call(
                [GDB, "-nx", "-batch", "-i=dap", "point",
                 "-ex", "set may-call-functions off", "-x", str(ROOT / "gdbinit.py"),
                 "-ex", "add-natvis point.natvis", "-x", "render.py"],
                cwd=directory, timeout=30)
            rendered = json.loads((work / "rendered.json").read_text())
            self.assertNotIn("error", rendered, rendered.get("error"))
            expected = ["[3, 4]", [["x", "3"], ["y", "4"]]]
            self.assertEqual(rendered, {"box.point": expected, "box": expected})
