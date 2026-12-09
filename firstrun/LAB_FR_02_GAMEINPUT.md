# Lab FR-02: GameInput

**Goal:** the title reads a gamepad. It imports GameInput by ordinal, which the loader couldn't give it; then it reads devices and their readings through the console's GameInput objects. You give it one gamepad, always connected, fed by an XInput controller, the keyboard, or a timed script of presses.

**Time:** 1 day.

**You'll touch:** `src/PE/PEMapper.cpp`, `src/HLE/Input.cpp` (new), `src/HLE/Hle.cpp`, `Wolfhound.vcxproj`, `WolfhoundTests/FirstRunTests.cpp`.

**Before you start:** lab 01.

---

## Part 0: An import with no name

With lab 01 the start-up screen offers "PLAYER", and the A button does nothing. Search the log for the input library:

```
[missing] GameInput.dll!#1 called
```

The title imports `GameInput.dll` by **ordinal**: entry 1, `GameInputCreate`, with no name in the import table. The loader asked `HleFind` for the import's name, and an ordinal import has none, so no HLE table could claim it, and it got a stub. The fix is in the Changes chapter (*Imports by ordinal reach the HLE tables*): an ordinal import is looked up as `"#<ordinal>"`, so a table entry `{"GameInput.dll", "#1", ...}` claims it.

Windows has a `GameInput.dll` with a `GameInputCreate` of its own, but its interface is the PC's, and the title's calls are the console's: different slots, different structures. So GameInput is ours, the whole of what the title uses.

---

## Part 1: What the title uses

Make `GameInputCreate` return an object whose every slot is a stub that says its number, and run. The title calls, in order:

| Object | Slot | What |
|---|---|---|
| input | 9 | register a device callback: kind gamepad (`0x40000`), status connected (`0x3`), enumerate |
| input | 3 | the current timestamp |
| input | 4 | the current reading of a kind (gamepad), of any device |
| input | 5, 6 | the next and previous readings after one |
| reading | 3–6 | its kind, sequence number, timestamp, device |
| reading | 22 | its gamepad state |
| device | 3, 4 | its information (the title reads its ID at +0x20), its status |

The input object has 22 slots, a device 21, a reading 25; the rest the title never calls in these screens. The gamepad state is the documented one:

```cpp
struct PadState {
  uint32_t buttons;
  float leftTrigger, rightTrigger, leftX, leftY, rightX, rightY;
};

enum : uint32_t {
  MENU = 0x1, VIEW = 0x2, A = 0x4, B = 0x8, X = 0x10, Y = 0x20, UP = 0x40, DOWN = 0x80, LEFT = 0x100, RIGHT = 0x200,
  LEFT_SHOULDER = 0x400, RIGHT_SHOULDER = 0x800, LEFT_STICK = 0x1000, RIGHT_STICK = 0x2000
};
```

---

## Part 2: Readings

A **reading** is a snapshot of a device: its state, a sequence number that grows with every change, and a timestamp. The title keeps the last reading it handled and asks for the next one after it, so every press it hasn't seen yet comes back in order, however slowly it polls. So the pad keeps a **history**: a reading for each change, the last 32 of them, each reference-counted (the title releases what it's handed):

```cpp
struct Reading {
  void **table;
  std::atomic<uint32_t> refs;
  Device *device;
  uint64_t sequence;
  uint64_t timestamp;
  PadState pad;
};

static Device pad;
static std::mutex lock;
static std::deque<Reading *> history;   // oldest first; each holds a reference for us
static uint64_t sequence;
```

Timestamps are microseconds since the start, the same clock as the input object's slot 3, so the title can compare them. Handing one out adds the title's reference, or answers `0x838A0003`, *reading not found*:

```cpp
static HRESULT Hand(Reading *r, Reading **out) {
  if(!out) return E_INVALIDARG;
  *out = r;
  if(!r) return READING_NOT_FOUND;
  ++r->refs;
  return S_OK;
}

static HRESULT STDMETHODCALLTYPE CurrentReading(This, uint32_t kind, Device *device, Reading **out) {
  std::lock_guard<std::mutex> hold(lock);
  return Hand(Wanted(device, kind) && !history.empty() ? history.back() : nullptr, out);
}
```

`NextReading` and `PreviousReading` walk the history by sequence number from the reading they're given; `TemporalReading` finds the newest reading no later than a time. `Wanted` says whether a kind and device name our pad: the gamepad kind, and our device or any.

---

## Part 3: The pad's sources

A thread polls every 8 milliseconds, makes the pad's state from three sources, and adds a reading when it changed:

```cpp
static void Poll() {
  PadState last = {};
  bool first = true;
  for(;;) {
    PadState s = {};
    FromXInput(s);
    FromKeyboard(s);
    FromScript(s);
    std::vector<Registration> enumerations;
    {
      std::lock_guard<std::mutex> hold(lock);
      if(first || !(s == last)) {
        Reading *r = new Reading{readingTable, 1, &pad, ++sequence, Now(), s};
        history.push_back(r);
        if(history.size() > 32) {
          ReadingRelease(history.front());
          history.pop_front();
        }
        last = s;
        first = false;
      }
      enumerations.swap(pendingEnumerations);
    }
    Deliver(enumerations);
    std::this_thread::sleep_for(std::chrono::milliseconds(8));
  }
}
```

- **XInput.** `xinput1_4.dll`'s `XInputGetState(0, ...)`: the host's first controller. Its button bits map one by one onto the console's (XInput's A is `0x1000`, the console's `0x4`, and so on); triggers become 0–1, sticks −1 to 1.
- **The keyboard**, only while one of our windows has the focus (`GetForegroundWindow`'s process is ours): Enter A, Backspace B, X, Y, Esc menu, Tab view, the arrows the D-pad, Q and E the shoulders, WASD the left stick.
- **A script.** `WOLFHOUND_INPUT_SCRIPT="A@120,DOWN@250,A@310"`: a button, held for 0.4 seconds, that many seconds after the start. For runs nobody watches, and for repeating one. Each press logs `[input] press 0x4 at 120.0 s`.

---

## Part 4: Device callbacks

The title doesn't poll for devices: it registers a callback for gamepads that are connected, and asks for an **enumeration**, a call for each device already there. With enumeration 1 (asynchronous) the calls come later, from GameInput's thread; with 2 (blocking) they come before the registration returns. Our pad is there from the start:

```cpp
static HRESULT STDMETHODCALLTYPE RegisterDevice(This, Device *device, uint32_t kind, uint32_t status,
                                                uint32_t enumeration, void *context, DeviceCallback callback,
                                                uint64_t *out) {
  if(!callback) return E_INVALIDARG;
  Registration r{tokens++, device, kind, context, callback};
  bool reports = enumeration && (status & STATUS_CONNECTED) && Wanted(device, kind);
  {
    std::lock_guard<std::mutex> hold(lock);
    registrations.push_back(r);
    if(reports && enumeration == ASYNC_ENUMERATION) pendingEnumerations.push_back(r);
  }
  if(out) *out = r.token;
  if(reports && enumeration != ASYNC_ENUMERATION) Deliver({r});
  return S_OK;
}
```

`Deliver` calls `callback(token, context, &pad, Now(), STATUS_CONNECTED, 0)`. An asynchronous enumeration waits for the poll thread's next turn, so the title's callback never runs inside its own registration call. The pad never disconnects, so nothing else ever calls a device callback.

The device's information has the documented layout, of which the title reads the ID at +0x20 (an `offsetof` check in the code keeps it there); `GameInputCreate` fills it once, starts the poll thread, and returns the input object:

```cpp
static HRESULT WINAPI GameInputCreate(void **out) {
  if(!out) return E_INVALIDARG;
  static std::once_flag once;
  std::call_once(once, [] {
    pad.table = deviceTable;
    pad.info.size = sizeof pad.info;
    memcpy(pad.info.id, "wolfhound pad", 13);
    memcpy(pad.info.rootId, pad.info.id, sizeof pad.info.id);
    pad.info.supportedInput = GAMEPAD_KIND;
    pad.info.rumbleMotors = 0x3;
    std::thread(Poll).detach();
  });
  *out = inputObject;
  return S_OK;
}

extern const HleExport inputExports[] = {
    {"GameInput.dll", "#1", (void *)&GameInputCreate},
};
```

Run the title, with the window in front, and press Enter. The start-up screen goes, and the first-run screens start: **brightness**, with a slider. The screens are there, mostly right; labs 03 to 07 are about the rest.

---

## Part 5: Tests

```cpp
// First-run lab 02: GameInput.
TEST_CLASS(LabFr02GameInput) {
  static void *Input() {
    using Create = HRESULT(WINAPI *)(void **);
    auto create = (Create)HLE::HleFind("GameInput.dll", "#1");
    Assert::IsNotNull((void *)create, L"GameInputCreate is ordinal 1");
    void *input = nullptr;
    Assert::AreEqual(S_OK, create(&input));
    return input;
  }

  static uint32_t seen;
  static void CALLBACK Seen(uint64_t, void *, void *, uint64_t, uint32_t current, uint32_t) { seen = current; }

 public:
  TEST_METHOD(ThereIsAReadingOfOnePad) {
    void *input = Input();
    using Current = HRESULT(STDMETHODCALLTYPE *)(void *, uint32_t, void *, void **);
    void *reading = nullptr;
    HRESULT hr = E_FAIL;
    for(int k = 0; k < 100 && hr != S_OK; k++) {
      hr = FirstRun::Slot<Current>(input, 4)(input, 0x40000, nullptr, &reading);
      if(hr != S_OK) std::this_thread::sleep_for(std::chrono::milliseconds(10));
    }
    Assert::AreEqual(S_OK, hr, L"the poll thread made one");
    Assert::AreEqual(0x40000u, FirstRun::Slot<uint32_t(STDMETHODCALLTYPE *)(void *)>(reading, 3)(reading), L"a gamepad's");
    using Device = void(STDMETHODCALLTYPE *)(void *, void **);
    void *device = nullptr;
    FirstRun::Slot<Device>(reading, 6)(reading, &device);
    const uint8_t *info = FirstRun::Slot<const uint8_t *(STDMETHODCALLTYPE *)(void *)>(device, 3)(device);
    Assert::AreEqual(0, memcmp(info + 0x20, "wolfhound pad", 13), L"its id at +0x20");
    using Next = HRESULT(STDMETHODCALLTYPE *)(void *, void *, uint32_t, void *, void **);
    void *next = nullptr;
    // nothing after the newest reading, unless a key was down just now
    HRESULT after = FirstRun::Slot<Next>(input, 5)(input, reading, 0x40000, nullptr, &next);
    Assert::IsTrue(after == HRESULT(0x838A0003) || after == S_OK);
    if(next) FirstRun::Slot<ULONG(STDMETHODCALLTYPE *)(void *)>(next, 2)(next);
    FirstRun::Slot<ULONG(STDMETHODCALLTYPE *)(void *)>(reading, 2)(reading);
  }

  TEST_METHOD(ABlockingEnumerationReportsThePad) {
    void *input = Input();
    using Register = HRESULT(STDMETHODCALLTYPE *)(void *, void *, uint32_t, uint32_t, uint32_t, void *, void *, uint64_t *);
    seen = 0;
    uint64_t token = 0;
    Assert::AreEqual(S_OK, FirstRun::Slot<Register>(input, 9)(input, nullptr, 0x40000, 0x3, 2, nullptr, (void *)&Seen, &token));
    Assert::AreEqual(0x3u, seen, L"connected, before RegisterDeviceCallback returned");
    using Unregister = bool(STDMETHODCALLTYPE *)(void *, uint64_t, uint64_t);
    Assert::IsTrue(FirstRun::Slot<Unregister>(input, 13)(input, token, 0));
  }
};
uint32_t LabFr02GameInput::seen;
```

(`FirstRun::Slot<Fn>(object, n)` is the n-th entry of an object's table, as in the GPU labs' tests.)

---

## Exercises

**2.1** Why keep a history of readings, instead of only the newest?

**2.2** A press in the script is held for 0.4 seconds. What would a press of one poll (8 ms) risk?

**2.3** An asynchronous enumeration is delivered on the poll thread's next turn, not inside `RegisterDevice`. Why does that matter?

---

## Done when

- [ ] imports by ordinal reach the HLE tables (the Changes chapter);
- [ ] the title gets our GameInput, with one pad and its readings;
- [ ] Enter (or A, or a script) takes the title from the start-up screen to its first-run screens;
- [ ] the `LabFr02` tests pass, with every earlier test.

---

## Answers

<details>
<summary>Exercise 2.1</summary>

The title handles input once a frame, and asks for every reading after the last one it handled. With only the newest, a press and release between two of its polls would never be seen, and two presses would look like one. The history gives it every change, in order, up to 32 back (a quarter of a second of continuous change at the poll rate, far more than a frame).
</details>

<details>
<summary>Exercise 2.2</summary>

That the title never looks while it's down. A press is two readings, down and up, both in the history, so a title that walks readings would see it; but a title that only samples the current state once a frame (some screens do) would miss any press shorter than a frame, and a slow frame in a Debug build can be 100 ms or more.
</details>

<details>
<summary>Exercise 2.3</summary>

The title registers from code that may hold its own locks, and its callback may take them too. Calling the callback inside the registration would run it on the title's thread in the middle of that code; with enumeration 1 the title asked not to be called that way, and the console's GameInput calls it from its own thread later, which is what the poll thread does.
</details>
