"""Java class files and jars put together byte by byte, after The Java Virtual Machine Specification, chapter 4. No compiler
made them and no foreign class is among them."""

from __future__ import annotations

import io
import struct
import zipfile
from collections.abc import Mapping, Sequence


def two(*numbers: int) -> bytes:
    return b"".join(struct.pack(">H", number & 0xFFFF) for number in numbers)


class JavaClass:
    def __init__(self, name: str, *, above: str = "java/lang/Object", version: int = 52, source: str = "") -> None:
        self.pool: list[bytes] = []
        self.numbers: dict[bytes, int] = {}
        self.next = 1
        self.version, self.fields, self.methods, self.attributes = version, [], [], []
        self.this, self.above = self.cls(name), self.cls(above)
        if source:
            self.attributes.append(self.attribute("SourceFile", two(self.word(source))))

    def add(self, entry: bytes) -> int:
        if entry not in self.numbers:
            self.pool.append(entry)
            self.numbers[entry] = self.next
            self.next += 2 if entry[0] in (5, 6) else 1  # a long and a double take two numbers
        return self.numbers[entry]

    def word(self, said: str | bytes) -> int:
        raw = said if isinstance(said, bytes) else said.encode()
        return self.add(b"\x01" + two(len(raw)) + raw)

    def cls(self, name: str) -> int:
        return self.add(b"\x07" + two(self.word(name)))

    def text(self, said: str | bytes) -> int:
        return self.add(b"\x08" + two(self.word(said)))

    def member(self, owner: str, name: str, kind: str, tag: int = 10) -> int:
        """9 a field, 10 a method, 11 a method of an interface."""
        named = self.add(b"\x0c" + two(self.word(name), self.word(kind)))
        return self.add(bytes([tag]) + two(self.cls(owner), named))

    def attribute(self, name: str, body: bytes) -> bytes:
        return two(self.word(name)) + struct.pack(">I", len(body)) + body

    def field(self, name: str, kind: str, *, flags: int = 2, value: int = 0) -> None:
        held = [self.attribute("ConstantValue", two(value))] if value else []
        self.fields.append(two(flags, self.word(name), self.word(kind), len(held)) + b"".join(held))

    def method(self, name: str, kind: str, code: bytes | None, *, flags: int = 1, lines: Sequence[tuple[int, int]] = (),
               names: Sequence[tuple[int, int, int, str, str]] = (), ranges: Sequence[tuple[int, int, int, int]] = ()) -> None:
        """Lines: (where it begins, the line). Names: (slot, from, length, name, type). Each line gets a table of its own,
        which the layout allows."""
        held = []
        if code is not None:
            tables = [self.attribute("LineNumberTable", two(1, at, line)) for at, line in lines]
            if names:
                rows = b"".join(two(first, length, self.word(what), self.word(of), slot) for slot, first, length, what, of in names)
                tables.append(self.attribute("LocalVariableTable", two(len(names)) + rows))
            handlers = two(len(ranges)) + b"".join(two(*one) for one in ranges)
            held.append(self.attribute("Code", two(9, 9) + struct.pack(">I", len(code)) + code + handlers + two(len(tables)) + b"".join(tables)))
        self.methods.append(two(flags, self.word(name), self.word(kind), len(held)) + b"".join(held))

    def data(self) -> bytes:
        return (b"\xca\xfe\xba\xbe" + two(0, self.version, self.next) + b"".join(self.pool) + two(0x21, self.this, self.above, 0)
                + b"".join(two(len(part)) + b"".join(part) for part in (self.fields, self.methods, self.attributes)))


RUN = "com/example/pay/PayRun"


def failing_class(*, lines: bool = True) -> bytes:
    """PayRun, whose method post(int) fails at line 212, where it calls Map.get."""
    one = JavaClass(RUN, source="PayRun.java" if lines else "")
    one.field("LIMIT", "I", flags=0x1A, value=one.add(b"\x03" + struct.pack(">i", 1000)))
    one.field("rates", "Ljava/util/Map;")
    rates, get = one.member(RUN, "rates", "Ljava/util/Map;", 9), one.member("java/util/Map", "get", "(Ljava/lang/Object;)Ljava/lang/Object;", 11)
    code = (b"\x1b\x3d"  # 0 iload_1, 1 istore_2
            + b"\x2a\xb4" + two(rates) + b"\x12" + bytes([one.text("EUR")]) + b"\xb9" + two(get) + b"\x02\x00\x57"  # 2, 3, 6, 8, 13 pop
            + b"\xb1\x4e\xb1")  # 14 return, 15 astore_3, 16 return
    one.method("post", "(I)V", code, lines=[(0, 210), (2, 212), (14, 213)] if lines else (),
               names=[(0, 0, 17, "this", f"L{RUN};"), (1, 0, 17, "amount", "I"), (2, 2, 15, "left", "I")] if lines else (),
               ranges=[(2, 14, 15, one.cls("java/lang/ClassCastException")), (0, 14, 15, 0)])
    pick = b"\x1b\xaa\0\0" + struct.pack(">iiiiii", 29, 1, 3, 27, 27, 29) + b"\x04\xac\x03\xac"  # 0 iload_1, 1 tableswitch, 28 and 30
    one.method("pick", "(I)I", pick, lines=[(0, 300)] if lines else ())
    one.method("pick", "(Ljava/lang/String;J)I", b"\x03\xac", flags=9, lines=[(0, 305)] if lines else ())
    one.method("beep", "()V", None, flags=0x101)
    return one.data()


def jar(entries: Mapping[str, bytes], manifest: str = "") -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as held:
        for name, data in ({"META-INF/MANIFEST.MF": manifest.encode()} if manifest else {}).items() | entries.items():
            held.writestr(zipfile.ZipInfo(name), data, zipfile.ZIP_DEFLATED)
    return out.getvalue()
