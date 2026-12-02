# idxpayoff

An index advisor for SQLite that measures instead of estimating, then picks the index set by exact optimization and proves it by re-measuring.

## The problem

Every serious database has an index advisor. PostgreSQL has HypoPG and Dexter, SQL Server has the Database Engine Tuning Advisor, MySQL has several. SQLite, which runs on more devices than all of them combined, has none, and the reason is structural: those tools all lean on a hypothetical index facility, a way to ask the planner "what would you do if this index existed" without building it. SQLite has no such facility. There is no `EXPLAIN` cost number to read either, so there is nothing to estimate with.

So the advice people actually follow is a folk rule: index every column that appears in a `WHERE` or `JOIN` clause. On the demo database in this repository that rule produces 32 indexes taking 60.7 MB on top of 13.7 MB of data, and it is 2.7 times slower than necessary, because every index has to be maintained on every insert, update and delete, and that write amplification is invisible until you measure it.

## What it does

`idxpayoff` takes a SQLite database and a workload file (read statements, write batches, and the weight of each), and returns the set of indexes worth creating.

1. **Enumerate candidates.** Columns are pulled out of the workload SQL and mapped back to tables through the live schema, tagged by the role each one plays (equality, join, range, order, group). Roles decide which multi column and covering candidates are worth considering. Columns that are already the rowid are skipped.
2. **Profile by measurement.** Each candidate is built on its own, `ANALYZE` is run so the planner sees fresh statistics, every statement is timed, and the index size is read from the page count. That is one index build per candidate, linear in the candidate set.
3. **Solve exactly.** The measurements become a mixed integer program: select indexes, assign each read statement to the one index that serves it, pay the write overhead of everything selected, and respect a byte budget. HiGHS, reached through `scipy.optimize.milp`, returns the optimum together with a dual bound, so the optimality gap is a reported number (0.0000 percent on the demo) rather than an assumption.
4. **Verify and refine.** The MILP optimum is a seed, not an answer, because the per candidate model ignores index interaction. Every proposal is materialized and timed for real; rejected sets come back to the solver as no good cuts; only a proposal that beats the incumbent by more than the measurement tolerance is accepted.
5. **Report.** Emitted as `CREATE INDEX` statements, with a round robin comparison against no indexes, index everything and ratio greedy, a measured budget frontier, and a sensitivity sweep over the read to write ratio.

## Why it is interesting

The thing that makes SQLite hard to tune is also what makes it easy. There is no what-if API, so an advisor cannot estimate. But SQLite is embedded and in process, so building an index and running the real workload costs milliseconds, which means an advisor does not have to estimate. Measuring every candidate directly is affordable here in a way it never is for a client server database, and it removes the estimation error that index advisors spend most of their complexity fighting.

The measurements then say things an estimate would never have found, all of them from the run in `docs/results.json`:

- `events(kind, ts)` is a completely reasonable looking index. On its own it makes the read workload **1784.6 ms per workload unit slower**, because the planner starts choosing it for a statement it does not actually help. Estimate based advisors produce exactly this index.
- The same index is in the final chosen set, and removing it from that set costs **504.3 ms**. Harmful alone, essential in company. Index interaction is not a second order correction here, it is the dominant term: the per candidate model is wrong by 34.1 percent on average and 40.9 percent at worst against measurement.
- More index space is not monotonically better. The measured frontier turns around: the best measured point sits at 19.2 MB, and both 26 MB and 60.7 MB of indexes are slower.
- The right answer depends on the write share, and it moves a lot. Re-pricing the same measurements for a workload with no writes selects all 32 candidates; at the demo's mix it selects 9; at four times the write weight it selects 6.

Two further properties make the result checkable rather than merely asserted. The MILP formulation is tested against exhaustive enumeration over all 2^8 subsets on random models, so the exactness claim is verified and not trusted. And `scripts/leave_one_out.py` drops each chosen index in turn and measures the consequence, which turns "these indexes pay for themselves" into a table of numbers.

## Architecture

FigJam board: https://www.figma.com/board/484MeYOGISOmViqVCX2sI6

The diagram shows the pipeline from database and workload through candidate enumeration, the measurement harness, the exact MILP and the refinement loop that feeds measured rejections back to the solver, out to the emitted DDL and the comparison report.

```mermaid
graph TD
  A["workload plus schema"] --> B["candidates"]
  B --> C["measure each candidate alone"]
  C --> D["cost model: read times, write overhead, bytes"]
  D --> E["exact MILP, HiGHS dual bound"]
  E --> F["materialize and measure"]
  F -->|"slower than the incumbent"| G["no good cut, re-solve"]
  G --> E
  F -->|"faster by more than the tolerance"| H["new incumbent"]
  H --> F
  F --> I["verified index set and DDL"]
```

## Results

![Before vs After](docs/before_after.png)

The metric is milliseconds of database time per workload unit, where one unit is roughly one second of traffic for a small order backend: 230 read executions across 15 statements, 400 inserted rows and 200 status updates. Every number below was measured on one machine in a single run, with configurations evaluated round robin and the per statement minimum taken across rounds.

| configuration | indexes | read ms | write ms | total ms | index space |
|---|---|---|---|---|---|
| no indexes (primary keys only) | 0 | 2345.50 | 4.91 | 2350.41 | 0 MB |
| index everything | 32 | 7.30 | 211.16 | 218.46 | 60.71 MB |
| ratio greedy, same measurements | 11 | 12.87 | 91.73 | 104.61 | 28.30 MB |
| idxpayoff | 9 | 28.73 | 51.22 | 79.95 | 19.93 MB |

The baseline is the untuned database, which needs 2350 ms of database time per second of traffic and therefore cannot keep up at all. The chosen set brings that to 79.95 ms, **29.4 times faster**, using 19.93 MB of indexes.

The more interesting comparison is against the alternatives a developer would actually reach for. Indexing every predicate column reaches 218.46 ms, so `idxpayoff` is **2.73 times faster using 3.05 times less index space**. The gap is almost entirely write amplification: index everything spends 211.16 of its 218.46 ms maintaining indexes, against 51.22 ms for the chosen set. Ratio greedy on the identical measurements reaches 104.61 ms with 11 indexes, so the exact solve is **1.31 times faster with 1.42 times less space**, and it dominates greedy at every one of the six budget points on the frontier.

Accepting a slower read time is the deliberate trade: the chosen set reads in 28.73 ms rather than 7.30 ms, and buys back four times that in write cost.

Measurement discipline behind the numbers:

- The no index configuration was re-measured at the end of the run as a drift check: 2442.80 ms at the start, 2441.32 ms at the end, a 0.06 percent difference over about ten minutes.
- Each timed write batch starts from a truncated write ahead log and pays for the checkpoint of its own dirty pages. Without this, a configuration is charged for write back that earlier configurations caused, which is decided by measurement order rather than by the index set: the identical 15 index set measured 51 to 54 ms of write cost one way and 26 to 27 ms the other, both repeatable.
- Index sizes are measured from live page counts, not estimated. The chosen set's 19.93 MB measured as a set agrees to 5 percent with the 18.94 MB sum of its members measured individually.
- The run cost 277 index builds and 4182 timed statement executions, about ten minutes.

Leave one out, from `scripts/leave_one_out.py`, measuring the chosen set at 78.01 ms and each set with one index removed:

| index removed | without it | delta |
|---|---|---|
| events(kind, customer_id) | 1897.48 ms | +2332.3% |
| order_items(order_id, product_id) | 1754.84 ms | +2149.4% |
| events(kind, ts) | 582.30 ms | +646.4% |
| orders(customer_id, placed_ts) | 462.48 ms | +492.8% |
| order_items(product_id, qty) | 395.92 ms | +407.5% |
| customers(email, region_id) | 151.76 ms | +94.5% |
| products(brand_id) | 137.11 ms | +75.8% |
| orders(status, placed_ts) | 113.44 ms | +45.4% |
| customers(region_id, tier) | 82.68 ms | +6.0% |

Every chosen index earns its place: removing any one of them makes the workload slower, the weakest by 6.0 percent and the strongest by a factor of 24.

## How to run it

Requires Python 3.9 or newer. SQLite comes from the standard library.

```
pip install -r requirements.txt
```

Run the full demo, which builds the database, tunes it and writes the result artifact. Expect roughly ten minutes, most of it index builds:

```
python scripts/run_demo.py
python scripts/make_chart.py
python scripts/leave_one_out.py
```

Tune your own database:

```
python -m idxpayoff --db path/to/your.db --workload path/to/workload.json
python -m idxpayoff --db path/to/your.db --workload workload.json --budget 8MB --json out.json
python -m idxpayoff --db path/to/your.db --workload workload.json --apply
```

Without `--apply` the database is left exactly as it was found: every index the harness creates is dropped on the way out. A workload file looks like this, with weights as execution counts:

```json
{
  "name": "example",
  "reads": [
    {"id": "by_customer", "weight": 40, "sql": "SELECT id FROM orders WHERE customer_id = 4211"}
  ],
  "writes": [
    {"id": "insert_items",
     "weight": 1,
     "sql": "INSERT INTO order_items(id, order_id, qty) VALUES(10000001, 5, 1)",
     "undo": "DELETE FROM order_items WHERE id >= 10000000"}
  ]
}
```

Write batches need an `undo` that restores the table exactly, because the harness replays each batch many times against the same database. `examples/shop_workload.json` shows larger batches built with a recursive CTE.

Tests, including the brute force check of the MILP formulation:

```
python tests/test_idxpayoff.py
```

## Example output

From `python scripts/run_demo.py`, abbreviated:

```
candidates: 32 over 5 tables
profiling each candidate on its own (one index build each)
baseline (no managed indexes)
  [ 1/32] order_items(order_id, product_id, qty, unit_cents)   5820.0 KB  read  -1111.19 ms  write   +12.46 ms
  [ 3/32] orders(customer_id, placed_ts, status, total_cents)   2500.0 KB  read   +382.38 ms  write   +12.49 ms
candidate set totals 60.70 MB, budget unbounded
solving the exact model optimum
  186 variables, 154 constraints, 0.015 s, model cost 131.49 ms, dual 131.49 ms, gap 0.0000%
  ratio greedy model cost 164.18 ms with 11 indexes
refining against measured workload time
  seed measured 78.46 ms (model said 131.49 ms, error -40.3%)
  milp-cut   9 indexes  20476.0 KB  measured    77.85 ms  (model   131.71 ms, -40.9%)
  add       10 indexes  20612.0 KB  measured    78.89 ms  (model   131.73 ms, -40.1%)
  drop       8 indexes  20476.0 KB  measured   136.38 ms  (model   132.30 ms,  +3.1%)
verifying all configurations round robin
  round 3/3: no-indexes=2350.4 ms  index-everything=218.5 ms  ratio-greedy=104.6 ms  idxpayoff=80.0 ms
  write weight x0.0   -> 32 indexes,  60.70 MB, model cost     56.39 ms
  write weight x1.0   ->  9 indexes,  18.94 MB, model cost    131.49 ms
  write weight x4.0   ->  6 indexes,  16.83 MB, model cost    284.99 ms

chosen indexes
  CREATE INDEX idxpayoff_customers__email_region_id ON customers(email, region_id);
  CREATE INDEX idxpayoff_customers__region_id_tier ON customers(region_id, tier);
  CREATE INDEX idxpayoff_events__kind_customer_id ON events(kind, customer_id);
  CREATE INDEX idxpayoff_events__kind_ts ON events(kind, ts);
  CREATE INDEX idxpayoff_order_items__order_id_product_id ON order_items(order_id, product_id);
  CREATE INDEX idxpayoff_order_items__product_id_qty ON order_items(product_id, qty);
  CREATE INDEX idxpayoff_orders__customer_id_placed_ts ON orders(customer_id, placed_ts);
  CREATE INDEX idxpayoff_orders__status_placed_ts ON orders(status, placed_ts);
  CREATE INDEX idxpayoff_products__brand_id ON products(brand_id);
```

The refinement loop confirmed the seed in this run: of the five alternatives it measured, the best was 0.8 percent faster, inside the tolerance that separates a real improvement from run to run variation. The full artifact, including every candidate measurement, the frontier and the sensitivity sweep, is in `docs/results.json`.

## Limitations

- Candidate extraction is lexical, not a SQL parser. It resolves qualified references and unambiguous bare columns against the live schema and skips anything ambiguous. Explicit candidates can be added through the workload's `extra_candidates` list.
- The cost model assigns each read statement to a single index. Statements that genuinely use two indexes at once are mispriced by the model, which is why nothing is reported without materializing and measuring it.
- Partial and expression indexes are not generated, and the harness assumes the write batches it is given are representative of production writes.
- Measurement is only as good as the machine it runs on. The drift check and the round robin comparison are there to make that visible rather than to hide it.
