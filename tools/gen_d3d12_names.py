# Generate D3D12XNames.h: each desktop interface's methods in vtable order,
# read from the Windows SDK's d3d12.h (public header).
import re, sys
hdr = sys.argv[1]
out = sys.argv[2]
s = open(hdr, encoding="latin1").read()
ifaces = ["ID3D12Device11", "ID3D12CommandQueue", "ID3D12CommandAllocator", "ID3D12DescriptorHeap",
          "ID3D12GraphicsCommandList7", "ID3D12Fence1", "ID3D12Resource2", "ID3D12Heap1",
          "ID3D12PipelineState", "ID3D12RootSignature", "ID3D12QueryHeap", "ID3D12CommandSignature"]
lines = ["// Generated from the Windows SDK's d3d12.h: each interface's methods in",
         "// vtable order. Struct-returning methods appear once (the header lists",
         "// them twice, once per calling convention).", "#pragma once", "", "namespace HLE {", "namespace D3D12 {"]
for name in ifaces:
    m = re.search(r"typedef struct " + name + r"Vtbl\s*\{(.*?)\}\s*" + name + "Vtbl;", s, re.S)
    body = m.group(1)
    # drop the second spelling of struct-returning methods (#else branch)
    body = re.sub(r"#else(.*?)#endif", "", body, flags=re.S)
    slots = re.findall(r"\(\s*STDMETHODCALLTYPE \*(\w+)\s*\)", body)
    lines.append("static const char *const %sNames[] = {" % name[1:])
    for i in range(0, len(slots), 4):
        lines.append("    " + " ".join('"%s",' % n for n in slots[i:i + 4]))
    lines.append("};  // %d slots" % len(slots))
lines.append("}")
lines.append("}")
open(out, "w").write("\n".join(lines) + "\n")
print("ok")
