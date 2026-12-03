"""wtrace: look inside a PE executable while tracing a stop (DirectStorage lab 08).

    python wtrace.py <exe> func    <rva>            the function holding <rva>, disassembled
    python wtrace.py <exe> dis     <rva> <end>      disassemble a range
    python wtrace.py <exe> tree    <rva> [depth]    imports reachable by direct calls from <rva>'s function
    python wtrace.py <exe> imports [hle-src]        every import: ours (in hle-src's tables), host, or stub
    python wtrace.py <exe> bytes   <rva> [n]        raw bytes at <rva>, with a guess at a string or GUID

All addresses are RVAs (offsets from the image base), as Wolfhound's crash
report prints them: "title+0x2237178" is RVA 2237178. Needs `pip install capstone`.

Do not name this file dis.py: Python's own `dis` module would be shadowed.
Write what you find in words; never copy the title's bytes or strings into a repository.
"""
import bisect, collections, ctypes, glob, re, struct, sys, uuid

from capstone import CS_ARCH_X86, CS_MODE_64, Cs


class Image:
    def __init__(self, path):
        self.data = data = open(path, "rb").read()
        pe = struct.unpack_from("<I", data, 0x3C)[0]
        nsec, = struct.unpack_from("<H", data, pe + 6)
        optsz, = struct.unpack_from("<H", data, pe + 20)
        self.opt = opt = pe + 24
        self.sections = []
        for i in range(nsec):
            s = pe + 24 + optsz + i * 40
            vsz, va, rsz, raw = struct.unpack_from("<IIII", data, s + 8)
            self.sections.append((va, max(vsz, rsz), raw))
        self.imports = self._imports()
        # .pdata: one entry per function with unwind data, sorted by start
        exc_rva, exc_size = self._dir(3)
        o = self.off(exc_rva)
        self.funcs = [struct.unpack_from("<III", data, o + i * 12)[:2] for i in range(exc_size // 12)]
        self.starts = [f[0] for f in self.funcs]
        self.md = Cs(CS_ARCH_X86, CS_MODE_64)

    def _dir(self, index):
        return struct.unpack_from("<II", self.data, self.opt + 112 + index * 8)

    def off(self, rva):
        """File offset of an RVA, or None."""
        for va, size, raw in self.sections:
            if va <= rva < va + size:
                return raw + rva - va
        return None

    def cstr(self, rva, limit=256):
        o = self.off(rva)
        return self.data[o:o + limit].split(b"\0")[0].decode(errors="replace")   # slice first: never copy the file

    def _imports(self):
        """IAT slot RVA -> "dll!function"."""
        out = {}
        rva, _ = self._dir(1)
        d = self.off(rva)
        while True:
            lookup, _, _, name, iat = struct.unpack_from("<IIIII", self.data, d)
            if name == 0:
                return out
            dll = self.cstr(name)
            t = self.off(lookup or iat)
            k = 0
            while True:
                e, = struct.unpack_from("<Q", self.data, t + k * 8)
                if e == 0:
                    break
                fn = "#%d" % (e & 0xFFFF) if e >> 63 else self.cstr((e & 0x7FFFFFFF) + 2)
                out[iat + k * 8] = dll + "!" + fn
                k += 1
            d += 20

    def function(self, rva):
        """(start, end) of the function holding rva, from .pdata. Leaf functions
        have no entry; then this is the nearest function before, so check that
        rva < end."""
        i = bisect.bisect_right(self.starts, rva) - 1
        return self.funcs[i]

    def guess(self, rva):
        o = self.off(rva)
        if o is None:
            return ""
        b = self.data[o:o + 64]
        s = b.split(b"\0")[0]
        if len(s) >= 4 and all(32 <= c < 127 for c in s):
            return " (text, %d chars)" % len(s)
        return ""

    def disassemble(self, start, end):
        o = self.off(start)
        for ins in self.md.disasm(self.data[o:o + (end - start)], start):
            note = ""
            m = re.search(r"\[rip ([+-]) (0x[0-9a-f]+|\d+)\]", ins.op_str)
            if m:
                target = ins.address + ins.size + int(m.group(2), 0) * (1 if m.group(1) == "+" else -1)
                note = "  ; " + self.imports[target] if target in self.imports else "  ; rva %x%s" % (target, self.guess(target))
            yield ins, note

    def callees(self, rva):
        start, end = self.function(rva)
        for ins, note in self.disassemble(start, end):
            if ins.mnemonic not in ("call", "jmp"):
                continue
            if ins.op_str.startswith("0x"):
                target = int(ins.op_str, 16)
                if not (ins.mnemonic == "jmp" and start <= target < end):
                    yield "f", target
            elif "!" in note:
                yield "i", note[4:]


def cmd_func(img, rva):
    start, end = img.function(rva)
    if not start <= rva < end:
        print("; no .pdata entry holds %x (a leaf function?); try: dis %x %x" % (rva, rva, rva + 0x40))
        return
    print("; function %x-%x" % (start, end))
    cmd_dis(img, start, end)


def cmd_dis(img, start, end):
    for ins, note in img.disassemble(start, end):
        print("%8x: %-8s %s%s" % (ins.address, ins.mnemonic, ins.op_str, note))


def cmd_tree(img, rva, depth=4):
    seen = {}
    found = collections.defaultdict(list)

    def walk(f, d, path):
        if seen.get(f, 99) <= d:
            return
        seen[f] = d
        for kind, t in img.callees(f):
            if kind == "i":
                found[t].append(" > ".join("%x" % p for p in path + [f]))
            elif d + 1 < depth:
                walk(t, d + 1, path + [f])

    walk(rva, 0, [])
    for name in sorted(found, key=lambda n: -len(found[n])):
        print("%3d  %s   first via %s" % (len(found[name]), name, found[name][0]))


def cmd_imports(img, hle_src=None):
    ours = set()
    if hle_src:
        for f in glob.glob(hle_src + r"\*.cpp"):
            s = open(f, encoding="utf-8", errors="ignore").read()
            for dll, fn in re.findall(r'"([^"]+\.dll)"\s*,\s*"([^"]+)"', s):
                ours.add((dll.lower(), fn))
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.LoadLibraryExA.restype = ctypes.c_void_p
    k32.LoadLibraryExA.argtypes = [ctypes.c_char_p, ctypes.c_void_p, ctypes.c_uint32]
    k32.GetProcAddress.restype = ctypes.c_void_p
    k32.GetProcAddress.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
    modules, count, stubs = {}, collections.defaultdict(collections.Counter), collections.defaultdict(list)
    for full in img.imports.values():
        dll, fn = full.split("!", 1)
        if (dll.lower(), fn) in ours:
            count[dll]["ours"] += 1
            continue
        if dll not in modules:   # load without running its code
            modules[dll] = k32.LoadLibraryExA(dll.encode(), None, 0x1)
        m = modules[dll]
        if m and not fn.startswith("#") and k32.GetProcAddress(m, fn.encode()):
            count[dll]["host"] += 1
        else:
            count[dll]["stub"] += 1
            stubs[dll].append(fn)
    total = collections.Counter()
    for dll in sorted(count, key=lambda d: (-count[d]["stub"], -count[d]["ours"], d)):
        c = count[dll]
        total.update(c)
        if c["stub"] or c["ours"]:
            print("%-44s ours %4d  host %4d  stub %4d" % (dll, c["ours"], c["host"], c["stub"]))
    print("total: ours %d, host %d, stub %d" % (total["ours"], total["host"], total["stub"]))


def cmd_bytes(img, rva, n=32):
    o = img.off(rva)
    b = img.data[o:o + n]
    print(b.hex(" "))
    if n >= 16:
        print("as a GUID:", uuid.UUID(bytes_le=b[:16]))


if __name__ == "__main__":
    if len(sys.argv) < 3:
        sys.exit(__doc__)
    img = Image(sys.argv[1])
    cmd, args = sys.argv[2], sys.argv[3:]
    hexes = [int(a, 16) for a in args if re.fullmatch(r"(0x)?[0-9a-fA-F]+", a)]
    if cmd == "func":
        cmd_func(img, hexes[0])
    elif cmd == "dis":
        cmd_dis(img, hexes[0], hexes[1])
    elif cmd == "tree":
        cmd_tree(img, hexes[0], int(args[1]) if len(args) > 1 else 4)
    elif cmd == "imports":
        cmd_imports(img, args[0] if args else None)
    elif cmd == "bytes":
        cmd_bytes(img, hexes[0], int(args[1]) if len(args) > 1 else 32)
    else:
        sys.exit(__doc__)
