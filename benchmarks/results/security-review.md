# Security Review Report

Scanned 50 Python files under src/agent_memory and scripts/.

**Findings: 0 HIGH, 0 MEDIUM, 0 LOW, 8 INFO**

| Severity | Rule | Location | Evidence |
| --- | --- | --- | --- |
| INFO | `SHELL_TRUE` | `src/agent_memory/consolidate.py:440` | shell=True, |
| INFO | `WEAK_HASH` | `src/agent_memory/embeddings.py:92` | digest = hashlib.md5(feature.encode("utf-8")).hexdigest() |
| INFO | `WEAK_HASH` | `src/agent_memory/embeddings.py:98` | digest = hashlib.md5(feature.encode("utf-8")).hexdigest() |
| INFO | `SQL_FSTRING` | `src/agent_memory/memory_links.py:189` | conn.execute(f"ALTER TABLE memory_links ADD COLUMN {name} {kind}") |
| INFO | `SQL_FSTRING` | `src/agent_memory/store.py:738` | self.conn.execute(f"ALTER TABLE memories ADD COLUMN {name} {kind}") |
| INFO | `SQL_FSTRING` | `src/agent_memory/store.py:760` | self.conn.execute(f"ALTER TABLE memories ADD COLUMN {name} {kind}") |
| INFO | `SQL_FSTRING` | `src/agent_memory/store.py:786` | self.conn.execute(f"ALTER TABLE memories ADD COLUMN {name} {kind}") |
| INFO | `SQL_FSTRING` | `src/agent_memory/store.py:831` | self.conn.execute(f"ALTER TABLE vector_embeddings ADD COLUMN {name} {kind}") |

## Remediation detail

### INFO `SHELL_TRUE` at `src/agent_memory/consolidate.py:440`

- Evidence: `shell=True,`
- Fix: Suppressed by inline allow marker: command comes from operator-controlled

### INFO `WEAK_HASH` at `src/agent_memory/embeddings.py:92`

- Evidence: `digest = hashlib.md5(feature.encode("utf-8")).hexdigest()`
- Fix: Suppressed by inline allow marker: md5 here is a locality-sensitive hash for

### INFO `WEAK_HASH` at `src/agent_memory/embeddings.py:98`

- Evidence: `digest = hashlib.md5(feature.encode("utf-8")).hexdigest()`
- Fix: Suppressed by inline allow marker: see _hash_index; same non-security use.

### INFO `SQL_FSTRING` at `src/agent_memory/memory_links.py:189`

- Evidence: `conn.execute(f"ALTER TABLE memory_links ADD COLUMN {name} {kind}")`
- Fix: Suppressed by inline allow marker: name/kind come from the

### INFO `SQL_FSTRING` at `src/agent_memory/store.py:738`

- Evidence: `self.conn.execute(f"ALTER TABLE memories ADD COLUMN {name} {kind}")`
- Fix: Suppressed by inline allow marker: name/kind come from the

### INFO `SQL_FSTRING` at `src/agent_memory/store.py:760`

- Evidence: `self.conn.execute(f"ALTER TABLE memories ADD COLUMN {name} {kind}")`
- Fix: Suppressed by inline allow marker: name/kind come from the

### INFO `SQL_FSTRING` at `src/agent_memory/store.py:786`

- Evidence: `self.conn.execute(f"ALTER TABLE memories ADD COLUMN {name} {kind}")`
- Fix: Suppressed by inline allow marker: name/kind come from the

### INFO `SQL_FSTRING` at `src/agent_memory/store.py:831`

- Evidence: `self.conn.execute(f"ALTER TABLE vector_embeddings ADD COLUMN {name} {kind}")`
- Fix: Suppressed by inline allow marker: name/kind come from the

