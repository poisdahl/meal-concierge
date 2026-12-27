# Household state growth

Run `python3 -I -B tests/benchmark_household_state.py --compare 50 500 2000`
from the repository root. The script generates a temporary offline household
with a built-in recipe bank. Each closed checkout has 24 synthetic lines
and a bound submit key. The fixture writes the history in one batch, then
times reopening the store, reading it, changing one profile preference,
publishing a local Duet archive and manifest, and restoring into a new
directory. It checks the restored file byte for byte and compares both sets
of replay records with the originals. Temporary files are removed on exit.

The connected service writes compact sorted JSON after a household change.
Both formats keep UTF-8, key ordering, finite-number validation, the trailing
newline and the same durable replacement procedure. Opening an unchanged
household preserves its previous bytes. Initialization, schema migrations,
native clients and store-free planning retain indented writes. Some native
MENY recovery checks reconstruct the exact indented bytes of a prior checkpoint.

The benchmark opts its synthetic store-free household into the connected
service's encoding to exercise Duet's existing backup and restore path.
`--compare` also runs each size with indented writes. One run on macOS with
Python 3.12.12 while other tests ran gave these times in milliseconds.

| Receipts | Format | State bytes | ZIP bytes | Reopen | Read | Mutation | Publish | Restore and reopen |
| ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 50 | Indented | 432,938 | 23,197 | 17 | 6 | 122 | 41 | 38 |
| 50 | Compact | 200,300 | 18,034 | 27 | 8 | 109 | 131 | 217 |
| 500 | Indented | 4,303,343 | 146,479 | 653 | 84 | 891 | 199 | 624 |
| 500 | Compact | 1,995,305 | 94,971 | 170 | 49 | 254 | 98 | 383 |
| 2,000 | Indented | 17,323,448 | 563,266 | 1,739 | 347 | 4,369 | 971 | 4,249 |
| 2,000 | Compact | 8,097,410 | 356,593 | 1,567 | 566 | 2,455 | 922 | 2,414 |

Compact encoding cut the largest state file by 53%. The same machine
previously took 6,743 ms to reopen and 6,777 ms to mutate the indented
2,000-receipt case. Load varies substantially between runs. Reopening
still parses and checks the entire document, and each change rewrites it.

The workload repeats product names and uses local files. It excludes
network sync, cold process startup, per-receipt insertion, menu history
and real payment evidence. Archive compression and timing will vary.
The automated test checks preservation without imposing a latency target.

Separate boundary checks used valid synthetic JSON padded with whitespace.
Duet backup validation, hosted Oda and the native MENY and Mathem readers
each accepted 67,108,864 bytes (64 MiB) and refused one byte more.
Working households should stay well below this input limit. The
[compatibility tests](../tests/test_household_compatibility.py) check the
configured limit and exercise the boundary with a smaller fixture.

For migration or rollback planning measure the **indented** size too.
Opening a compact document on a compatible older build can leave its
bytes unchanged until the next write expands it. Compact bytes alone
cannot establish that a subsequent indented backup will fit.

Check the stored reader version before upgrading or restoring. Managed
Oda and Mathem checkout evidence requires at least v17. Managed Oda writes
v18 before sending an eligible original Vipps request without a bound
order number. It retains the history of possible orders and, after an
owner-directed local closure, the evidence that prevents duplicate
purchases. The measurements above exclude this extra evidence. Neither
resolution nor a later delivery or checkout lowers the required version.
Keep the full journal and use a compatible build when restoring a backup.

The large case makes a full state rewrite costly. Repeat measurements on
the target host before changing persistence. If common household sizes
approach operation deadlines, compare an indexed archive of closed
receipts against this baseline. Require identical confirmation and submit
replay after restart, backup, restore and rollback. Keep unresolved writes
and their evidence together. Deleting old receipts to reduce file size
would remove duplicate protection.
