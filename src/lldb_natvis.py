"""Natvis visualizers for LLDB.

The XML side is shared with the GDB printers: ``natvis`` parses the documents and
``templates`` matches the type names. Only the evaluation of the expressions and
the presentation are LLDB specific, because LLDB exposes values instead of GDB's
types and values.

Load it with ``command script import <checkout>/src/lldb_natvis.py``, and add the
natvis files of a project with ``natvis add <file>``.
"""

import os
import re
import shlex
import sys
import traceback

import lldb

_here = os.path.dirname(os.path.abspath(__file__))
if _here not in sys.path:
    sys.path.insert(0, _here)
_root = os.path.dirname(_here)
for _extra in (os.path.join(_root, "lib"),):
    if _extra not in sys.path:
        sys.path.append(_extra)

import natvis
import templates

MANAGER = natvis.NatvisManager()
DEBUGGER = None
_REGEXES = set()
_DISCOVERED = False
_ALIASES = None
_ALIAS_SIGNATURE = None

_SKIPPED_DIRS = {"out", "build", "vendor", ".git", "node_modules", "cache", "no-git"}


def _log(message):
    if os.environ.get("LLDB_NATVIS_DEBUG") is not None:
        print("lldb-natvis: " + message)


def _debugger():
    global DEBUGGER
    if DEBUGGER is None:
        DEBUGGER = lldb.debugger
    return DEBUGGER


# ----------------------------------------------------------------- natvis file ---

def _find_natvis(filename):
    """Yields the natvis files next to a file and in its parent directories."""
    directory = filename if os.path.isdir(filename) else os.path.dirname(filename)
    seen = set()
    while directory and directory not in seen:
        seen.add(directory)
        try:
            children = os.listdir(directory)
        except OSError:
            break
        for child in children:
            path = os.path.join(directory, child)
            if os.path.isfile(path) and path.endswith(".natvis"):
                yield path
        parent = os.path.dirname(directory)
        if parent == directory:
            break
        directory = parent


def _discover(target):
    global _DISCOVERED
    if _DISCOVERED:
        return
    _DISCOVERED = True

    # The program of the session lives in the project's build tree, so the
    # natvis files are found next to the binary it belongs to.
    paths = []
    try:
        for index in range(target.GetNumModules()):
            module = target.GetModuleAtIndex(index)
            path = module.GetFileSpec().fullpath
            if path:
                paths.append(path)
    except Exception:
        _log("no modules: " + traceback.format_exc())

    for path in paths:
        for natvis_path in _find_natvis(path):
            add_natvis_file(natvis_path)


def add_natvis_file(path):
    if path in MANAGER.loaded_files:
        return
    try:
        MANAGER.load_natvis_file(path)
    except Exception:
        _log("could not parse " + path + ": " + traceback.format_exc())
        return
    for natvis_type in MANAGER.loaded_types:
        _register_type(natvis_type)


def _type_regex(type_name):
    """Turns a natvis name into the LLDB match regex of the same type."""
    pieces = []
    for token in re.split(r"(\s+|\*)", str(type_name)):
        if not token:
            continue
        if token.isspace():
            # LLDB matches these regular expressions with its own engine, which
            # has no \s, so a run of spaces is spelled out instead.
            pieces.append(" *")
        elif token == "*":
            pieces.append(".+")
        else:
            pieces.append(_escape_regex(token))
    return "^" + "".join(pieces) + "$"


def _escape_regex(text):
    """Escapes regex specials, keeping the punctuation of a C++ type name."""
    return re.sub(r"([.^$*+?()\[\]{}|\\])", r"\\\1", text)


def _collect_aliases():
    """Maps the canonical names of the loaded types to the names they appear under."""
    global _ALIASES, _ALIAS_SIGNATURE
    debugger = _debugger()
    if debugger is None:
        return {}

    signature = (debugger.GetNumTargets(), tuple(
        target.GetNumModules() for target in (debugger.GetTargetAtIndex(index)
                                             for index in range(debugger.GetNumTargets()))))
    if _ALIASES is not None and signature == _ALIAS_SIGNATURE:
        return _ALIASES

    aliases = {}
    for target_index in range(debugger.GetNumTargets()):
        target = debugger.GetTargetAtIndex(target_index)
        for module_index in range(target.GetNumModules()):
            module = target.GetModuleAtIndex(module_index)
            types = module.GetTypes()
            for type_index in range(types.GetSize()):
                sbtype = types.GetTypeAtIndex(type_index)
                canonical = sbtype.GetCanonicalType().GetName()
                name = sbtype.GetName()
                if canonical and name:
                    aliases.setdefault(canonical, set()).add(name)
    _ALIASES = aliases
    _ALIAS_SIGNATURE = signature
    return aliases


def _alias_names(natvis_type):
    """The names of the loaded types that have the natvis type as their own type."""
    names = set()
    for canonical, aliases in _collect_aliases().items():
        try:
            template_type = templates.parse_template_type(canonical)
        except Exception:
            continue
        if natvis_type.template_type.matches(template_type):
            names.update(aliases)
    return names


def _register_type(natvis_type):
    debugger = _debugger()
    if debugger is None:
        return

    # A type appears under its own name and under every name it is an alias of,
    # and LLDB matches the summary and the synthetic children by that name.
    names = {str(natvis_type.template_type)}
    names.update(_alias_names(natvis_type))

    interpreter = debugger.GetCommandInterpreter()
    for name in sorted(names):
        regex = _type_regex(name)
        if regex in _REGEXES:
            continue
        _REGEXES.add(regex)

        result = lldb.SBCommandReturnObject()
        interpreter.HandleCommand('type summary add -x "%s" -F lldb_natvis.summary' % regex,
                                  result)
        if not result.Succeeded():
            _log("could not add the summary of " + regex + ": " + result.GetError())
        interpreter.HandleCommand(
            'type synthetic add -x "%s" -l lldb_natvis.SyntheticProvider' % regex, result)
        if not result.Succeeded():
            _log("could not add the children of " + regex + ": " + result.GetError())


# ------------------------------------------------------------------ evaluation ---

_TOKEN = re.compile(r"\s*(0[xX][0-9a-fA-F]+|\d+\.\d+|\d+|->|<<|>>|<=|>=|==|!=|&&|\|\||[A-Za-z_]\w*|\S)")


def _tokenize(text):
    tokens = []
    position = 0
    while position < len(text):
        match = _TOKEN.match(text, position)
        if not match:
            break
        tokens.append(match.group(1))
        position = match.end()
    return tokens


_INTEGER_TYPES = {
    lldb.eBasicTypeBool,
    lldb.eBasicTypeChar,
    lldb.eBasicTypeSignedChar,
    lldb.eBasicTypeUnsignedChar,
    lldb.eBasicTypeShort,
    lldb.eBasicTypeUnsignedShort,
    lldb.eBasicTypeInt,
    lldb.eBasicTypeUnsignedInt,
    lldb.eBasicTypeLong,
    lldb.eBasicTypeUnsignedLong,
    lldb.eBasicTypeLongLong,
    lldb.eBasicTypeUnsignedLongLong,
    lldb.eBasicTypeChar16,
    lldb.eBasicTypeChar32,
}

_FLOAT_TYPES = {
    lldb.eBasicTypeFloat,
    lldb.eBasicTypeDouble,
    lldb.eBasicTypeLongDouble,
    lldb.eBasicTypeHalf,
}


def _is_integer(sbtype):
    return sbtype.GetBasicType() in _INTEGER_TYPES


def _is_float(sbtype):
    return sbtype.GetBasicType() in _FLOAT_TYPES


class Value:
    """One value of a natvis expression: an SBValue or a plain Python value."""

    def __init__(self, sbvalue=None, plain=None, target=None):
        self.sbvalue = sbvalue
        self.plain = plain
        self.target = target

    @property
    def is_plain(self):
        return self.plain is not None

    @property
    def is_pointer(self):
        return self.sbvalue is not None and self.sbvalue.GetType().IsPointerType()

    @property
    def is_float(self):
        if self.sbvalue is None:
            return isinstance(self.plain, float)
        return _is_float(self.sbvalue.GetType())

    def pointee(self):
        return self.sbvalue.GetType().GetPointeeType()

    def address(self):
        if self.is_pointer:
            return self.sbvalue.GetValueAsUnsigned()
        return self.sbvalue.GetLoadAddress()

    def dereference(self):
        if not self.is_pointer:
            return self
        return Value(self.sbvalue.CreateValueFromAddress("", self.address(), self.pointee()), target=self.target)

    def member(self, name):
        sbvalue = self.sbvalue
        if sbvalue is None:
            return Value(plain=None, target=self.target)
        if sbvalue.GetType().IsPointerType():
            sbvalue = sbvalue.CreateValueFromAddress(name, sbvalue.GetValueAsUnsigned(), sbvalue.GetType().GetPointeeType())
        result = _child(sbvalue, name)
        if result is None:
            return Value(plain=None, target=self.target)
        return Value(result, target=self.target)

    def index(self, index):
        if self.is_plain:
            return Value(plain=self.plain[index], target=self.target)
        sbvalue = self.sbvalue
        if sbvalue.GetType().IsPointerType():
            pointee = sbvalue.GetType().GetPointeeType()
            address = sbvalue.GetValueAsUnsigned() + index * pointee.GetByteSize()
            return Value(sbvalue.CreateValueFromAddress("[{}]".format(index), address, pointee), target=self.target)
        child = sbvalue.GetChildAtIndex(index) if 0 <= index < sbvalue.GetNumChildren() else None
        return Value(child, target=self.target)

    def integer(self):
        if self.is_plain:
            return self.plain
        if self.sbvalue is None:
            return None
        if self.is_pointer:
            return self.sbvalue.GetValueAsUnsigned()
        value = self.sbvalue.GetValueAsSigned()
        if value is None:
            return self.sbvalue.GetValueAsUnsigned()
        return value

    def number(self):
        if self.is_plain:
            return self.plain
        if self.sbvalue is None:
            return None
        return self.sbvalue.GetValueAsUnsigned()

    def named(self, name, parent=None):
        """The child a synthetic provider returns: a value with the child name."""
        if self.sbvalue is not None:
            address = self.sbvalue.GetLoadAddress()
            if address != lldb.LLDB_INVALID_ADDRESS:
                return self.sbvalue.CreateValueFromAddress(name, address, self.sbvalue.GetType())
            return self.sbvalue
        if parent is not None:
            value = parent.CreateValueFromExpression(name, self.text())
            if value is not None and value.IsValid():
                return value
        return None

    def text(self):
        """The text of a value as the debugger would show it."""
        if self.is_plain:
            if isinstance(self.plain, bool):
                return "true" if self.plain else "false"
            return str(self.plain)
        sbvalue = self.sbvalue
        if sbvalue is None:
            return ""

        if _is_integer(sbvalue.GetType()):
            return sbvalue.GetValue() or str(sbvalue.GetValueAsUnsigned())
        if _is_float(sbvalue.GetType()):
            return sbvalue.GetValue() or str(sbvalue.GetValueAsUnsigned())
        if sbvalue.GetType().IsPointerType():
            if sbvalue.GetType().GetPointeeType().GetBasicType() in (lldb.eBasicTypeChar, lldb.eBasicTypeSignedChar,
                                                                     lldb.eBasicTypeUnsignedChar):
                summary = sbvalue.GetSummary()
                if summary:
                    return summary
            return "0x{:x}".format(sbvalue.GetValueAsUnsigned())
        summary = sbvalue.GetSummary()
        if summary:
            return summary
        value = sbvalue.GetValue()
        if value:
            return value
        if sbvalue.GetNumChildren() > 0:
            # A struct has no value of its own; show its members as natvis
            # does for an object in a display string.
            members = []
            for index in range(sbvalue.GetNumChildren()):
                child = sbvalue.GetChildAtIndex(index)
                if child is None or not child.IsValid():
                    continue
                name = child.GetName()
                if not name:
                    continue
                members.append(name + " = " + Value(child, target=self.target).text())
            if members:
                return "{" + ", ".join(members) + "}"
        return ""

    def truth(self):
        if self.is_plain:
            return bool(self.plain)
        if self.sbvalue is None:
            return False
        if self.is_pointer:
            return self.sbvalue.GetValueAsUnsigned() != 0
        if _is_integer(self.sbvalue.GetType()) or _is_float(self.sbvalue.GetType()):
            return bool(self.sbvalue.GetValueAsSigned())
        return bool(self.sbvalue.GetValueAsUnsigned())


def _child(sbvalue, name):
    """Finds a member, looking through anonymous structs and unions as GDB does."""
    if sbvalue is None:
        return None
    result = sbvalue.GetChildMemberWithName(name)
    if result is not None and result.IsValid():
        return result
    for index in range(sbvalue.GetNumChildren()):
        child = sbvalue.GetChildAtIndex(index)
        if child is None or not child.IsValid():
            continue
        child_name = child.GetName()
        if not child_name:
            # An anonymous struct or union: its members belong to the parent
            found = _child(child, name)
            if found is not None:
                return found
    return None


class _Parser:
    def __init__(self, tokens, value):
        self.tokens = tokens
        self.position = 0
        self.value = value

    def peek(self):
        return self.tokens[self.position] if self.position < len(self.tokens) else None

    def take(self):
        token = self.peek()
        self.position += 1
        return token

    def expect(self, token):
        if self.peek() == token:
            self.position += 1

    def parse(self):
        return self.binary(0)

    _LEVELS = [
        ("||",),
        ("&&",),
        ("|",),
        ("^",),
        ("&",),
        ("==", "!="),
        ("<", "<=", ">", ">="),
        ("<<", ">>"),
        ("+", "-"),
        ("*", "/", "%"),
    ]

    def binary(self, level):
        if level >= len(self._LEVELS):
            return self.unary()
        left = self.binary(level + 1)
        while self.peek() in self._LEVELS[level]:
            operator = self.take()
            right = self.binary(level + 1)
            left = _apply(operator, left, right)
        return left

    def unary(self):
        token = self.peek()
        if token in ("&", "*", "!", "~", "-", "+"):
            self.take()
            operand = self.unary()
            return _unary(token, operand, self.value)
        return self.postfix()

    def postfix(self):
        value = self.primary()
        while True:
            token = self.peek()
            if token in (".", "->"):
                self.take()
                name = self.take() or ""
                if token == "->":
                    value = value.dereference()
                value = value.member(name)
            elif token == "[":
                self.take()
                index = self.parse()
                self.expect("]")
                value = value.index(int(index.integer() or 0))
            else:
                break
        return value

    def primary(self):
        token = self.take()
        if token is None:
            return Value(plain=None, target=self.value.target)

        if token == "(":
            # A parenthesized expression or a cast such as (Type*)value
            start = self.position
            depth = 1
            while self.position < len(self.tokens):
                current = self.tokens[self.position]
                self.position += 1
                if current == "(":
                    depth += 1
                elif current == ")":
                    depth -= 1
                    if depth == 0:
                        break
            inner = self.tokens[start:self.position - 1]
            if inner and self.position < len(self.tokens) and _is_type_name(inner):
                operand = self.unary()
                if inner[-1] == "*":
                    # A cast to a pointer: the operand stays a pointer, so it
                    # is still shown as an address.
                    return operand
                return Value(plain=operand.integer(), target=self.value.target)
            return _Parser(inner, self.value).parse()

        if re.match(r"^0[xX]", token) or token.isdigit():
            if "." in token:
                return Value(plain=float(token), target=self.value.target)
            return Value(plain=int(token, 0), target=self.value.target)
        if token == "nullptr":
            return Value(plain=None, target=self.value.target)
        if token in ("true", "false"):
            return Value(plain=token == "true", target=self.value.target)

        # A functional cast such as uint32_t(...): the operand is what matters
        if self.peek() == "(" and re.match(r"^[A-Za-z_]\w*$", token):
            self.take()
            depth = 1
            start = self.position
            while self.position < len(self.tokens):
                current = self.tokens[self.position]
                self.position += 1
                if current == "(":
                    depth += 1
                elif current == ")":
                    depth -= 1
                    if depth == 0:
                        break
            inner = self.tokens[start:self.position - 1]
            result = _Parser(inner, self.value).parse()
            if result.is_pointer:
                return Value(plain=result.integer(), target=self.value.target)
            return result

        return self.value.member(token)


_TYPE_WORDS = {
    "void", "bool", "char", "short", "int", "long", "unsigned", "signed", "float", "double",
    "wchar_t", "char8_t", "char16_t", "char32_t", "size_t", "uint8_t", "uint16_t", "uint32_t",
    "uint64_t", "int8_t", "int16_t", "int32_t", "int64_t",
}


def _is_type_name(tokens):
    """Whether tokens spell a type, as they do inside a C-style cast."""
    if not tokens:
        return False
    if tokens[-1] == "*":
        return True
    return tokens[0] in _TYPE_WORDS or "::" in tokens


def _unary(operator, value, root):
    if operator == "&":
        if value.sbvalue is not None:
            address = value.sbvalue.AddressOf()
            if address is not None and address.IsValid():
                return Value(address, target=root.target)
            address = value.sbvalue.GetLoadAddress()
            if address != lldb.LLDB_INVALID_ADDRESS:
                return Value(plain=address, target=root.target)
        return Value(plain=value.address(), target=root.target)
    if operator == "*":
        return value.dereference()
    if operator == "!":
        return Value(plain=not value.truth(), target=root.target)
    if operator == "~":
        return Value(plain=~int(value.integer() or 0), target=root.target)
    if operator == "-":
        return Value(plain=-int(value.integer() or 0), target=root.target)
    if operator == "+":
        return Value(plain=int(value.integer() or 0), target=root.target)
    return value


def _number(value):
    if value.is_pointer:
        return value.address()
    number = value.number()
    return 0 if number is None else number


def _element_size(value):
    """The size of the type a pointer points at, as C++ uses it to step it."""
    try:
        size = value.pointee().GetByteSize()
    except Exception:
        size = 0
    return size or 1


def _apply(operator, left, right):
    target = left.target
    if operator in ("==", "!=", "<", "<=", ">", ">="):
        left_number = _number(left)
        right_number = _number(right)
        result = {
            "==": left_number == right_number,
            "!=": left_number != right_number,
            "<": left_number < right_number,
            "<=": left_number <= right_number,
            ">": left_number > right_number,
            ">=": left_number >= right_number,
        }[operator]
        return Value(plain=result, target=target)
    if operator == "&&":
        return Value(plain=left.truth() and right.truth(), target=target)
    if operator == "||":
        return Value(plain=left.truth() or right.truth(), target=target)

    # A pointer steps by the size of its element, and two pointers subtract
    # to a number of elements, exactly as they do in C++ and in GDB.
    if operator in ("+", "-") and left.is_pointer:
        size = _element_size(left)
        if right.is_pointer and operator == "-":
            return Value(plain=(left.address() - right.address()) // size, target=target)
        step = _number(right) * size
        return Value(plain=left.address() + (step if operator == "+" else -step), target=target)

    left_number = _number(left)
    right_number = _number(right)
    result = {
        "+": lambda: left_number + right_number,
        "-": lambda: left_number - right_number,
        "*": lambda: left_number * right_number,
        "/": lambda: left_number // right_number if right_number else 0,
        "%": lambda: left_number % right_number if right_number else 0,
        "<<": lambda: left_number << right_number,
        ">>": lambda: left_number >> right_number,
        "&": lambda: left_number & right_number,
        "|": lambda: left_number | right_number,
        "^": lambda: left_number ^ right_number,
    }[operator]()
    return Value(plain=result, target=target)


def evaluate(value, expression):
    """Evaluates a natvis expression relative to a value."""
    tokens = _tokenize(expression)
    if not tokens:
        return Value(plain=None, target=value)
    return _Parser(tokens, value).parse()


# -------------------------------------------------------------------- printing ---

def find_instance(sbvalue):
    if sbvalue is None:
        return None
    canonical = sbvalue.GetType().GetCanonicalType()
    name = canonical.GetName()
    if not name:
        return None
    try:
        template_type = templates.parse_template_type(name)
    except Exception:
        return None
    for instance in MANAGER.lookup_types(template_type):
        return instance
    return None


class Printer:
    def __init__(self, instance, sbvalue):
        self.instance = instance
        self.original = sbvalue
        self.value = Value(sbvalue.GetNonSyntheticValue(), target=None)

    def check_condition(self, condition):
        if not condition:
            return True
        result = evaluate(self.value, self.instance.replace_vars(condition))
        return result.truth()

    def display_string(self):
        for string in self.instance.type.display_parsers:
            if not self.check_condition(string.condition):
                continue
            parts = []
            for code in string.parser.code_parts:
                result = evaluate(self.value, self.instance.replace_vars(code.base_expression))
                parts.append(result.text())
            return string.parser.template_string.format(*parts)
        return ""

    def children(self):
        self.instance.type  # keep the type alive
        for item in self.instance.type.expand_items or []:
            if isinstance(item, natvis.ExpandItem):
                if not self.check_condition(item.condition):
                    continue
                value = evaluate(self.value, self.instance.replace_vars(item.expression.base_expression))
                yield item.name, value
            elif isinstance(item, natvis.ExpandIndexListItems):
                if not self.check_condition(item.condition):
                    continue
                size = evaluate(self.value, self.instance.replace_vars(item.size_expr))
                for index in range(int(size.integer() or 0)):
                    value = evaluate(self.value, self.instance.replace_vars(item.value_node, i=str(index)))
                    yield "[{}]".format(index), value
            elif isinstance(item, natvis.ExpandArrayItems):
                if not self.check_condition(item.condition):
                    continue
                size = evaluate(self.value, self.instance.replace_vars(item.size_expr))
                pointer = evaluate(self.value, self.instance.replace_vars(item.value_ptr_expr))
                for index in range(int(size.integer() or 0)):
                    yield "[{}]".format(index), pointer.index(index)
            elif isinstance(item, natvis.ExpandExpandedItem):
                if not self.check_condition(item.condition):
                    continue
                value = evaluate(self.value, self.instance.replace_vars(item.expression))
                if value.sbvalue is None:
                    continue
                nested = find_instance(value.sbvalue)
                if nested is not None:
                    yield from Printer(nested, value.sbvalue).children()
                    continue
                for index in range(value.sbvalue.GetNumChildren()):
                    child = value.sbvalue.GetChildAtIndex(index)
                    if child is not None and child.IsValid():
                        yield child.GetName() or "", Value(child, target=None)
            elif isinstance(item, natvis.ExpandSynthetic):
                yield str(item.type.template_type), Value(plain=item.type, target=None)


def summary(sbvalue, internal_dict):
    instance = find_instance(sbvalue)
    if instance is None:
        return None
    try:
        return Printer(instance, sbvalue).display_string()
    except Exception:
        _log("summary failed for " + sbvalue.GetType().GetName() + ": " + traceback.format_exc())
        return None


class SyntheticProvider:
    def __init__(self, sbvalue, internal_dict):
        self.sbvalue = sbvalue
        self.children = []
        self.child_names = []
        instance = find_instance(sbvalue)
        if instance is None:
            return
        try:
            for name, value in Printer(instance, sbvalue).children():
                self.child_names.append(name)
                self.children.append(value)
        except Exception:
            _log("children failed: " + traceback.format_exc())

    def update(self):
        return False

    def num_children(self):
        return len(self.children)

    def get_child_index(self, name):
        try:
            return self.child_names.index(name)
        except ValueError:
            return -1

    def get_child_at_index(self, index):
        if index < 0 or index >= len(self.children):
            return None
        child = self.children[index].named(self.child_names[index], self.sbvalue)
        if child is None or not child.IsValid():
            return None
        return child


# --------------------------------------------------------------------- command ---

class NatvisCommand:
    def __init__(self, *args):
        # LLDB instantiates a scripted command with the debugger and its own
        # dictionary, so the arguments are accepted and ignored.
        self.name = "natvis"

    def get_short_help(self):
        return "Load natvis visualizer files"

    def __call__(self, debugger, command, exe_ctx, result):
        args = shlex.split(command)
        if not args:
            result.PutCString("natvis: usage: natvis add <file-or-directory>...")
            return
        if args[0] == "add":
            for path in args[1:]:
                if os.path.isdir(path):
                    for child in sorted(os.listdir(path)):
                        child_path = os.path.join(path, child)
                        if os.path.isfile(child_path) and child_path.endswith(".natvis"):
                            add_natvis_file(child_path)
                else:
                    add_natvis_file(path)
            # A launch loads the files before the target exists, and only then
            # are the typedefs of the program known, so every loaded type is
            # registered again. It is idempotent.
            for natvis_type in MANAGER.loaded_types:
                _register_type(natvis_type)
            result.PutCString("natvis: {} files loaded".format(len(MANAGER.loaded_files)))
            return
        if args[0] == "files":
            for path in sorted(MANAGER.loaded_files):
                result.PutCString(path)
            return
        result.PutCString("natvis: unknown command '{}'".format(args[0]))

    def get_completion_type(self):
        return lldb.eArgTypeFilename


def __lldb_init_module(debugger, internal_dict):
    global DEBUGGER
    DEBUGGER = debugger
    if debugger is not None:
        debugger.HandleCommand("command script add -c lldb_natvis.NatvisCommand natvis")
    _log("loaded")
