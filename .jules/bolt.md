## 2024-10-26 - O(N^2) SQLite Batching
**Learning:** `executemany` over an O(N^2) combination of entities in SQLite provides a massive performance boost over individual `.execute()` calls within nested loops, especially since SQLite overhead adds up significantly for many operations.
**Action:** When updating or deleting many interconnected entities in SQLite (like a co-occurrence graph), collect the pairs in Python and use `.executemany` rather than issuing a separate query per pair.
