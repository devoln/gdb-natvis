import os
import sys
import traceback
from typing import Tuple, Iterable, Iterator, Optional, Union, Any

import gdb
import gdb.printing as gdb_printing
from gdb.printing import PrettyPrinter

import logger
import natvis
import parser
from templates import TemplateType
from type_mapping import TypeManager
from utils import get_type_name_or_tag, get_basic_type, is_pointer

DEBUGGING = False


class GdbValueWrapper(object):
    """
    Wrapper class around a gdb.Value
    This overrides the __str__ method since that causes problems in the debugger when it tires to print a recursive data
    structure
    """

    def __init__(self, obj):
        '''
        Wrapper constructor.
        @param obj: object to wrap
        '''
        # wrap the object
        self._wrapped_obj = obj

    def __str__(self) -> str:
        vis = gdb.default_visualizer(self)
        return vis.to_string()

    def __getitem__(self, item):
        return self._wrapped_obj[item]

    def __getattr__(self, attr):
        # see if this object has attr
        # NOTE do not use hasattr, it goes into
        # infinite recurrsion
        if attr in self.__dict__:
            # this object has it
            return getattr(self, attr)
        # proxy to the wrapped object
        return getattr(self._wrapped_obj, attr)


class NatvisPrinter:
    def __init__(self, parent: 'NatvisPrettyPrinter', instance: natvis.NatvisTypeInstance, val: gdb.Value):
        self.instance = instance
        self.parent = parent
        self.val = val
        self.type = self.instance.type
        self.c_type_name, self.c_type = self.parent.type_manager.get_type_string(self.val.type)

    def check_condition(self, cond: str) -> bool:
        if cond is None:
            return True

        return self._get_value(cond, bool)

    def _get_value(self, expression, convert_func=None, **kwargs: str):
        replaced = self.instance.replace_vars(expression, **kwargs)
        # Evaluating a natvis expression must not run the program: GDB falls
        # back to calling a method when it cannot read a field, and that call
        # resumes the inferior, so a stopped session silently runs on.
        try:
            may_call = gdb.parameter("may-call-functions")
        except Exception:
            may_call = True
        try:
            gdb.execute("set may-call-functions off", to_string=True)
        except Exception:
            may_call = None
        try:
            val = parser.evaluate_expression(self.val, self.c_type_name, self.c_type, replaced)
        except Exception:
            val = None
        finally:
            if may_call is not None:
                try:
                    gdb.execute("set may-call-functions %s" % ("on" if may_call else "off"), to_string=True)
                except Exception:
                    pass
        if val is not None:
            if convert_func is not None:
                try:
                    return convert_func(val)
                except:
                    return None
            else:
                return val
        else:
            # Return the expression as a string in case the execution failed
            return "{" + replaced + "}"

    def display_hint(self):
        return 'string'

    def _get_natvis_type_display_string(self, t: natvis.NatvisType):
        for string in t.display_parsers:
            if self.check_condition(string.condition):
                display_args = []
                for code in string.parser.code_parts:
                    code_val = self._get_value(code.base_expression)
                    visualizer = gdb.default_visualizer(code_val) if isinstance(code_val, gdb.Value) else None
                    if isinstance(visualizer, (NatvisPrinter, StructPointerPrinter)):
                        # A display string needs the summary, without expanding pointer children.
                        display_args.append(visualizer.to_string())
                    else:
                        display_args.append(str(code_val))
                return string.parser.template_string.format(*display_args)

        return "No visualizer available"

    def to_string(self):
        return self._get_natvis_type_display_string(self.type)

    def children(self):
        # MI needs a synthetic child for DisplayString. DAP uses to_string()
        # directly. Casting a debugger-owned string to char* allocates memory
        # in the inferior, which can resume it during a hover or expansion.
        if "gdb.dap" not in sys.modules:
            yield "[display string]", gdb.Value(self.to_string()).cast(gdb.lookup_type("char").pointer())
        yield from self.expanded_children()

    def expanded_children(self):
        if self.type.expand_items is None:
            return

        for item in self.type.expand_items:
            if isinstance(item, natvis.ExpandItem):
                yield from self._expand_item_children(item)
            elif isinstance(item, natvis.ExpandIndexListItems):
                yield from self._expand_index_list_items(item)
            elif isinstance(item, natvis.ExpandArrayItems):
                yield from self._expand_array_items(item)
            elif isinstance(item, natvis.ExpandExpandedItem):
                yield from self._expand_expanded_item(item)
            elif isinstance(item, natvis.ExpandSynthetic):
                yield from self._expand_synthetic_item(item)

    def _expand_synthetic_item(self, item: natvis.ExpandSynthetic):
        yield str(item.type.template_type), self._get_natvis_type_display_string(item.type)

    def _expand_expanded_item(self, item: natvis.ExpandExpandedItem):
        if self.check_condition(item.condition):
            item = self._get_value(item.expression)
            if not isinstance(item, gdb.Value):
                return
            visualizer = gdb.default_visualizer(item)
            if visualizer is not None:
                if isinstance(visualizer, NatvisPrinter):
                    yield from visualizer.expanded_children()
                else:
                    try:
                        yield from visualizer.children()
                    except AttributeError:
                        # Make sure we don't break the iteration if the child visualizer does not have this function
                        pass

    def _expand_item_children(self, item: natvis.ExpandItem):
        if self.check_condition(item.condition):
            value = self._get_value(item.expression.base_expression)
            yield item.name, value

    def _expand_index_list_items(self, item: natvis.ExpandIndexListItems):
        if not self.check_condition(item.condition):
            return

        size: int = self._get_value(item.size_expr, int)

        if size is None:
            # The size node has an invalid value
            return

        for i in range(size):
            val = self._get_value(item.value_node, i=str(i))
            yield "[{}]".format(i), val

    def _expand_array_items(self, item: natvis.ExpandArrayItems):
        if self.check_condition(item.condition):
            return

        size: int = self._get_value(item.size_expr, int)

        if size is None:
            # The size node has an invalid value
            return

        current_val = self._get_value(item.value_ptr_expr)
        for i in range(size):
            yield "[{}]".format(i), current_val.dereference()
            current_val = current_val + 1


def template_arg_to_string(arg) -> str:
    if isinstance(arg, gdb.Type):
        return get_type_name_or_tag(arg)
    else:
        return str(arg)


def get_template_args(type: gdb.Type) -> Iterable[TemplateType]:
    index = 0
    while True:
        try:
            yield gdb_to_template_type(type.template_argument(index))
        except:
            break

        index += 1


def gdb_to_template_type(type: gdb.Type):
    type_name = template_arg_to_string(type)
    template_index = type_name.find("<")
    if template_index != -1:
        type_name = type_name[:template_index]

    return TemplateType(type_name, list(get_template_args(type)))


def is_void_ptr(type: gdb.Type):
    if type.code != gdb.TYPE_CODE_PTR:
        return False

    target = type.target()

    return target.code == gdb.TYPE_CODE_VOID


def strip_references(val: gdb.Value) -> Tuple[Optional[gdb.Value], Optional[gdb.Type]]:
    """
    Removes all types of references off of val. The result is a value with a non-pointer or reference type and a value of
    the same type
    :param val: The value to process
    :return: The basic value, the unqualified type of that value
    """
    while val.type.code == gdb.TYPE_CODE_REF or val.type.code == gdb.TYPE_CODE_RVALUE_REF or val.type.code == gdb.TYPE_CODE_PTR:
        if is_void_ptr(val.type):
            return None, None
        val = val.referenced_value()
    return val, val.type.unqualified()


def find_valid_type(type_manager: TypeManager, iter: Iterator[natvis.NatvisTypeInstance], value: gdb.Value):
    c_type_name, c_type = None, None

    for t in iter:
        if c_type_name is None and c_type is None:
            c_type_name, c_type = type_manager.get_type_string(value.type)

        valid = True
        for expression, required in t.type.enumerate_expressions():
            replaced = t.replace_vars(expression, i="int()")

            if required and not parser.check_expression(c_type_name, c_type, replaced):
                valid = False
                break

        if valid:
            return t

    return None


def polymorphic_type(value: gdb.Value) -> Optional[gdb.Type]:
    """The most derived class of a value whose declared type is a base class.

    A debugger resolves the vptr itself: MSVC shows the members of the real
    class behind a `Base*` without a natvis entry, and GDB does the same in the
    console once `set print object on` is set.  The variable tree of an editor
    is built from the declared type instead, so the printer below is what puts
    the derived object there.

    Returns None for anything that is not a class behind a base: a non-class
    value, an object without a vptr, or a value whose dynamic type is its own.
    """
    try:
        static_type = value.type.strip_typedefs()

        if static_type.code not in (gdb.TYPE_CODE_STRUCT, gdb.TYPE_CODE_UNION):
            return None

        if value.address is None:
            return None

        dynamic_type = value.dynamic_type
    except Exception:
        return None

    if dynamic_type is None:
        return None

    dynamic_type = dynamic_type.strip_typedefs()

    if dynamic_type == static_type:
        return None

    return dynamic_type


def member_fields(value: gdb.Value):
    """The fields of VALUE, with base class subobjects flattened.

    A base class of a polymorphic object has the same dynamic type as the
    object itself, so yielding the subobject would make the tree repeat the
    whole object under it.  Its members belong to the object instead, which is
    also how a person reads a class hierarchy.
    """
    for field in value.type.fields():
        if not hasattr(field, "bitpos"):
            continue
        # The vtable pointer is debugger bookkeeping, not a member a person
        # reads; a base subobject only repeats it.
        if field.name and field.name.startswith("_vptr"):
            continue

        try:
            if field.is_base_class:
                yield from member_fields(value[field])
            else:
                yield (field.name or "<anonymous>"), value[field]
        except Exception:
            continue


class DynamicPrinter(gdb.ValuePrinter):
    """Lists the members of the real class behind a base class handle.

    The class name in `to_string` is what says that the declared type of a
    handle is not the real one; `children` expands the object itself.  Clients
    ask for the children of a pointer's target through this printer, which is
    what makes the derived members appear in the variable panel.
    """

    def __init__(self, value: gdb.Value, dynamic_type: gdb.Type):
        self.value = value
        self.dynamic_type = dynamic_type
        self.object = value.address.cast(dynamic_type.pointer()).dereference()

    def to_string(self) -> str:
        # The members are the children of this value, which GDB prints after
        # the string in a console expression; naming the class here is what
        # says that the declared type of the handle is not the real one.
        return "(%s)" % get_type_name_or_tag(self.dynamic_type)

    def children(self):
        yield from member_fields(self.object)


class StructPointerPrinter(gdb.ValuePrinter):
    """Lists the members of a struct a pointer points at, without a wrapper.

    GDB's variable tree puts the target of a pointer under a child named
    `value`, so a pointer member is one level deeper than the object it points
    at.  A printer for the pointer itself gives the client the members
    directly, the way an object of that type would be shown.  When the target
    has its own visualizer (natvis, a standard library printer), its children
    are kept instead of the raw fields.
    """

    def __init__(self, value: gdb.Value, target: gdb.Value, dynamic_type):
        self.value = value
        self.target = target
        self.dynamic_type = dynamic_type

    def to_string(self) -> str:
        try:
            text = "0x%x" % int(self.value)
        except Exception:
            return "?"

        # The class name says what the declared type of the pointer does not:
        # the members below belong to the real class, not to the base.
        if self.dynamic_type is not None:
            return "(%s) %s" % (get_type_name_or_tag(self.dynamic_type), text)

        return text

    def children(self):
        if self.dynamic_type is not None:
            yield from DynamicPrinter(self.target, self.dynamic_type).children()
            return

        visualizer = gdb.default_visualizer(self.target)

        if (visualizer is not None and hasattr(visualizer, "children") and
                not isinstance(visualizer, Summary)):
            yield from visualizer.children()
            return

        yield from member_fields(self.target)


class StructPointer(gdb.printing.PrettyPrinter):
    """Matches a pointer to a struct or union."""

    def __init__(self):
        super().__init__("StructPointer")

    def __call__(self, value: gdb.Value):
        try:
            pointer_type = value.type.strip_typedefs()

            if pointer_type.code != gdb.TYPE_CODE_PTR:
                return None

            target_type = pointer_type.target().strip_typedefs()

            if target_type.code not in (gdb.TYPE_CODE_STRUCT, gdb.TYPE_CODE_UNION):
                return None

            target = value.dereference()

            if target.address is None:
                return None

            dynamic_type = polymorphic_type(target)
        except Exception:
            return None

        return StructPointerPrinter(value, target, dynamic_type)


class PolymorphicPrinter(gdb.printing.PrettyPrinter):
    """Shows the derived members of every polymorphic object.

    It is registered after the natvis printers, so an explicit visualizer of
    the declared type wins, and before the DAP summary printer, so the tree
    gets the derived members rather than the fields of the base.
    """

    def __init__(self):
        super().__init__("Polymorphic")

    def __call__(self, value: gdb.Value):
        dynamic_type = polymorphic_type(value)

        if dynamic_type is None:
            return None

        return DynamicPrinter(value, dynamic_type)


def is_natvis_taget(val: gdb.Value) -> bool:
    t = val.type.strip_typedefs()

    if is_pointer(t):
        target_t = t.target().strip_typedefs()
        if is_pointer(target_t):
            # We do not handle Pointer to pointer types since they probably are not meant to be used that way
            # The remaining code of the pretty printer would strip any pointer references away from the value so we need
            # to check for that here
            return False
        else:
            return True
    else:
        # Just assume that everything else is fine
        return True


NATVIS_MANAGER = natvis.NatvisManager()

# The source file of a type name, or None when the name is not a global
# symbol.  The lookup is cached: asking for a name that does not exist scans
# every symbol table, and most types have no .natvis of their own.
_TYPE_FILES = {}


def type_file(name: str):
    """The file a type is declared in, so a .natvis beside it can be found.

    A global lookup answers at once, while the context-aware one walked every
    symbol table and cost a third of a second per unknown name, which is what
    made stepping in a GDB session slow: every value the panel asks about goes
    through this printer first."""
    if name in _TYPE_FILES:
        return _TYPE_FILES[name]

    filename = None

    try:
        symbol = gdb.lookup_global_symbol(name)
    except Exception:
        symbol = None

    if symbol is not None and getattr(symbol, "symtab", None) is not None:
        filename = symbol.symtab.filename

    _TYPE_FILES[name] = filename
    return filename


class NatvisPrettyPrinter(PrettyPrinter):
    def __init__(self, name, subprinters=None):
        super().__init__(name, subprinters)
        self.type_manager = TypeManager()

    def __call__(self, val: gdb.Value):
        val = GdbValueWrapper(val) if DEBUGGING else val

        try:
            if not is_natvis_taget(val):
                return None

            val, val_type = strip_references(val)
            if val is None:
                # Probably a void ptr
                return None

            val_type = val_type.strip_typedefs()
            if not val_type:
                return None

            val_type: gdb.Type = get_basic_type(val_type)

            if get_type_name_or_tag(val_type) is None:
                # We can't handle unnamed types
                return None

            if val_type.code != gdb.TYPE_CODE_UNION and val_type.code != gdb.TYPE_CODE_STRUCT:
                # Non-structs are not handled by this printer
                return None

            template_type = gdb_to_template_type(val_type)

            # A document that is already loaded answers first.  The file of the
            # type is only needed when none of them knows it, because that is
            # when a .natvis next to its source could still add one.
            natvis_type = find_valid_type(self.type_manager, NATVIS_MANAGER.lookup_types(template_type), val)

            if natvis_type is None:
                filename = type_file(get_type_name_or_tag(val_type))

                if filename is not None:
                    natvis_type = find_valid_type(
                        self.type_manager, NATVIS_MANAGER.lookup_types(template_type, filename), val)

            if natvis_type is None:
                return None

            return NatvisPrinter(self, natvis_type, val)
        except Exception as e:
            exc_type, exc_value, exc_tb = sys.exc_info()
            logger.log_message("".join(traceback.format_exception(type(e), e, exc_tb)))
            return None


# Set while a summary is being built, so that asking GDB for the printer of a
# member does not come back here and recurse.
_summarizing = False

# How much of a member list a summary shows before it stops.
_SUMMARY_MEMBERS = 3
_SUMMARY_TEXT = 32


def _brief(value: gdb.Value) -> str:
    """The shortest text that still says what VALUE holds."""
    code = value.type.strip_typedefs().code

    if code in (gdb.TYPE_CODE_STRUCT, gdb.TYPE_CODE_UNION, gdb.TYPE_CODE_ARRAY):
        other = gdb.default_visualizer(value)

        if other is not None and not isinstance(other, Summary):
            try:
                text = str(other.to_string())
            except Exception:
                text = ""

            if text:
                return text if len(text) <= _SUMMARY_TEXT else text[: _SUMMARY_TEXT - 2] + ".."

        return "{...}"

    try:
        text = value.format_string(raw=True, styling=False)
    except Exception:
        return "?"

    return text if len(text) <= _SUMMARY_TEXT else text[: _SUMMARY_TEXT - 2] + ".."


class Summary(gdb.ValuePrinter):
    """One line of members for a struct, the way LLDB shows it."""

    def __init__(self, value: gdb.Value):
        self.value = value

    def to_string(self):
        global _summarizing

        if _summarizing:
            return ""

        _summarizing = True

        try:
            parts = []

            for field in self.value.type.strip_typedefs().fields():
                if not hasattr(field, "bitpos") or field.name is None:
                    continue
                if field.name.startswith("_vptr"):
                    continue

                try:
                    parts.append("%s:%s" % (field.name, _brief(self.value[field])))
                except Exception:
                    continue

                if len(parts) >= _SUMMARY_MEMBERS:
                    parts.append("...")
                    break

            return "{" + ", ".join(parts) + "}"
        finally:
            _summarizing = False

    def children(self):
        """The fields of the object, with base class subobjects flattened.

        A base class subobject of a polymorphic object has the dynamic type of
        the whole object, so expanding it lists every member a second time.
        GDB's default expansion lists the inherited members in place instead,
        which is what a person reads; this is the same list, once.
        """
        yield from member_fields(self.value)


class DapSummaryPrinter(gdb.printing.PrettyPrinter):
    """Gives a struct a value in a DAP session.

    GDB's DAP prints the members of a struct as children but sends an empty
    string as the value itself, so a client shows `Font =` with nothing after
    it until the entry is opened.  LLDB sends `{mRenderer:0x..., ...}` for the
    same value.

    Every other printer wins: GDB is asked which one it would use, so natvis,
    the standard library printers and a project's own printers keep their
    text.  Only a CLI session is left alone entirely, because there the value
    is the expansion a person reads."""

    def __init__(self):
        super().__init__("NatvisDapSummary")

    def __call__(self, value: gdb.Value):
        global _summarizing

        if _summarizing or "gdb.dap" not in sys.modules:
            return None

        code = value.type.strip_typedefs().code

        if code not in (gdb.TYPE_CODE_STRUCT, gdb.TYPE_CODE_UNION):
            return None

        _summarizing = True

        try:
            other = gdb.default_visualizer(value)
        except Exception:
            other = None
        finally:
            _summarizing = False

        if other is not None and not isinstance(other, Summary):
            return None

        return Summary(value)


class AddNatvis(gdb.Command):

    def __init__(self):
        super().__init__("add-natvis", gdb.COMMAND_USER)

    def invoke(self, argument: str, from_tty: bool) -> None:
        """Loads the .natvis files named on the command line.

        A directory is searched recursively, so a project can name its root
        once instead of listing every file it has today: a file that is added
        or renamed afterwards is found by the next session."""
        args = gdb.string_to_argv(argument)

        if len(args) <= 0:
            print("Usage: add-natvis <file-or-directory>...")
            return

        global NATVIS_MANAGER

        for path in args:
            if os.path.isdir(path):
                for found in natvis.natvis_files_in(path):
                    NATVIS_MANAGER.load_natvis_file(found)
            else:
                NATVIS_MANAGER.load_natvis_file(path)

    def dont_repeat(self) -> bool:
        return True

    def complete(self, text: str, work: str) -> Optional[Union[Iterable[str], Any]]:
        return gdb.COMPLETE_FILENAME


_natvis_printers_registered = False


def add_natvis_printers():
    global _natvis_printers_registered

    # The same init file can be sourced twice: by the user's ~/.gdbinit and by a
    # debug session that does not know about it. GDB refuses the second one.
    if _natvis_printers_registered:
        return

    if os.environ.get("GDB_NATVIS_DEBUG") is not None:
        import pydevd as pydevd
        pydevd.settrace('localhost', port=41879, stdoutToServer=True, stderrToServer=True, suspend=False)

        global DEBUGGING
        DEBUGGING = True

    AddNatvis()
    gdb_printing.register_pretty_printer(None, NatvisPrettyPrinter("Natvis"))
    gdb_printing.register_pretty_printer(None, PolymorphicPrinter())
    gdb_printing.register_pretty_printer(None, StructPointer())
    gdb_printing.register_pretty_printer(None, DapSummaryPrinter(), replace=True)
    _natvis_printers_registered = True
