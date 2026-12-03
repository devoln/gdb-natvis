# natvis visualizers for GDB: source this file from ~/.gdbinit, or let a debug
# session source it. The paths are relative to this file, so the checkout can
# live anywhere.
import os
import sys

_root = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_root, "src"))
sys.path.append(os.path.join(_root, "lib"))

try:
    import printer
    printer.add_natvis_printers()
except ImportError:
    import traceback
    traceback.print_exc()
