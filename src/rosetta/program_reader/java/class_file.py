# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""A Java class file, read by its published layout (The Java Virtual Machine Specification, chapters 4 and 6). Every length
is checked against what is there; a file that breaks a rule is refused, never read in part."""

from __future__ import annotations

import struct
from dataclasses import dataclass, field
from typing import Any, Final, NamedTuple

from rosetta.program_reader.load_module import Refused

CLASS_MAX_BYTES: Final = 4 << 20

# name:form, in the order of the operation codes. b, s: a number of 1 or 2 bytes; B: a slot; c, C: a constant by 1 or 2
# bytes; j, J: a jump by 2 or 4; i: iinc; t, l: the switches; I, D: invokeinterface, invokedynamic; n, m: new arrays; w: wide.
_CODES: Final = (
    "nop aconst_null iconst_m1 iconst_0 iconst_1 iconst_2 iconst_3 iconst_4 iconst_5 lconst_0 lconst_1 fconst_0 fconst_1 "
    "fconst_2 dconst_0 dconst_1 bipush:b sipush:s ldc:c ldc_w:C ldc2_w:C iload:B lload:B fload:B dload:B aload:B iload_0 "
    "iload_1 iload_2 iload_3 lload_0 lload_1 lload_2 lload_3 fload_0 fload_1 fload_2 fload_3 dload_0 dload_1 dload_2 "
    "dload_3 aload_0 aload_1 aload_2 aload_3 iaload laload faload daload aaload baload caload saload istore:B lstore:B "
    "fstore:B dstore:B astore:B istore_0 istore_1 istore_2 istore_3 lstore_0 lstore_1 lstore_2 lstore_3 fstore_0 fstore_1 "
    "fstore_2 fstore_3 dstore_0 dstore_1 dstore_2 dstore_3 astore_0 astore_1 astore_2 astore_3 iastore lastore fastore "
    "dastore aastore bastore castore sastore pop pop2 dup dup_x1 dup_x2 dup2 dup2_x1 dup2_x2 swap iadd ladd fadd dadd isub "
    "lsub fsub dsub imul lmul fmul dmul idiv ldiv fdiv ddiv irem lrem frem drem ineg lneg fneg dneg ishl lshl ishr lshr "
    "iushr lushr iand land ior lor ixor lxor iinc:i i2l i2f i2d l2i l2f l2d f2i f2l f2d d2i d2l d2f i2b i2c i2s lcmp fcmpl "
    "fcmpg dcmpl dcmpg ifeq:j ifne:j iflt:j ifge:j ifgt:j ifle:j if_icmpeq:j if_icmpne:j if_icmplt:j if_icmpge:j "
    "if_icmpgt:j if_icmple:j if_acmpeq:j if_acmpne:j goto:j jsr:j ret:B tableswitch:t lookupswitch:l ireturn lreturn "
    "freturn dreturn areturn return getstatic:C putstatic:C getfield:C putfield:C invokevirtual:C invokespecial:C "
    "invokestatic:C invokeinterface:I invokedynamic:D new:C newarray:n anewarray:C arraylength athrow checkcast:C "
    "instanceof:C monitorenter monitorexit wide:w multianewarray:m ifnull:j ifnonnull:j goto_w:J jsr_w:J")
_FORMS: Final = tuple((name, form) for name, _, form in (one.partition(":") for one in _CODES.split()))
_ARRAY_OF: Final = {4: "boolean", 5: "char", 6: "float", 7: "double", 8: "byte", 9: "short", 10: "int", 11: "long"}
_REPEATED: Final = frozenset({"LineNumberTable", "LocalVariableTable", "LocalVariableTypeTable"})  # the layout lets these repeat

UTF8, INTEGER, FLOAT, LONG, DOUBLE, CLASS, STRING, FIELD, METHOD, INTERFACE_METHOD, NAME_AND_TYPE = 1, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12
METHOD_HANDLE, METHOD_TYPE, DYNAMIC, INVOKE_DYNAMIC, MODULE, PACKAGE = 15, 16, 17, 18, 19, 20

type Constant = tuple[int, Any]


def damaged() -> Refused:
    return Refused("java_damaged")


class Bytes:
    """Numbers and parts of the file from its front to its end, never past it."""

    def __init__(self, data: bytes) -> None:
        self.data, self.at = data, 0

    def take(self, length: int) -> bytes:
        if self.at + length > len(self.data):
            raise damaged()
        self.at += length
        return self.data[self.at - length : self.at]

    def number(self, length: int, signed: bool = False) -> int:
        return int.from_bytes(self.take(length), "big", signed=signed)

    def two(self) -> int:
        return self.number(2)

    def end(self) -> None:
        if self.at != len(self.data):
            raise damaged()


class Instruction(NamedTuple):
    at: int
    name: str
    given: tuple[Any, ...]


class Range(NamedTuple):
    """From the first place to before the last one an exception of this kind ("" for every kind) goes to its handler."""

    first: int
    last: int
    handler: int
    kind: str


class Local(NamedTuple):
    slot: int
    first: int
    last: int
    name: str


@dataclass(slots=True)
class Code:
    size: int
    instructions: list[Instruction]
    ranges: list[Range]
    lines: list[tuple[int, int]]  # where the instructions of a source line begin, and the line; by place
    names: list[Local]

    def of_line(self, line: int) -> list[tuple[int, int]]:
        """The stretches of instructions that belong to this source line."""
        ends = [*(at for at, _ in self.lines[1:]), self.size]
        return [(at, end) for (at, number), end in zip(self.lines, ends, strict=False) if number == line and at < end]


@dataclass(slots=True)
class Member:
    flags: int
    name: str
    kind: str  # its type as the file writes it, for example (I)V
    attributes: dict[str, list[bytes]]
    code: Code | None = None


@dataclass(slots=True)
class ClassFile:
    version: int
    constants: list[Constant | None]
    flags: int = 0
    name: str = ""
    above: str = ""  # the class it extends
    interfaces: list[str] = field(default_factory=list)
    fields: list[Member] = field(default_factory=list)
    methods: list[Member] = field(default_factory=list)
    attributes: dict[str, list[bytes]] = field(default_factory=dict)
    linked: list[tuple[int, list[int]]] = field(default_factory=list)  # what invokedynamic calls go through

    def constant(self, number: int, *kinds: int) -> Constant:
        found = self.constants[number] if 0 < number < len(self.constants) else None
        if found is None or (kinds and found[0] not in kinds):
            raise damaged()
        return found

    def word(self, number: int) -> str:
        return str(self.constant(number, UTF8)[1])

    def class_at(self, number: int) -> str:
        return self.word(self.constant(number, CLASS)[1])

    def name_and_type(self, number: int) -> tuple[str, str]:
        name, kind = self.constant(number, NAME_AND_TYPE)[1]
        return self.word(name), self.word(kind)


def modified_utf8(raw: bytes) -> str:
    """The text of a constant: zero stands as two bytes, a character above FFFF as two halves of three bytes each."""
    if raw.isascii():
        return raw.decode("ascii")
    try:
        said = raw.replace(b"\xc0\x80", b"\0").decode("utf-8", "surrogatepass")
    except UnicodeDecodeError:
        raise damaged() from None
    return said.encode("utf-16", "surrogatepass").decode("utf-16", "replace") if any(0xD800 <= ord(one) < 0xE000 for one in said) else said


def _constants(file: Bytes) -> list[Constant | None]:
    count = file.two()
    held: list[Constant | None] = [None] * count
    number = 1
    while number < count:
        kind = file.number(1)
        value: Any
        if kind == UTF8:
            value = modified_utf8(file.take(file.two()))
        elif kind in (INTEGER, LONG):
            value = file.number(4 if kind == INTEGER else 8, signed=True)
        elif kind in (FLOAT, DOUBLE):
            value = struct.unpack(">f" if kind == FLOAT else ">d", file.take(4 if kind == FLOAT else 8))[0]
        elif kind in (CLASS, STRING, METHOD_TYPE, MODULE, PACKAGE):
            value = file.two()
        elif kind in (FIELD, METHOD, INTERFACE_METHOD, NAME_AND_TYPE, DYNAMIC, INVOKE_DYNAMIC):
            value = (file.two(), file.two())
        elif kind == METHOD_HANDLE:
            value = (file.number(1), file.two())
        else:
            raise damaged()
        held[number] = (kind, value)
        number += 2 if kind in (LONG, DOUBLE) else 1
    return held


def read(data: bytes) -> ClassFile:
    """The class of these bytes, or Refused."""
    if not data.startswith(b"\xca\xfe\xba\xbe"):
        raise Refused("not_java")
    if len(data) > CLASS_MAX_BYTES:
        raise Refused("java_too_large")
    file = Bytes(data)
    file.take(6)
    version = file.two()
    if version < 45:
        raise damaged()
    cls = ClassFile(version, _constants(file))
    cls.flags, cls.name = file.two(), cls.class_at(file.two())
    above = file.two()
    cls.above = cls.class_at(above) if above else ""
    cls.interfaces = [cls.class_at(file.two()) for _ in range(file.two())]
    cls.fields = [_member(cls, file) for _ in range(file.two())]
    cls.methods = [_member(cls, file) for _ in range(file.two())]
    cls.attributes = _attributes(cls, file)
    file.end()
    for table in map(Bytes, cls.attributes.get("BootstrapMethods", ())):
        cls.linked = [(table.two(), [table.two() for _ in range(table.two())]) for _ in range(table.two())]
    for method in cls.methods:
        for code in method.attributes.get("Code", ()):
            method.code = _code(cls, code)
    return cls


def _attributes(cls: ClassFile, file: Bytes) -> dict[str, list[bytes]]:
    held: dict[str, list[bytes]] = {}
    for _ in range(file.two()):
        name = cls.word(file.two())
        if name in held and name not in _REPEATED:
            raise damaged()
        held.setdefault(name, []).append(file.take(file.number(4)))
    return held


def _member(cls: ClassFile, file: Bytes) -> Member:
    return Member(file.two(), cls.word(file.two()), cls.word(file.two()), _attributes(cls, file))


def _code(cls: ClassFile, raw: bytes) -> Code:
    file = Bytes(raw)
    file.take(4)  # the depth of its stack and the number of its slots
    body = file.take(file.number(4))
    rows = [(file.two(), file.two(), file.two(), file.two()) for _ in range(file.two())]
    held = _attributes(cls, file)
    file.end()
    lines: list[tuple[int, int]] = []
    for table in map(Bytes, held.get("LineNumberTable", ())):
        lines += [(table.two(), table.two()) for _ in range(table.two())]
    names: list[Local] = []
    for table in map(Bytes, held.get("LocalVariableTable", ())):
        for _ in range(table.two()):
            first, length, name, _kind, slot = (table.two() for _ in range(5))
            names.append(Local(slot, first, first + length, cls.word(name)))
    return Code(len(body), instructions(body), [Range(first, last, at, cls.class_at(kind) if kind else "") for first, last, at, kind in rows],
                sorted(lines, key=lambda one: one[0]), names)


def instructions(body: bytes) -> list[Instruction]:
    code = Bytes(body)
    out: list[Instruction] = []
    while code.at < len(body):
        at, operation = code.at, code.number(1)
        if operation >= len(_FORMS):
            raise damaged()
        name, form = _FORMS[operation]
        given: tuple[Any, ...] = ()
        if form in ("b", "s"):
            given = (code.number(1 if form == "b" else 2, signed=True),)
        elif form in ("B", "c", "C"):
            given = (code.number(2 if form == "C" else 1),)
        elif form in ("j", "J"):
            given = (at + code.number(2 if form == "j" else 4, signed=True),)
        elif form == "i":
            given = (code.number(1), code.number(1, signed=True))
        elif form == "n":
            if (kind := code.number(1)) not in _ARRAY_OF:
                raise damaged()
            given = (_ARRAY_OF[kind],)
        elif form in ("I", "D"):
            given = (code.two(),)
            code.take(2)
        elif form == "m":
            given = (code.two(), code.number(1))
        elif form == "w":
            name, given = _wide(code)
        elif form:
            given = _switch(code, at, form)
        out.append(Instruction(at, name, given))
    return out


def _wide(code: Bytes) -> tuple[str, tuple[Any, ...]]:
    operation = code.number(1)
    name, form = _FORMS[operation] if operation < len(_FORMS) else ("", "")
    if form not in ("B", "i"):
        raise damaged()
    return f"{name}_w", (code.two(), code.number(2, signed=True)) if form == "i" else (code.two(),)


def _switch(code: Bytes, at: int, form: str) -> tuple[Any, ...]:
    """The cases with their places, and the place of every other value."""
    code.take(-code.at % 4)
    other = at + code.number(4, signed=True)
    low = code.number(4, signed=True) if form == "t" else 0
    count = code.number(4, signed=True) - low + 1 if form == "t" else code.number(4, signed=True)
    if count < 0 or count * (4 if form == "t" else 8) > len(code.data) - code.at:
        raise damaged()
    return [(low + number if form == "t" else code.number(4, signed=True), at + code.number(4, signed=True)) for number in range(count)], other
