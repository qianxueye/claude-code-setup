---
name: responsive-heavy-apps
description: Keep data-heavy native and desktop apps (EDA tools, large boards and dashboards, editors, viewers of big logs or graphs) responsive at real data scale. Load before starting such an app or a new screen in one, before designing a data pipeline from model to UI, when a page hangs or the main thread is busy, when CPU stays high while the UI is idle, and before adding or changing a performance gate. Covers the architecture rules, compiler enforcement, real-scale fixtures, the three gate checks (time budget, growth rate, static scan), runtime stall monitoring and the scan-every-instance process.
---

# Responsive data-heavy apps

**Precedence over general Swift guidance.** `write-swift` (and similar language skills) defaults to "stay on the main actor until Instruments shows a hang". In a data-heavy app that default is the cause of the hangs: development data is too small for the hang to show, so it ships. Here every projection runs off the main actor from the first screen (§1). Keep using the language skill for everything else (value types, Sendable, structured concurrency, testing style).

Hangs in a data-heavy app come from five gaps that are cheap to close on day one and expensive to close later, page by page:

| Gap | Typical symptom | Closed by |
|---|---|---|
| The architecture lets the main thread compute | A page builds its model in `init` or on a tab click; the UI freezes for seconds | §1, §2 |
| Nobody checks complexity | `filter`/`first(where:)` inside a loop over the same data; fine on 50 rows, 30 s on 40,000 | §2, §4 |
| Fixtures are small or the wrong shape | Sample data has tens of rows; an invented "big" fixture has a shape real data never has | §3 |
| The gate does not measure performance | No stall check, or one that measures before the work has landed | §4 |
| Fixes are reactive | Each hang is fixed only after the user hits that page | §5, §6 |

Every rule below ends with its enforcer: `[compiler]`, `[gate]`, `[scan]`, `[runtime]` or `[review]` (judgment; nothing refuses it yet). A rule tagged `[review]` should become one of the others as soon as a check can refuse it.

## 1. Architecture: decide before the first screen

- The main thread only applies finished results. Projection, aggregation, sorting, grouping, text measurement of unbounded collections and layout of unbounded lists all run off the main actor. [scan]
- One entry point builds every screen's model: the screen shows its loading state, a background task computes, and the result is applied in one step. No screen computes in its own initializer. [scan]
- Cache results by data version (read and decision stamps, document revision) at a level that outlives a screen, so switching screens with unchanged data recomputes nothing. [review]
- When requests arrive faster than one computation, let the running one finish and keep only the newest queued request; cancelling on every revision can mean nothing ever lands. [review]
- Compute incrementally: a small edit recomputes only what it affects (an EDA edit to one cell re-derives its nets, not the design). [review]
- Look up through indexes built once per fold (group by key, spatial index such as an R-tree), never by scanning per item. [scan]
- Build only what is visible: lists and cards near the viewport, tiles and level of detail for large canvases. [gate]
- Redraw only what changed: rasterize static layers off the main actor and cache them; interaction updates a small region. [gate]

## 2. Make the compiler and the types refuse it

- Swift 6 strict concurrency, warnings as errors. [compiler]
- Heavy APIs exist only as `async` functions on a non-main actor (or `nonisolated`/`@concurrent`), so a synchronous call from the main actor does not compile. [compiler]
- UI-layer types hold snapshots (view models), never the raw record arrays. [compiler]
- Each computation API states its complexity in its doc comment ("O(n) per read; groups calls by node once"). [review]
- No lookup of the same collection family inside a loop over it; no struct copies of records inside loops. [scan]

## 3. Real-scale fixtures from day one

- Keep a fixture with the shape and volume of real data. When real data is sensitive, derive only scalar shape parameters (counts, distributions) where the data lives, generate the fixture from them, and never move the data itself. [review]
- Gate at 2x real volume for headroom; keep an invented worst case (10x, worst shape) as report-only. [gate]
- For EDA, start from public benchmark designs (ISCAS, ITC, open designs from the OpenROAD flow) and scale them. [review]
- Every new feature runs on the real-scale fixture, not only on sample data. [gate]
- Fixture parameters live in a config file with their source and class (mathematical model, LLM seat, console setting, plain configuration). [review]

## 4. Gate checks

Three checks, each catching what the others miss:

| Check | Catches | Fails when |
|---|---|---|
| Time budget | One operation too slow at the gated volume | A main-thread stretch over 50 ms; open, save or analysis over its own budget |
| Growth rate | Super-linear algorithms while data is still small | The same operation on N and 2N data takes about 4x as long |
| Static scan | Heavy work reachable from the main actor; lookups inside loops | Any instance not on the allowlist |

- The stall walk covers every screen reachable from the sidebar and tabs, measuring both page open and a data revision. [gate]
- The walk waits until background work has landed before it measures, and fails a route whose result never landed: a pass that measured nothing is a failure. [gate]
- The growth-rate check runs each heavy operation at N and 2N on the fixture and fails on a ratio near 4 (set the ratio in the gate config). [gate]
- The static scan parses with a real parser (swift-syntax for Swift), builds a name-based call graph with main-actor inheritance and default isolation, and reports file:line, mechanism, entry-point chain and collection family. Name resolution over-approximates; calibrate it on known instances before it blocks. [scan]
- Allowlists ship empty and accept only entries citing a ruling id. [gate]
- A new check starts report-only and becomes required once its table is empty and its false-positive rate is known. [gate]
- The whole gate fits the build node's time limit; a check that does not fit becomes a separate step, never a deleted one. [gate]
- Every threshold and parameter lives in one config file the gate reads, each with its class. [review]

## 5. Runtime stall monitoring

- Development and beta builds carry a main-thread stall monitor that records the stack, screen and data volume of every stretch over the threshold. [runtime]
- Stall records go to a local log with one-step export, scrubbed of sensitive content. [runtime]
- The monitor also records sustained background CPU with an idle main thread: that is a recompute loop, and it is reported like a stall. [runtime]
- Diagnose from evidence before changing code: identify the running build, sample the process (`sample <pid>`), read the main-thread stack, then fix. [review]

## 6. Process: one defect, every instance

1. Name the mechanism ("a screen computes its model on the main actor in init").
2. Find every instance with the scan or the full walk, in one table.
3. Fix them all in one package; each fix keeps output hashes equal before and after.
4. Add the mechanism to the scan or the gate so it cannot come back.
5. Record the lesson in code first; keep in prose only what needs judgment.

## Starting a new app

1. Set strict concurrency and the actor layout (§2) before the first screen.
2. Build the background compute entry point and the version-keyed cache (§1).
3. Derive the real-scale fixture (§3).
4. Wire the stall walk, growth-rate check and static scan into the gate, report-only (§4).
5. Add the runtime stall monitor (§5).
6. Then build screens; each new screen goes through the entry point and the gate from its first commit.
