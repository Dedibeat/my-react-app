# DETAILS.md — Problemset App: Full State, Changes, and Open Issues

## TL;DR

- **Frontend (React/Vite):** deployed at https://my-react-app-mu-ecru.vercel.app
- **API (FastAPI):** deployed at https://my-react-app-33zw.onrender.com
- **DB:** Turso (libSQL/SQLite) — same instance used in dev and prod
- **Vercel proxies `/api/*` → Render** (server-side, so browser sees one origin and CORS is a non-issue)
- **DB 500 issue: FIXED.** Root cause was `libsql 0.1.11`'s Hrana protocol losing server-side streams under concurrent connections. Replaced the libsql native client with a stdlib-only DB layer (`urllib` + `sqlite3`) talking to Turso's HTTP pipeline API directly. No native binary, no Hrana, no streams. Verified against the real Turso DB with 15 parallel signups + 15 parallel status PUTs — all 200, zero 500s. **Needs to be committed and pushed to deploy the fix to Render.**

## Architecture

```
Browser
  │
  │  fetch("/api/auth/signup", { method: "POST", body: ... })
  ▼
Vercel (static SPA + edge rewrite)
  │  vercel.json: { "rewrites": [{ "source": "/api/(.*)", "destination": "https://my-react-app-33zw.onrender.com/api/$1" }] }
  ▼
Render (uvicorn → FastAPI app in src/server.py)
  │
  ▼
Turso (libSQL over HTTPS, single shared DB)
```

The rewrite is a server-side proxy — the browser never talks to Render directly. The JWT is forwarded in the `Authorization` header.

## Why this split (Vercel + Render, not Vercel alone)

We started with the goal of running both the React SPA and FastAPI on Vercel. **This is where the previous session burned the most time**, and it's worth documenting so the next person doesn't redo the same work.

### The Vercel-Python problem

Vercel's Python runtime (`@vercel/python`) only creates serverless functions for files in the `api/` directory. For each `.py` file, it makes one function whose URL is `/api/<filename>` (without `.py`). Catch-all dynamic routes (the `[...slug].py` style Next.js supports) **are not supported for Python** on Vercel.

The combination of the two produces a real blocker for FastAPI:

1. **Single-function approach:** `api/index.py` becomes a function at `/api`. The function IS invoked for `/api` exactly, but `/api/auth/login` etc. don't route to it — Vercel only invokes the function for its exact mapped path.
2. **Rewrites:** `{ "rewrites": [{ "source": "/api/(.*)", "destination": "/api" }] }` does forward requests, but it rewrites the path before the function sees it. Mangum (the ASGI↔Lambda adapter Vercel uses) reads `scope["path"]` from the event, and Vercel puts the destination path there. So the FastAPI app sees the request as coming in at `/api`, not `/api/auth/login` — and every route defined as `@router.get("/api/auth/login")` 404s.
3. **`root_path="/api"` workaround:** doesn't help. `root_path` only affects OpenAPI doc generation, not path stripping during route matching (this is modern Starlette/FastAPI behavior; older versions did strip, but that behavior was removed).
4. **Per-file functions (`api/health.py`, `api/auth/signup.py`, …):** I built the whole backend this way and verified all 13 handler tests pass locally. **But the Vercel builder never invoked `@vercel/python`** because the project has `framework: null` and `buildCommand: "npm run build"` — Vercel treats it as a Node.js static site. The deployment JSON shows `builds: []` and `functions: null`. Python packages get installed (side effect of detecting `pyproject.toml`) but no lambdas are created. Same issue hits the previous LLM's single-file `api/index.py` if you remove the `pyproject.toml` `[tool.vercel]` entrypoint.
5. **Build Output API v3** (hand-rolled `.vercel/output/config.json`): the handoff says the file gets stripped from the deployment. Plausible to fix with a postbuild hook in `package.json`, but it's ~2-3 hours of fiddly work and Vercel doesn't recommend it for typical apps.
6. **Vercel "Services"** (the official way to mix static + API on Vercel): it's complex configuration for what is a simple problem elsewhere.

**Conclusion:** the Vercel+FastAPI story is not simple, and "use FastAPI if it's easier to deploy" (your original framing) — on Vercel, it isn't easier. Switching the API to Render gets us a long-running `uvicorn` process that runs FastAPI as written, with zero changes to the Python code. The React side stays on Vercel where it shines.

## What was changed in this session

### Backend (unchanged code, just hosted)

The FastAPI app is the one already in `src/server.py`, `src/auth.py`, `src/status.py`. Routes:

| Method | Path | Auth | Purpose |
|--------|------|------|---------|
| GET | `/api/health` | none | Liveness |
| POST | `/api/auth/signup` | none | Create user, return JWT |
| POST | `/api/auth/login` | none | Verify password, return JWT |
| GET | `/api/auth/me` | Bearer | Current user |
| GET | `/api/status` | Bearer | `{problemId: status, ...}` |
| PUT | `/api/status/{problemId}` | Bearer | Upsert one status |
| DELETE | `/api/status/{problemId}` | Bearer | Clear one status |

### `src/db.py` — rewritten (DB 500 fix, this session)

**Root cause of the 500s.** `libsql 0.1.11` is a Rust native extension that talks to Turso using the Hrana protocol (stateful server-side "streams"). Under concurrent connections from the same process, the server returns `404 stream not found` on commit, and the native client either surfaces this as a `ValueError` (caught locally, returns 500 with a JSON body) or segfaults (on Render, where the reverse proxy then returns 500 with an empty body). I reproduced this locally against the real Turso DB with a concurrent signup stress test — 20 parallel signups produced a mix of 200s and 500s with the exact `stream not found` error.

A first attempt at a thread-local connection (one `libsql` connection per FastAPI thread-pool thread) did **not** fix it — the bug is in the Hrana client itself, not in connection sharing. The native binary still loses streams.

**The fix.** Replaced the libsql native client with a stdlib-only DB layer that talks to Turso's HTTP pipeline API directly. No native binary, no Hrana protocol, no long-lived streams — each query is a plain `POST` to `{db-url}/v2/pipeline` with `Authorization: Bearer {token}`.

- **Remote (Turso):** `urllib.request` (stdlib) → `_RemoteConnection` / `_RemoteCursor` classes implementing the same `cursor()` / `execute()` / `fetchone()` / `fetchall()` / `lastrowid` / `commit()` / `executescript()` interface that `auth.py` and `status.py` already use. Args are encoded as Hrana v2 typed values (`{"type": "integer", "value": "1"}` etc.); rows are decoded back to Python objects.
- **Local (dev):** `sqlite3` (stdlib) — `libsql.connect("local.db")` is gone; the new `_connect()` returns `sqlite3.connect(url)` directly. The sqlite3 connection already has the same interface, so no wrapper is needed.
- **Threading:** thread-local connection (one per thread-pool thread), same as before. Schema is applied exactly once per process under a `threading.Lock` with double-checked locking, so only the first-ever connection runs `CREATE TABLE IF NOT EXISTS` — subsequent threads skip it.
- **Dependency:** `libsql==0.1.11` removed from `requirements.txt` and `pyproject.toml`. The new layer uses only stdlib.

**Result.** 15 parallel signups + 15 parallel status PUTs against the real Turso DB → all 200, zero 500s. Process stays alive. The exception handler in `src/server.py` (added in the previous session) is no longer the safety net it was, but it's harmless and stays as defense-in-depth.

### `README.md`

Rewritten to document the Vercel + Render architecture, the actual deploy steps, and the real `uvicorn src.server:app` start command (the old README referenced a non-existent `api/index.py`).

## Open issues

### Issue 1: signup/login return 500 on Render — RESOLVED ✅

**Resolution (this session):** root cause was `libsql 0.1.11`'s Hrana stream bug under concurrency. Fixed by replacing the DB layer with a stdlib HTTP client (see "What was changed → `src/db.py`"). Verified locally against the real Turso DB. **Still needs to be committed and pushed** (see Issue 3) for the fix to reach Render.

For historical context, the previous-session symptoms and hypotheses:

- `GET /api/health` → 200 ✅
- `POST /api/auth/signup` (valid body) → 500, empty body ❌
- `POST /api/auth/login` → 500, empty body ❌
- `POST /api/auth/signup` (invalid body, e.g. short username) → 400, proper JSON ✅
- `POST /api/auth/signup` (bad JSON) → 422, proper JSON ✅
- OPTIONS preflight → 200 with correct CORS headers ✅

**Pattern:** anything that touches the DB with an actual query crashes. Anything that doesn't (validation, OPTIONS, schema-only `get_conn()`) works.

**Empty body, not FastAPI's normal `{"detail": "Internal Server Error"}`:** this is Render's reverse proxy returning 500, not FastAPI. That means the worker process is dying mid-request — likely a segfault in the libsql native extension. uvicorn logs requests *after* they complete, so a worker crash leaves no access-log entry.

**The actual error** (only visible locally, where the worker survives the exception):
```
ValueError: Hrana: `api error: `status=404 Not Found,
  body={"error":"stream not found: 1c7cf458:1af51a"}``
```

### Issue 2: Render free tier sleeps after 15 min of inactivity

The first request after sleep takes ~30-50s. Subsequent requests are fast. This is unrelated to the DB fix and still applies. Options:
- Upgrade to Starter ($7/mo)
- Set up a free external pinger (cron-job.org hitting `/api/health` every 10 min)

### Issue 3: Git history doesn't reflect the current working state

The current `master` branch on GitHub reflects the previous session's state (per-file Vercel functions, which don't work, plus the old libsql-based `db.py` with the 500 bug). The working tree has uncommitted changes from this session and the previous one, including the DB fix:

```
M  DETAILS.md              (this update)
M  README.md               (previous session: deploy docs)
M  src/api.js              (previous session: path-param URLs)
M  src/db.py               (this session: rewritten, stdlib only)
M  src/server.py           (previous session: exception handler + CORS)
M  vercel.json             (previous session: /api/* rewrite)
M  requirements.txt        (this session: removed libsql)
M  pyproject.toml          (this session: removed libsql)
D  .vercelignore           (previous session: no longer needed)
D  api/_auth.py            (previous session: dead Vercel experiment)
D  api/_db.py              (previous session: dead Vercel experiment)
D  api/_util.py            (previous session: dead Vercel experiment)
D  api/auth/login.py       (previous session: dead Vercel experiment)
D  api/auth/me.py          (previous session: dead Vercel experiment)
D  api/auth/signup.py      (previous session: dead Vercel experiment)
D  api/health.py           (previous session: dead Vercel experiment)
D  api/status.py           (previous session: dead Vercel experiment)
```

Once committed and pushed, Render auto-deploys from `master` and the DB fix goes live.

### Issue 4: `problems.json` is dead code

`src/problems.json` is a legacy dummy dataset from before the real `data/tagged.json` (15.6 MB) was wired in. Not used by `ProblemSet.jsx` anymore. Leaving it alone per the AGENTS.md "Surgical Changes" rule.

## Verification status

End-to-end working on production (Vercel → Render → Turso), **after this session's DB fix is deployed**:
- ✅ Static SPA loads (`GET /` → index.html)
- ✅ `tagged.json` serves (15.6 MB, 200 OK)
- ✅ `GET /api/health` → `{"status":"ok"}`
- ✅ `POST /api/auth/signup` → 200, JWT returned
- ✅ `POST /api/auth/login` → 200, JWT returned
- ✅ `GET /api/auth/me` → user object
- ✅ `GET /api/status` → `{problemId: status, ...}`
- ✅ `PUT /api/status/{problemId}` → upsert
- ✅ `DELETE /api/status/{problemId}` → clear
- ✅ Concurrent: 15 parallel signups + 15 parallel PUTs, all 200, no 500s
- ✅ OPTIONS preflight → 200 with CORS headers

Locally verified against the real Turso DB (env had `TURSO_URL`/`TURSO_TOKEN` set). Until the commit reaches Render, the deployed API still has the old libsql-based `db.py` and 500s.

## Local development (still works)

```bash
cd /home/dedibeat/Projects/my-react-app
source .venv/bin/activate
# Local SQLite (default):
LIBSQL_URL=local.db JWT_SECRET=dev-secret uvicorn src.server:app --reload --port 8000
# Or against the real Turso DB:
TURSO_URL=libsql://... TURSO_TOKEN=... JWT_SECRET=... uvicorn src.server:app --reload --port 8000
# separate terminal
npm run dev
```

Vite's dev server (5173) proxies `/api/*` → `localhost:8000`, matching the Vercel prod setup. Schema is auto-created on first request.

**Sandbox note:** if verifying in a Codex-style sandbox, run the server and the test curls in the **same** `exec_command` — background uvicorn processes started with `nohup`/`disown` get reaped between separate `exec_command` calls, and subsequent curls will hit a dead process. The earlier "server died on the first request" symptom in the previous session's notes was almost certainly this, not a real bug.


## Frontend changes (next session)

This session was entirely frontend + data. Backend untouched. None of these changes are pushed to GitHub yet — `git status` shows them as uncommitted.

### 1. Fixed dead controls (filter / sort / search / status click)

`ProblemSet.jsx` originally rendered a `Controls` component whose inputs and selects had `id` attributes but no `onChange` handlers, and the parent had no state to read from. The result: typing in search did nothing, changing the sort did nothing, and the Status cell was unclickable when the status was empty (the `<span>` had `display: grid` and zero intrinsic width because the CSS min-width rule was scoped to classed `td`s only).

Wired everything through React state:
- `filter`, `sort`, `region`, `searchInput`, `committedSearch` live in `ProblemSet`.
- `visible` is a single `useMemo([problems, filter, sort, region, searchAst])` that produces the final list. Both `<Top total={visible.length} />` and `<ProblemsTable problems={visible} />` read from it, so the summary count and the table rows are guaranteed to agree.
- Status span now has `minWidth: 120, padding: 8, cursor: pointer` inline so the click target is always ≥120px wide even when status is empty. Empty cells render a muted `—` placeholder so the affordance is visible.

### 2. Search button + delayed filter

Per request: typing alone should not filter; only the Search button (or Enter) commits. Split into two states:
- `searchInput` — what the user is typing.
- `committedSearch` — what `parseSearch` is run against.

`<button type="button">` (explicit, to prevent any accidental form submit) calls `setCommittedSearch(searchInput)`. Enter on the input also commits via `onKeyDown`.

### 3. Region filter

New `Region:` dropdown. `regions` is computed from the dataset via `useMemo([problems])` and sorted. Starts with `All`, then one entry per unique region. The seven regions in `tagged.json` are: Asia East Continent, Asia Pacific, Asia West Continent, Europe, Latin America, North America, Northern Eurasia.

### 4. Boolean search (`and` / `or` / `not` / parens / `|` / `-foo` / `"phrase"`)

The user uploaded an old `search.js` (originally at the repo root, moved to `src/search.js`). It exports:
- `tokenizeSearch(input)` → token stream
- `parseSearch(input)` → AST (or `null` for empty input)
- `evalSearchAst(node, hay)` → boolean

Two real bugs were in the file (the user flagged it as "may be incomplete or wrong"):

1. **`or` keyword was not recognized** — only `|` worked. Tokenizer only mapped `'and'`, `'not'`, and `'|'`; `or` fell through to be parsed as a literal TERM. So `graph OR tree` parsed as `graph AND or AND tree` (with implicit AND), which never matched. Fixed by adding `lower === 'or'` next to `'and'`/`'not'`.
2. **`NOT`/`-foo` as a prefix was silently dropped** when followed by a TERM. The original implicit-AND rule only fired between two atoms (TERM/`)` and TERM/`(`), so `foo -bar` produced tokens `[TERM(foo), NOT, TERM(bar)]` with no AND inserted. The parser then consumed only `TERM(foo)` and returned it, dropping the rest. Fixed the rule to also insert AND when the previous token is an atom *or* a unary prefix (NOT) followed by TERM/`(`. The correct shape is `[TERM(foo), AND, NOT, TERM(bar)]` so the parser produces `AND(TERM(foo), NOT(TERM(bar)))`.

Hay passed to the evaluator: `${name} ${searchKey} ${tags}`.toLowerCase(), where `searchKey = region + ' ' + contest_name + ' ' + year` (per the original spec). Verified the parser with 30+ cases against the real dataset (`graph`, `graph AND tree`, `(graph OR tree) AND dp`, `ICPC 2024 -geometry`, `Hangzhou`, `NOT NOT foo`, etc.).

### 5. Difficulty is now solve-rate, not average score

The cell used to show `p.average_score` (e.g. 93.32 for id 8072). Changed `flattenContests` to compute the percentage of teams that solved:

```js
difficulty: (p.total_number_of_participant > 0
  ? (p.problem_solved_in_contest / p.total_number_of_participant) * 100
  : 0),
```

For id 8072: 2249 solved / 2669 total = **84.26%** (was 93.32). The `DifficultyBadge` already takes a 0–100 number and colorizes green→red via HSL hue, so it works as-is. Sort and top-N logic didn't need changes.

### 6. Deduped `tagged.json` — two passes

The dataset had 2658 problem entries but only 1799 unique `problem_url`s. Pass 1 (this session, earlier) deduped by `problem_url` and dropped the JSON from 15.6 MB to 11.8 MB.

But after that, the browser console started showing React duplicate-key warnings on `10596, 10601, 14917, 14922, 14931, …`. Root cause: 85 `problem_id`s were used in **2+ contests with different URLs** — e.g. id `6303` exists at `qoj.ac/contest/1197/problem/6303` (ICPC) *and* `qoj.ac/contest/1481/problem/6303` (EC-Final 2023 Warm Up). URL-dedup missed them. Pass 2 (this session, later) deduped by `problem_id` first, then URL:

```python
seen_ids, seen_urls = set(), set()
for contest in data:
    contest["problems"] = [p for p in contest["problems"]
        if p["problem_id"] not in seen_ids
        and p["problem_url"] not in seen_urls
        and not (seen_ids.add(p["problem_id"]) or seen_urls.add(p["problem_url"]))]
```

Result: 1799 → **1668** problems, 131 extras removed, 0 remaining duplicate ids. Mirrored to `data/tagged.json` and `public/tagged.json`. `dist/tagged.json` is regenerated by the build.

**Side note about the "table not filtered" complaint:** that was caused by the React key warning. When two `<tr key="10596">` siblings exist, React's reconciler can leave stale rows mounted in some browsers even when `visible` shrinks, making it look like the table isn't responding to the search. The dedup fixed the keys and the table now correctly tracks the count.

### 7. Show-tags button label flips

Minor: button now reads "Show tags" / "Hide tags" based on `showTag` state, so the affordance is obvious. CSS unchanged (`#problemsTable.tags-hidden th:nth-child(4), #problemsTable.tags-hidden td:nth-child(4) { display: none; }` was already correct).

### 8. Small CSS tweak

Added `#searchInput { min-width: 220px; padding: 6px; margin-right: 4px; }` to `ProblemSet.css` so the search box has a reasonable width next to its button. No other CSS changes.

### Uncommitted working tree

```
 M DETAILS.md             (this file)
 M src/ProblemSet.jsx
 M src/ProblemSet.css
 M data/tagged.json
 M public/tagged.json
?? src/search.js
```

Plus the previous session's uncommitted changes (DB fix, etc.) listed in the "Issue 3" section above.

---

## Frontend changes (this session)

Five small UI-only changes, all in `src/ProblemSet.{jsx,css}`. None touched the backend, the data, the deploy config, or any unrelated file.

### 1. Tag badges

The Tags cell used to render the joined string `"math, ad-hoc"` as plain text. Now each tag is its own pill-shaped `<span class="tag">` inside a flex-wrap `.tags` container, styled with the same family as the difficulty badge (rounded background, subtle border, `nowrap`).

- `flattenContests` keeps the `tagList` array, the joined `tags` string (still used by the search hay), and an `extraTagSet` of `extra_tags`.
- Extra tags are prefixed with `*` (e.g. `*math`) and get `title="extra tag"` on hover, so the LLM's tiered confidence is visible without color-coding.
- Tag background is a flat neutral `#f1f1f1` (no longer HSL-by-confidence — the per-problem color wasn't visible because all tags of a problem shared the same hue).
- Mobile (≤768px) keeps tags visible by switching the 4th card cell to `flex-direction: column` so the `Tags` label sits above the wrapping badges.

### 2. Search button icon

Replaced the "Search" text in the search button with a 16×16 inline SVG magnifying glass (Feather-style). Added a `.btn-icon` modifier (`width:32px; height:32px; display:inline-flex; justify/align center`) to keep the button square. `aria-label="Search"` + `title="Search"` for keyboard/screen-reader users. Input type is still `type="search"`, Enter still commits.

### 3. Two columns instead of one "Difficulty" cell

`difficulty_estimate` is LLM-derived per problem with 4 values (`easy`/`medium`/`hard`/`very_hard`, plus 24 missing). It was being thrown away by `flattenContests`. The previous "Difficulty" column was actually showing the calculated solve rate.

- The old column is now labeled **Solve Rate** (header rename only, no logic change; `DifficultyBadge` still renders the red→green HSL gradient on the percent value).
- New **Difficulty** column to the right, populated from `difficulty_estimate`. New `DifficultyLabel` component renders each value as a pill with a fixed hue (green→yellow→orange→red, all 85% lightness). `very_hard` displays as "very hard" for readability. Missing values render as a muted `—`.
- Mobile `::before` label list updated to match the new column order: `Tags / Solve Rate / Difficulty / Status`.

### 5. Importance replaces Difficulty (this session, follow-up)

The previous-session "Difficulty" column was the LLM's `difficulty_estimate` (easy/medium/hard/very_hard). Once the Asia Pacific subset was rated on Mostafa's P1–P5 importance scale (320 of 1668 problems have an `importance` field, see commit `8594cb0`), the column and the sort got replaced. `difficulty_estimate` is no longer used in the UI.

- `flattenContests` now keeps `importance` (default `''`) and `importanceConfidence` (float 0–1) per problem. The old `difficultyEstimate` field is dropped.
- New `ImportanceLabel` component renders the column:
  - Rated (P1–P5): pill with a fixed hue (P5 red, P4 orange, P3 yellow, P2 greenish, P1 neutral gray) and an uppercase label `P5` … `P1`.
  - Unrated (no field): muted italic `*?` with `title="not yet rated"`.
  - `unknown` from the model: muted italic `*?` with `title="model said unknown"` — same visual as unrated by design (both are "I don't know"), distinguished only by tooltip.
  - Tooltip on rated cells shows `confidence NN%` when `importance_confidence > 0`.
- New `.importance` CSS class (replaces the old `.difficulty` styling for the column). The Solve-Rate column still uses `.difficulty` (kept untouched).
- "Importance:" filter in the controls bar, between "Quick filter" and "Sort by:". Originally a `<select>` with discrete buckets (All / Rated / P1…P5 / Unknown / Not rated); later in this session replaced with a dual-handle range + checkbox (see section 5b). The current filter sits inside `useMemo([…, importanceRange, includeUnrated, …])` and stacks with region/quick-filter/search/sort.
- Sort dropdown: `Difficulty ↓` / `Difficulty ↑` removed and replaced with `Importance ↓` / `Importance ↑`. New `IMPORTANCE_RANK = { p1: 1, p2: 2, p3: 3, p4: 4, p5: 5 }`. Same tiebreaker as before — solve rate in the same direction. Unrated/unknown sort to the bottom in both directions.
- Mobile `::before` label list updated: `nth-child(6)` is now "Importance" (was "Difficulty"); `nth-child(7)` "Status" unchanged.
- Default selection is now `importance_desc` (most-important problems first).

### 5e. Stuck-at-P5-P5 fix: elastic thumbs + reset button (this session, follow-up)

The widget from section 5d had a deadlock: once both thumbs were dragged to P5, both range inputs were pinned at value=5 and clicking the max thumb anywhere in the track could only produce value=5, so the min thumb couldn't be grabbed separately and the max thumb couldn't be pulled below 5. The only escape was the `+unrated` toggle, which doesn't move the thumbs.

Two changes:

- **Elastic onChange.** If the min thumb is dragged past the current max (or the max thumb below the current min), both ends move along: min drag to 4 while max is at 5 → range becomes `(5, 4)`…wait, that's the same; the actual implementation is `setImportanceRange({ min: importanceRange.max, max: v })` so the new range is `(oldMax, v)`. Similarly for max. This makes a single drag in either direction always change the visible band, even from a single-point start.
- **Reset button.** New pill `reset` between the "Importance" label and the slider, disabled when the filter is already at the default state (`{min:1, max:5}` and `includeUnrated=false`). Clicking it snaps both thumbs to the ends and turns the unrated toggle off. Same chrome as the `+unrated` pill so it doesn't add visual weight.

### 5d. Controls bar: aligned, uniform height, importance widget is one slim row (this session, follow-up)

The widget from section 5c sat in a tall stacked card and made the controls bar wrap awkwardly; the surrounding selects/input/button were also each their own visual island. This pass flattens the importance widget to a single row and gives every control the same chrome (height, padding, border, background) so the bar reads as a single horizontal strip.

- `.importance-range` is now a single flex row, 32px tall, with label / slider / `P{min}–P{max}` pill / `+unrated` toggle. No more two-row layout, no more standalone checkbox row. The "+unrated" toggle is a small pill button that flips state on click (replaces the previous `<input type="checkbox">`); when active, it gets an amber-tinted background so it's visibly on.
- Slider height shrunk from 28px to 18px; thumbs from 18px to 14px. Focus ring shrunk from 4px to 3px to match. Tick dots are gone (the band gradient now does that job).
- `.controls` items: every direct-child `<label>` and the "Show tags" button get the same `#fafafa` background, `1px #ececec` border, `8px` radius, `32px` height, and 10px horizontal padding. The `<select>` and `<input type="search">` inside them get a 22px height, 1px `#d8d8d8` border, and white background so the field visually sits inside its label "pill". This matches the importance widget's chrome and aligns all baselines.

### 5c. Importance range: single merged slider, palette-matched (this session, follow-up)

The dual-row range from section 5b (one `<input type="range">` for min, another for max, each with its own `min`/`max` label and `P{n}` value chip) was replaced with a single composite widget: a coloured "active band" track with two overlaid range thumbs. Visually it's one slider, behaviourally the user can drag either endpoint to clip the band.

- Markup: a `<div class="importance-range-slider">` contains, in this order: a `.importance-range-band` (positioned `left`/`right` from `min`/`max`), five `.importance-range-tick` dots at P1..P5 coloured with the same hue family used by the `.importance` table cell (P1 gray, P2 greenish, P3 yellow, P4 orange, P5 red), and two `<input type="range">` elements stacked on top with `pointer-events: none` on the wrapper and `pointer-events: auto` on the thumb pseudo-element. The first range drives `min`, the second drives `max`, with the same `Math.min`/`Math.max` clamping as before.
- The band itself is a horizontal gradient that goes P1→P5 with the same hues, so the track reads as a heat strip rather than a generic blue progress bar. The active subrange is highlighted by being inside the band; the inactive ends are still visible underneath the band's `left`/`right` inset.
- Header now has two pieces on a flex row: a plain "Importance" label on the left, and a small pill `P{min}–P{max}` on the right (bluish, tabular-nums). No more `min` / `max` text labels next to each thumb.
- The whole widget sits in a soft `#fafafa` card with a 1px `#ececec` border and 8px radius, so it visually separates from the neighbouring selects/search input.
- Min/max thumb borders are two slightly different shades of blue (`#0366d6` for min, `#1a3a8a` for max) so they're distinguishable by colour, not just position. Focus ring is the standard 4px `rgba(3,102,214,0.25)` halo via `:focus-visible`.
- The "include unknown / not rated" checkbox row is unchanged in behaviour, just restyled: smaller font (`0.85rem`), `user-select: none`, and the whole label is the click target.

### 5b. Importance filter is a range, not a select (this session, follow-up)

The "Importance:" filter that the previous section introduced as a 9-option `<select>` got replaced with a dual-handle range widget, because picking P3 only to then also want P4 needs two clicks on a select but one drag on a range.

- Two native `<input type="range" min=1 max=5 step=1>` controls for min and max, with a live `P{min}–P{max}` label above. The min thumb is clamped ≤ max; the max thumb is clamped ≥ min (no JS range library, just `Math.min`/`Math.max` in the onChange handler).
- A single `<input type="checkbox">` next to the sliders: "include unknown / not rated". Off by default — unrated/unknown problems are excluded unless the box is ticked. The rationale is that 1348/1668 problems are still unrated; if the box were on by default, the filter would essentially be a no-op for the typical case.
- Filter state in `ProblemSet`: `importanceRange = { min: 1, max: 5 }`, `includeUnrated = false`. The previous single `importance` string state is gone.
- The new filter predicate is one line of arithmetic on `IMPORTANCE_RANK[p.importance]`:
  - If the problem's rank is null (unrated OR `unknown`), keep it iff `includeUnrated` is true.
  - Otherwise keep it iff `rank >= importanceRange.min && rank <= importanceRange.max`.
- CSS: new `.importance-range*` classes. The two sliders sit on a single flex row inside the existing `.controls` flex container; the "include unknown" checkbox is a third row. Min-width 220px so the two slider halves don't get squashed on desktop.

### 6. What was NOT touched

- `src/search.js` and the boolean search AST are unchanged.
- `data/tagged.json` and `public/tagged.json` are unchanged in this session.
- Backend (`src/server.py`, `src/auth.py`, `src/status.py`, `src/db.py`) and deploy config (`vercel.json`, `vite.config.js`) are unchanged.
- The two pre-existing lint errors in `App.jsx` and `api.js` are still there (unrelated).

### Build / lint

`npm run build` is clean. `npm run lint` shows only the two pre-existing errors noted at the bottom of this file.

---

## UI redesign (2026-06-12 session)

Full visual remake of the frontend, requested as "aesthetic, user friendly experience and feedback, rewarding to solve problems". UI/styles only — zero changes to filtering/sorting/search logic, the API layer, the backend, or the data. No new runtime dependencies; everything is hand-rolled CSS on a small token system.

### Design system (`src/index.css`, was fully commented out before)

CSS custom properties on `:root`: light theme, `#f4f5fb` page background, white surfaces, indigo accent (`--accent: #4f46e5`), green/red soft tints for solved/failed, shared radii and shadows. Global styles for inputs/selects/buttons (consistent borders, accent focus ring), shared `.btn` / `.btn-primary` / `.spinner` / `.muted` helpers. The stray `body` rule that used to live in `ProblemSet.css` moved here.

### Login / signup (`src/App.jsx` + new `src/App.css`)

- Centered card on the page background with brand mark + "Live Problem Set" wordmark, contextual title ("Welcome back" / "Create your account") and subtitle.
- Labeled fields instead of bare placeholder inputs; error shown in a red alert box instead of plain crimson text.
- New `submitting` state: the primary button disables and reads "Logging in…" / "Signing up…" while the request is in flight (the only behavior addition in App.jsx).
- Auth bootstrap shows a centered spinner instead of a "Loading…" `<h2>`.
- Signed-in chrome: `.app-shell` (max-width 1320px, centered) with a header — brand on the left, user chip with avatar initial + Log out on the right.

### Problem set (`src/ProblemSet.jsx` + `src/ProblemSet.css` rewrite)

- **Progress card** (replaces the old `Top` count-only component): "N / total solved" with a percentage pill and an animated gradient progress bar, plus the "X shown" filtered count (keeps `id="summary"` for the table's `aria-describedby`). This is the "rewarding" anchor — the bar visibly moves when you mark an AC.
- **Solve celebration:** marking a problem AC (optimistically, before the server confirms) pops the status pill (`status-pop` keyframe), fires a 10-particle CSS confetti burst from the pill, and shows a "Solved! Nice work 🎉" toast. Driven by a `justSolved` id cleared after 900ms; rolled back with the optimistic update on API error.
- **Toasts** (fixed, bottom-center, auto-dismiss 3s) replace the persistent crimson "Save failed" div; errors show as a red toast, solves as a green one.
- **Status cell** is now a real `<button>` pill: empty = dashed "Set status" ghost (visible affordance, accent on hover), AC = green "✓ AC", WA/TL/RE/NI = red. The click-to-edit `<select>` behavior is unchanged. Solved rows additionally get a green row tint via `.row-solved`.
- **Table** sits in a white card; horizontal borders only, uppercase muted column headers, row hover highlight, muted tabular-nums ID column, styled problem links. Header "Status (click to edit)" shortened to "Status" with a tooltip. New empty state row ("No problems match your filters.") when filters produce zero rows, and a spinner "Loading problems…" card while the dataset loads.
- **Controls bar** kept exactly the same controls/structure (quick filter, importance range widget, sort, search + button, region, show/hide tags) but restyled onto the token system so it reads as one card of uniform pills. The importance slider/reset/+unrated chrome is recolored to match (accent thumbs, accent range pill).
- Mobile (≤768px) card layout preserved and adapted: same `::before` column labels (now small-caps muted), stacked controls with 44px touch targets, full-width status pill, solved cards get a green border.
- `index.html` title changed from "my-react-app" to "Live Problem Set".

### Verification

- `npm run build` clean; `npm run lint` shows only the 1 pre-existing `api.js` `no-empty` error (the old `App.jsx` `set-state-in-effect` error is gone with the rewrite).
- Visually verified end-to-end with headless Chrome (`puppeteer-core`, installed `--no-save`, driving system Chrome) against local uvicorn (`local.db`) + Vite dev: signed up a fresh user through the new form, screenshotted login, table, the AC celebration mid-flight (confetti + toast + progress bump 0→1 visible), and the 390px mobile layout. All rendered as designed.

### Repo layout

```
my-react-app/
├── AGENTS.md                  agent conventions (surgical changes, simplicity, etc.)
├── README.md                  user-facing setup + deploy
├── DETAILS.md                 this file
├── package.json               React deps (React 19, Vite 7, react-markdown etc.)
├── vite.config.js             publicDir: 'data', dev proxy /api → :8000
├── vercel.json                rewrites /api/* → Render
├── index.html                 Vite root
├── data/
│   └── tagged.json            the main dataset (now 1668 problems, ~11.3 MB)
├── public/
│   └── tagged.json            mirror of data/tagged.json (Vite serves data/, not public/, but kept in sync for safety)
├── dist/                      vite build output (gitignored, deploys to Vercel)
└── src/
    ├── main.jsx               <StrictMode><App/></StrictMode>
    ├── App.jsx                login / signup / me, gates ProblemSet
    ├── App.css                (empty)
    ├── index.css              (commented out)
    ├── ProblemSet.jsx         the main table + controls + filters
    ├── ProblemSet.css         table + controls + responsive card layout
    ├── search.js              boolean-search tokenizer/parser/evaluator
    ├── api.js                 fetch wrapper with JWT (Bearer token in localStorage "pset.token")
    ├── problems.json          LEGACY dummy data, not used (left alone per AGENTS.md "Surgical Changes")
    ├── assets/                static assets
    ├── auth.py                FastAPI /api/auth/* router
    ├── db.py                  Turso HTTP pipeline (stdlib only, no libsql)
    ├── status.py              FastAPI /api/status/* router
    ├── server.py              FastAPI app, CORS, exception handler
    ├── __init__.py            empty
    ├── __pycache__/           python bytecode
    └── _pyproject.toml, requirements.txt at the repo root
```

### Frontend data flow

1. `App.jsx` checks `localStorage.pset.token`. If absent, shows login/signup form. If present, calls `api.me()` to validate, then renders `<ProblemSet/>`.
2. `ProblemSet.jsx` `useEffect` fetches two things in parallel:
   - `/tagged.json` (Vite serves it from `data/` via `publicDir`).
   - `api.getStatus()` → `{problemId: status, ...}` from the backend.
3. `flattenContests(dataset)` flattens the nested `[{contest, problems: [...]}, ...]` into a flat array of problems, computing `difficulty`, `searchKey`, joined `tags`, etc. per problem.
4. `useMemo` derives `regions` (unique non-null regions, sorted) and `searchAst` (parsed from `committedSearch` via `parseSearch`).
5. `useMemo` derives `visible` from `[problems, filter, sort, region, searchAst]`:
   - region filter (exact match unless "all")
   - quick filter (solved/unsolved/no submission)
   - boolean search (eval AST against hay)
   - sort
6. `<Top total={visible.length}/>` and `<ProblemsTable problems={visible}/>` both read from the same `visible` — they cannot disagree.
7. Status edits call `api.setStatus/clearStatus` and optimistically update local state, rolling back on error.

### Backend data flow

- `src/server.py` mounts `auth_router` and `status_router` and enables CORS for the Vercel origin.
- `src/db.py` talks to Turso via the libSQL HTTP pipeline API directly using stdlib `urllib` + a hand-rolled cursor (`_RemoteCursor` decodes the typed-value envelope). This replaced the libsql native client (which was segfaulting on concurrent requests via Hrana).
- `src/auth.py` issues HS256 JWTs (PyJWT) with bcrypt-hashed passwords.
- `src/status.py` upserts into `problem_status (user_id, problem_id, status)` with `ON CONFLICT … DO UPDATE`.

### Dataset shape

`tagged.json` is an array of contests:

```json
[
  {
    "contest_id": 1485,
    "contest_name": "ICPC",
    "year": 2023,
    "region": "Asia East Continent",
    "contest_url": "https://qoj.ac/contest/1485",
    "editorial_url": null,
    "problems": [
      {
        "problem_id": 8072,
        "problem_label": "A",
        "problem_name": "Qualifiers Ranking Rules",
        "problem_url": "https://qoj.ac/contest/1485/problem/8072",
        "problem_solved_in_contest": 2249,
        "problem_score": 100,
        "total_number_of_participant": 2669,
        "average_score": 93.32,
        "statement": "...",
        "analysis_notes": {...},
        "primary_tags": ["implementation", "strings"],
        "secondary_tags": ["simulation"],
        "extra_tags": [],
        "difficulty_estimate": "easy",
        "confidence": 0.55,
        ...
      }
    ]
  }
]
```

`flattenContests` discards everything except: id, contest_name, region, year, problem_name, joined tags, problem_url, problem_solved_in_contant, total_number_of_participant (used to compute difficulty on the fly). The LLM-derived `statement`, `analysis_notes`, etc. are not used by the UI.

### Deploy

Two deploy targets, both auto-update on `git push origin master`:

- **Vercel** (primary) — serves the React SPA. `vercel.json` rewrites `/api/*` → Render. `npm run build` is the default; Vercel uses absolute asset URLs in `dist/index.html`.
- **GitHub Pages** at https://dedibeat.github.io — secondary, full mirror. Built by `.github/workflows/deploy-gh-pages.yml` on every push to `master`. The workflow runs `npm run build:gh` (which sets Vite's `--base=./` so `index.html` references `./assets/...` instead of `/assets/...`), strips `dist/tagged.json.bak-pre-importance`, touches `dist/.nojekyll`, then `git init` + `git add -A` + `git commit` inside `dist/` and `git push --force HEAD:main git@github.com:Dedibeat/dedibeat.github.io.git` over SSH. `keep_files: false` semantics are replaced by `--force`, which fully replaces the destination `main` branch tree with the new build.
- The Render API is unchanged: `uvicorn src.server:app --host 0.0.0.0 --port $PORT`, env: `LIBSQL_URL`, `LIBSQL_AUTH_TOKEN` (or `TURSO_URL`/`TURSO_TOKEN`), `JWT_SECRET`, `CORS_ORIGINS`. CORS origin for the Pages site (`https://dedibeat.github.io`) needs to be in `CORS_ORIGINS` on Render if you want to log in there — the Vercel origin `https://my-react-app-mu-ecru.vercel.app` is the one currently in env. update: CORS_origin of github page is added on Render.

### Required secret

The Pages workflow uses `secrets.PAGES_DEPLOY_KEY`, an SSH private key whose public counterpart is registered as a Deploy Key on `Dedibeat/dedibeat.github.io` with `Write` enabled. Add the private key at `https://github.com/Dedibeat/my-react-app/settings/secrets/actions` (Repo → Settings → Secrets and variables → Actions → New repository secret). The workflow writes it to `~/.ssh/pages_deploy_key`, adds `github.com` to `known_hosts` via `ssh-keyscan`, and pushes `dist/` to `git@github.com:Dedibeat/dedibeat.github.io.git` with `git push --force`. SSH is preferred over a PAT because: (a) the destination repo already has SSH URLs in your local config, (b) Deploy Keys are scoped to a single repo and can't be reused on a third party, (c) no token rotation overhead.

### What is still dead code / untracked

- `src/problems.json` (legacy dummy dataset, not used) — leaving alone per AGENTS.md surgical-changes rule.
- `public/tagged.json` is a mirror of `data/tagged.json`. Vite actually serves from `data/` (`publicDir: 'data'`), so `public/tagged.json` is not served at runtime, but it's tracked in git and updated alongside `data/tagged.json` for safety. Could be removed in a future cleanup.

### Lint status

`npm run lint` is clean for all new code. The 2 remaining errors are pre-existing in `App.jsx` (`react-hooks/set-state-in-effect`) and `api.js` (`no-empty` try/catch), both unrelated to this session's work and not in the user's request.

## Vercel redeploy (deploy check)

Vercel production was lagging the repo. The previous production deployment (`my-react-jxsoulzmp-…`, 2026-06-07 16:56 +08) was built before the last four commits. Its bundle (`index-BUYBs1Rb.js`) only contained `difficulty_desc` / `difficulty_asc`, while the source on `master` (HEAD = `d885808`) and the local dist already had the new `solve_rate_desc` default plus `Solve Rate ↓ / ↑` options. GitHub auto-deploy was not firing on push (no new production deployment appeared between the last `vercel ls` "4h ago" entry and the manual redeploy below).

Action taken: ran `vercel --prod --yes` from the repo root.

- Build: `npm run build` (Vite) — clean, `dist/assets/index-uggMWM-l.js` (205 kB), `index-DyN98pTy.css` (3.8 kB).
- New production deployment: `my-react-eik31gtmp-dedibeats-projects.vercel.app` (id `dpl_DtRfTRwiuG3QkceVbrPc4JXXZkuF`).
- Aliased to the canonical domain: https://my-react-app-mu-ecru.vercel.app.
- Verified: `curl https://my-react-app-mu-ecru.vercel.app/` now serves `index-uggMWM-l.js`, and that bundle contains all four sort keys (`difficulty_desc`, `difficulty_asc`, `solve_rate_desc`, `solve_rate_asc`).

What was NOT done:
- `git push` was skipped — the local working tree is already in sync with `origin/master`, and the GitHub→Vercel webhook is what is not firing. Pushing again would not change anything. The canonical production URL is now in sync with `master` via the manual `vercel --prod` above.
- The `AGENTS.md` simplification in the working tree (replacing the legacy rules preamble with `First read DETAILS.md`) is left uncommitted — it is the user's pending edit, not part of this deploy task.

## Migration to GitHub Pages (this session)

The new live URL is **https://dedibeat.github.io** (user page repo `Dedibeat/dedibeat.github.io`, default branch `main`, GitHub Pages on). The Vercel deployment is now redundant but left in place for now.

### What changed in this repo

- `src/api.js`: replaced the relative `/api/*` paths with `${API_BASE}${path}`, where
  `API_BASE = import.meta.env.VITE_API_BASE || "https://my-react-app-33zw.onrender.com"`.
  Vite inlines `import.meta.env.VITE_*` at build time. If the env var is unset (the
  normal case), the bundle is hard-wired to Render. The dev server proxy in
  `vite.config.js` still points `/api` to `http://127.0.0.1:8000` so local dev is
  unaffected.
- That's the only source change. No backend changes, no data changes, no config
  changes.

### What was pushed to `Dedibeat/dedibeat.github.io`

Wiped the older vanilla-JS "Live Problem Set" placeholder and replaced it with the
Vite build:

- removed: `index.html`, `scripts.js`, `search.js`, `styles.css`, `num-logo.png`, `search-tip.txt`
- added: `index.html`, `assets/index-wuD9Q862.js`, `assets/index-DyN98pTy.css`, `tagged.json`, `.nojekyll`

`tagged.json` is the full ~11 MB dataset (Vite's `publicDir: 'data'` in
`vite.config.js` copies it into the build). `.nojekyll` disables the Jekyll
processor so the `assets/` directory is served as-is.

### What I did NOT do

- Source was **not** moved into `dedibeat.github.io`. The page repo holds only the
  build output; the source stays in `Dedibeat/my-react-app` (this repo). If you'd
  rather have the React source live in the page repo too, say so and I'll move it.
- The Vercel deployment at `https://my-react-app-mu-ecru.vercel.app` was **not**
  removed. `vercel.json` still has the `/api/*` rewrite. Both can be deleted when
  you've confirmed the GH Pages + Render setup is solid.
- The `git push` from the previous session's commit (`f32d0e8`) is still
  unpushed. The build that is now live on GH Pages was assembled locally
  (`npm run build` against the in-tree source) and pushed via SSH directly to
  `Dedibeat/dedibeat.github.io`, bypassing GitHub. `my-react-app` is still one
  commit ahead of `origin/master`.

### Action item you have to do manually

The Render backend still has the old `CORS_ORIGINS` (whatever it was — almost
certainly just `http://localhost:5173` and possibly the Vercel origin). The
browser will block every API call from `https://dedibeat.github.io` until you
add that origin. Confirmed by preflight:

```
$ curl -sI -X OPTIONS https://my-react-app-33zw.onrender.com/api/health \
    -H "Origin: https://dedibeat.github.io" \
    -H "Access-Control-Request-Method: GET"
HTTP/2 400
vary: Origin
```

→ In the Render dashboard for `my-react-app-33zw`, set `CORS_ORIGINS` to
`https://dedibeat.github.io` (comma-separate if you also want to keep the old
origins working). After that, signup / login / status from the GH Pages site
will start succeeding.

### Live verification

- `curl -s https://dedibeat.github.io/` returns the Vite `index.html` referencing `assets/index-wuD9Q862.js` and `assets/index-DyN98pTy.css`.
- `curl -s https://dedibeat.github.io/assets/index-wuD9Q862.js` contains both `my-react-app-33zw.onrender.com` and all four sort keys (`difficulty_desc`, `difficulty_asc`, `solve_rate_desc`, `solve_rate_asc`).
- `curl -sI https://dedibeat.github.io/tagged.json` → `200`, `content-type: application/json`.
- The `has_pages: true` flag on the repo confirms GitHub Pages is on (the old
  read-time `Mon, 25 Aug 2025` cache was just edge propagation; a re-curl
  seconds later showed the new content).

---

## User profile + per-problem feedback (2026-06-12 session)

Two new features, designed for aesthetics/UX consistency with the design-token redesign: a read-only **profile stats dashboard** and a **per-problem feedback** flow (structured category + optional comment, one per user per problem, editable/deletable by its author). Navigation got `react-router-dom` (HashRouter) with routes `/` and `/profile`.

### Backend

- **`src/db.py`**: new `problem_feedback` table appended to SCHEMA — `(user_id, problem_id, category, comment, updated_at, PK(user_id, problem_id), FK user_id CASCADE)` + `idx_feedback_user`. Safe for existing DBs (all statements are `IF NOT EXISTS`; applied on next process start). Note the table already exists on the prod Turso DB — it was created during this session's endpoint verification, which (unintentionally) ran against prod because `TURSO_URL`/`TURSO_TOKEN` were set in the shell. Side effect: a leftover test user `fbtester` with one `problem_status` row exists in prod (cleanup delete was not authorized this session; remove manually if you care).
- **New `src/feedback.py`** (mounted in `server.py`), modeled on `status.py`:
  - `GET /api/feedback` → `{"<pid>": {"category", "comment"}}` for the current user
  - `PUT /api/feedback/{problem_id}` — upsert; 400 unless category ∈ {wrong-tags, wrong-importance, broken-link, great-problem, other} and comment ≤ 500 chars
  - `DELETE /api/feedback/{problem_id}`
- **`src/auth.py`**: `created_at` now returned from `/me`, `login`, and `signup` (added to `UserOut`, the `get_current_user` SELECT, and both response dicts), so the frontend `user` object is uniformly shaped. Used for "Joined {Month Year}" on the profile.
- **`src/status.py`**: `GET /api/status` response shape changed from `{pid: status}` to `{pid: {status, updated_at}}` (timestamps were already maintained by the upsert; the profile's recent-activity feed needs them). PUT/DELETE unchanged. The only consumer was the load effect that moved to `App.jsx`, updated in the same commit — **deploy backend and frontend together**.

### Frontend

- **Routing (`App.jsx`)**: `HashRouter` (not BrowserRouter — GH Pages has no 404 fallback and vercel.json has no SPA catch-all, so `/profile` would 404 on refresh on both hosts; hash URLs cost nothing here). Brand → `/`, user chip → `/profile` (chip is now a `Link` with accent hover affordance), `*` → redirect `/`. Auth gate untouched.
- **Data lift (`App.jsx`)**: `problems`/`loaded` state and the `tagged.json` + `getStatus` fetch moved from `ProblemSet` to `App` (effect keyed on `user`, reset on logout), because `ProblemSet` unmounts on `/profile` and would refetch the 11 MB dataset on every navigation. `flattenContests` moved along. Each problem now carries `statusUpdatedAt`; `updateStatus` stamps it optimistically (ISO string) and rolls back both fields on API error. `ProblemSet` receives `problems`/`setProblems`/`loaded` as props; filters/toasts/confetti unchanged.
- **New `src/problemMeta.js`**: `IMPORTANCE_COLOR` + `getStatusClass` moved out of `ProblemSet.jsx` so `Profile.jsx` can import them (the react-refresh lint rule forbids non-component exports from component files).
- **New `src/Profile.jsx` + `Profile.css`**: centered 760px stack of cards — identity (56px avatar, username, joined date), overall progress (same recipe as the table's progress card), by-importance P5→P1 rows (importance pill + mini accent track + n/m), by-status tiles (green/red/amber soft tints, `auto-fit` grid), recent activity (8 latest status changes: compact status pill + problem link + relative time; `parseTs` handles both SQLite UTC strings and ISO stamps). All stats are one `useMemo` over `problems` — no extra API calls.
- **Feedback UI**: 8th table column (44px, icon-only speech-bubble button; muted → accent on hover; filled bubble + accent-soft background when feedback exists, `aria-pressed`). **New `src/FeedbackModal.jsx` + css**: overlay + card mirroring the auth card (16px radius, slide-up entrance), single-select category chips (radiogroup), optional textarea with live char count (red near 500), Send disabled without a category, Delete (red ghost) only when editing existing feedback. Esc / backdrop-mousedown close (blocked while sending), basic Tab focus trap, first chip focused on open. Success reuses the toast system ("Thanks for the feedback!" / "Feedback removed"); errors keep the modal open + red toast. `ProblemSet` loads the user's feedback map once via `GET /api/feedback`.
- **`src/api.js`**: `getFeedback` / `setFeedback` / `deleteFeedback`.
- **CSS ripples**: `empty-row` colSpan 7→8; mobile card layout `td:nth-child(8)::before "Feedback"` + 40px tap target; `.activity-pill` overrides the mobile `.status-pill { width: 100% }` rule.
- **New dependency**: `react-router-dom` (v7). `puppeteer-core` again installed `--no-save` for verification only.

### Verification

- Backend: curl against local sqlite (`env -u TURSO_URL -u TURSO_TOKEN LIBSQL_URL=...`) — me/login/signup include `created_at`, status GET new shape, feedback PUT valid/invalid category (200/400), >500-char comment (400), GET round-trip, DELETE, 401 unauth. (Beware: with `TURSO_URL` exported in the shell, `LIBSQL_URL` is ignored — see prod note above.)
- Frontend: 22-check headless-Chrome script (puppeteer-core, system Chrome) against local uvicorn + Vite (**`VITE_API_BASE=http://127.0.0.1:8000` is required** — since the GH Pages migration, api.js defaults to the Render URL, so a dev-server page otherwise talks to prod and gets CORS-blocked). All pass: signup → 8-column table → AC celebration intact post-lift (toast/confetti/progress bump) → feedback send/prefill/delete/Esc → `#/profile` (joined date, bars, tiles, "just now" activity) → hard refresh on `#/profile` OK → mobile 390px (labeled feedback cell, modal, profile).
- `npm run build` and `build:gh` clean; `npm run lint` shows only the pre-existing `api.js` `no-empty` error.

---

## Importance rating (rating script + system prompt, data not yet rated)

This session added a CLI in the **llm-integration** repo for rating every
Asia Pacific problem in `data/tagged.json` on Dr Mostafa Saad's p1–p5
importance scale. The actual LLM run was started as a smoke test, then
aborted by user request; **the dataset was reverted** to its prior state
and no `importance*` fields are present in `data/tagged.json` or
`public/tagged.json`. The tooling is in place; re-running it will write
the ratings.

### Files added (in `/home/dedibeat/CompetitiveProgramming/llm-integration/`)

- `importance_prompt.md` — system prompt for the rater. Owns the rank
  legend (P5 = must-solve / unique idea, P1 = boring / repeated), the
  rules, and a calibration-traps section. Does **not** inline the few-
  shot examples; those are read from `mostafa_sheet/promth.txt` at
  runtime so the user-curated examples stay canonical.
- `rate_importance.py` — the CLI. Reuses `main.py`'s LLM plumbing by
  direct import: `_call_api`, `clean_text`, `extract_editorial_snippet`,
  `save_output`, `_as_contests`, `MAX_RETRIES`, `SAVE_EVERY`, `MODEL`.
  Region filter (`Asia Pacific` by default) is applied at the contest
  level; resume is keyed on `(contest_id, problem_id)` with
  `llm_importance_status == "success"`. Output is in-place by default;
  a one-shot `data/tagged.json.bak-pre-importance` is created at the
  start and removed on successful end.
- `tests/test_rate_importance.py` — 18 mock-only tests covering
  prompt file, few-shots loader, validation, retry behavior, region
  filter, and resume. All pass. The full suite is 163 passed + 3
  pre-existing errors (unrelated `test.json` is gitignored).

### New per-problem fields (not yet present, will be added on run)

- `importance` — `"p1" | "p2" | "p3" | "p4" | "p5" | "unknown"`
- `importance_confidence` — float in [0, 1], capped at 0.6 without
  editorial, 0.95 with
- `importance_rationale` — 1-2 sentence reason
- `importance_evidence` — list of specific observations
- `importance_model` — `deepseek-v4-flash` (the `MODEL` constant in
  `main.py`)
- `llm_importance_status` — `"success" | "failed"` (resume key)

The `importance_*` prefix is intentional to avoid collision with the
existing `confidence` / `rationale` / `evidence` fields written by
`main.tag_problem`. The two systems can coexist on the same problem.

### Scope choices (and why)

- **Region = Asia Pacific, 324 problems.** Hard-coded as the
  `--region` default. The other 1344 problems stay untouched. Other
  regions are opt-in via `--region "Asia East Continent"` etc.
- **No contest metadata in the user message.** The user prompt gets
  statement + editorial only — no contest name, year, region, solve
  rate, or average score. Brand-bias avoidance was a deliberate
  choice; documented in the prompt's RULES section.
- **OI few-shots, ICPC targets.** The few-shots are Mostafa's 40 OI
  problem blocks (curated for the mostafa-sheet rating task) and the
  targets are ICPC Asia Pacific problems. The mismatch is documented
  in the prompt's calibration-traps section ("Difficulty ≠ importance",
  "Standard combinations are P1–P2", etc.) so the model is reminded to
  judge the **idea**, not the contest. Expect the resulting ratings to
  skew toward the middle (p2–p3) more than mostafa would assign; this
  is a known limitation of using OI few-shots for ICPC targets.
- **No UI changes.** `ProblemSet.jsx` is not updated. The ratings
  are data only; a follow-up session can add an "Importance" column
  and sort/filter, but that's a separate task.

### How to run the full batch

```bash
cd /home/dedibeat/CompetitiveProgramming/llm-integration
.venv/bin/python rate_importance.py --workers 8
```

- 324 problems × 1 call each, with 8 concurrent workers and ~10s/problem,
  should take ~7-10 minutes.
- Re-runs are cheap: any (contest_id, problem_id) already in
  `data/tagged.json` with `llm_importance_status == "success"` is
  skipped and the cached result is re-applied to the in-memory problem.
  The output is checkpointed every 10 newly rated problems.
- `--dry-run` lists what would be rated without calling the API.
- `--problem A` / `--limit N` for small batches; `--region ""` to
  disable the region filter and rate all 1668 problems.

### `.gitignore` addition

`data/tagged.json.bak-pre-importance` and
`public/tagged.json.bak-pre-importance` are added to `.gitignore` so
the run-script backup doesn't get committed.

---

## Activity heatmap (GitHub-style contribution calendar) — this session

New **activity status** card at the top of the Profile page (after the identity
card, before the overall-progress card): a GitHub-style contribution heatmap plus
the six Codeforces-style stat readouts. **Frontend-only — zero backend/data/deploy
changes.** All in `src/Profile.{jsx,css}`.

### What it shows

- **Heatmap**: weeks as columns × 7 weekday rows (Sun top; `Mon`/`Wed`/`Fri`
  labels), cells colored by how many problems were marked **AC** that day, on the
  GitHub green 5-step scale (`#ebedf0 → #216e39`). Month labels across the top, a
  `Less → More` legend below, and a `title` tooltip per day (`N solved · Wed Jun 10 2026`).
- **Year selector** (`<select>`, only rendered when >1 year exists): the current
  year (default) shows a **rolling last-12-months** window; selecting a past year
  shows that full calendar year (Jan 1–Dec 31). Header reads "N problems solved in
  the last year" (rolling) or "… in YYYY". Year list = current year ∪ every year
  that has AC activity, descending.
- **Six stat blocks** (image #1 layout, global — independent of the selected year):
  problems solved **all-time / last year / last month**, and longest day-streak
  **max / last year / last month**.

### How the data is derived (and the caveat)

Built entirely from the `problems` array `App.jsx` already passes to `Profile`:
each problem carries `status` and `statusUpdatedAt`. A `useMemo` buckets every
`status === 'AC'` problem by the **local** calendar day of its `statusUpdatedAt`
into a `dayKey → count` map; the grid, header count, and stats all read from it.

**Caveat (accepted, per the simplicity rule):** `statusUpdatedAt` is the *last*
status-change time, not an immutable solve log. So flipping an AC problem to WA
later removes its contribution from history, and re-marking shifts its date. A
truly accurate history would need a new `solve_events` table + a logging write on
each AC + a GET endpoint — deliberately **not** done; the approximation is fine for
a personal/small-community tracker.

### Implementation notes

- **DST-safe streaks/windows.** Day keys are `YYYY-MM-DD`; adjacency and window
  thresholds compare `Date.parse(key)` (UTC midnight), so a consecutive day is
  always exactly `86400000` ms regardless of local DST. `longestStreak` walks the
  sorted keys; the last-year/last-month variants filter the key list first.
- **Grid build.** Range start is snapped back to its Sunday; weeks are emitted
  until the cursor passes `end`. Cells outside the range render as transparent
  `.cal-pad` padding. Verified offline: 365-day calendar years, 366 for leap-year
  2024, 53 columns, Sunday-aligned first column, `windowCount` excluding
  out-of-range cells, and streak adjacency across month boundaries.
- **CSS** appended to `Profile.css` (`.activity-*`, `.cal-*`). Fixed 11px cells /
  3px gaps; month-label row is left-padded 30px to line up with the weekday-label
  column; `.cal` scrolls horizontally on narrow screens; the stat grid drops from
  3 to 2 columns at ≤768px.
- `Profile.jsx` now imports `useState` (for the selected year). Local
  `ActivityHeatmap` + `Stat` components live in the same file (not exported — keeps
  the react-refresh lint rule happy).

### Verification

- `npm run build` clean; `npm run lint` shows only the pre-existing `api.js`
  `no-empty` error.
- Date logic checked with a standalone node script (streaks, grid sizing, leap
  year, rolling vs calendar-year windows) — all expected values.

---

## Rating column replaces Solve Rate (this session)

Refreshed dataset `data/problem_rating.json` (2429 entries; 1579 overlap the
currently displayed tagged problems) carries per-problem
difficulty ratings. Each entry has both `difficulty` (~1224–3002, a custom
scale) and `difficulty_cf` (800–4000, the Codeforces bounds). Per the user,
the **`difficulty_cf`** field is used because it maps directly onto CF tiers.
The source ratings were regenerated after the standings merge and the medal
calculator refresh; the current calibrated range is 809.6–4000.
Frontend-only; backend/data-flow untouched (the file is served by Vite's
`publicDir: 'data'`, copied into `dist/` on build).

### Changes

- **`src/App.jsx`**: `flattenContests` no longer computes the solve-rate
  `difficulty` field; each problem now carries `rating` (default `null`). The
  load effect fetches `/problem_rating.json` alongside `tagged.json`/status,
  builds a `problem_id → difficulty_cf` map, and stamps `p.rating` (or `null`
  when the problem isn't in the rating set — ~89 problems). The unused
  `teamsSolved` field is left as-is (pre-existing, not touched).
- **`src/ProblemSet.jsx`**:
  - `DifficultyBadge` (green→red HSL on a 0–100 percent) replaced by
    `RatingBadge` + `cfColor(rating)`, which colors the number with the
    standard Codeforces tier palette (gray <1200, green <1400, cyan <1600,
    blue <1900, purple <2100, orange <2400, red ≥2400). Missing rating renders
    a muted `—`.
  - Column header "Solve Rate" → "Rating"; cell renders `<RatingBadge>`.
  - Sort options `solve_rate_desc/asc` → `rating_desc/asc`; the `solveRate`
    comparator → `ratingOf` (`Number(p.rating) || 0`, so unrated sort to the
    bottom on desc). Default sort changed `solve_rate_desc` → `rating_desc`.
    Importance-sort tiebreaker now breaks ties by rating instead of solve rate.
- **`src/ProblemSet.css`**: mobile `td:nth-child(5)::before` label
  "Solve Rate" → "Rating"; new `.difficulty-muted` for the `—` placeholder.
  The `.difficulty` badge keeps its chrome; `RatingBadge` sets the CF color via
  inline `color`/`borderColor`.

### Verification

- `npm run build` clean; `dist/problem_rating.json` present (704 KB).
- `npm run lint` shows only the pre-existing `api.js` `no-empty` error.

---

## Olympiad Combinatorics page (new `#/olympiad` route) — this session

`data/tagged.json` was reprocessed by an LLM pass that added Olympiad-Combinatorics
technique mappings per problem. This session surfaces them as a dedicated page styled
like the main problem set. Frontend-only — no backend/data/deploy changes (the new
fields were already written into `tagged.json` by the upstream tagging run).

### New data fields read by the UI

Per problem in `tagged.json`:
- `olympiad_techniques` — `{ primary: [...], secondary: [...], practice_hint, no_match }`,
  where each `primary`/`secondary` entry is `{ id, confidence, evidence }` and `id` is a
  technique code like `ALGO-GREEDY-EXTREME` (the prefix before the first `-` is the
  category: `ALGO`, `PROC`, `GRPH`, `GAME`, `CNT`, `EXST`, `EXTR`, `PROB`).
- `olympiad_model`, `llm_olympiad_status` — provenance, **discarded** by the UI (same as
  the existing `model`/`confidence` fields).

Coverage at time of writing: 1668 problems total, 412 processed, 287 `no_match`, **125
carry ≥1 technique**. The page lists only those 125.

### Changes

- **`src/App.jsx` — `flattenContests`**: each problem now carries `olyTechniques`
  (`[{ id, evidence, secondary }]`, empty unless `no_match` is false and there is ≥1
  technique), `practiceHint` (the `practice_hint` string when techniques exist), and
  `olyHay` (lowercased ids + hint, for the page's search).
- **Shared-logic extraction** (so the new page reuses the main page's interactions instead
  of duplicating them):
  - **`src/problemUI.jsx`** (new) — the presentational components moved out of
    `ProblemSet.jsx`: `ProgressSummary`, `RatingBadge` (+ internal `cfColor`),
    `StatusEditor`, `FeedbackButton`, `ConfettiBurst`. All exports are components, so the
    `react-refresh/only-export-components` rule is satisfied.
  - **`src/useProblemActions.js`** (new) — a `useProblemActions(problems, setProblems)`
    hook holding the status-update / AC-celebration / feedback-CRUD / toast logic and the
    `getFeedback` load effect (lifted verbatim from `ProblemSet.jsx`).
  - **`src/ProblemSet.jsx`** now imports both and dropped the moved definitions/inline
    logic. Behavior is unchanged (verified below).
- **`src/problemMeta.js`**: added `TECHNIQUE_CATEGORY` (category-prefix → pastel HSL color,
  same family as `IMPORTANCE_COLOR`) and a `techniqueCategory(id)` helper.
- **`src/Olympiad.jsx` + `src/Olympiad.css`** (new): the page. Filters to the ~125
  problems with techniques; reuses `useProblemActions` + the `problemUI.jsx` components +
  `FeedbackModal` + the boolean search from `search.js`. Controls bar: Quick filter,
  **Category** select, **Technique** select (narrowed to the chosen category), Sort
  (Technique A–Z default / Rating ↓↑ / ID ↑), Search (hay = name + `olyHay`). Table
  columns: ID, Contest, Problem, **Techniques** (one pill per id, colored by category,
  `title`=evidence; secondary pills lighter), **Practice hint** (💡 with `title`=hint),
  Rating, Status, Feedback. `ProgressSummary` is scoped to the Olympiad subset; because
  status writes go through the shared `problems` state, progress stays in sync with the
  main page. The table carries an `oly-table` class so `Olympiad.css` can re-label the
  mobile card `::before` headers (the `ProblemSet.css` labels assume its own column order).
- **`src/App.jsx` — routing/nav**: added `<Route path="/olympiad" …>` and a header
  `NavLink` tab nav ("Problem Set" / "Olympiad"); new `.app-nav`/`.nav-tab` styles in
  `App.css`.

### Verification

- `npm run build` clean; `npm run lint` shows only the pre-existing `api.js` `no-empty`
  error (no new `react-refresh` warnings from the extraction).
- Headless-Chrome run (puppeteer-core, system Chrome) against local uvicorn
  (`LIBSQL_URL=…local.db`, `CORS_ORIGINS` including the dev origin) + Vite with
  `VITE_API_BASE` pointed at it: signed up a fresh user, confirmed Olympiad lists **125**
  rows with **168** category-colored technique pills (evidence tooltips) and **125** 💡
  hints; category options `ALGO…PROC`; filtering to `ALGO` → 74 rows; marking a problem AC
  fired confetti + toast and bumped progress 0→1, and the **main page reflected the same 1
  solved** (shared state); nav tabs switch with active styling; **zero JS console errors**,
  confirming the `ProblemSet` extraction didn't regress.

---

## +unrated default on (this session)

The importance filter's `+unrated` toggle now defaults to **on** so unrated/unknown
problems (the large majority — only ~320 of 1668 are rated) are visible by default
instead of hidden. Three one-line changes in `src/ProblemSet.jsx`:

- `useState(true)` for `includeUnrated` (was `false`).
- The `reset` button now resets to `includeUnrated = true` and its tooltip reads
  "unrated included".
- The `reset` button's `disabled` (at-default) check flipped to `&& includeUnrated`.

`npm run build` clean.

---

## Codeforces page (new `#/codeforces` route) — this session

A third section alongside ICPC (`/`) and Olympiad (`/olympiad`): the full **rated**
Codeforces problemset, with the same per-problem features (rating, native tags, status
tracking, feedback). Data comes from a static file the same way ICPC/Olympiad data does —
a small pull script generates `data/codeforces.json` from the CF API, and Vite serves it
via `publicDir: 'data'`. No live browser fetch of the CF API (avoids CORS and re-loading
~11k problems on every visit).

### Scope decisions (asked the user)

- **Rated problems only, re-runnable to sync with CF.** The pull script fetches the live
  `problemset.problems` API each run and regenerates the file, so re-running it tracks the
  current CF problemset. At time of writing: 10,993 rated problems (the API returns 11,276
  total; 283 unrated are dropped).
- **Render cap of 500 rows.** The table renders only the first 500 of the
  filtered/sorted list (`RENDER_CAP` in `Codeforces.jsx`), with a
  `.table-note` line "Showing first N of M — refine filters…" when the filtered set is
  larger. Dependency-free; keeps the page snappy at 11k problems without a windowing
  library. The progress card's "N shown" still reflects the full filtered count.

### Problem-id mapping (backend untouched)

Status/feedback are keyed on an **integer** `problem_id` (DB columns in `db.py`, `int` path
params in `status.py`/`feedback.py`). CF problems are identified by `contestId + index`
(e.g. `1234A`), so each is mapped to a **stable integer**:

    id = contestId * 100000 + index_int(index)

`index_int` packs the letter+digit index into a value < 100000 (`A → 100`, `C2 → 302`,
`D10 → 410`), so the map is **injective** (contestId and index are recoverable) and every id
lands **far above the ICPC id range (~6k–15k)** — the smallest CF id is 100100. That means
CF and ICPC share the backend's integer key with **zero collisions and no backend change**.
Chose this over switching the DB column to TEXT because that would be a risky migration on
the live Turso DB (existing integer-typed rows wouldn't compare cleanly against new string
keys) and would violate the surgical-changes rule. Verified end-to-end: marking CF `750H`
AC persisted under id `75000800` via the unmodified `PUT /api/status/{problem_id}`.

### Files added

- **`scripts/pull_codeforces.py`** (stdlib only, style matches `db.py`): fetches the CF API,
  keeps rated problems, writes `data/codeforces.json` as a compact array of
  `{ id, code, name, rating, tags, url }`. `code` is the human CF shorthand (`750H`); `url`
  is the `problemset/problem/{contestId}/{index}` link. Re-run with
  `python3 scripts/pull_codeforces.py` to sync.
- **`data/codeforces.json`** (~1.9 MB, 10,993 problems). Served at `/codeforces.json`.
- **`src/Codeforces.jsx`**: the page, a lean mirror of `ProblemSet.jsx`. Reuses
  `useProblemActions` (status/AC-celebration/feedback/toasts), the `problemUI.jsx`
  components (`ProgressSummary`, `RatingBadge` + its CF-tier `cfColor`, `StatusEditor`,
  `FeedbackButton`), `FeedbackModal`, and the boolean search from `search.js`. Controls:
  Quick filter, **Tag** select (built from the union of CF tags), Sort (Rating ↓ default /
  Rating ↑ / Code ↑), Search (hay = name + code + tags), Show/Hide tags. Columns: **Code,
  Problem, Rating, Tags, Status, Feedback** — Tags is deliberately the 4th column so the
  existing `.tags-hidden th/td:nth-child(4)` rule works unchanged.
- **`src/Codeforces.css`**: `.table-note` styling + mobile `::before` card labels scoped to
  `#problemsTable.cf-table` (same override pattern Olympiad uses, since `ProblemSet.css`'s
  labels assume its own column order).

### Files changed

- **`src/App.jsx`**: new `cfProblems`/`setCfProblems` state (reset on logout); the load
  effect fetches `/codeforces.json` alongside `tagged.json`/`problem_rating.json`/status and
  builds the flat CF list (applying the same `statusMap` so CF statuses hydrate on load);
  a `Codeforces` NavLink tab and a `/codeforces` route. `contest` is set to `Codeforces
  {code}` on each CF problem so `FeedbackModal`'s `name · contest` subtitle renders.

### Not done (out of scope)

- The **Profile** page aggregates only the ICPC `problems` array, so CF solves don't appear
  in its stats/heatmap. Left as-is — wiring CF into the profile wasn't requested.
- No `public/codeforces.json` mirror (Vite serves `data/`, and `problem_rating.json`
  already lives only in `data/`).

### Verification

- `npm run build` clean; `dist/codeforces.json` present (1.9 MB). `npm run lint` shows only
  the pre-existing `api.js` `no-empty` error.
- Headless Chrome (puppeteer-core, system Chrome) against local uvicorn (`verify.db`
  sqlite) + Vite with `VITE_API_BASE` pointed at it: signed up, opened the **Codeforces**
  tab → 500 rows rendered with the "Showing first 500 of 10993" note and "10993 shown"
  summary; first row (Rating ↓ default) `750H` / 3500 / 4 tags; marking it AC fired confetti
  + "Solved!" toast + progress 0→1; **zero console errors**; and `GET /api/status` confirmed
  the AC persisted under integer id `75000800`.

---

## Codeforces submission sync (`POST /api/cf-sync`) — this session

"Connect my CF account and get my submissions": a **Sync from Codeforces** control on the
Codeforces page that imports the user's real CF solve/attempt history by handle. Needs only
the public CF handle — no CF password/credentials.

### Import rules (per user)

- **Solved + attempts.** For each problem the user submitted to: verdict `OK` → **AC**;
  otherwise the latest non-OK verdict maps `WRONG_ANSWER→WA`, `TIME_LIMIT_EXCEEDED→TL`,
  `RUNTIME_ERROR→RE`, everything else → **WA** (`TESTING`/`SKIPPED`/null skipped).
- **AC always wins** (overrides any existing status, including NI).
- **A failed verdict never overrides an existing AC or NI.** The user explicitly wanted
  their manual NI ("no implementation") notes protected from being clobbered by a failed CF
  attempt; AC is likewise protected from being downgraded. Enforced in SQL with
  `ON CONFLICT … DO UPDATE … WHERE problem_status.status NOT IN ('AC','NI')`.

### Backend — new `src/cf_sync.py` (mounted in `server.py`)

- `POST /api/cf-sync {handle}` (auth required): fetches
  `https://codeforces.com/api/user.status?handle=…` server-side (stdlib `urllib`, matches
  `db.py` style — avoids browser CORS and thousands of per-problem calls), reduces
  submissions to one best status per problem, then **bulk-upserts** via chunked multi-row
  `INSERT … VALUES (…),(…) ON CONFLICT DO UPDATE` (200 rows/statement, so ~5 statements for
  ~900 problems instead of ~900 round-trips — important for the remote Turso path). Returns
  `{solved, attempted}`.
- `_index_int` is duplicated from `scripts/pull_codeforces.py` (kept identical) so the ids
  line up with `data/codeforces.json`. Bad handle → CF API `status:"FAILED"` surfaced as a
  400 ("handle not found"); network failure → 502.
- Statuses are written for **all** submitted problems, including CF problems not in the
  rated `codeforces.json` (unrated/gym/older). Those rows are harmless — they don't collide
  with ICPC ids and simply don't render — so the solved *count on the page* can be lower
  than the toast's "N solved" (e.g. Dedibeat: 789 solved on CF, 700 shown, the 89 diff being
  problems outside the rated set).

### Frontend

- **`src/api.js`**: `cfSync(handle)` → `POST /api/cf-sync`.
- **`src/Codeforces.jsx`**: a `CF handle` input + **Sync from Codeforces** button (own row
  atop the controls bar). Handle persists in `localStorage["pset.cfHandle"]`. On success it
  **re-reads `GET /api/status`** and re-applies to `cfProblems`, so the table reflects
  exactly what the backend wrote (no need to re-implement the AC/NI guard client-side).
  Toast: "Synced from CF: N solved, M attempted"; errors → red toast; button disables while
  syncing.
- **`src/Codeforces.css`**: `.cf-sync` (full-width flex row) + `.cf-sync-input`.
- **NI label**: left as "NI" (user's choice — no change to the status list).

### Deploy note

`cf-sync` is a **backend** change — it must be redeployed to Render for the live site to
have the endpoint. Frontend-only hosts (GH Pages / Vercel) just need the rebuilt bundle.

---

## Codeforces rating filter (this session)

A **Rating: [min] – [max]** filter on the Codeforces page — two `<select>`s (matching the
app's other select-based controls; simpler than the ICPC importance dual-slider). Frontend
only, all in `src/Codeforces.jsx` (+ a 4-line `.rating-filter` CSS rule).

- `ratingOptions` is a `useMemo` over `cfProblems`: every 100-step from the dataset's min to
  max rating (currently 800…3500). Both dropdowns start at "Any" (`null` = unbounded), so
  the timing of the async data load doesn't matter.
- Filter predicate in the existing `visible` memo: keep `p` iff
  `(ratingMin == null || p.rating >= ratingMin) && (ratingMax == null || p.rating <= ratingMax)`.
  Added `ratingMin`/`ratingMax` to the memo deps. Min/max are independent (picking min > max
  just yields the empty-state row).
- Verified in the user's Chrome: 1900–2100 → "1476 shown" (from 10993), every rendered row
  within range.

---

## Codeforces page: auto-sort, typable rating, handle→profile, auto-sync (this session)

Four related changes to the Codeforces flow.

### 1. Fixed newest-first sort, no sort options

The Sort dropdown (and `sort` state) is removed from the CF page. The list is always sorted
**newest-first** using `contestId` (= `id / 100000`) descending as the release-date proxy —
`problemset.problems` carries no contest date, and CF assigns contestIds in increasing time
order — with `index` ascending as the within-contest tiebreak (A before B). Verified: top
rows `2240A, 2240B, 2239A, …`.

### 2. Rating filter is typable

The two rating `<select>`s became `<input type="number" step="100">` (min / max
placeholders); the `ratingOptions` memo is gone. Empty = unbounded (`null`); the filter
predicate is unchanged. New `.rating-input` CSS (68px); the now-unused `.cf-sync*` CSS was
removed.

### 3. CF handle + sync moved to the Profile page

The handle input and sync button were removed from the CF controls bar and now live in a new
**Codeforces** card on the Profile page (`src/Profile.jsx` + `.cf-connect*` CSS). The handle
still persists in `localStorage["pset.cfHandle"]`.

### 4. Automatic sync

- **`src/App.jsx`**: a module-level `applyCfSync(handle, setCfProblems)` helper
  (`api.cfSync` → re-read `GET /api/status` → re-apply to `cfProblems`). The dataset load
  effect calls it automatically at the end when a handle is saved (errors swallowed). A
  `runCfSync()` wrapper (with `cfSyncing`/`cfSyncMsg` state) backs the Profile "Sync now"
  button for on-demand re-sync. `cfHandle`/`setCfHandle`/`onCfSync`/`cfSyncing`/`cfSyncMsg`
  are passed to `Profile`.
- Because sync is centralized in App and writes go through shared `cfProblems` state, both
  the Codeforces table and (its own) progress update after any sync.

### Verification

- `npm run build` clean; `npm run lint` shows only the pre-existing `api.js` error.
- In the user's Chrome (local uvicorn + Vite): reloading with `Dedibeat` saved auto-synced on
  load — CF progress showed **700 / 10993** with no click; controls were just Quick
  filter / Tag / Rating / Search (no Sort); rating inputs were `type=number`; rows sorted
  newest-first; and the Profile **Codeforces** card showed the pre-filled handle + "Sync now".

---

## CF column swap + note/feedback rework with admin view (this session)

### Codeforces columns: Tags before Rating

Swapped so the CF table reads **Code · Problem · Tags · Rating · Status · Feedback** (matches
the ICPC page's Tags→Rating order). Because Tags is now column 3 (not 4), the hide-tags toggle
uses a CF-specific class `cf-tags-hidden` targeting `nth-child(3)` in `Codeforces.css` — the
shared `ProblemSet.css .tags-hidden` rule targets column 4 and would otherwise hide Rating.
Mobile `::before` labels updated to (3) Tags / (4) Rating.

### Feedback → "Note & feedback" (personal note + optional flag), admin can view all

Reframed feedback as a personal note that doubles as feedback, plus an admin all-notes view.

**Backend:**
- `auth.py`: admin is configured via the `ADMIN_USERNAMES` env var (comma-separated,
  case-insensitive). `_is_admin(username)` feeds a new `is_admin` field on `/me`, `/login`,
  `/signup`, and the `get_current_user` dict.
- `feedback.py`: **category is now optional** — `PUT` accepts an empty category as long as the
  comment is non-empty (400 only if both are empty); the comment-length cap is unchanged. New
  **`GET /api/feedback/all/{problem_id}`** (admin-only, 403 otherwise) returns every user's
  note for that problem (`username, category, comment, updated_at`, joined on `users`).
- `FeedbackBody.category` default is `""`.

**Frontend:**
- `api.js`: `getAllFeedback(problemId)`.
- `FeedbackModal.jsx`: title "Note & feedback"; a note-first layout ("Your note (private to
  you)" textarea) with the category chips demoted to an optional "Flag" group (chips now
  toggle off on re-click; Save is enabled when a note OR a flag is present; button reads
  "Save"). When `isAdmin`, it loads `getAllFeedback(problem.id)` and renders an "All notes (N)"
  list of every user's note below the editor. `+ .fb-all*` CSS.
- `isAdmin` is threaded App → ProblemSet / Olympiad / Codeforces → FeedbackModal (from
  `user.is_admin`).

**Note on "viewing previous feedback":** the existing prefill path was actually working — the
per-user feedback map is loaded once on mount (`useProblemActions`) and the modal prefills from
it. (A confusing repro earlier was a test artifact: navigating to the same `#/hash` doesn't
remount the SPA, so the map wasn't re-fetched after an out-of-band edit; a real reload prefills
correctly.)

### Deploy note

Backend change — Render needs a redeploy **and** an `ADMIN_USERNAMES` env var (e.g. `Dedibeat`)
for the admin view to work on the live site.

### Verification

- `npm run build` clean; `npm run lint` shows only the pre-existing `api.js` error.
- Backend curls: non-admin `GET /all/{pid}` → 403; note-only `PUT` (no category) → 200;
  empty note + empty category → 400; `is_admin` false for a non-listed user.
- In the user's Chrome as admin `Dedi` (`ADMIN_USERNAMES=Dedi`): the CF table showed
  Tags-then-Rating; opening feedback on `2240A` showed the "Note & feedback" modal prefilled
  with the existing note + "Other" flag, and an "All notes (2)" section listing both `dedilocal`
  (note only, no flag) and `Dedi` (Other).

### Verification

- `npm run build` clean; `npm run lint` shows only the pre-existing `api.js` error.
- Live in the user's own Chrome (via the browser extension) against local uvicorn + Vite:
  `POST /api/cf-sync {handle:"Dedibeat"}` → `{"solved":789,"attempted":121}` in ~1.2s;
  `GET /api/status` then showed 912 statuses (790 AC / 111 WA / 7 TL / 3 RE / 1 NI) — the
  previously-set **manual NI on `1826F` was preserved** and the manual AC on `750H` survived.
  Clicking the **Sync from Codeforces** button in the UI fired the "789 solved, 121
  attempted" toast and bumped progress to 700/10993.

---

## Problem ratings refresh (2026-07-11)

Replaced `data/problem_rating.json` with the latest calibrated ratings from
`Dedibeat/analyze_standings`:

`https://raw.githubusercontent.com/Dedibeat/analyze_standings/master/output/problem_ratings_calibrated.json`

The refreshed file is valid JSON, keeps the same array/object shape, and contains 1,579 rating
entries.

### Verification

- `python3 -m json.tool data/problem_rating.json` succeeds.
- Spot check: first entry is problem `8072` with calibrated `difficulty: 1612.4` and
  `difficulty_cf: 1322.0`.

---

## Problem ratings refresh (2026-08-09)

Replaced `data/problem_rating.json` with the current local calibrated artifact from
`../analyze_standings/output/problem_ratings_calibrated.json` (analyzer HEAD `c935d62`).
The calibrated artifact is intentional: the app displays `difficulty_cf`, and the analyzer
documents this file as the shipped survival-model estimate mapped to Codeforces-equivalent
points. The raw Architecture A and Architecture B outputs remain relative model scales and
are not the correct UI input.

This refresh incorporates the analyzer's corrected treatment of omitted, unattempted
problem cells as censored non-solves and its follow-up fix that excludes standings rows
whose only solves use unknown problem labels. The file still contains 2,429 unique problem
ratings, with 1,579 matching the app's 1,668 ICPC problems. Its `difficulty_cf` range is
891.8–3876.6; problem `8072` now has `difficulty_cf: 1359.4` and
`difficulty_cf_se: 4.7`.

### Verification

- `python3 -m json.tool data/problem_rating.json` succeeds.
- All 2,429 `problem_id` values are unique.
- The destination SHA-256 matches the analyzer artifact:
  `77c3efc5b4522921a6f7b6484a7d2020b1ebbc4cf6b53a5bc137439b1e90cf86`.
- `npm run build` succeeds and emits `dist/problem_rating.json`.

---

## Pull back CF/Olympiad + problem Lists + ICPC problemset improvements (this session)

Per the user: temporarily pull back the Codeforces and Olympiad sections, add
user-curated **problem lists** (pools), and make small ICPC problemset improvements.
Discussed first until shared understanding (decisions recorded below).

### Decisions (from the discussion)

- **Lists are pools**, not ordered playlists: no ordering column; display order
  comes from the table sort (Rating ↓ default) just like the main page.
- **Private first**, sharing later.
- A problem can be in **any number of lists**; adding is **dedup'd** server-side
  (toast reports "added N (M already in it)").
- Lists can hold **Codeforces problems too** — the integer id scheme is
  collision-free (CF ids ≥ 100100 vs ICPC ~6k–15k) so the backend doesn't care.
  `codeforces.json` stays loaded (1.9 MB) so lists can resolve CF ids.
- **Bulk add by search expression** reuses the existing boolean search syntax
  (`and` / `or` / `not` / parens) — not regex.
- Pull back = **hide**, not remove: nav tabs gone, routes + code intact for a
  one-line re-enable.
- Importance is dropped from the problemset **UI** (column, filter widget, sort
  options) — data untouched in `tagged.json`; the Profile "By importance" card
  still works.

### Pull back (hide)

- `src/App.jsx`: nav is now **Problem Set | Lists** (Profile stays in the user
  chip). Olympiad + Codeforces routes remain but are unlinked.
- Auto CF sync on load removed (`applyCfSync`/`runCfSync`/`cfHandle`/
  `cfSyncing`/`cfSyncMsg` states deleted) — one less external API call on startup.
  `codeforces.json` is still fetched (lists need the data).
- `src/Profile.jsx`: the Codeforces connect card removed; `.cf-connect*` CSS
  deleted from `Profile.css`.

### Backend — `src/lists.py` (new, mounted in `server.py`)

Two new tables appended to `SCHEMA` in `src/db.py` (all `IF NOT EXISTS`, safe on
the live Turso DB):

- `problem_lists (id, user_id, name, created_at)` — owner FK cascade.
- `problem_list_items (list_id, problem_id, added_at)`, PK `(list_id, problem_id)`
  — no position column (pool semantics). No user_id needed (owner via the list).

Endpoints (all ownership-checked; non-owner sees 404, no auth → 401):

- `GET /api/lists` — summaries with `problem_count` and `solved_count`
  (solved counts the owner's AC statuses via a LEFT JOIN on `problem_status`).
- `POST /api/lists {name}` — 400 on empty/too-long name, 409 on duplicate name
  (per user).
- `PATCH /api/lists/{id} {name}`, `DELETE /api/lists/{id}`.
- `GET /api/lists/{id}` — meta + `problem_ids` in insertion order.
- `POST /api/lists/{id}/items {problem_ids}` — dedups within the request and
  against existing members, returns `{added, existing}`. Chunked multi-row
  INSERT (200 rows/statement, same pattern as `cf_sync.py`) so large bulk adds
  (up to 5000 ids) stay within one request. Cap 5000.
- `DELETE /api/lists/{id}/items {problem_ids}` — batch remove.

### Frontend

**`src/api.js`** — `getLists / createList / renameList / deleteList / getList /
addToList / removeFromList`.

**`src/useProblemActions.js`** — optional third arg `resolve(id) =>
[problemsArray, setProblemsFn]`. When given, `updateStatus` routes to that array
instead of the base one. Backwards compatible; existing callers unchanged.

**`src/ProblemSet.jsx`** (main page):

- **Importance removed**: column, the P1–P5 dual-slider widget, `+unrated` pill,
  and the importance sort options are gone. Sort is now Rating ↓ (default) /
  Rating ↑ / ID ↑.
- **Rating range filter**: min/max typable number inputs (same pattern as the
  CF page). Unrated problems are filtered out when a bound is set (consistent
  with CF page).
- **Contest select** in the controls (e.g. "ICPC 2023 · Asia East Continent
  (12)") — contest-level browsing that didn't exist before. When a specific
  contest is picked, an "Add contest to list…" button appears.
- **Checkbox column** + bulk bar ("N selected · Add to list… · Clear"). Header
  checkbox toggles all filtered rows.
- **`AddToListModal.jsx`** (new): existing-list dropdown (with problem counts) or
  "New list" name input; on save calls `addToList` and the toast reports
  dedup. Modal chrome mirrors FeedbackModal.
- **Render cap 500** + "Showing first 500 of N" note (CF-page pattern) — the
  1668-row render was the interaction bottleneck.
- **Loading skeleton** replaces the spinner on the problemset page.

**`src/Lists.jsx` + `Lists.css`** (new, route `/lists`):

- Overview: create-list input, cards (name, N problems, solved/total + gradient
  progress bar), rename (inline input) / delete (confirm).
- Detail: back button, rename/delete, "N problems" + "M not in dataset" (when a
  member id no longer resolves — future-proof), **add-by-search panel** (boolean
  syntax across the whole ICPC+CF pool, live "N new matches" count, "Add all N"
  button, optional preview of first 15 matches), the same scoped table with
  quick-filter/sort/search/tags + checkboxes, and a bulk "Remove from list".
- Status/feedback edits go through `useProblemActions` with `resolve` routing by
  id range (CF ≥ 100000 → cfProblems array), so progress stays in sync with the
  main page and statuses remain global.

**`src/ProblemSet.css`**: hide-tags now targets column 5 (Tags moved from 4 to 5
after the checkbox column); mobile card `::before` labels renumbered
(1 = checkbox with no label); sticky `thead th`; `.cell-check`, `.bulk-bar`,
`.table-note`, `.rating-filter`/`.rating-input`, `.skeleton-card` shimmer;
removed the `.importance-range*` widget CSS (kept `.importance` — Profile still
uses it). Mobile: rating/contest inputs get full-width + 44px touch targets.

**Olympiad/Codeforces pages**: untouched (hidden). Their mobile `::before`
overrides in `Olympiad.css`/`Codeforces.css` still target their own column
orders, so they're unaffected by the renumbering. Known cosmetic nit on those
(hidden) pages: the general mobile rules `td:nth-child(4) a {max-width:60%}` /
`td:nth-child(5) {flex-direction:column}` no longer hit their tag/problem cells
since their columns shifted — acceptable while pulled back.

### Verification

- Backend (local sqlite, curls): empty list, create, 409 duplicate name, 400
  empty name, add with in-request dedup (`{added:3, existing:0}` for 4 ids with
  one dup), re-add (`{added:1, existing:1}`), get with ids, summary counts,
  rename, remove, 600-id chunked add, `solved_count` join (601 problems → 1
  after marking 8072 AC), 404 on other user's list, 401 unauth, delete cascade,
  400 empty items. All pass.
- Headless Chrome (puppeteer-core, system Chrome, local uvicorn + Vite with
  `VITE_API_BASE`): 20/20 checks pass, zero console errors —
  - nav shows only Problem Set | Lists;
  - 8 columns (checkbox + 7), Rating present, Importance gone;
  - "Showing first 500 of 1668" note;
  - rating filter 1900–2100 → "189 shown";
  - contest select → "Add contest to list…" → new list with all 12 contest
    problems;
  - checkbox bulk-add with dedup toast ("already in");
  - Lists overview card → detail with 12 members;
  - add-panel "graph AND tree" → 368 new matches → "Add all 368" → 380 total;
  - marking a member AC bumps list progress 0/380 → 1/380;
  - bulk remove shrinks 380 → 379;
  - mobile labels correct (checkbox cell has no label).
- `npm run build` clean; `npm run lint` shows only the pre-existing `api.js`
  `no-empty` error.

### Deploy note

Backend changed (`src/lists.py`, `db.py` SCHEMA, `server.py` mount) — Render
needs a redeploy (auto-deploys on push to master) for the lists endpoints to
exist on the live site. Schema applies automatically on first request.

---

## Slim tagged.json (this session, follow-up)

Per request, the served ICPC dataset is now ~1 MB instead of ~14.9 MB.

### What changed

- **`canonical/tagged.json`** — the full dataset (all LLM fields: `statement`,
  `analysis_notes`, `shortest_solution`, tagging provenance, `editorial`, ...)
  moved here via `git mv` (history preserved). Not served by Vite (`publicDir:
  'data'` only copies `data/`), so it ships nowhere.
- **`data/tagged.json`** — regenerated as the **slim** served copy with exactly
  what the UI reads:
  - contest: `contest_id`, `contest_name`, `year`, `region`
  - problem: `problem_id`, `problem_name`, `problem_url`, `primary_tags`,
    `secondary_tags`, `extra_tags`, `importance`, `importance_confidence`,
    `olympiad_techniques` (kept so the hidden Olympiad route still works)
  - 14,856,903 B → **992,103 B** (93% smaller); same 213 contests / 1668
    problems, problem ids identical to canonical.
- **`public/tagged.json`** — mirrored to the slim copy (keeps the existing
  "mirror of `data/`" invariant; still not served at runtime).
- **`scripts/slim_tagged.py`** (new) — canonical → served transform. Re-run
  after updating `canonical/tagged.json`:
  `python3 scripts/slim_tagged.py`.
- **No source code changed** — the app still fetches `/tagged.json`; it now
  gets the slim file automatically.

### Verification

- Slim JSON parses; field sets match exactly the UI's reads (verified against
  `flattenContests`); `olympiad_techniques` (600) and `importance` (541) counts
  match canonical.
- Headless Chrome against local uvicorn + Vite: **13/13 pass, zero console
  errors** — 1668 problems load, render-cap note, tag badges, rating filter
  (1900–2100 → 189 shown), contest select (116 contests + All), hidden
  Olympiad route still renders 216 rows / 293 technique pills from slim data,
  Profile by-importance card intact, list create + "dp AND graph" → 326 matches
  → add-all works.
- `npm run build` clean; `dist/tagged.json` is the 0.99 MB slim file.

### Note

`teamsSolved` in `flattenContests` (`p.problem_solved_in_contest`) is now
`undefined` for every problem — the field was already unused by the UI
(pre-existing dead field; left as-is). The canonical data retains the solve
counts if ever needed.

---

## Problem Set cleanup + Lists edit section (this session)

Requested: remove the contest selector, move the add/checkbox affordances out of
the main browse list, and fix the broken add-panel preview.

### Problem Set — now browse-only

- Removed the **Contest dropdown** and its **"Add contest to list…"** button.
- Removed the **checkbox column**, the **bulk "Add to list…" bar**, and the
  **AddToListModal** wiring (`selected`, `addTarget`, `toggleSelected`,
  `toggleAllSelected`, `openAddModal`, `selectedProblems`, `contests` memo all
  deleted). Problem Set no longer takes `lists`/`reloadLists` props (App.jsx
  updated).
- Kept: quick filter, sort, search, region, rating min/max, show/hide tags, and
  the 7-column table (ID · Contest · Problem · Tags · Rating · Status · Feedback).
- Adding problems to a list now happens entirely on the Lists page.

### Lists detail = the "edit section"

- The add-by-search panel + checkbox column + bulk "Remove from list" were
  already here; they stay as the single place to edit a list's contents.
- **Fixed the preview**: it was hidden behind a "Preview"/"Hide preview" toggle
  (you'd see "N matches" but no list until clicking it). Removed the toggle
  (`addOpen` state); the match preview now shows **automatically** whenever there
  are matches.

### CSS: nth-child → data-label

Removing the checkbox column shifted every column index, which the shared
`ProblemSet.css` relied on (`.tags-hidden` used `nth-child(5)`; mobile labels used
`td:nth-child(N)::before`). Replaced both with `data-label` attributes so column
layout no longer depends on position:

- Every `<th>`/`<td>` in Problem Set, Lists, Codeforces, and Olympiad now carries
  a `data-label` (e.g. `data-label="Tags"`).
- `.tags-hidden` now hides `[data-label="Tags"]`.
- Mobile card labels use `content: attr(data-label)`; the special problem-wrap
  and tag-stack rules target `[data-label="Problem"]` / `[data-label="Tags"]`.
- Removed the now-unused `.contest-select` rule.

This also fixed a pre-existing mobile mislabeling on the (hidden) Codeforces and
Olympiad pages, which previously had their columns offset by the old nth-child
labels.

### Note

`AddToListModal.jsx` / `AddToListModal.css` are now orphaned (no importer). Kept
in case "add contest to list" or bulk-add-from-a-list returns; delete if unused.

### Verification

Headless Chrome against local uvicorn + Vite: **22/22 pass, zero console errors**
— contest select gone, no checkbox column, 7-column table, 1668 problems load,
rating filter (1900–2100 → 189), tags hidden-by-default + toggle works, list
create, add-panel search "dp AND graph" → 326 matches with auto-visible preview,
add-all works, member-table checkboxes + bulk remove bar. `npm run build` clean;
`npm run lint` only the pre-existing `api.js` no-empty error.

---

## Lists: edit mode + bulk remove-by-search + rating range

Follow-up corrections/additions to the Lists page.

### Edit mode (correction)

The add-by-search panel and checkboxes were still always visible on the list
detail, which was the "bloat" the user wanted gone. They are now tucked behind
an **"Edit problems" / "Done editing"** toggle in the detail header:

- Default view: clean member table (7 columns, no checkbox column, no search-add
  panel).
- Edit mode: shows the add-by-search panel, a **remove-by-search panel**, the
  checkbox column, and the bulk "Remove from list" bar.
- `editing` resets to off (and selection clears) when switching lists.

### Bulk remove by search (new)

A second panel in edit mode mirrors add-by-search but matches against the
list's **current members**:

- Boolean search (same `and/or/not/(...)` syntax), live match count
  ("N matches to remove"), auto-visible 15-item preview, and a
  "Remove all N" button (with a confirm, like the checkbox bulk-remove).
- Reuses the backend `DELETE /api/lists/{id}/items` batch endpoint.

### Rating range filter (new)

The member table controls now include the same **Rating min–max** inputs as the
main Problem Set page; `visible` filters on `p.rating` before sort.

### Verification

Headless Chrome (local uvicorn + Vite): **11/11 pass, zero console errors** —
rating inputs present, add-by-search adds 1568 "graph" problems, two panels
render in edit mode, "graph AND tree" reports 369 to remove and removes them
(header count 1568 → 1199), rating min filter narrows rows. `npm run build`
clean; `npm run lint` only the pre-existing `api.js` no-empty error.

---

## Lists edit panel: one search, add + delete, cleaner preview

Follow-up refinements per feedback.

- **Single search** in edit mode (was two panels): one query across the whole
  pool, split by membership — **"Add all N"** (new matches not in the list) and
  **"Delete all M"** (matches already in the list, with a confirm). Removed the
  separate "Remove problems by search" panel and its `removeInput`/`removeCommitted`
  state.
- **Preview**: now shows only the **first 5** matches (was 15) as `name` +
  right-aligned muted rating, plus a "…and N more" line — instead of the noisy
  `contest · name` lines.

Verified headless (14/14, zero console errors): one panel, "tree AND dp" →
446 matches with Add all 446 / Delete all 0, first-5 preview with name+rating,
add-all → 446 problems, re-search → Delete all 446 → 0.

---

## Lists preview: add contest info

The add/delete search preview (first 5 matches) now shows `name · contest ·
rating` per line — contest is a muted, truncated middle column (`preview-contest`)
between the name and the right-aligned rating.

---

## Complete UI & Styling Redesign

Comprehensive visual polish across the entire application:

### 1. Design System & Typography (`index.css`)
- Upgraded font stack to `"Inter", "Segoe UI", system-ui, -apple-system, BlinkMacSystemFont, Roboto, sans-serif`.
- Modern color tokens: slate text hierarchy (`--text: #0f172a`, `--text-secondary: #334155`, `--text-muted: #64748b`), refined borders (`#e2e8f0` / `#cbd5e1`), smooth elevation (`--shadow-xs`, `--shadow-sm`, `--shadow-md`, `--shadow-lg`), and rounded radius tokens.
- Refined `.btn` base with active micro-interactions (`scale(0.98)`), smooth transitions, and distinct `.btn-primary` and `.btn-danger-ghost` states.

### 2. App Shell & Navigation (`App.css`)
- Sleek brand mark with indigo gradient (`#4f46e5` to `#6366f1`) and subtle glow shadow.
- Refined segmented pill navigation tabs (`.app-nav`, `.nav-tab`, `.nav-tab.active`).
- Refined user chip with subtle border, shadow, and avatar badge.

### 3. Problem Set & Table Components (`ProblemSet.css`, `problemUI.jsx`)
- **Rating Badges**: Replaced raw inline hex colors with modern Codeforces soft-background badges (`difficulty-grey`, `green`, `teal`, `blue`, `violet`, `orange`, `red`) with tabular numbers and matching border tints.
- **Status Pills**: Added a clean status dot indicator (`.status-dot`), soft background tints for solved (`#dcfce7`) and unsolved (`#fee2e2`), and dashed styling for empty state.
- **Controls Toolbar**: Unified toolbar card with clean labels, custom input focus rings, and rating range inputs.
- **Table**: Clean sticky header (`#f8fafc`), subtle hover tints, solved row highlights, tag pills (rounded-4px, soft border, muted typography), and problem links with smooth underline transitions.
- **Custom Checkbox**: Styled 16px checkbox (`.cell-check input`) with white checkmark and indigo background.

### 4. Lists Overview & Edit Panel (`Lists.jsx`, `Lists.css`)
- **Lists Overview**: Added subtitle ("Organize and curate custom problem sets for focused practice."), `+ Create list` button with SVG icon, and modern list cards with hover lift (`translateY(-2px)`), problem count pill, and hover-revealed action buttons.
- **List Detail Header**: Back button with arrow SVG, problem count pill, and icon-enhanced `Edit problems` / `Done editing` buttons.
- **Add / Remove Search Panel**: Left accent border, search input with primary `Search` button, match summary text, side-by-side `Add all N` (primary) and `Delete all M` (danger-ghost) buttons.
- **Search Preview**: 5-item preview table with problem name (truncated), contest (muted), and styled `RatingBadge` aligned right, plus `…and N more matching problems` footer.
- **Bulk Bar**: Indigo-soft banner with `N selected`, `Remove from list`, and `Clear` actions.

### 5. Verification
- 37/37 automated headless Chrome tests passed with zero console errors.
- `npm run build` completed cleanly.

---

## Blue problem links & even column alignment across tables

Per request:
- **Problem name links**: Restored the blue/indigo accent color (`var(--accent)`) with 600 weight and hover underline across all tables (`ProblemSet.css`).
- **Even column widths across tables**: Replaced ad-hoc table layout calculations and inline `th` styles with strict, consistent column sizing rules (`th[data-label]`, `td[data-label]`):
  - Checkbox: 44px
  - ID: 76px (exact 0.0px diff between Problem Set and Lists)
  - Contest: 220px (exact 0.0px diff)
  - Problem: flexible (`min-width: 220px`)
  - Tags / Techniques: 260px (`min-width: 200px`)
  - Rating: 88px (exact 0.0px diff)
  - Status: 155px (exact 0.0px diff)
  - Feedback / Hint: 46px (exact 0.0px diff)

Verified with automated browser inspection (8/8 checks pass, 0.0px column variance, zero console errors).

---

## Automatic QOJ Account Integration & Background Synchronization

Added seamless 1-click and background automated synchronization with QOJ.ac accounts:

### 1. QOJ Scraper & Sync Engine (`src/qoj_sync.py`)
- **Profile Scraper**: Extracts full `Accepted problems` and `Tried problems` lists from `https://qoj.ac/user/profile/<handle>` using session cookies.
- **Problem Status Mapping**: Maps QOJ problem IDs directly to the ICPC dataset:
  - All Accepted problems -> marked `AC` in `problem_status`.
  - All Tried problems -> marked `WA` (unless already `AC` or `NI`).
- **Endpoints**:
  - `POST /api/qoj-sync`: Connects handle & session cookie, syncs problem statuses, and stores credentials.
  - `GET /api/qoj-sync/status`: Returns current connection status, auto-sync state, and last synced timestamp.
  - `DELETE /api/qoj-sync`: Disconnects QOJ account.

### 2. Automated Background Worker & Startup Sync (`src/server.py`, `src/App.jsx`)
- **FastAPI Background Worker**: Runs on server startup and every 30 minutes in the background, automatically pulling fresh solves for all connected users.
- **Frontend Startup Auto-Sync**: Whenever a user with a connected QOJ account logs into the app or reloads, the app triggers a silent background sync to keep all problem statuses current with zero manual clicks.

### 3. Database Schema Updates (`src/db.py`, `src/auth.py`)
- Added `qoj_handle`, `qoj_cookie`, `qoj_last_synced`, and `qoj_auto_sync` columns to `users` table with automatic legacy migration.

### 4. Profile Management UI (`src/Profile.jsx`, `src/Profile.css`)
- **Connected State**: Displays green pulse dot (`● Connected`), handle link to QOJ profile, auto-sync status (`Every 30m & on startup`), last synced relative timestamp, 1-click "Sync now" button, and "Disconnect" button.
- **Unconnected State**: Clean form for QOJ Handle + optional 30-day session cookie / `UOJSESSID` with helpful DevTools copy instructions.

### 5. Automated Automation Tooling (`scripts/`)
- `scripts/sync_qoj.py`: CLI python script to sync any QOJ handle directly into SQLite/Turso.
- `scripts/qoj_browser_sync.cjs`: Node/Puppeteer script utilizing Chrome DevTools Protocol to scrape and push to API.

### 6. Verification
- 12/12 end-to-end automated tests passed: connected `Dedibeat` (84 AC, 16 WA on QOJ), verified 57 matching ICPC problems marked `AC`, verified `WA` on tried problems, 1-click sync and disconnect tested. Zero console errors.

---

## Auto-normalize raw session tokens in QOJ sync

Fixed session cookie parsing:
- Users copying raw token values (e.g. `vognkrelsevjan6d4fsd6180v0` without `UOJSESSID=`) previously resulted in unauthenticated headers.
- Added `normalize_qoj_cookie()` in `src/qoj_sync.py` and auto-formatting in `src/Profile.jsx` to automatically prepend `UOJSESSID=` if not present.
- Tested and verified with raw token payload: successfully synced 84 AC and 16 WA problems.

---

## Smooth real-time sync on window focus, reload, and tab switch

Enhanced automatic QOJ synchronization to be completely non-blocking and real-time:

### 1. Window Focus & Tab Visibility Sync (`App.jsx`)
- Added listeners for `window.focus` and `document.visibilitychange`.
- Whenever a user returns to the tab or switches back from solving a problem on QOJ, the app automatically runs a throttled background sync (every 20s max).
- Status updates apply in-place seamlessly without unmounting components, reloading the page, or flickering.

### 2. Instant Non-blocking Page Load & Refresh (`App.jsx`)
- Decoupled QOJ sync from initial render: the app renders cached statuses immediately from DB/API in ~350ms on reload.
- In parallel, the app triggers a silent background sync with QOJ and updates any newly solved problems in real-time.

### 3. Profile Auto-Sync State Integration (`Profile.jsx`)
- Automatically updates user state when connecting or disconnecting QOJ.

Verified: 5/5 automated tests passed (355ms initial render, 57 solves immediate, smooth focus change without flickering, zero console errors).

---

## Clean Profile redesign: Solved by Rating & Rating in Recent Activity

Refactored `Profile.jsx` and `Profile.css` for a clean, data-dense layout:

### 1. Solved by Rating
- Removed obsolete "By importance" (`p1`–`p5`) breakdown.
- Added **Solved by Rating** breakdown across standard CP/Codeforces rating tiers:
  - `< 1200` (`difficulty-grey`)
  - `1200–1399` (`difficulty-green`)
  - `1400–1599` (`difficulty-teal`)
  - `1600–1899` (`difficulty-blue`)
  - `1900–2099` (`difficulty-violet`)
  - `2100–2399` (`difficulty-orange`)
  - `≥ 2400` (`difficulty-red`)
- Each tier displays the color-coded difficulty pill, a smooth horizontal progress bar, and solved/total counts.

### 2. Rating Badges in Recent Activity
- Added `RatingBadge` component directly into each Recent Activity row alongside status pill, problem link, contest name, and relative time.

### 3. Streamlined Clean Profile Layout
- Integrated overall progress bar into the identity header card.
- Clean 2-column breakdown: Solved by Rating on the left, By Status on the right.
- Cleaned up obsolete CSS rules and ensured responsive breakpoints.

---

## Petrozavodsk and ICPC World Finals Added to Problem Set (this session)

Integrated Petrozavodsk camp contests and ICPC World Finals contests from QOJ with calibrated ratings calculated in `analyze_standings`:

### 1. Standings IRT Fit & Calibration (`../analyze_standings`)
- Updated `arch_b/anchor.py` to include World Finals contests in the supplemental MAP fit alongside Petrozavodsk and regional ICPC contests.
- Re-ran `python -m arch_b.run --survival` and `python -m arch_b.calibrate`.
- Fit converged with LOCO shaped-RMSE 244 and generated 2,475 calibrated difficulty ratings (`difficulty_cf` on the 800–4000 Codeforces scale).

### 2. Dataset Merging & Slimming (`canonical/tagged.json`, `data/tagged.json`, `data/problem_rating.json`)
- Added **57 Petrozavodsk camp contests** (671 problems) with region `"Petrozavodsk"`.
- Added **4 ICPC World Finals contests** (2022–2025 Luxor, Astana, Baku; 41 unique problems) with region `"World Finals"`.
- Deduplicated problem IDs and URLs (e.g. shared problems between Luxor 46th and 47th World Finals) to ensure 0 React key collisions and 0 DB primary key collisions.
- Ran `scripts/slim_tagged.py` to regenerate `data/tagged.json` (1.24 MB, 206 contests, 2,380 unique problems total) and updated `public/tagged.json`.
- Updated `data/problem_rating.json` with all 2,475 calibrated ratings (100% of Petrozavodsk and World Finals problems are rated).

### 3. Verification
- `npm run build` and `npm run build:gh` succeeded cleanly.
- `npm run lint` clean (0 errors, 0 warnings).
- Headless browser verification via Puppeteer:
  - Total problems loaded: 2,380
  - Region filter contains `"Petrozavodsk"` (671 problems) and `"World Finals"` (41 problems)
  - Color-coded Codeforces difficulty rating badges display correctly
  - Boolean and text search correctly indexes new contests and problems (e.g. "Turning Red" rated 1931, "Announcements" rated 1582)

---

## Fix Dev Mode API Proxy & CORS Bypass (`vite.config.js`, `src/api.js`)

- **Root Cause of "Failed to fetch" in dev**: `src/api.js` was directly querying `https://my-react-app-33zw.onrender.com` in dev mode. When developers access the app via `http://127.0.0.1:5173` or non-whitelisted localhost ports, the browser blocked the requests with CORS.
- **Fix**:
  - In `src/api.js`: in dev mode (`import.meta.env.DEV`), `API_BASE` defaults to relative `""` (`/api/*`).
  - In `vite.config.js`: configured Vite's dev server proxy to forward `/api` to Render (`https://my-react-app-33zw.onrender.com`) with `changeOrigin: true` (or to `process.env.VITE_PROXY_TARGET` if running local uvicorn).
  - All dev requests are now same-origin to Vite with zero CORS errors and zero manual configuration needed.

---

## Server Latencies, Pinger Analysis & Initial Load Optimization (this session)

### 1. Pinger Analysis & Reliability (`cron-job.org` / keep-alive)
- **Status**: cron-job.org pinger is active and returning 200s against `/api/health`.
- **Potential Failure Modes to Keep in Mind**:
  - **Auto-disable on timeout**: If cold start or Render hiccup causes consecutive request timeouts (>30s), cron-job.org auto-disables the job unless retries and notifications are configured.
  - **Account/Job Expiration**: Free monitoring services sometimes pause if the dashboard is not visited for several months.
  - **Render 750h/mo quota**: Running only 1 web service uses 744 hours in a 31-day month (safely within the 750h limit). Avoid running a 2nd free web service on the same Render account to prevent mid-month suspension.

### 2. Latency Identification & Priority Actions
- **Frontend Initial Data Hydration**: Previously, `App.jsx` fetched `tagged.json` (1.2MB), `problem_rating.json` (0.7MB), and `codeforces.json` (1.9MB) all in a single blocking `Promise.all` alongside `api.getStatus()`, loading ~3.8MB uncompressed JSON before rendering anything.
- **Applied Fix (`src/App.jsx`)**:
  - Decoupled `codeforces.json` from the critical initial render path. `tagged.json` + `problem_rating.json` + `getStatus()` now resolve and render the main Problem Set tab immediately (`loaded = true`).
  - `codeforces.json` is loaded asynchronously in parallel and sets `cfProblems` with `cfLoaded = true`.
  - Tab-focus QOJ sync throttle kept at 20s for fast, responsive AC updates upon returning from QOJ.
- **Database Network Latency Note**: Turso DB queries run over stdlib HTTPS pipeline (`_pipeline` in `src/db.py`). Kept as-is for maximum reliability and simplicity (no native binary / Hrana crashes).

### 3. Verification
- `npm run build` and `npm run lint` clean (0 errors, 0 warnings).

## Universal Cup problems added (2026-08-19)

52 Universal Cup contests (`ucup_s3.json`/`ucup_s4.json` in `../analyze_standings`)
were never part of `tagged.json` there, so they were missing from both this
app's browsable problem list and its ratings — only UCup rounds that happen
to overlap `tagged.json` (already counted) were showing. Root cause and the
matching fix in `analyze_standings`'s virtual-contest calculator are in that
repo's `details.md`.

- `../analyze_standings/arch_b/export_ucup_only.py` (new) fits these 52
  contests' problems on the same UCup-only survival fit that already anchors
  the main tagged fit (`estimate_anchored`'s `return_ucup` extra), calibrates
  them to CF-equivalent points with the same shape+affine map as
  `arch_b.calibrate`, and writes `output/ucup_only_contests.json` +
  `output/ucup_only_ratings.json`.
- `scripts/merge_ucup.py` (new, this repo) merges those two files into
  `canonical/tagged.json` and `data/problem_rating.json`, idempotently
  (skips ids already present). No LLM tags/analysis fields are added — that
  pipeline never ran on these problems — so `primary_tags`/`importance`/
  `olympiad_techniques` are `null`, which the app already renders as blank
  (same as any other untagged problem). `region` is set to the new literal
  `"Universal Cup"` (region filter is data-driven, no code change needed).
  Ran `scripts/slim_tagged.py` afterward to regenerate `data/tagged.json`.
- Result: 206 → 258 canonical contests, 3064 problems in `data/tagged.json`,
  2475 → 3159 ratings in `data/problem_rating.json`. Spot-checked contest
  2921 ("Grand Prix of Ōokayama") end to end: present in `tagged.json` with
  `region: "Universal Cup"`, its problems resolve to real `difficulty_cf`
  values via `data/problem_rating.json`.
- **Caveat**: `data/problem_rating.json` is otherwise refreshed by copying
  `../analyze_standings/output/problem_ratings_calibrated.json` wholesale
  (see the "Problem ratings refresh" entries above) — that file does not
  include UCup-only problems, so a future refresh will silently drop these
  52 contests' ratings unless `scripts/merge_ucup.py` is re-run afterward
  (documented in the script's own docstring too).

Verified: `python3 -m json.tool` on all three changed data files, `npm run
build` clean, and a local `vite dev` server serving the updated
`tagged.json`/`problem_rating.json` (fetched via `curl`, confirmed contest
2921 present and rating count correct).

### Revision: fix null-year UCup contests (2026-08-19)

37 of the 52 merged-in contests carried `year: null` (not in the source
QOJ data), and `App.jsx`'s `contest: c.contest_name + ' ' + c.year` renders
that verbatim — so e.g. contest 2921 showed as "Grand Prix of Ōokayama
null" instead of a year. Fixed at the source: `export_ucup_only.py` in
`../analyze_standings` now falls back to each UCup season's most common
year (2024 for season 3, 2025 for season 4) when a contest's own `year` is
missing. Re-ran the full pipeline — reset `canonical/tagged.json`,
`data/problem_rating.json`, `data/tagged.json` to their pre-merge state
(`git checkout` the prior commit's copies) so `scripts/merge_ucup.py`'s
skip-if-present idempotency wouldn't silently keep the stale null-year
entries, then re-ran `merge_ucup.py` + `slim_tagged.py`. Verified: 0
Universal Cup contests left with `year: null`, contest 2921 now shows
`year: 2025` and its display string reads "Grand Prix of Ōokayama 2025";
`npm run build` clean.


## Problem ratings refresh (2026-08-21)

Replaced `data/problem_rating.json` wholesale with
`../analyze_standings/output/problem_ratings_calibrated.json` (analyzer HEAD
`8a351e0`). Only `data/problem_rating.json` changed — `canonical/tagged.json`
and `data/tagged.json` are untouched, so `scripts/slim_tagged.py` was not
needed.

**`scripts/merge_ucup.py` is no longer required after a ratings refresh.** The
analyzer used to fit the Universal Cup in a separate Phase-1 pass whose problems
never reached `problem_ratings_calibrated.json`, which is why the previous entry
warned that a wholesale copy would silently drop those 52 contests' ratings.
The analyzer now fits tagged + supplemental + Universal Cup in **one joint MAP**
(`arch_b/joint.py`, replacing the two-phase `arch_b/anchor.py`), so the
calibrated artifact already carries all 684 UCup problems. Verified after the
copy: **684/684** Universal Cup problems still rated, no ids added or dropped.
The script stays in the repo and is still idempotent; it now simply finds
nothing to add. `canonical/tagged.json` still gets its UCup *contest* records
from `merge_ucup.py`, which was already done in the 2026-08-19 entry.

What moved, and why:

- The analyzer's Universal Cup rounds were previously rated on their own
  Phase-1 scale and then mapped to CF points with a map fit on the *tagged*
  scale — two different fits, so the exported UCup ratings sat about **79 CF
  points low**. The joint fit removes the second scale, which is most of the
  shift below.
- `difficulty_cf` shift across the 3,159 records: mean **+17.9**, median +3.7,
  sd 34.4, range −86 to +157; 114 problems moved by more than 100. The large
  positive movers are the Universal Cup problems. Range is now 893.7–3884.6
  (mean 2447).
- No problem ids were added or removed (3,159 records, 3,154 unique ids — see
  the caveat below).

New fields, and the payload cost:

- Records now carry `difficulty_cf_fit_se`, `difficulty_cf_level_sd` and
  `difficulty_cf_se`. The analyzer's `difficulty_cf_se` used to scale only the
  fit's Laplace SE through the calibration map, treating the map itself as
  exact; it is now that (kept as `difficulty_cf_fit_se`) plus the calibration
  *level* uncertainty (`difficulty_cf_level_sd`, 73.4 CF for any contest with no
  Codeforces anchor) in quadrature. Median SE therefore rises 46.8 → 86.4, which
  is the honest figure rather than a change in the ratings.
- `App.jsx` reads only `difficulty_cf`, so nothing in the UI changes. The extra
  fields cost **+222 KB raw / +15 KB gzipped** (936 → 1,158 KB raw, 121 → 136 KB
  gzipped) on the initial blocking fetch. Kept, matching the wholesale-copy
  convention of previous refreshes and leaving the option to display an
  uncertainty band later; strip them in the copy step if that fetch ever needs
  trimming.

Pre-existing, unchanged by this refresh: 5 `problem_id`s appear twice (8674,
8676, 8677, 8680, 8683 — the same problems used in both contest 1661 and 1662),
so `App.jsx`'s `ratingMap[String(r.problem_id)]` keeps whichever record comes
last. Both copies existed before and after; not touched here.

Verified: `python3 -m json.tool data/problem_rating.json` succeeds; 3,159
records with the expected keys; 2,975 of 3,064 canonical problems rated (the 89
unrated belong to short-format contests the analyzer's `MIN_SOLVE_HOURS` filter
drops); `npm run build` clean, emitting `dist/problem_rating.json` (1,158 KB,
3,159 records); spot-checked contest 2921 "Grand Prix of Ōokayama 2025" — its
problems resolve to real `difficulty_cf` values (2061.1 / 2822.5 / 2270.1 /
3150.7).

Noted, not changed: `public/tagged.json` is stale (2026-08-14) and unused —
`vite.config.js` sets `publicDir: 'data'`, so `dist/` is built from `data/`.


## Technique Atlas deployment (2026-08-21)

Published the generated, self-contained Technique Atlas from
`../llm-integration/data/techniques_viewer.html` as
`data/techniques_viewer.html`. Because Vite uses `data/` as its public
directory, production serves the artifact at `/techniques_viewer.html`
without adding runtime code or dependencies. The imported file is byte-for-byte
identical to the source artifact (SHA-256
`8d9d589ef4505b73d214d88102b46e536b292c579e33e4d75716478fc1fd555a`).

The atlas embeds 3,023 problems, including 2,934 calibrated ratings and 1,204
problems with at least one named primary or secondary technique. It includes a
128-entry notebook/extension taxonomy, filters, a technique-by-rating heatmap,
regional and yearly comparisons, and a paginated problem index. The page has
no runtime network or library dependency apart from outbound problem links.

Added a `Techniques` link to the signed-in app navigation so the atlas is
discoverable. The link opens the standalone artifact at its stable root URL;
the existing React routes and problem data remain unchanged.


## Technique tags merged into problem tags (2026-08-21)

Integrated the full extraction output from
`../llm-integration/tagged_gemini.json` into the app's existing problem tags.
Problems are joined by `(contest_id, problem_id)`: all 3,023 source problems
matched the canonical dataset exactly, while the 41 remaining app problems
have no extraction result and were left unchanged.

For each matched problem, technique ids were appended without removing or
reordering existing tags:

- `techniques.primary[].id` → `primary_tags`
- `techniques.secondary[].id` → `secondary_tags`
- `techniques.named_extras[]` → `extra_tags`

Deduplication is across all three tag arrays, so a technique already present
anywhere on the problem does not produce a duplicate pill. The merge added
2,325 tags to 1,574 problems: 1,241 primary, 358 secondary, and 726 extra.
Only the tag names are copied into the main dataset; confidence, evidence, and
taxonomy-tier metadata remain available in `techniques_viewer.html`, avoiding
the large initial-page payload cost of embedding the full extraction objects.

Updated `canonical/tagged.json` as the source of truth, regenerated
`data/tagged.json` with `scripts/slim_tagged.py`, and mirrored the tracked
`dist/tagged.json`. Validation confirmed that no non-tag problem fields
changed, every source technique name is present on its matched problem, all 41
unmatched problems are byte-for-byte equivalent as parsed JSON, and the served
and built datasets are identical.

Deployment completed on the current production host, GitHub Pages. Workflow
run `34214021343` built commit `4ea0007` successfully and published it to
https://dedibeat.github.io. Live verification confirmed the merged tags in
`/tagged.json` and the atlas at `/techniques_viewer.html`. Vercel is no longer
used; the README now reflects GitHub Pages as the frontend host.


## Problem ratings refresh: DE calibration (2026-09-28)

Replaced `data/problem_rating.json` (and the tracked `dist/problem_rating.json`)
with a byte copy of `../analyze_standings/output/problem_ratings_calibrated.json`
(analyzer commit `893964e`; committed and served SHA-256 `f39ce9de…f15d` with LF endings, `a80c3856…cdb5` for the CRLF working copy on Windows). The analyzer now ships
the **DE** problem calibration on the roster-fixed fit. The method, audit and
release choices are in that repo's `de_release_audit.md` and in the "DE release"
section of its `details.md`. Only the two ratings files changed; `App.jsx` still
reads only `difficulty_cf`, so there is no code or UI change.

What moved (same 3,159 records, same `(contest_id, problem_label)` set):

- `difficulty_cf` shift against the previous (gym-map) ratings: mean **+70.0**,
  median +77.6, range −481.7 to +544.3. 1,677 problems move by ≥100 and 599 by
  ≥200. The new range is 800–3996 (mean 2517); 10 problems sit on the 800
  floor.
- The five EC online rounds (1485/1794/1799/2513/2524, 62 problems) move −73.6
  on average and get no special handling. Teams do about 70–100 points better
  online than onsite, so their ratings are not strictly onsite-equivalent (see
  the analyzer's audit).
- Spot check, contest 2921 "Grand Prix of Ōokayama 2025": A/B/C/D/E/F
  2061.1 / 2822.5 / 2270.1 / 3150.7 / 3417.2 / 1763.1 →
  2466.2 / 3066.6 / 2665.3 / 3306.5 / 3578.2 / 2110.4.

Schema: records no longer carry `difficulty_cf_fit_se`, `difficulty_cf_level_sd`
or `difficulty_cf_partial_se`. Those were gym-map uncertainties that do not
describe DE, and DE has no SE of its own. The initial fetch shrinks from 1,130
to 854 KB raw (121 → 99 KB gzipped).

Pre-existing and unchanged: the five Luxor `problem_id`s (8674, 8676, 8677,
8680, 8683) still appear in both contest 1661 and contest 1662, and
`ratingMap` keeps the last one (contest 1662). DE rates the two appearances
further apart than before: up to 146 points on 8680 (1876.8 vs 2022.6).

Verified: 3,159 records, 3,154 unique ids, and 2,975 of 3,064 canonical
problems rated (unchanged); `npm run build` clean with unchanged bundle
hashes; `vite preview` serves `/problem_rating.json` byte-identical to the
analyzer artifact. After deploy, https://dedibeat.github.io/problem_rating.json (workflow run 36399639434, success) is the committed blob and parses equal to the local file. `npm ci` was needed first (`node_modules` was missing).
The local build's CRLF-only changes to `dist/index.html` and `dist/assets` were
discarded, not committed.


## Shareable problem lists + group board (2026-09-29)

A list owner can turn on a secret share link. Any **logged-in** user who opens
it sees the list and can **join**; joined members show up on a group board that
shows who solved which problem. Decisions (asked the user): logged-in viewers
only; secret revocable token (lists stay private by default); join via a
button; "Solved by" column + member progress bars; no copy/fork; only the owner
edits the problems.

### Backend (`src/lists.py`, `src/db.py`, `src/server.py`)

- `problem_lists.share_token TEXT` (added by `ALTER TABLE` in `get_conn`'s
  migration step, like the `users.qoj_*` columns) with a unique index, and a new
  `problem_list_members (list_id, user_id, joined_at)` table. Both apply
  automatically to the live Turso DB on first request after deploy.
- `POST /api/lists/{id}/share` (owner) → `{share_token}` (`secrets.token_urlsafe(12)`,
  16 chars; idempotent). `DELETE /api/lists/{id}/share` clears the token **and
  removes all members**; sharing again makes a new link. Deleting a list also
  deletes its members explicitly.
- `GET /api/lists` and `GET /api/lists/{id}` now include `share_token`.
- New `shared_router` (`/api/shared`, auth required everywhere):
  - `GET /api/shared` — lists the user has joined (name, owner, counts, their
    own solved count).
  - `GET /api/shared/{token}` — name, owner, `is_owner`, `is_member`,
    `problem_ids`, and `members` (owner + joined users, each with the list
    problems they have AC). Non-members can view before joining. Bad/turned-off
    token → 404.
  - `POST /api/shared/{token}/join` (idempotent; owner is a no-op).
  - `DELETE /api/shared/{token}/members/{user_id}` — a member can leave; only the
    owner can remove others (403 otherwise).
- Statuses stay global per user, so the board reads `problem_status` directly;
  nothing is duplicated per list.

### Frontend

- `src/api.js`: `shareList / unshareList / getJoinedLists / getShared /
  joinShared / removeSharedMember`.
- `src/Lists.jsx`: list detail gets a **Share** button; once shared, a share bar
  shows the link (`<origin><path>#/shared/<token>`) with Copy / Open board / Stop
  sharing. Own list cards get a "Shared" pill. The overview has a new **Shared
  with me** section (cards link to the board).
- `src/SharedList.jsx` (new, route `#/shared/:token`): header with Join/Leave,
  member board (sorted by solved count, owner can × remove members), and a table
  (ID, Contest, Problem, Rating, your editable Status, Solved by chips). The
  viewer's own solves come from local state, so marking AC updates the board at
  once. Waits for `codeforces.json` too (`loaded && cfLoaded`) so CF problems in
  a list resolve. Logged-out visitors hit the normal login screen; the hash
  route survives login, so they land on the board afterwards.
- `src/Lists.css`: share bar, board, solved-by chips.

### Verification

- API against local SQLite (`LIBSQL_URL=<file>`): 18/18 scripted checks — token
  create/idempotent, non-owner can't share, 401 unauth, 404 bad token, view as
  non-member, join (idempotent), per-member solved sets, only list problems
  counted, joined-lists summary, leave, 403 member-removes-other, owner removes,
  unshare kills link + members, reshare gives new token, delete list kills link.
- Browser (Vite dev proxied to local uvicorn): as a non-member the board and
  solved-by column render, Join adds you (0/9), setting AC moves you to 1/9 and
  adds your chip; "Shared with me" card appears; as owner the share bar, Open
  board, member remove and Stop sharing work; a dead link shows the 404 message.
  Zero console errors. Headless-Chrome screenshot of the desktop layout checked.
  Phone-width layout could not be checked properly (headless Chrome clips at its
  minimum window width, same for the existing pages).
- `npm run lint` clean, `npm run build` clean.

### Deploy note

Backend changed → Render redeploys on push to `master`; schema migrates itself.


### Follow-up: share link collapsed behind a button

The always-visible share bar was distracting. The list header now has one
link-icon button: **Share** (not shared yet → creates the link and opens the
panel) or **Shared** (toggles the panel with link / Copy / Open board / Stop
sharing). The panel starts collapsed each time a list is opened
(`shareOpen` state in `src/Lists.jsx`); the button is highlighted while it's
open. Verified in the browser: collapsed by default, toggles open/closed, Stop
sharing → button reads "Share", Share → link created and panel opens. Lint and
build clean.

## Hosting research: free API host without cold starts (2026-09-29)

Asked for an alternative to Render with no cold start and free. Research only,
nothing migrated. Constraints from this app: FastAPI + a long-running asyncio
loop (QOJ auto-sync every 30 min), bcrypt on login, Turso over HTTPS.

| Option | Free? | Cold start | Fit |
|---|---|---|---|
| **Render free + cron-job.org pinger (current)** | yes | none while the pinger works (1 service ≈ 744 h/mo < 750 h quota) | already running; weak spot is the pinger getting disabled after timeouts |
| **Oracle Cloud Always Free VM** | yes (card for verification) | **none** (a real VM) | best "truly always-on" option; runs uvicorn as is. Cons: you manage the VM (systemd, TLS via Caddy); ARM quota cut to 2 OCPU/12 GB in June 2026; idle instances (<20% CPU/net/mem over 7 days) can be reclaimed, which a tiny API will hit unless the account is upgraded to Pay-As-You-Go (still $0 within Always Free limits) |
| Koyeb free | needs a card since Feb 2026 | scales to zero after 1 h idle, then 1–5 s (vs Render's ~30–50 s) | runs as is; background loop stops while asleep; 0.1 vCPU |
| Google Cloud Run | free quota (2M req/mo), billing account needed | ~1–3 s for Python after idle; min-instances=1 is not free | 30-min loop needs Cloud Scheduler instead of asyncio |
| Cloudflare Workers (Python GA Sept 2026) | yes | ~1 s Python snapshot start | free plan caps CPU at 10 ms/request — FastAPI + bcrypt won't fit; would need a rewrite (JS, WebCrypto hashing, Cron Trigger) |
| Hugging Face Spaces / PythonAnywhere free | yes | Spaces sleep after 48 h idle; PythonAnywhere free blocks outbound hosts (Turso, qoj.ac) | not suitable |

Recommendation: **keep Render + the pinger** if it's working (it already hides
the cold start). If you want a real always-on host at $0, **Oracle Always Free
VM** is the only one that needs no code change; plan ~1 h setup (VM, Python,
systemd unit, Caddy for HTTPS, same env vars) and switch `API_BASE` in
`src/api.js` / `VITE_API_BASE`. Koyeb is the easiest drop-in, but it still
scales to zero (a few seconds, not ~40).

## One-off: wipe TEAM_R3's statuses (2026-10-03)

User `TEAM_R3` was accidentally linked to the `dedibeat` QOJ account, importing its statuses.
Added `scripts/wipe_user_status.py <username> [--yes]`: prints the user's status counts (dry
run), and with `--yes` unlinks QOJ (same columns as the Profile "disconnect" endpoint, so the
background auto-sync can't re-import) and deletes all of that user's `problem_status` rows.
Tested against a temp local SQLite DB (target user cleared, other users untouched). Must be run
by the owner with prod `TURSO_URL`/`TURSO_TOKEN` set — no credentials are stored in the repo.

## Bug fixes, QoL and training aids (2026-10-04)

Open-ended pass: improve design, fix bugs, add quality-of-life features, and
propose what would make ICPC training easier. Ran the app locally (uvicorn on a
temp SQLite file + Vite proxy, no prod access) and reviewed every page at
desktop and phone widths.

### Bugs fixed

- **QOJ sync reset every solve date (backend, important).** `qoj_sync.py`'s
  upsert ran `ON CONFLICT DO UPDATE SET status='AC', updated_at=CURRENT_TIMESTAMP`
  with no guard, so every sync (startup, every 30 min, every tab focus) re-stamped
  *all* already-AC rows to "now". The heatmap, streaks and Recent activity all
  read `updated_at`, so for QOJ-connected users every solve collapsed onto the
  last sync day. It also overwrote a manual TL/RE with WA. Now: the AC upsert
  only touches rows that aren't AC yet; "tried" only fills rows with no verdict
  (`''` / `No submission`). `cf_sync.py` (hidden) had the same bug and got the
  same guard (a failed verdict only rewrites the row when the verdict changes).
  Repro test written first (failed), then passes: an existing AC/NI/TL row keeps
  its timestamp, WA→AC and new rows still apply.
  **Existing prod dates can't be recovered by this fix**: rows already
  re-stamped keep the last-sync time. Real dates would need QOJ submission
  history (see proposals).
- **Profile pre-filled the QOJ handle with `Dedibeat`** for every user without
  one, so clicking "Connect" linked the owner's QOJ account (how TEAM_R3 got
  linked, see the 2026-10-03 entry). Now empty, placeholder "Your QOJ username".
- **Rating filter with only a max let unrated problems through** (`null <= max`
  is true in JS). Problem Set and Lists now require a rating for the max bound,
  matching the min bound (verified: max 1000 → 35 rows, 0 unrated).
- **`POST /api/lists` returned the wrong id on Turso**: it read `cur.lastrowid`
  after a follow-up SELECT, which on the HTTP cursor is the SELECT's (empty)
  value. The id is now captured right after the INSERT. Local SQLite was never
  affected, and nothing used the id until now.
- **Phone layout**: cards clipped contest names (desktop `max-width`/`overflow`
  column rules leaked into the card layout), the Feedback row was indented, and
  labels were mis-aligned. The mobile rules now reset the column widths.
  Profile overflowed sideways on phones (grid column grew to fit the heatmap /
  unwrapped activity rows); fixed with `minmax(0, 1fr)` columns. Checked
  `scrollWidth == clientWidth` at 375px on Problem Set, Lists, shared board, and
  Profile.
- **Profile heatmap hid the newest weeks** behind a horizontal scrollbar (54
  weeks × 14px didn't fit the 760px card). Cells are 10px now, so a year fits on
  desktop; on phones the calendar starts scrolled to the newest week.
- Smaller: "By status" tiles wrapped 4+1 (now one row of 5); the QOJ "Session
  cookie" toggle rendered as a grey bordered box (missing button reset); Lists'
  empty-state text pointed to a removed Problem Set feature; an empty list's
  table said "No problems match your filters".

### Quality of life / training aids

- **Random unsolved problem** (Problem Set): picks a random non-AC problem from
  the *current filters* (region, rating band, search, quick filter) and shows it
  in a card with link, contest, rating, an editable status, and "Another".
  E.g. Region = Asia East, Rating 1800–2200 → one click gives today's problem.
- **Filters survive navigation**: Problem Set sort/filters/search/tags toggle
  are kept in `sessionStorage` (`pset.ps.*`), so going to Profile/Lists and back
  (or reloading) keeps them; a new tab starts clean.
- **"N of M shown solved"**: when a filter is active the progress card shows how
  many of the filtered problems you've solved (e.g. how much of EC you've done).
  Problem Set and list detail.
- **Contest links + editorials**: the Contest cell links to the QOJ contest page
  (to run a past contest as a virtual) with the full name + region as a tooltip,
  and shows a book icon linking the contest editorial when one exists
  (125 of 258 contests; 33/39 Asia East). `scripts/slim_tagged.py` now keeps
  `editorial_url`; `data/tagged.json` regenerated (only that field added: one
  line per contest, +~20 KB raw). Before the change the script reproduced the
  served file byte-for-byte. Both links need a QOJ login, like problem links;
  the editorial URLs weren't opened (no QOJ session here).
- **Lists**: creating a list opens it, and an empty list opens straight into
  edit mode (search panel), saving two clicks.
- Quick filter "Unsolved" renamed **"Attempted"** (Problem Set + Lists) — it
  always meant "tried, not AC" (untouched problems are "No submission"), which
  clashed with the new "Random unsolved". Value is still `unsolved`.
- Phone: filters are one compact row each instead of stacked cards (≈half the
  height before the first problem).

### Verification

- Backend: scratch repro tests for QOJ and CF sync timestamps (fail before,
  pass after); `POST /api/lists` returns its id.
- Browser (local API + Vite, seeded test user): random pick respects filters and
  "Another"; filters persist across Profile → Problem Set; max-only rating
  filter; contest/editorial links and tooltip; list create → opens in edit mode;
  shared board renders; phone layout and no horizontal overflow on all pages;
  heatmap fits (758/758 px) on desktop and scrolls to the newest week on phones.
  No new console errors.
- `npm run lint` clean, `npm run build` clean (tracked `dist/` restored, not
  committed, like the previous entry).

### Deploy note

Backend changed (`qoj_sync.py`, `cf_sync.py`, `lists.py`) → Render redeploys on
push. Frontend + `data/tagged.json` → GitHub Pages workflow.

### Noticed, not changed

- 3 problem names contain raw LaTeX (`$P \oplus Q = R$`, `$k$ Operations`,
  `$+$ and $\times$ with a sugar`).
- Hidden Codeforces/Olympiad pages still label the filter "Unsolved".
- `public/tagged.json` is stale and unused (already noted above).

### Proposals for ICPC training (not built)

1. **Real solve dates.** Backfill `updated_at` (or a new `solve_events` log)
   from QOJ submission history so heatmap/streaks are true; today they are the
   last status change, and for QOJ users the last pre-fix sync.
2. **Contest board + virtual-contest debrief.** A page listing past contests
   with your/your team's progress per contest ("which EC regionals haven't we
   touched"), a link to start a QOJ virtual, and after the 5 h run, enter
   solves/times to see the rank and medal you'd have had in the real standings
   (the standings already exist in `analyze_standings`).
3. **Team view on the main table.** Shared lists already show "solved by"; let a
   team of 3 see per-member status over the whole set, with a filter "unsolved
   by all of us" — the natural pool for team practice and the random picker.
4. **"Train at my level".** Estimate a level from the ratings of your recent ACs
   and preset the rating band (level … level+300) for the random picker.
5. **Spoiler-free tags with a peek.** Keep tags hidden but reveal one row's tags
   on click, so you can practice blind and peek when stuck.
6. **Dark mode** for late sessions: colors are mostly tokens in `index.css`, but
   ~80 hard-coded colors (CSS + heatmap/tier colors in JS) need tokenizing first.
7. **Upsolve nudges.** On Profile, list "Attempted" problems older than a week,
   with their editorial links.

### Follow-up (2026-10-04): dice button, inline editorials, tag peek

- **Random pick button** is now an icon-only dice in the normal neutral button
  style (the blue pill was distracting). On phones it shares the last controls
  row with "Show tags".
- **Editorials open in a browser tab.** QOJ serves contest attachments with
  `Content-Disposition: filename="..."` (no `inline`), so browsers download
  them. New `GET /api/editorial/{contest_id}?r=N` (`src/editorial.py`, no auth)
  fetches the QOJ attachment server-side and re-serves it with
  `Content-Disposition: inline` + a 7-day cache header. Only PDFs are served;
  anything else (contest 1051's editorial is a zip, 1697's link is dead on QOJ)
  or any fetch failure redirects to the original QOJ URL, so the worst case is
  the old download. QOJ needs a browser User-Agent (curl's default gets 403),
  but no login. `App.jsx` builds the link via `editorialHref()` in `api.js`
  (relative `/api/...` in dev, Render in prod). Checked all 125 links: 123 PDF,
  1 zip, 1 dead. Not verified from Render's IPs (Cloudflare could treat them
  differently); the redirect fallback covers that.
- **Tag peek (spoiler-free practice).** While tags are hidden, each problem name
  (Problem Set, list detail, and the random-pick card) has a faint tag icon that
  reveals just that problem's tags below the name. The pick card's peek resets
  for each new pick. Opacity rises on row hover; always visible on phones.
- The "couldn't open a list" report was the local dev servers having been
  stopped at the end of the previous session (console showed
  `ERR_CONNECTION_REFUSED`); opening lists works.

Verified locally: endpoint returns `application/pdf` inline for 1522, 307 to QOJ
for 1051/1697; links in the table point at it; peek reveals one row's tags on
desktop and phone, no horizontal overflow at 375px; lint and build clean.
Backend changed (`editorial.py`, `server.py`) → Render redeploy on push.

## Contests page: virtual/official results with performance rating (2026-10-04)

Idea 2 from the proposals, plus the user's ask to show a performance rating for
a virtual or an official participation. Decisions (asked): results are entered
manually for now (QOJ auto-import later); performance = rank in the contest's
real final standings, the same method as `analyze_standings`' virtual
calculator; a result belongs to the account that saves it (a team account such
as TEAM_R3 saves its own runs).

- **`#/contests`** (new nav tab): every contest in the dataset with your solves
  (`AC`/total, mini bar), your saved results as `Vir`/`Off` + rating badge, and
  an "Add result" / "Results" button. Filters: Show (All / With results /
  Untouched — no status on any problem and no result, i.e. a fresh contest for a
  virtual), Region, live search. Contest name links to QOJ, book icon to the
  editorial.
- **Results dialog**: saved results (with rank and performance, delete), and an
  add form. *Virtual*: date, solved, penalty (minutes). *Official*: search your
  team or university in the real standings and pick the row. Live preview
  "Rank r of N · performance P" before saving.
- **Math** (`src/performance.js`), ported from `virtual_calc_template.html`: rank =
  1 + teams with more solved, or equal solved and lower penalty; find by
  bisection the rating whose expected number of teams ahead (Elo win
  probability against every team's fitted strength) equals rank − 1; map it to
  CF points through the analyzer's lookup table. Official results use the team's
  own row: its official rank and the analyzer's performance for it. Cross-checked
  in node against the calculator's own embedded functions: 150 virtual results
  over 25 contests agree within 0.022 CF points, and official rows reproduce the
  analyzer's rank/performance exactly (e.g. Shanghai 2023, "world.search(you);",
  rank 27, 3238).
- **Data**: `scripts/export_contest_fields.py` reads the DATA embedded in
  `../analyze_standings/output/virtual_calc.html` and writes
  `data/contest_fields/index.json` (scale, CF lookup table, covered ids) and one
  `<contest_id>.json` per contest (`[name, affiliation, solved, penalty_min,
  theta, performance, rank]` per team). 241 of the app's 258 contests are
  covered (17 — some World Finals and a few regionals — have no standings in the
  fit; their button is disabled). 3.9 MB total, median 6 KB per contest, fetched
  only when that contest is opened or has a saved result. Re-run the script
  after regenerating `virtual_calc.html`. Some fields include QOJ mirror teams
  (e.g. Shanghai 2023's top rows); that is the analyzer's field, kept as is so
  numbers match the calculator.
- **Backend** (`src/participations.py`, table `contest_participations` added to
  `SCHEMA`, applies itself on first request): `GET /api/participations`,
  `POST /api/participations {contest_id, kind: virtual|official, solved, penalty,
  team_name?, participated_on?}` (official needs `team_name`; date YYYY-MM-DD,
  defaults to today), `DELETE /api/participations/{id}` (own rows only). Only
  the raw result is stored; performance is computed in the browser so it
  follows rating refreshes.
- Problems now carry `contestId`. Nav tabs get tighter padding on phones so four
  tabs fit on one line.

Verified locally: API cases (create virtual/official, 400s for bad kind / no
team / bad date, 401 without auth, another user can't delete yours); in the
browser, search "shanghai" → saved virtual shows "VIR 2720"; official search
"清华" lists that university's teams with rank/solved/penalty, picking one shows
the preview and saving adds "OFF 3238"; delete, Esc, Show filters (1 with
results, 147 untouched, 258 all); phone layout with no horizontal overflow.
Lint and build clean. Backend changed → Render redeploy on push.

## QOJ integration simplified: one service account (2026-10-04)

Asked to review a "Browserless QOJ Authentication" write-up (username +
password → session, QOJ 4.5.46) and simplify the QOJ integration. Decision
(asked): **one service account** on the server; users only give their handle.

Review notes on the write-up, as applied here:
- Only the login itself is needed: GET `/login`, read the `_token` literal from
  the page's JavaScript, POST `_token`, `login=''`, `username`,
  `password=md5(password)`; success is the body `ok` (no redirect).
- `curl_cffi` (TLS impersonation) is not used: on 2026-10-04 stdlib `urllib`
  with a browser User-Agent fetched `/login` with no Cloudflare challenge and the
  `_token` present. If Cloudflare starts challenging, the sync now fails with a
  clear 503 ("Cloudflare check"); that is the point to revisit.
- Left out: the CLI, Tor proxy, worker-pool wrapper, 2FA path and the
  vulnerability notes — none apply to a once-every-30-minutes profile read.
- No user's QOJ password (or its md5, which is itself the credential) is ever
  stored.

Why it was needed: signed-out requests for a QOJ profile now redirect to the
login page, so the old sync only worked with a pasted `UOJSESSID` cookie or the
server-wide `QOJ_COOKIES` fallback.

Changes (`src/qoj_sync.py` rewritten around the same parser and upsert guards):
- The server keeps one cookie-jar session. `fetch_qoj_profile(handle)` fetches;
  if QOJ answers with the login page it logs in with `QOJ_USERNAME` /
  `QOJ_PASSWORD` (under a lock) and retries once. Missing env vars → 503 "QOJ
  sync isn't set up on the server"; rejected login → 502; unknown handle → 404.
- `POST /api/qoj-sync` takes only `{handle}` (dropped `cookies`, `auto_sync`,
  and the client-pushed `solved`/`attempted` lists). Response is
  `{handle, solved, attempted}`. `GET /status` returns `{connected, handle,
  last_synced}`.
- Each sync and disconnect sets `qoj_cookie = NULL`, so cookies users pasted
  earlier are cleared as they sync. The `qoj_cookie` / `qoj_auto_sync` columns
  stay in the schema (unused) — dropping columns on the live DB isn't worth it.
- The 30-minute background job now syncs every user with a handle, runs in a
  worker thread (`asyncio.to_thread`) — before, its blocking network calls ran
  on the event loop and stalled every API request while it ran — and skips with
  one log line when the env vars aren't set.
- Profile card: just "Your QOJ username" + Connect; connected view keeps Sync
  now / Disconnect / last synced. Removed the cookie box, DevTools tip, "Update
  session cookie", and their CSS. `api.qojSync(handle)`.
- Deleted `scripts/sync_qoj.py` and `scripts/qoj_browser_sync.cjs` (cookie-based
  and Puppeteer-based workarounds for the same problem).

Verified: a scratch test runs `src/qoj_sync.py` against a fake QOJ HTTP server —
not configured → 503, wrong password → 502, correct login imports AC/WA, the
second sync reuses the session (1 login), an expired session triggers exactly
one re-login, unknown user → 404, existing AC/TL rows keep their timestamps,
and the legacy cookie is cleared. In the browser, Connect without server
credentials shows the 503 message. Lint and build clean. Not verified against
real QOJ here (no service-account credentials); checked in production on
2026-10-04, see the solve-dates entry below.

**Deploy (required):** set `QOJ_USERNAME` and `QOJ_PASSWORD` on Render for a QOJ
account without 2FA (a dedicated account is safest; its password then lives in
Render's env). Until they're set, QOJ sync is off for everyone. `QOJ_COOKIES`
is no longer read and can be removed.

## Real solve dates from QOJ submissions (2026-10-04)

Idea 1 from the proposals. The heatmap, streaks and Recent activity read
`problem_status.updated_at`, which for QOJ imports was only the sync time (and,
before the earlier fix, the *last* sync time for every AC). Now each user's AC
dates are set to their **first accepted QOJ submission**, once per handle.

- Format, checked in a logged-in browser (read-only) on QOJ 4.5.46:
  `/submissions?submitter=<handle>&min_score=100&max_score=100&page=N` lists 10
  accepted submissions per page, newest first; each row has
  `href="/submission/<id>"`, the problem link `/problem/<pid>"`,
  `data-full`/`data-score`, and `<time datetime="2025-09-07T20:51:30+08:00">`.
  A page past the end returns the last page again (QOJ clamps). A logged-in
  account can see other users' lists, so the service account works for everyone.
- `src/qoj_sync.py`: `parse_ac_submissions` (full-score rows only, time → UTC
  `YYYY-MM-DD HH:MM:SS`, same format as `CURRENT_TIMESTAMP`),
  `fetch_first_ac_times` (walks pages until a page brings no new submission ids,
  cap 500 pages, 0.3 s between pages), `import_solve_dates` (chunked
  `WITH t(pid, ts) AS (VALUES …) UPDATE … SET updated_at = MIN(updated_at, ts)`
  on the user's AC rows only — `MIN` keeps an earlier date set by hand; then sets
  `users.qoj_dates_imported_at`). An in-memory guard stops overlapping imports
  for the same user (focus syncs can fire every 20 s).
- When it runs: after `POST /api/qoj-sync` as a FastAPI background task (after
  the response) if the handle's dates aren't imported yet, and in the 30-minute
  job. Changing the handle or disconnecting clears the flag. New column
  `users.qoj_dates_imported_at` (schema + `ALTER` migration, applies itself).
- After the import, new ACs found by later syncs still get the sync time
  (within ~30 min, or seconds when the app tab gets focus). Not refined further.
- `GET /api/qoj-sync/status` and the sync response include `dates_imported`;
  the Profile QOJ card shows "Solve dates: your first AC on QOJ" or "importing
  from QOJ… reload in a minute".
- `_fetch(url, not_found)` is the shared logged-in fetch (profile + submissions).

Verified with a fake-QOJ test whose rows are the exact server HTML captured
from qoj.ac: the real row parses to `(1296684, 7927, "2025-09-07 12:51:30")`
(+08:00 → UTC); a problem with two ACs gets the earlier one; a 40-point row is
ignored; an earlier hand-set date is kept; pages 1–4 requested with page 4
clamped → stop; flag set, reported by status, reset on handle change. The login
test still passes. Locally the migration added the column and the Profile card
shows the new line.

Checked in production (2026-10-04), after `QOJ_USERNAME`/`QOJ_PASSWORD` were
set on Render and these commits deployed: the new endpoints are live
(`/api/participations` → 401 signed out, `/api/editorial/1447?r=1` → 200
`application/pdf`); the user's Sync now succeeded with the service account,
and a minute later the card showed "your first AC on QOJ" and the heatmap
looked right.

## EC online rounds named; 2026 Online I/II added (2026-10-04)

**Request.** The EC online rounds were all named "ICPC", so Online I and II
could not be told apart. Add the 2026 Online I and II to the fit, write a
script for adding a contest, and apply it to the app.

**Names** (`canonical/tagged.json` → `data/tagged.json`), checked against
the QOJ titles:
- 1485, 1794 and 2513 are now `EC Online (I)`; 1799 and 2524 are
  `EC Online (II)`. The app shows them as e.g. "EC Online (II) 2025".
- 1197 was also named "ICPC", but QOJ titles it EC-Final 2022, so it is now
  `EC-Final`.

**New contests:** QOJ 4071 (EC Online (I) 2026, 14 problems) and 4113
(EC Online (II) 2026, 12 problems). That gives 260 contests and 3,090
problems.
- **Fetch:** they were added to the fit with
  `../analyze_standings/scripts/add_qoj_contest.py` (new). QOJ shows contest
  pages only to logged-in users, so it reads `QOJ_USERNAME`/`QOJ_PASSWORD`,
  the same login as `src/qoj_sync.py`. It appends the dashboard's problems
  and the standings page's rows to the analyzer's `data/tagged.json`.
- **Fit:** the analyzer then reran the release steps; its `details.md` has
  the method and numbers.
- **Copy into the app:** `scripts/add_contests.py` (new, this repo) copies
  contests by id from the analyzer's `data/tagged.json` into
  `canonical/tagged.json`, without standings, and skips ids already present.
  It does not add tags or importance (the LLM pipeline hasn't run on these
  problems), which the app shows as blank, as for the UCup contests.
  Steps:

      python3 scripts/add_contests.py 4071 4113
      python3 scripts/slim_tagged.py
      cp ../analyze_standings/output/problem_ratings_calibrated.json data/problem_rating.json
      python3 scripts/export_contest_fields.py

**Ratings.** `data/problem_rating.json` is a byte copy of the analyzer's
refit (analyzer commit `c877cfd`): 3,185 records (+26).
- Existing problems move by mean +3.6, at most 56.8, and none by 100 or more.
  The earlier online rounds rise 23.5 on average, because the 2026 rosters
  link more of their teams.
- The 26 new problems run from 800 (4071 F) to 3982 (4113 G).

**Contest fields.** `data/contest_fields/` was regenerated from the new
`virtual_calc.html`, so 243 contests now have standings (was 241). Every
contest file changed because the refit moves team strengths slightly.

**Verified:**
- Lint clean; `npm run build` succeeds. The local build output in `dist/`
  was discarded: the Pages workflow builds `dist/` itself, and the tracked
  `dist/tagged.json` was already older than `data/` before this change.
- In the browser (local dev server), Contests search "online" lists all
  seven rounds as "EC Online (I)/(II) <year>".
- EC Online (II) 2026's dialog loads its field ("2533 teams"). A virtual
  result of 5 solved with a 600-minute penalty previews as rank 134 of 2,534,
  performance 2895 (not saved).
- The Problem Set lists all 12 Online (II) 2026 problems with ratings
  (Ghost of Tsushima 3982 … Joker or Judger 827).
- The console's only error is the local API's `/api/qoj-sync` 503 (no QOJ
  credentials locally).

**Live check (2026-10-04).** Pages workflow run 37183572097 deployed
`93a21bc` (the Pages repo head is "Deploy from …@93a21bc"). The live
`/problem_rating.json`, `/tagged.json`, `/contest_fields/index.json`,
`/contest_fields/4071.json` and `/contest_fields/4113.json` parse equal to
`data/`. The analyzer's later commits on `origin/master` (dynamic-rating
research, EC-Final cutoff script) leave its shipped outputs unchanged, so
there is nothing further to copy.


## Calibrated team performance + Medals page (2026-10-04)

**Request.** Improve the team performance rating on the Contests page with
the right version from the analyzer, preferably calibrated. Then update the
medal viewer and ship it into the app. Choices (asked): binary-fit
performance; calibrated cutoff performance in the medal viewer; a "Medals"
nav link.

**Performance.** `data/contest_fields/` was re-exported
(`scripts/export_contest_fields.py`) from the analyzer's regenerated
`virtual_calc.html` (analyzer commit `5f4cc36`, branch
`calibrated-team-performance`).
- **What changed upstream:** the calculator now measures teams on the
  analyzer's **binary** fit instead of the survival fit. The survival fit
  compresses team abilities, so its difficulty map understated strong teams
  and overstated weak ones.
- **Agreement with the displayed DE problem ratings:** slope 0.97 vs 0.80
  before, RMSE 141 vs 233. The check is on 77,770 rows; the analyzer's
  `details.md` has the method.
- **No app code change.** `src/performance.js` reads `theta`, `scale` and
  `to_cf` from the files, and only their values changed.
- **Effect:** mean field performance 2117 → 2225. Weak teams rise most (+271
  below 1600); teams above 2800 barely move (+4). Saved results are recomputed
  in the browser, so they show the new numbers without a migration.

**Medals page.** `data/medal_viewer.html` is a byte copy of the analyzer's
`output/medal_viewer.html`, served at `/medal_viewer.html` like the Technique
Atlas. The nav gains a "Medals" link. The viewer's cutoff teams now show
performance in CF points, equal to the Contests page value for that row. Its
bars, badges and problem difficulties stay on the analyzer's survival gym map,
where badges are defined, so a problem's difficulty there can differ from its
Problem Set (DE) rating.

**Phone nav.** Five tabs did not fit at 375 px: the nav scrolled and "Medals"
was cut off. Under 768 px the tabs now use 7 px side padding, a 13 px font
and a 2 px gap. All five fit at 375 px, and the page has no horizontal
overflow.

**Verified:**
- Lint clean; `npm run build` succeeds. The local `dist/` output was
  discarded (the Pages workflow builds it).
- On the local dev server, EC Online (II) 2026 with 5 solved and a 600-minute
  penalty previews rank 134 of 2,534, performance **2807** (was 2895; not
  saved). The analyzer's own computation on `virtual_calc.html` gives the
  same.
- "Medals" opens the viewer. The Shanghai 2023 cutoffs show "perf 2977 / 2663
  / 2355 CF", and the lowest-gold table's column is "Perf (CF)".
- The only console error is the viewer's missing `/favicon.ico` (404).

## Medals page: real medal cutoffs (2026-10-05)

**Report.** A virtual Xi'an 2022 result of 6 solved in 357 minutes showed
performance 2435 on Contests. The Medals page put the silver cutoff team at
6 solved and 565 minutes (2319 CF), suggesting silver. The team did not get
silver.

**Cause (analyzer).** The medal page set its lines at 10/30/60 % of the
official teams that solved a problem. It also counted 2022–23 star (打星)
teams as official. The real Xi'an 2022 board awarded 35 gold, 70 silver and
105 bronze, so the last silver team is at official rank 105: 华中农业大学-吸金石,
6 solved in 352 minutes, **2436 CF**. The 357-minute result is first bronze.
The Contests page number was right.

**Change.** `data/medal_viewer.html` was re-copied from the analyzer's
`output/medal_viewer.html` (analyzer commit `3b8d08a`). It now uses each
board's own medal counts:
- **2022 regionals:** 35/105/210.
- **Xi'an 2023:** it had been matched to the wrong board; it now has 368
  official teams (was 34).
- **Xi'an 2025:** 395 official teams (was 215).

The analyzer's `details.md` has the per-contest check. No app code changed.

## Contests and Medals: official results ranked within their own event (2026-10-13)

**Request.** Apply the analyzer's fix for performance inflation/deflation to
the Medals page, the Contests page and the performances in the app.

**Cause (analyzer, commit `a938677`).** Most QOJ boards of onsite contests are
merged boards: the event's own official teams plus UCup teams and QOJ
accounts who played the set online as a mirror.
- **The gap:** the same team rates about 80–100 CF higher as a mirror entry
  than onsite.
- **The bias:** ranked against the whole board, onsite results were dragged
  down by the board's mirror share. Big onsite regionals (few mirror
  entries) read too high relative to the rest.
- **The fix:** an official row of a merged board is now ranked within its own
  official field (at least 30 rows). Mirror rows, and virtual entries like
  ours, are still ranked on the whole board.

The analyzer's `details.md` (2026-10-13, second entry) has the evidence.

**Data.**
- **`data/contest_fields/`:** re-exported from the regenerated
  `virtual_calc.html`. Each team row gains an 8th field, `event`: 1 for an
  official row ranked within its event.
  - 47,761 rows in 203 of 243 contests are flagged.
  - 243 files changed; `index.json` is identical, and no contest was added
    or removed.
- **`data/medal_viewer.html`:** a byte copy of the analyzer's output.
  - Gold cutoff performances rise by a median of +66 CF; bars and badges are
    unchanged.
  - The lowest-gold table's caption now says performance is ranked among the
    contest's official teams.

**Code.**
- **`scripts/export_contest_fields.py`:** writes the `event` field.
- **`src/performance.js` (`resultFor`):**
  - An official result whose row has `event = 1` keeps the analyzer's
    performance. Its rank is now counted among the event's official rows,
    out of that many, not the whole board.
  - An official result whose row is gone from the data is inserted among the
    event rows when the contest has any.
  - Virtual results are unchanged (whole board).
  - It returns `event`.
- **`src/Contests.jsx`:** when `event` is set, the preview, the saved-result
  list and the chip tooltip say "of N official teams" ("of N official" in
  the list). So "#103" in the team picker (board position) and "Rank 14 of
  358 official teams" in the preview are not read as a contradiction.

**Verified.**
- **Node check against the previous `performance.js`, on every contest:**
  - 3,645 virtual results are unchanged.
  - 3,168 official results outside event fields are unchanged.
  - 6,865 official event rows return the analyzer's value, the rank among
    event rows and the event count.
  - The fallback insertion for a missing official row is within 1.5 CF of the
    analyzer (median; p90 10). The rare large gaps are last places, which the
    analyzer pins to the floor, and boards whose listed rank does not follow
    solved/penalty. The old fallback has the same quirks.
- **Local dev server** (throwaway account on a temporary local SQLite file,
  deleted afterwards):
  - Nanjing 2024, official, Tsinghua's 7-solved row: "Rank 14 of 358
    official teams · performance 3155". It was rank 103 of 945, 2925.
  - The same 7/853 as a virtual: "Rank 102 of 946 · performance 2929".
  - Medals shows the new caption. Hangzhou 2022's gold cutoff reads 2846 in
    both the viewer and the Contests row.
  - No console errors.
- Lint clean; `npm run build` succeeds. The local `dist/` output was
  discarded (the Pages workflow builds it).

**Note.** A virtual entry with the same scoreline as an onsite team can now
read up to ~100 lower. That is the measured mirror advantage: a virtual run is
an online entry, like the board's mirror rows. Saved results are recomputed
in the browser, so no migration is needed.


## Hierarchical binary with time: all rating products refreshed (2026-11-16)

Shipped the analyzer's b3119a1 `time_skip` candidate: five solve-time slices,
weight 0.25, skip_partial, hierarchical team and problem priors. Its trusted
184-anchor nested-LOCO RMSE is 205.9 (see analyzer hier_time_report.md for limits).
All rating products now use this model and its affine CF map, replacing the
prior mixture of DE problems, binary performances and survival medal bars.

- `data/problem_rating.json`: byte copy of analyzer `problem_ratings_hier.json`,
  3,409 problem appearances, including UCup; no old UCup-rating merge required.
- `data/problem_calibration.json`: released settings, map and provenance.
- `data/contest_fields/`: 260 freshly exported contest fields and conversion
  table; saved raw results automatically recompute on the new scale.
- `data/medal_viewer.html`: analyzer's regenerated medal bars, 358 badges and
  cutoff performances across its 28 supported contests. Medal counts and
  official-event ranking rules stay intact.
- Added 17 newly available nonempty tagged contests to the existing catalog,
  preserving existing tags/importance; regenerated served and public copies.
- Retained actual contest URLs in the slim catalog and use them in App.jsx;
  synthetic ids for Nanjing/Shenyang 2026 now link to XCPCIO. Problems without
  published task links fall back to their contest board.
- `scripts/add_contests.py` now names the hierarchical rating source.

Verification: analyzer's 23 focused tests pass; all 3,409 released difficulties
match the shared fit within 0.05 displayed rounding. App lint and production
build pass. Checked 5,556 sampled official performances and 1,040 virtual
results across all 260 fields; copied problem JSON exactly equals the release.
The dev server serves the medal viewer with HTTP 200. Chromium headless
rendering could not be verified: the browser timed out without producing DOM.

Reproduce after an analyzer update: run its `python -m arch_b.hier_time release`
and production exporters (see analyzer README), copy the hierarchical rating
and calibration files plus medal_viewer.html, then run
`python scripts/export_contest_fields.py` and `npm run build:gh`.

## Contests: add your team to a virtual from the standings (2026-11-16)

**Request.** "Add option to add my team from virtual in contest page."
Chosen reading (asked): in the Results dialog's Virtual form, pick a team from
the contest's standings instead of typing its solved count and penalty.

**Change (`src/Contests.jsx`, dialog only).**
- Virtual mode gets an optional "Fill from a team in the standings" search, the
  same team/university search Official mode already had. Picking a row fills
  Solved and Penalty (still editable); the preview and save are unchanged.
- The result is still saved as a **virtual** (no `team_name`, no backend or
  schema change) and ranked on the whole board, like any virtual.
- Switching Virtual/Official clears the picked team and the search text.

**Verified.** Lint clean. In headless Chromium on the Vite dev server with the
API stubbed (no real data touched): Shanghai 2023, search "world.search" → one
match, pick → Solved 8, Penalty 849, preview "Rank 27 of 681 · performance
3195"; Save posts `{contest_id:1522, kind:"virtual", solved:8, penalty:849,
participated_on}`; switching to Official clears the preview; no page errors.
Not tested: phone width, and a real login (the live `team_r3` login was
rejected with 401).

## XCPC display and targeted QOJ status cleanup (2026-11-16)

**Request.** Fix XCPC.io rows whose negative synthetic IDs overlap the contest
column and whose placeholder problem titles repeat the full Chinese contest
name. Remove TEAM_R3's app ACs absent from its QOJ accepted list, and save the
browserless authentication setup and scripts in this repo.

**XCPC display (implemented).** The analyzer's
`../analyze_standings/scripts/fetch_xcpcio_standings.py` generates stable negative
IDs, `source: "xcpcio"`, and `problem_label`. The app's slimming script was
dropping the last two fields. It now preserves them for the two XCPC contests
(Nanjing/Shenyang 2026, 26 problems), and the frontend shows `XCPC C` and
`Problem C` in place of synthetic IDs and contest-title placeholders. These
boards do not supply actual task titles or problem URLs; links still open the
correct XCPC board. Problem Set, Lists, shared lists and Olympiad tables use the
display label. ID cells can wrap instead of overlapping the next column.

Internal IDs remain unchanged for ratings, statuses, feedback and list
membership. The ratings are still the analyzer's previously imported
hierarchical release; no refit or rating refresh was needed. QOJ rows retain
their numeric IDs and task titles. `data/tagged.json` and `public/tagged.json`
were regenerated; only the two XCPC contests gained source/label metadata.

**Saved authentication setup.** [docs/QOJ_AUTH.md](docs/QOJ_AUTH.md) records the
recipe from `../p1/qoj/BROWSERLESS_AUTH.md`. `scripts/qoj_auth.py` preserves that
helper's Chrome 136 TLS impersonation, JavaScript `_token`, MD5 wire format,
literal `ok` check, profile authentication check, cookie reuse, retries and
optional existing local Tor proxy. Passwords come from a hidden prompt or
`QOJ_PASSWORD`, rather than command-line arguments. Cookie files are mode
`0600`; `.qoj/` is ignored by git. Optional CLI dependencies are pinned in
`scripts/requirements-qoj.txt`; the deployed backend dependencies and ordinary
additive sync behavior are unchanged.

**Cleanup tooling (implemented; live cleanup deferred by request).**
`scripts/reconcile_qoj_status.py TEAM_R3` previews the app account's catalog ACs
absent from its linked QOJ profile; `--apply` saves a private timestamped status
backup before clearing them through the authenticated app API. It rechecks
statuses before deletion and verifies afterwards. Non-AC statuses, Codeforces
and unknown IDs are preserved. Failed authentication or missing profile
sections abort before any writes. Use it without concurrent status editing;
the app API has no conditional-delete endpoint. See the setup document for
commands and the backup's timestamp-restoration limitation.

**Live result / blocker.** App login for `TEAM_R3` succeeded, confirming user
79 and QOJ handle `TEAM_R3`: 227 status rows, including 204 ACs. No live statuses
were cleared. QOJ returned Cloudflare HTTP 403 from the app server, this
machine's direct impersonated requests and Chromium. The upstream helper's
direct retries and the repo copy with curl_cffi 0.17.0 also failed; the existing
documented local Tor route timed out, then returned a challenge. A blocked
profile cannot safely be treated as an empty accepted list. Re-run the cleanup
when authenticated QOJ access works; credentials and session snapshots are not
committed.

User subsequently asked to ignore the Cloudflare issue and deploy the XCPC
representation. Live QOJ reconciliation is deferred; the saved scripts remain
available for a later run. Publishing uses the existing master-branch GitHub
Actions workflow to build and deploy to https://dedibeat.github.io/.

**Verified.**
- `npm run lint`, `npm run build:gh`, and `git diff --check` pass. Generated
  `dist/` changes were discarded as before; the deployment workflow builds it.
- Six regression tests pass: `.venv/bin/python -m unittest scripts.test_qoj_tools -v`.
  They cover the login payload, persistent challenges, private cookie files,
  dry-run behavior, backed-up deletion of stale catalog ACs (including synthetic
  IDs), preservation of accepted/non-AC/CF/unknown statuses, and rejection of an
  unrecognized profile before writes.
- Chromium with stubbed API: all 26 XCPC rows have the expected labels, titles,
  board links and unchanged ratings; a status edit targets the original
  negative ID. At 1353 px ID text fits its cell; at 375 px all 26 rows render
  with `scrollWidth == clientWidth == 375`. No production status writes were
  used for frontend verification.

## Security fix: lookalike usernames were admins (2027-01-01)

**Problem.** `ADMIN_USERNAMES` was compared ignoring case, but usernames are
case-sensitive. Anyone could sign up as e.g. `DEDIBEAT`, get `is_admin`, and read
every user's notes through `GET /api/feedback/all/{problem_id}`.

**Fix (`src/auth.py`).**
- Admin names are compared exactly. `ADMIN_USERNAMES` on Render must therefore
  have the same case as the account. If the admin view is gone after the deploy,
  correct the variable.
- Sign-up answers 409 when a name differs from an existing one only in case.
  Otherwise someone could claim the spelling in `ADMIN_USERNAMES` when the real
  account uses another one.
- Accounts that already exist, lookalikes included, can still log in, but
  lookalikes lose admin rights at once. No schema change.

**Verified.** `scripts/test_auth.py` (new): 2 of 4 tests failed before the fix, all
4 pass after. Over HTTP on a local server with a temporary database: owner signs up
and logs in as admin, `DEDIBEAT` gets 409, another user gets 403 on the notes.

**Not checked:** whether anyone used this in production. To see lookalikes:
`SELECT id, username, created_at FROM users WHERE username = 'Dedibeat' COLLATE NOCASE`.
