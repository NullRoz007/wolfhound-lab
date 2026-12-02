# Lab DS 06: workers and completion order

**Goal:** `Submit` returns at once, and the requests run **in parallel** on a pool of worker threads. Statuses still complete in order, with the same failure rules. You'll also give queues their **capacity** (a full queue waits for room, or submits itself), and make `Close` wait for what's running.

**Time:** one to one and a half days. If threads, mutexes and condition variables are new to you, take Parts 0 and 1 slowly. Everything after builds on them.

**You'll touch:** `src/HLE/DStorage.cpp`, `DStorageTests.cpp`.

**Before you start:** lab 05 is done. Your `Advance` from lab 03 is what keeps order here, so make sure you understand it.

---

## Part 0: Why move off the title's thread?

Since lab 03, `Submit` runs every request before it returns. Two things are wrong with that once the title loads in earnest:
1. **The title's thread stops.** The title submits a batch and expects to carry on: building the next batch, running its loading screen, streaming the world as the player moves. A `Submit` that takes 200 ms to inflate 50 MB freezes all of that.
2. **One core does all the work.** Inflating is CPU-bound, so a batch of 2,000 requests on one thread takes 2,000 requests' worth of time. The console's hardware runs requests in parallel. Your PC has cores to do the same.

So `Submit` will just hand requests to **workers**: threads that do nothing but take a request, run it, record its result, and take the next.

---

## Part 1: The pieces of a thread pool

If you've used these before, skim. If not, they're the core of every thread pool you'll ever write.

**A thread** (`std::thread(Worker)`) runs a function at the same time as everything else. `detach()` lets it run on its own. Ours run until the process ends, so nothing ever waits to join them.

**A mutex** (`std::mutex`) makes code take turns. Only one thread at a time can hold it. You've used one since lab 03, for title threads sharing a queue. Now workers share data too.

**A job list** (`std::deque<Job>`) holds requests waiting for a worker, guarded by its own mutex.

**A condition variable** (`std::condition_variable`) lets a thread **sleep until something changes**, instead of spinning. A worker with nothing to do mustn't burn a core checking "anything yet? anything yet?". The pattern always has three parts:

```cpp
// The waiting side:
std::unique_lock<std::mutex> hold(lock);
ready.wait(hold, [] { return !jobs.empty(); });   // sleeps until the condition is true
// here: the lock is held AND the condition is true

// The changing side:
{
  std::lock_guard<std::mutex> hold(lock);
  jobs.push_back(job);        // change the condition under the lock
}
ready.notify_all();           // then wake the sleepers
```

`wait(hold, condition)` checks the condition. If it's false, it **releases the lock and sleeps in one atomic step** (so a notify can't slip in between), then wakes, re-takes the lock and checks again. It always re-checks because wake-ups can be **spurious**: a thread may wake with nothing changed. The condition-taking form of `wait` loops for you, so you never act on a false wake-up.

`std::unique_lock` instead of `std::lock_guard`: `wait` needs to unlock and relock, and only a `unique_lock` allows that.

---

## Part 2: The workers

```cpp
// src/HLE/DStorage.cpp: add the includes
#include <condition_variable>
#include <thread>
```

Add two fields to `Queue`:

```cpp
struct Queue {
  Objects::Object base;
  std::mutex lock;                     // everything below
  std::condition_variable changed;     // a request finished (room, Close)
  uint16_t capacity = 0;
  bool closed = false;
  // Enqueued, not yet submitted.
  std::vector<DStorage::Request> unsubmitted;
  std::vector<Status> unsubmittedStatuses;
  // Submitted. Requests are numbered 0, 1, 2... in the order enqueued.
  uint64_t enqueued = 0;               // requests submitted so far
  uint64_t done = 0;                   // every request below this has finished
  std::deque<HRESULT> results;         // from `done` on: RUNNING, or the result
  HRESULT firstError = S_OK;           // the first failure since the last status written
  std::deque<Status> statuses;         // submitted, not yet written
  std::atomic<int> running = 0;        // requests a worker is running now (lab 06)
};
```

Then the pool:

```cpp
struct Job {
  Queue *queue;
  uint64_t number;   // the request's number in its queue
  Request request;
};
static std::deque<Job> g_jobs;
static std::mutex g_jobsLock;   // after a queue's lock, never before
static std::condition_variable g_jobsReady;

static void Finished(Queue *q, uint64_t number, HRESULT result) {
  std::lock_guard<std::mutex> hold(q->lock);
  q->results[size_t(number - q->done)] = result;
  Advance(q);
  q->running--;
  q->changed.notify_all();
}

static void Worker() {
  for (;;) {
    Job j;
    {
      std::unique_lock<std::mutex> hold(g_jobsLock);
      g_jobsReady.wait(hold, [] { return !g_jobs.empty(); });
      j = g_jobs.front();
      g_jobs.pop_front();
      j.queue->running++;   // counted before g_jobsLock is let go: Close relies on it
    }
    Finished(j.queue, j.number, Run(j.request));
  }
}
```

**`Finished` is where order is kept.** A request's result goes into its own place, `results[number - done]`, whenever it arrives. Then `Advance` (lab 03, unchanged) moves forward from the front as far as finished results allow. Request 7 finishing before request 6 just sits in the deque until 6 arrives. That's why lab 03 built order on numbers rather than on "the order things happen".

**`Run` runs with no lock held.** Look where it's called: after the job lock's scope ends, and before `Finished` takes the queue lock. That matters for two reasons:
- **Speed.** A request can take milliseconds (a large inflate). Holding the queue lock that long would block the title's `EnqueueRequest` calls and every other worker finishing on that queue.
- **Faults.** `Run`'s `memcpy` into title memory can fault on a trapped page (memory lab 06). Your handler then runs on this worker thread and takes the **region's** lock. The rule from memory lab 06 is to hold as little as possible while you might fault, and to never hold a lock the handler might need. Holding nothing at all is the simplest way to follow it.

Start the workers in the factory's set-up, at the end of the lambda:

```cpp
    unsigned n = std::max(2u, std::thread::hardware_concurrency() / 2);
    for (unsigned i = 0; i < n; i++) std::thread(Worker).detach();
    return Objects::Object{table, 1, "dstorage factory"};
```

**Half the hardware threads, at least two.** On a 6-core, 12-thread CPU, that's 6 workers. The title runs its own threads (rendering, simulation, audio, its loading thread) and they need cores too. Using all of them would make loading faster and everything else stutter. Treat the number as a starting point you can measure later.

---

## Part 3: Submitting to the pool

```cpp
// Hands the enqueued requests and statuses to the workers. Queue locked by
// the caller.
static void SubmitLocked(Queue *q) {
  std::vector<Job> jobs;
  for (const Request &r : q->unsubmitted) {
    jobs.push_back({q, q->enqueued++, r});
    q->results.push_back(RUNNING);
  }
  q->unsubmitted.clear();
  q->statuses.insert(q->statuses.end(), q->unsubmittedStatuses.begin(), q->unsubmittedStatuses.end());
  q->unsubmittedStatuses.clear();
  Advance(q);   // statuses with nothing before them
  {
    std::lock_guard<std::mutex> hold(g_jobsLock);
    g_jobs.insert(g_jobs.end(), jobs.begin(), jobs.end());
  }
  g_jobsReady.notify_all();
}

// Queue slot 6: what was enqueued starts now.
static void WINAPI Submit(Queue *q) {
  std::lock_guard<std::mutex> hold(q->lock);
  SubmitLocked(q);
}
```

Compared with lab 03's `Submit`, there's one real change: `RUNNING` goes into `results` and the request goes to `g_jobs`. The `Advance` call still matters, because a status submitted with no requests before it (say, a second status right after the first) can be written immediately.

### Two locks, one order

`SubmitLocked` holds the **queue's** lock and then takes **`g_jobsLock`**. Every other place that takes both does it in the same order. `Worker` takes only `g_jobsLock`, and `Finished` only the queue's. Why insist?

A **deadlock** needs two threads each holding one lock and waiting for the other's:

```
thread A: holds queue lock,  wants g_jobsLock
thread B: holds g_jobsLock,  wants queue lock      → both wait forever
```

If every thread takes them in the same order (queue first, then jobs), thread B can never be holding `g_jobsLock` while wanting a queue lock, and the cycle can't form. That's what the comment on `g_jobsLock` records. It's the same discipline memory lab 09 uses for its locks.

### Memory order, again

Lab 02 introduced the release store and acquire load on status entries. Now they're doing real work. A worker writes a request's bytes into title memory, then (in `Finished`, through `Advance`) stores the status with `memory_order_release`. The title's thread loads it with `memory_order_acquire` in `IsComplete`. That pair is the guarantee: **when the title sees "complete", it sees the bytes too.** And because `Advance` only writes a status after every earlier request's `Finished` has run, it covers *all* the status's requests, not just the last one.

---

## Part 4: Capacity

A queue holds `capacity` entries: requests and statuses, submitted or not. The console keeps **one slot free** (its "empty slots" count never reaches zero). When the title enqueues into a full queue, the call **waits** until a request finishes and makes room. That's back-pressure: a title producing requests faster than they run gets slowed down, instead of piling up unbounded work.

```cpp
// Requests and statuses the queue holds, submitted or not.
static size_t Entries(Queue *q) {
  return q->unsubmitted.size() + q->unsubmittedStatuses.size() + size_t(q->enqueued - q->done) + q->statuses.size();
}

// Waits until the queue has room for one more entry; one slot always stays
// free. A queue full of entries nobody submitted submits itself: nothing
// else could make room. False if the queue was closed meanwhile.
static bool WaitForRoom(Queue *q, std::unique_lock<std::mutex> &hold) {
  size_t limit = std::max<size_t>(q->capacity, 2);
  while (!q->closed && Entries(q) + 1 >= limit) {
    if (q->enqueued == q->done && (!q->unsubmitted.empty() || !q->unsubmittedStatuses.empty())) {
      fprintf(stderr, "dstorage: a queue full of entries nobody submitted submits itself\n");
      SubmitLocked(q);
      continue;
    }
    q->changed.wait(hold);
  }
  return !q->closed;
}

// Queue slot 3.
static void WINAPI EnqueueRequest(Queue *q, const Request *r) {
  std::unique_lock<std::mutex> hold(q->lock);
  if (WaitForRoom(q, hold)) q->unsubmitted.push_back(*r);
}

// Queue slot 4: pending from now; written once the requests before it finish.
static void WINAPI EnqueueStatus(Queue *q, StatusArray *a, uint32_t index) {
  if (index >= a->count) {
    fprintf(stderr, "[fail] dstorage EnqueueStatus(index %u of %u): out of range\n", index, a->count);
    return;
  }
  std::unique_lock<std::mutex> hold(q->lock);
  if (!WaitForRoom(q, hold)) return;
  a->entries[index].store(E_PENDING, std::memory_order_release);
  q->unsubmittedStatuses.push_back({q->enqueued + q->unsubmitted.size(), a, index});
}
```

### The self-submit

Picture a queue of capacity 4 (room for 3) where the title enqueues a 4th request before submitting. Nothing is running, because nothing was submitted. So nothing will ever finish, so no room will ever appear, and `EnqueueRequest` waits forever with the title's thread inside it. The title can't reach its `Submit`. That's a deadlock with one thread.

When the queue is full **and nothing is in flight** (`enqueued == done`) but entries are waiting, the only way forward is to submit them yourself. It bends lab 03's Rule 1 (nothing starts before the title's submit), which is why it logs. With this title it shouldn't happen: NVictory saw batches of up to 4,095 requests in queues of 4,159. If the line ever appears, look at the queue's capacity in its `CreateQueue` log line.

`std::max<size_t>(capacity, 2)` guards against a capacity of 0 or 1, where "keep one free" would leave no room at all.

`changed.wait(hold)` here is the plain form, with no condition. The `while` around it is the condition loop, re-checked after every wake. `Finished` notifies `changed` each time a request completes.

---

## Part 5: Close, properly

```cpp
// Queue slot 8: the end of the queue. What hasn't started never will; this
// returns once what's running has finished (it writes title memory).
static void WINAPI Close(Queue *q) {
  std::unique_lock<std::mutex> hold(q->lock);
  q->closed = true;
  q->unsubmitted.clear();
  q->unsubmittedStatuses.clear();
  q->statuses.clear();
  {
    std::lock_guard<std::mutex> jobs(g_jobsLock);
    std::erase_if(g_jobs, [q](const Job &j) { return j.queue == q; });
  }
  q->changed.wait(hold, [q] { return q->running == 0; });
  q->changed.notify_all();   // anyone waiting for room: the queue is closed
}
```

When the title closes a queue, it's about to free or reuse the memory its requests were writing. So `Close` must not return while a worker is still writing it:
1. **Drop what hasn't started**: the unsubmitted lists, the statuses, and this queue's jobs still in `g_jobs`. `std::erase_if` (C++20) removes every element matching the condition. The queue lock is held while taking `g_jobsLock`, so this follows the lock order.
2. **Wait for what's running.** `running` counts requests a worker has taken and not yet finished.

The subtle part is **when** `running` goes up. Look back at `Worker`: it increments `running` *while still holding `g_jobsLock`*, in the same locked block where it takes the job. So when `Close` holds `g_jobsLock` to erase jobs, every job is in exactly one of two states:
- still in `g_jobs`, so it's erased now and will never run;
- already taken, so it's already counted in `running`, and `Close` waits for it.

If the worker incremented `running` *after* releasing `g_jobsLock`, there'd be a moment when a job was in neither place: taken, but not counted. `Close` could see `running == 0` and return while that worker was about to write title memory. One line's position closes that gap.

`running` is a `std::atomic<int>` because the worker changes it under `g_jobsLock` and `Finished` changes it under the queue lock, so no single mutex guards it.

The final `notify_all` wakes any title thread stuck in `WaitForRoom` on this queue. It sees `closed`, gives up, and returns.

---

## Part 6: Prove it

One more helper:

```cpp
static void Close(void *q) { SlotOf<VoidFn>(q, 8)(q); }
```

```cpp
TEST_CLASS(LabDs06Workers) {
 public:
  TEST_METHOD(ManyRequestsAllLandInOrder) {
    auto data = Pattern(64 << 16, 4);
    void *file = Open(TitleFile("ds06.bin", data));
    std::vector<uint8_t> to(data.size());
    void *a = NewStatusArray(8);
    void *q = NewQueue(256);
    for (int i = 0; i < 64; i++) {
      Enqueue(q, FileRead(file, uint64_t(i) << 16, 1 << 16, to.data() + (size_t(i) << 16), 1 << 16));
      if (i % 8 == 7) EnqueueStatus(q, a, i / 8);
    }
    Submit(q);
    for (uint32_t s = 0; s < 8; s++) Assert::AreEqual(S_OK, Wait(a, s));
    Assert::IsTrue(to == data);
  }

  TEST_METHOD(AFullQueueSubmitsItself) {
    auto data = Pattern(4096);
    std::vector<uint8_t> to(4096);
    void *a = NewStatusArray(1);
    void *q = NewQueue(4);   // room for 3
    for (int i = 0; i < 10; i++) Enqueue(q, FileRead(data.data(), 0, 4096, to.data(), 4096, DStorage::MEMORY_SOURCE));
    EnqueueStatus(q, a, 0);   // would wait forever if the queue couldn't make room
    Submit(q);
    Assert::AreEqual(S_OK, Wait(a, 0));
  }

  TEST_METHOD(AClosedQueueTakesNothingMore) {
    auto data = Pattern(4096);
    std::vector<uint8_t> to(4096);
    void *a = NewStatusArray(1);
    void *q = NewQueue();
    Enqueue(q, FileRead(data.data(), 0, 4096, to.data(), 4096, DStorage::MEMORY_SOURCE));
    Close(q);
    EnqueueStatus(q, a, 0);   // ignored: stays as it was
    Assert::IsTrue(IsComplete(a, 0));
    Assert::IsFalse(to == data, L"enqueued, never submitted: never run");
  }
};
```

**Run every DirectStorage test, not just these.** Labs 03 to 05's tests now run on workers, and they still pass because they `Wait` as the title does. Then run the whole set five or ten times. Threading bugs are often rare: a test that passes once and fails one time in twenty has a race, and the twentieth run is when you find out.

> **Exercise 6.1:** in `ManyRequestsAllLandInOrder`, suppose request 9 finishes long before request 8. Walk `results`, `done` and the status entries through request 9's `Finished`, then request 8's.

> **Exercise 6.2:** why does `AFullQueueSubmitsItself` enqueue **10** requests into a queue with room for 3, and not just 4?

---

## Done when

- [ ] `Submit` returns immediately, and requests run on workers;
- [ ] statuses still complete in order, with the first failure;
- [ ] a full queue waits for room, and submits itself when nothing else could make room;
- [ ] `Close` drops what hasn't started and waits for what's running;
- [ ] every `LabDs` test passes, repeatedly.

---

## Answers

<details>
<summary>Exercise 6.1</summary>

Say `done` = 8, so `results[0]` is request 8 and `results[1]` is request 9, both `RUNNING`. Status 1 (`A[1]`) has `before` = 16.
- **Request 9 finishes:** `results[9 - 8]` = `results[1]` = `S_OK`. `Advance`: no status satisfied (16 > 8); the front (`results[0]`, request 8) is `RUNNING`, so stop. Nothing visible changes.
- **Request 8 finishes:** `results[0]` = `S_OK`. `Advance`: pop request 8 (`done` = 9), pop request 9 (`done` = 10), then stop at request 10 if it's still running. `A[1]` waits for `done` to reach 16.

Request 9's early finish was recorded, but it only "counted" once everything before it had finished.
</details>

<details>
<summary>Exercise 6.2</summary>

The self-submit only happens when the queue is full with nothing in flight. With 4 requests, the 4th enqueue finds 3 waiting and nothing running, so it submits. After that, the queue has requests in flight, and the next enqueue **waits** for one to finish instead. Ten requests exercise both paths: submitting itself when stuck, and waiting for room when work is running. The status at the end then has to wait for all ten.
</details>
