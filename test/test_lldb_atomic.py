import os
from pathlib import Path
import shlex
import shutil
import subprocess
import tempfile
import unittest

LLDB = shutil.which("lldb")
CXX = shlex.split(os.environ.get("CXX", "c++"))
FORMATTER = Path(__file__).resolve().parents[1] / "src" / "lldb_natvis.py"


@unittest.skipUnless(LLDB and shutil.which(CXX[0]), "requires LLDB and a C++ compiler")
class LldbAtomicTest(unittest.TestCase):
    def test_integral_atomic_in_display_string(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "main.cpp").write_text(
                "#include <atomic>\n"
                "using Count = std::atomic<int>;\n"
                "struct Owner { Count refs; };\n"
                "Owner owner = {ATOMIC_VAR_INIT(1)}, negative = {ATOMIC_VAR_INIT(-3)};\n"
                "int main() { return owner.refs.load(); }\n")
            (root / "view.natvis").write_text(
                '<AutoVisualizer xmlns="http://schemas.microsoft.com/vstudio/debugger/natvis/2010">'
                '<Type Name="Owner"><DisplayString>Shared({refs})</DisplayString></Type>'
                '</AutoVisualizer>')
            subprocess.run(CXX + ["-std=c++11", "-gdwarf-4", "-O0", "main.cpp", "-o", "example"],
                           cwd=temp, check=True, timeout=30)
            output = subprocess.check_output(
                [LLDB, "--no-lldbinit", "--batch", "example",
                 "-o", "command script import " + shlex.quote(str(FORMATTER)),
                 "-o", "natvis add view.natvis", "-o", "target variable owner negative"],
                cwd=temp, universal_newlines=True, timeout=30)
            self.assertIn("owner = Shared(1)", output)
            self.assertIn("negative = Shared(-3)", output)
