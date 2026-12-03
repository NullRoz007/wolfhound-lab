# Lab 06: exceptions, traps and block flags

**Goal:**
- a **vectored exception handler** that turns deliberate access violations into events the memory system handles;
- regions that have been quiet for a while get **trapped** read-only, so they stop being scanned;
- **one protection per block, computed from its flags.** Later labs add more reasons to protect memory, and they can never undo each other.

**Time:** one and a half days. Parts 0–2 are the foundation for labs 10–12; don't skim them.

**You'll touch:** `Memory.h`, `Memory.cpp`, `Xmem.cpp`, `Wolfhound.cpp`, `MemoryTests.cpp`.

**Before you start:** lab 05 is done. Revisit lab 01's Part 4 (protection is per page, all or nothing, committed pages only) and Part 5 (a fault costs about a microsecond).

---

## Part 0: What happens when an access faults

You've already caught access violations with `__try`/`__except` (lab 01) and you have a crash reporter. Now you need the whole picture, because you're about to cause faults **on purpose** and recover from them.

### The path of a fault

```
1. The CPU executes  mov [rax], ecx   on a read-only page.
2. The CPU stops before the write happens and enters the kernel (a page fault).
3. Windows sees: the page is there, but writing isn't allowed. It builds an
   EXCEPTION_RECORD (what happened) and a CONTEXT (every register of the
   thread at that instruction), and sends them back to user mode, to the
   faulting thread.
4. In user mode, ntdll's dispatcher offers the exception, in order, to:
     a. vectored exception handlers (VEH), newest-first ones first;
     b. structured handlers (__try/__except) on the thread's stack, innermost first;
     c. the unhandled-exception filter (crash dialog, debugger).
   Each says "handled, continue" or "not mine, keep looking".
5. "Handled, continue" means: load the CONTEXT back into the CPU and run the
   faulting instruction AGAIN.
```

Step 5 is the key to everything in this lab. A handler can **fix the cause**, by changing the page's protection, and say "continue". The instruction runs again, this time succeeds, and the program never knows anything happened. That's how Windows itself implements stack growth, guard pages and copy-on-write.

### What a handler receives

```cpp
LONG CALLBACK Handler(EXCEPTION_POINTERS *e);

e->ExceptionRecord->ExceptionCode            // EXCEPTION_ACCESS_VIOLATION (0xC0000005), and others
e->ExceptionRecord->ExceptionInformation[0]  // for an access violation: 0 read, 1 write, 8 execute (DEP)
e->ExceptionRecord->ExceptionInformation[1]  // the address that was accessed
e->ContextRecord                              // the registers (we won't change them)
```

It returns:
- `EXCEPTION_CONTINUE_EXECUTION`: "fixed, run the instruction again";
- `EXCEPTION_CONTINUE_SEARCH`: "not mine", and the next handler gets it.

### Why vectored, not `__try`?

A `__try` block only catches faults inside code it wraps. Our faults happen **in the title's code**, on any of its threads, anywhere. A VEH is process-wide: it sees every exception on every thread, before any `__try`. That's what we need.

### Order of handlers

`AddVectoredExceptionHandler(1, f)` puts `f` **first** in line; `0` puts it last. Your crash reporter is installed with `1`. If the trap handler is also installed with `1` **after** the crash reporter, it runs before it. That's what we want: the crash reporter should only see faults the memory system doesn't claim.

> **Exercise 0.1:** a handler returns `EXCEPTION_CONTINUE_EXECUTION` without changing the protection. What happens next? How would that look from outside the process?

---

## Part 1: The smallest useful handler

Before building the real one, prove the mechanism in a test:

```cpp
static uint8_t *g_page;   // the page the handler is allowed to fix

static LONG CALLBACK FixOnWrite(EXCEPTION_POINTERS *e) {
  auto *x = e->ExceptionRecord;
  if (x->ExceptionCode != EXCEPTION_ACCESS_VIOLATION || x->ExceptionInformation[0] != 1)
    return EXCEPTION_CONTINUE_SEARCH;   // not a write fault: not ours
  auto *at = (uint8_t *)x->ExceptionInformation[1];
  if (at < g_page || at >= g_page + 4096) return EXCEPTION_CONTINUE_SEARCH;   // not our page
  DWORD old;
  VirtualProtect(g_page, 4096, PAGE_READWRITE, &old);   // fix the cause...
  return EXCEPTION_CONTINUE_EXECUTION;                 // ...and run the write again
}

TEST_CLASS(Lab06Traps) {
 public:
  TEST_METHOD(AHandlerCanFixAFaultAndContinue) {
    g_page = (uint8_t *)VirtualAlloc(nullptr, 4096, MEM_RESERVE | MEM_COMMIT, PAGE_READONLY);
    void *h = AddVectoredExceptionHandler(1, FixOnWrite);
    g_page[100] = 7;   // faults once; the handler fixes it; the write happens
    RemoveVectoredExceptionHandler(h);
    Assert::AreEqual(7, int(g_page[100]));
  }
};
```

Set a breakpoint in `FixOnWrite` and run the test under the debugger. You'll see the handler called on the test's own thread, *inside* the line `g_page[100] = 7`, and the line completing after it returns.

(The debugger may stop on the access violation first, as a "first-chance exception". Press Continue, or untick "Break when thrown" for Access Violation in **Exception Settings**.)

---

## Part 2: The rules for code that runs inside a fault

A trap handler runs **in the middle of someone else's instruction**, on whatever thread faulted. That thread might hold any lock: one of yours, the CRT heap's, the loader's. Four rules follow; break one and you get hangs that only happen sometimes.

1. **Never fault inside the handler on memory the handler manages.** If the handler touches a trapped page, it faults again, enters itself, and takes the same lock: deadlock (SRW locks aren't re-entrant, lab 04). The same goes for anything we call *while holding a region's lock*: it must never touch that region's trapped memory. Lab 09 meets this rule head-on.
2. **Keep it short and allocate little.** The faulting thread might have been inside `malloc`, holding the heap lock. An allocation in the handler can then deadlock, or at least stall. Our handler does a few lookups and one `VirtualProtect`. Lab 10's copy-down does more, and it's written with this rule in mind.
3. **Only claim what's yours.** Check the code, the access kind and that the address is in one of our regions. Everything else returns `CONTINUE_SEARCH`, so real crashes still reach the crash reporter with the right address.
4. **After "fixing", check that it's really fixed.** If the access still isn't allowed (the title wrote to a reserved, uncommitted page: a genuine bug), returning `CONTINUE_EXECUTION` would fault again forever. Pass it on instead.

One more fact, which bites in lab 10: **the kernel doesn't raise exceptions into user mode for its own accesses.** When `ReadFile` writes into a buffer that's read-only, the kernel's write fails and `ReadFile` returns `FALSE` with `ERROR_NOACCESS`. Our handler never sees it. Lab 10 prepares such buffers before handing them to Windows.

---

## Part 3: Block flags and one protection per block

By the end of the series, a block can be protected for several reasons at once:

| Flag | Set in lab | Means | Protection it needs |
|---|---|---|---|
| `B_DIRTY` | 08 | Upload this block whatever write watch says | — |
| `B_GPU` | 10 | The GPU wrote it; title RAM is stale | **no access** |
| `B_READS` | 10 | The CPU has read GPU results here before | — |
| `B_PROBE` | 12 | Learning: no access until first touched | **no access** |
| `B_RO` | 11 | A page-pool block the mirror matches | **read-only** |
| `B_VIEW` | 11 | A page-pool block with pages mapped | — |
| *(region)* `trapped` | 06 | The whole region is quiet | **read-only** |

The trap is this: if each feature calls `VirtualProtect` on its own, they overwrite each other. Un-trapping a region by setting it all read/write would silently drop the no-access protection lab 10 put on GPU-written blocks, and the CPU would read stale data without anyone noticing.

So there's **one** function that decides a block's protection, from **all** its flags, and every feature calls it after changing flags:

```cpp
// Memory.h
enum : uint8_t {
  B_DIRTY = 1, B_GPU = 2, B_READS = 4, B_PROBE = 8, B_RO = 16, B_VIEW = 32,
};

// in struct Region, with the others:
  bool trapped = false;   // read-only until the next CPU write
  uint32_t clean = 0;     // submissions in a row with nothing written
  uint32_t passes = 0;    // submissions that looked at it

// The protection each block wants, applied to [first, last], committed
// pages only. Region locked by the caller.
void Apply(Region &r, uint32_t first, uint32_t last);
```

```cpp
// Memory.cpp
static DWORD Want(const Region &r, uint8_t b) {
  if (b & (B_GPU | B_PROBE)) return PAGE_NOACCESS;   // the strongest reason wins
  if ((b & B_RO) || r.trapped) return PAGE_READONLY;
  return PAGE_READWRITE;
}
```

Read `Want` as a priority list. "No access" beats "read-only" beats "read/write". A block the GPU wrote stays no-access even in a trapped region; un-trapping the region turns read-only blocks back to read/write, but leaves no-access blocks alone, because their flag still says so.

### Applying it: committed pages only, in runs

```cpp
// VirtualProtect fails on a range with uncommitted pages in it, and changes
// nothing (lab 01, Part 4). So: walk the range with VirtualQuery and protect
// only the committed runs, and only where they differ.
static void ProtectCommitted(uint8_t *a, size_t n, DWORD protect) {
  uint8_t *end = a + n;
  while (a < end) {
    MEMORY_BASIC_INFORMATION mi;
    VirtualQuery(a, &mi, sizeof(mi));
    uint8_t *runEnd = std::min(end, (uint8_t *)mi.BaseAddress + mi.RegionSize);
    DWORD old;
    if (mi.State == MEM_COMMIT && mi.Protect != protect) VirtualProtect(a, runEnd - a, protect, &old);
    a = runEnd;
  }
}

void Apply(Region &r, uint32_t first, uint32_t last) {
  for (uint32_t b = first; b <= last;) {
    DWORD want = Want(r, r.block[b]);
    uint32_t e = b;   // extend the run while the next block wants the same
    while (e + 1 <= last && Want(r, r.block[e + 1]) == want) e++;
    size_t from = size_t(b) * BLOCK, to = std::min(r.size, size_t(e + 1) * BLOCK);
    ProtectCommitted(r.base + from, to - from, want);
    b = e + 1;
  }
}
```

Why each part:
- **Runs of equal protection:** one `VirtualProtect` per run, not per block. Lab 01 measured why: one big call is far cheaper per page than many small ones.
- **`VirtualQuery` splits the run** into committed and reserved pieces, and into separate views (lab 03: a `VirtualQuery` run never crosses an allocation, and every view is one). Without it, the first hole would make the whole `VirtualProtect` fail silently. It's an easy bug to write and a hard one to see.
- **`mi.Protect != protect`** skips pages already right. Most `Apply` calls change one block among many that are already correct.
- **`std::min(r.size, …)`** handles a last block shorter than 64 KiB.

> **Exercise 3.1:** a region has blocks `[RW, RW, B_GPU, RW]` and is trapped. What does `Apply(r, 0, 3)` do: how many `VirtualProtect` calls, with what protections?

---

## Part 4: Traps for quiet regions

Lab 05 showed the cost of scanning a region nobody writes: about 1.4 ms per GiB, per submission. Many regions are written once (a level's static geometry) and then only read. So:
- **after a region has been clean for 64 submissions in a row**, protect it read-only and stop scanning it;
- **the first write** faults once (~2 µs), and the handler un-traps the region, which goes back to being scanned.

```cpp
// Memory.h
constexpr uint32_t kTrapAfter = 64;
// After a submission looked at `r`: count clean passes, trap after kTrapAfter.
void Passed(Region &r, bool anyWritten);
```

```cpp
// Memory.cpp
void Passed(Region &r, bool anyWritten) {
  r.passes++;
  if (!r.watched) return;   // page-pool regions are tracked per block (lab 11)
  if (anyWritten) {
    r.clean = 0;
  } else if (!r.trapped && ++r.clean >= kTrapAfter) {
    r.trapped = true;
    Apply(r, 0, r.Blocks() - 1);
    stats.trapped++;
  }
}

// DirtyBlocks gains one line at the top: a trapped region has, by
// construction, not been written since it was trapped.
  if (!r.watched || r.trapped) return;
```

### Why is skipping a trapped region safe?

Because a write to it **can't happen silently**:
1. The region is read-only, so a write faults *before* it happens.
2. The handler sets `trapped = false` and makes the region writable (through `Apply`).
3. The write runs again and happens. The page was writable at that point, so **write watch records it**.
4. The next scan, now not skipped, finds that page.

No write is ever lost, and the cost is one fault per *quiet period*, not per write.

### Why 64?

It's a balance. Too small, and a region written every few frames traps and un-traps constantly: each cycle costs a full-region `VirtualProtect` and a fault. Too large, and you scan quiet regions for longer before saving anything. At 60 submissions a second, 64 is about a second of quiet. The `trapped` and `untrapped` counters tell you if it's wrong: un-traps every frame mean too low.

---

## Part 5: The handler

```cpp
// Memory.h
void InstallTraps();   // after the crash reporter, so it runs first

// Memory.cpp
// What one touch of block `b` needs. Region locked by the caller.
// Later labs add the B_GPU, B_PROBE and B_RO cases above the last one.
static void TouchBlock(Region &r, uint32_t b, bool write) {
  if (write && r.trapped) {
    r.trapped = false;
    r.clean = 0;
    stats.untrapped++;
    Apply(r, 0, r.Blocks() - 1);
    return;
  }
  Apply(r, b, b);
}

static LONG CALLBACK OnFault(EXCEPTION_POINTERS *e) {
  EXCEPTION_RECORD *x = e->ExceptionRecord;
  // Rule 3: only access violations, and not execution (DEP) faults.
  if (x->ExceptionCode != EXCEPTION_ACCESS_VIOLATION || x->ExceptionInformation[0] == 8)
    return EXCEPTION_CONTINUE_SEARCH;
  bool write = x->ExceptionInformation[0] == 1;
  void *a = (void *)x->ExceptionInformation[1];
  Region *r = Find(a);
  if (!r) return EXCEPTION_CONTINUE_SEARCH;   // not in our memory
  AcquireSRWLockExclusive(&r->lock);
  TouchBlock(*r, r->BlockOf(a), write);
  ReleaseSRWLockExclusive(&r->lock);
  // Rule 4: is the access allowed now? If not (an uncommitted page, say),
  // it was never ours to fix: pass it on.
  MEMORY_BASIC_INFORMATION mi;
  VirtualQuery(a, &mi, sizeof(mi));
  bool allowed = mi.State == MEM_COMMIT && (mi.Protect == PAGE_READWRITE || (!write && mi.Protect == PAGE_READONLY));
  return allowed ? EXCEPTION_CONTINUE_EXECUTION : EXCEPTION_CONTINUE_SEARCH;
}

void InstallTraps() { AddVectoredExceptionHandler(1, OnFault); }
```

Install it in `main`, right after the crash reporter:

```cpp
  CrashReporter::InstallCrashReporter(peMapper.mappedBase, peMapper.mappedSize);
  Memory::InstallTraps();   // added after, with "first": runs before the crash reporter
```

### Walking through it

- **Two threads fault on the same trapped region at once.** Both `Find` it. One takes the lock, un-traps and releases. The second takes the lock, finds `trapped` already false, and calls `Apply(r, b, b)`, which changes nothing. `VirtualQuery` says read/write, so it continues too. Both writes happen. That's why `TouchBlock` ends with `Apply` rather than doing nothing: it makes the handler correct to call *again* for the same cause.
- **The title writes to a reserved page in a region** (its own bug). `TouchBlock` changes nothing useful, `VirtualQuery` says `MEM_RESERVE`, and the handler returns `CONTINUE_SEARCH`. The crash reporter prints the real crash, as before.
- **Locking:** the region's lock is held while flags and protection change, so a submission scanning this region on another thread (lab 09) sees either "trapped" or "not trapped", never half of each.

### Commits inside a region

One gap remains. The title can reserve a region, then **commit** parts of it later through `XMemVirtualAlloc` with an address. Freshly committed pages get the protection the title asked for (read/write), even if the region is trapped and they should be read-only. Writes to them would then go unseen, because the region isn't scanned while trapped. Re-apply after every commit inside a region:

```cpp
// XMemVirtualAlloc, before the address-requirements code:
  if (address)
    if (Memory::Region *r = Memory::Find(address)) {
      void *at = VirtualAlloc2(GetCurrentProcess(), address, size, kind, host, nullptr, 0);
      if (at && (kind & MEM_COMMIT)) {
        AcquireSRWLockExclusive(&r->lock);
        Memory::Apply(*r, r->BlockOf(at), r->BlockOf((uint8_t *)at + size - 1));
        ReleaseSRWLockExclusive(&r->lock);
      }
      return at;
    }
```

---

## Part 6: Prove it

```cpp
static void InstallOnce() {
  static bool done = (Memory::InstallTraps(), true);
  (void)done;
}

static Memory::Region *Watched(size_t size) {
  void *p = VirtualAlloc(nullptr, size, MEM_RESERVE | MEM_COMMIT | MEM_WRITE_WATCH, PAGE_READWRITE);
  return Memory::Add(p, size, Memory::Kind::Shared, true);
}

// One "submission" that looks at `r`, as lab 09's Execute will.
static std::vector<uint32_t> Pass(Memory::Region *r) {
  std::vector<uint32_t> blocks;
  AcquireSRWLockExclusive(&r->lock);
  Memory::DirtyBlocks(*r, blocks);
  Memory::Passed(*r, !blocks.empty());
  ReleaseSRWLockExclusive(&r->lock);
  return blocks;
}

  TEST_METHOD(QuietRegionsAreTrappedAndWakeOnWrite) {
    InstallOnce();
    Memory::Region *r = Watched(1 << 20);
    r->base[0] = 1;
    Pass(r);                                     // dirty: not quiet
    for (uint32_t i = 0; i < Memory::kTrapAfter; i++) Pass(r);
    Assert::IsTrue(r->trapped);
    uint64_t calls = Memory::stats.watchCalls;
    Pass(r);
    Assert::AreEqual(calls, uint64_t(Memory::stats.watchCalls), L"a trapped region isn't scanned");
    r->base[5 * Memory::BLOCK] = 2;              // one fault, handled
    Assert::IsFalse(r->trapped);
    auto blocks = Pass(r);
    Assert::AreEqual(size_t(1), blocks.size(), L"the write that woke it was recorded");
    Assert::AreEqual(5u, blocks[0]);
  }

  TEST_METHOD(ApplySkipsHolesAndKeepsStrongerFlags) {
    InstallOnce();
    auto *p = (uint8_t *)VirtualAlloc(nullptr, 1 << 20, MEM_RESERVE | MEM_WRITE_WATCH, PAGE_READWRITE);
    VirtualAlloc(p + 3 * Memory::BLOCK, 2 * Memory::BLOCK, MEM_COMMIT, PAGE_READWRITE);   // blocks 3-4 only
    Memory::Region *r = Memory::Add(p, 1 << 20, Memory::Kind::Shared, true);
    AcquireSRWLockExclusive(&r->lock);
    r->block[4] |= Memory::B_GPU;   // pretend: lab 10's no-access
    r->trapped = true;
    Memory::Apply(*r, 0, r->Blocks() - 1);
    ReleaseSRWLockExclusive(&r->lock);
    MEMORY_BASIC_INFORMATION mi;
    VirtualQuery(p + 3 * Memory::BLOCK, &mi, sizeof(mi));
    Assert::AreEqual(DWORD(PAGE_READONLY), mi.Protect, L"the hole didn't stop the trap");
    VirtualQuery(p + 4 * Memory::BLOCK, &mi, sizeof(mi));
    Assert::AreEqual(DWORD(PAGE_NOACCESS), mi.Protect, L"the stronger flag won");
    r->block[4] = 0;   // tidy up for the next step
    p[3 * Memory::BLOCK] = 1;   // un-traps
    VirtualQuery(p + 4 * Memory::BLOCK, &mi, sizeof(mi));
    Assert::AreEqual(DWORD(PAGE_READWRITE), mi.Protect);
  }

  TEST_METHOD(RealCrashesStillReachTheNextHandler) {
    InstallOnce();
    auto *p = (uint8_t *)VirtualAlloc(nullptr, 1 << 20, MEM_RESERVE | MEM_WRITE_WATCH, PAGE_READWRITE);
    Memory::Add(p, 1 << 20, Memory::Kind::Shared, true);
    Assert::IsTrue(Faults(p + 100, true), L"uncommitted: not ours to fix");
  }
```

`RealCrashesStillReachTheNextHandler` is the safety net. If the handler ever claimed a fault it can't fix, this test hangs instead of failing, because the write faults forever. If you see a hang, check rule 4 first.

---

## Done when

- [ ] `B_*` flags, `Want`, `ProtectCommitted` and `Apply` exist, and nothing else in the codebase calls `VirtualProtect` on region memory;
- [ ] `Passed` traps quiet regions; `DirtyBlocks` skips trapped ones;
- [ ] `OnFault` is installed after the crash reporter, and handles only what it can fix;
- [ ] commits inside a region re-apply protection;
- [ ] `Lab06Traps` passes;
- [ ] you can explain, in your own words, why no write is lost while a region is trapped.

---

## Answers

<details>
<summary>Exercise 0.1</summary>

The instruction runs again, faults again, the handler returns "continue" again, and so on forever. The thread is stuck at 100% of one core and never returns. From outside, the process hangs with one busy thread. That's why rule 4 checks the result before claiming the fault.
</details>

<details>
<summary>Exercise 3.1</summary>

`Want` gives `[RO, RO, NOACCESS, RO]`: trapped makes the read/write blocks read-only, and `B_GPU` wins over the trap. The runs are blocks 0–1 (RO), block 2 (NOACCESS) and block 3 (RO), so three `VirtualProtect` calls, fewer if some were already right (`mi.Protect != protect`). Note that blocks 0–1 and 3 can't be merged into one call: block 2 sits between them with a different protection.
</details>
