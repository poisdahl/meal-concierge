# Household state growth

Run `python3 -I -B tests/benchmark_household_state.py 50 500 2000` from
the repository root. The script generates a temporary offline household
with a built-in recipe bank. Each closed checkout has 24 synthetic lines
and a bound submit key. The fixture writes the history in one batch, then
times reopening the store, reading it, changing one profile preference,
publishing a local Duet archive and manifest, and restoring into a new
directory. It verifies the entire restored state and compares both sets
of replay records with the originals. Temporary files are removed on exit.

A single local run with Python 3.12.12 on macOS while other tests ran gave
the following times in milliseconds, rounded to whole numbers.

| Receipts | State bytes | ZIP bytes | Reopen | Read | Mutation | Publish | Restore and reopen |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 50 | 432,938 | 23,145 | 69 | 17 | 118 | 48 | 178 |
| 500 | 4,303,343 | 146,390 | 572 | 427 | 2,636 | 525 | 697 |
| 2,000 | 17,323,448 | 565,843 | 6,743 | 2,183 | 6,777 | 1,652 | 4,639 |

The workload repeats product names and uses local files. It excludes
network sync, cold process startup, per-receipt insertion, menu history
and real payment evidence. Archive compression and timing will vary.
The automated test checks preservation without imposing a latency target.

Separate boundary checks used valid synthetic JSON padded with whitespace.
Duet backup validation, hosted Oda and the native MENY and Mathem readers
each accepted 67,108,864 bytes (64 MiB) and refused one byte more. This
is an input limit, not a target size for a working household. The
[compatibility tests](../tests/test_household_compatibility.py) check the
configured limit and exercise the boundary with a smaller fixture.

The large case makes a full state rewrite costly. Repeat measurements on
the target host before changing persistence. If common household sizes
approach operation deadlines, compare an indexed archive of closed
receipts against this baseline. Require identical confirmation and submit
replay after restart, backup, restore and rollback. Keep unresolved writes
and their evidence together. Deleting old receipts to reduce file size
would remove duplicate protection.
