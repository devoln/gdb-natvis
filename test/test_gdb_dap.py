import json
from pathlib import Path
import shutil
import subprocess
import sys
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
    with open("expressions.json") as source:
        expressions = json.load(source)
    for expression in expressions:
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
    def render(self, cpp, natvis, expressions):
        interpreters = subprocess.check_output(
            [GDB, "-nx", "-batch", "-ex", "complete interpreter-exec "],
            universal_newlines=True, timeout=30)
        if "interpreter-exec dap" not in interpreters.splitlines():
            self.skipTest("requires GDB with DAP support")

        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            (work / "point.cpp").write_text(cpp)
            (work / "point.natvis").write_text(natvis)
            (work / "expressions.json").write_text(json.dumps(expressions))
            (work / "render.py").write_text(RENDER)
            # Batch GDB reads the executable before the macOS loader applies chained fixups.
            linker_flags = ["-Wl,-no_fixup_chains"] if sys.platform == "darwin" else []
            subprocess.check_call(
                [CXX, "-O0", "-g", "-gdwarf-4", *linker_flags, "-std=c++11", "point.cpp", "-o", "point"],
                cwd=directory, timeout=30)
            subprocess.check_call(
                [GDB, "-nx", "-batch", "-i=dap", "point",
                 "-ex", "set may-call-functions off", "-x", str(ROOT / "gdbinit.py"),
                 "-ex", "add-natvis point.natvis", "-x", "render.py"],
                cwd=directory, timeout=30)
            rendered = json.loads((work / "rendered.json").read_text())
            self.assertNotIn("error", rendered, rendered.get("error"))
            return rendered

    def test_display_and_expansion_with_inferior_calls_disabled(self):
        cpp = """struct Point { int x, y; };
struct Box { Point point; };
Box box = {{3, 4}};
int main() { return box.point.x; }
"""
        rendered = self.render(cpp, NATVIS, ["box.point", "box"])
        expected = ["[3, 4]", [["x", "3"], ["y", "4"]]]
        self.assertEqual(rendered, {"box.point": expected, "box": expected})

    def test_owner_of_type_with_static_member_and_scoped_enum(self):
        cpp = """namespace example {
enum class Mode : unsigned char { ready };
struct Item {
    static const Item prototype;
    Mode mode;
    int number;
};
const Item Item::prototype = {Mode::ready, 0};
}
template<class T> struct Storage { int count; union { T value; }; };
template<class T> struct Owner { Storage<T>* data; };
Storage<example::Item> storage = {2, {{example::Mode::ready, 7}}};
Owner<example::Item> owner = {&storage}, empty = {};
int main() { return owner.data->value.number; }
"""
        natvis = """<AutoVisualizer xmlns="http://schemas.microsoft.com/vstudio/debugger/natvis/2010">
  <Type Name="Owner&lt;*&gt;">
    <DisplayString Condition="data == nullptr">empty</DisplayString>
    <DisplayString>count={data->count} at {&amp;data->value}</DisplayString>
    <Expand><ExpandedItem>data->value</ExpandedItem></Expand>
  </Type>
</AutoVisualizer>"""
        rendered = self.render(cpp, natvis, ["owner", "empty"])
        summary, children = rendered["owner"]
        self.assertRegex(summary, r"^count=2 at 0x[1-9a-f][0-9a-f]*$")
        self.assertEqual([name for name, _ in children], ["mode", "number"])
        self.assertEqual(children[1][1], "7")
        self.assertEqual(rendered["empty"], ["empty", []])
