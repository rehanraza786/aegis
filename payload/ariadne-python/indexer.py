#!/usr/bin/env python3
"""
Ariadne (GraphRAG-style)-style codebase indexer.

Builds a queryable graph of the repository in SQLite (.ariadne/index.db):
  - files:    every source file (path, language, hash)
  - symbols:  functions/classes/methods/etc. with signatures and line numbers
  - edges:    import/dependency edges between files (module-level graph)
  - chunks:   FTS5 full-text index over code chunks for lexical retrieval

Usage:
  python3 indexer.py --full           # index everything from scratch
  python3 indexer.py --incremental    # reindex only files changed since last run (via git)
  python3 indexer.py --status         # print index stats
"""

import argparse
import hashlib
import json
import logging
import multiprocessing
import os
import re
import sqlite3
import subprocess
import sys
import time
from bisect import bisect_left
from pathlib import Path

# True in parallel-extract worker processes (spawn re-imports this module):
# workers compute only — no DB, no lock, no log rotation, no chatty INFO lines.
_IS_CHILD = multiprocessing.parent_process() is not None

SCHEMA_VERSION = 6
# set by connect() when a pre-v6 chunks table was migrated: the FTS index is
# derived data, so the migration IS a forced full rebuild (see main).
CHUNKS_MIGRATED = False

def _discover_roots():
    env = os.environ.get("ARIADNE_ROOTS")
    if env:
        return [Path(p.strip()).resolve() for p in env.split(",") if Path(p.strip()).exists()]
    top = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True).stdout.strip()
    if top:
        return [Path(top).resolve()]
    cwd = Path.cwd()
    kids = [d for d in cwd.iterdir() if d.is_dir() and not d.name.startswith(".") and (d / ".git").exists()]
    return kids or [cwd]


ROOTS = _discover_roots()
MULTI = len(ROOTS) > 1
REPO_ROOT = Path.cwd().resolve() if MULTI else ROOTS[0]
ROOT_BY_PREFIX = {(r.name if MULTI else ""): r for r in ROOTS}


def abs_path(rel):
    if not MULTI:
        return REPO_ROOT / rel
    head, _, rest = rel.partition("/")
    root = ROOT_BY_PREFIX.get(head)
    return (root / rest) if root else (REPO_ROOT / rel)
DB_DIR = Path(os.environ.get("ARIADNE_HOME", REPO_ROOT)) / ".ariadne"
DB_PATH = DB_DIR / "index.db"
LOCK_PATH = DB_DIR / ".index.lock"

DB_DIR.mkdir(exist_ok=True)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.FileHandler(DB_DIR / "index.log"), logging.StreamHandler()])
log = logging.getLogger("ariadne")

# Optional overrides from .ariadne/config.json: skipDirs, aliasPrefixes,
# maxFileBytes, chunkLines, extraExtensions ({".vue": "javascript"}),
# testPathPatterns, prodPathPatterns
_cfg = {}
try:
    _cfg = json.loads((DB_DIR / "config.json").read_text(encoding="utf-8"))
    if not _IS_CHILD:
        log.info("Loaded .ariadne/config.json overrides")
except (OSError, json.JSONDecodeError):
    pass
ALIAS_PREFIXES = tuple(_cfg.get("aliasPrefixes", ["@/", "~/"]))
AST_EXTRACT = None
AST_LANGS = {"java", "kotlin", "typescript", "javascript", "python"}

LANG_BY_EXT = {
    ".py": "python", ".js": "javascript", ".jsx": "javascript", ".mjs": "javascript",
    ".ts": "typescript", ".tsx": "typescript", ".java": "java", ".cs": "csharp",
    ".go": "go", ".rs": "rust", ".rb": "ruby", ".php": "php", ".c": "c", ".h": "c",
    ".cpp": "cpp", ".hpp": "cpp", ".cc": "cpp", ".kt": "kotlin", ".kts": "kotlin", ".gradle": "config", ".swift": "swift",
    ".scala": "scala", ".sql": "sql", ".sh": "shell", ".yaml": "config", ".yml": "config", ".properties": "config",
    ".toml": "config", ".json": "config", ".xml": "config", ".prisma": "config", ".md": "docs", ".pdf": "docs",
}
LANG_BY_EXT.update(_cfg.get("extraExtensions", {}))  # user mappings override built-ins
SKIP_DIRS = {".git", ".ariadne", "node_modules", "vendor", "dist", "build", "target",
             "__pycache__", ".venv", "venv", ".next", "coverage", ".idea", ".vscode"}
SKIP_DIRS |= set(_cfg.get("skipDirs", []))
MAX_FILE_BYTES = int(_cfg.get("maxFileBytes", 1_500_000))
# ceiling on entries loaded from docs/insights.json. parity: Node DEFAULTS.maxInsights
MAX_INSIGHTS_CFG = int(_cfg.get("maxInsights", 2000)) or 2000
CHUNK_LINES = int(_cfg.get("chunkLines", 40))

# classifies WHERE a file lives (test vs production), decided once at index time;
# readers consume files.is_test. parity: must match isTestPath (Node edition)
TEST_PATTERNS = [re.compile(p) for p in _cfg.get("testPathPatterns", [])]
PROD_PATTERNS = [re.compile(p) for p in _cfg.get("prodPathPatterns", [])]
TEST_DIRS = {"test", "tests", "__tests__", "__mocks__"}


def is_test_path(rel):
    if any(p.search(rel) for p in PROD_PATTERNS):
        return False
    if re.search(r"(^|/)src/main/", rel):
        return False
    if re.search(r"(^|/)src/(test|integrationTest|testFixtures)/", rel):
        return True
    segs = rel.split("/")
    if any(s in TEST_DIRS for s in segs[:-1]):
        return True
    base = segs[-1]
    if re.search(r"(Test|Tests|IT|ITCase)\.(java|kt|kts)$", base):
        return True
    if re.search(r"\.(test|spec)\.(ts|tsx|mts|js|jsx|mjs|cjs)$", base):
        return True
    if re.search(r"^test_.+\.py$", base) or re.search(r"_test\.py$", base) or base == "conftest.py":
        return True
    return any(p.search(rel) for p in TEST_PATTERNS)

# ---------------------------------------------------------------- extraction

SYMBOL_PATTERNS = {
    "python": [
        (re.compile(r"^(?P<indent>\s*)def\s+(?P<name>\w+)\s*(?P<sig>\([^)]*\))", re.M), "function"),
        (re.compile(r"^(?P<indent>\s*)class\s+(?P<name>\w+)\s*(?P<sig>\([^)]*\))?", re.M), "class"),
    ],
    "javascript": [
        (re.compile(r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s*\*?\s*(?P<name>\w+)\s*(?P<sig>\([^)]*\))", re.M), "function"),
        (re.compile(r"^\s*(?:export\s+)?class\s+(?P<name>\w+)", re.M), "class"),
        (re.compile(r"^\s*(?:export\s+)?const\s+(?P<name>\w+)\s*(?::\s*[\w.<>,\[\]{}| ]+?)?=\s*(?:async\s*)?(?P<sig>\([^)]*\)|\w+)\s*(?::\s*[\w.<>,\[\]| ]+)?\s*=>", re.M), "function"),
    ],
    "java": [
        (re.compile(r"^\s*(?:public|protected|private)?\s*(?:static\s+)?(?:final\s+)?(?:class|interface|enum|record)\s+(?P<name>\w+)", re.M), "class"),
        (re.compile(r"^\s*(?:public|protected|private|default)\s+(?:static\s+|final\s+|abstract\s+|synchronized\s+)*[\w<>\[\], ?]+\s+(?P<name>\w+)\s*(?P<sig>\([^)]*\))\s*(?:throws[\w, ]+)?\s*[;{]", re.M), "method"),
        # interface/abstract declarations: no modifier, semicolon-terminated
        (re.compile(r"^\s{2,}(?!new\b|return\b|throw\b|else\b|if\b|while\b|for\b|switch\b|super\b|this\b)[\w<>\[\], ?]+\s+(?P<name>\w+)\s*(?P<sig>\([^)]*\))\s*(?:throws[\w, ]+)?\s*;", re.M), "method"),
    ],
    "csharp": [
        (re.compile(r"^\s*(?:public|internal|protected|private)?\s*(?:static\s+|sealed\s+|abstract\s+|partial\s+)*(?:class|interface|enum|record|struct)\s+(?P<name>\w+)", re.M), "class"),
        (re.compile(r"^\s*(?:public|internal|protected|private)\s+(?:static\s+|async\s+|virtual\s+|override\s+)*[\w<>\[\], ?]+\s+(?P<name>\w+)\s*(?P<sig>\([^)]*\))", re.M), "method"),
    ],
    "go": [
        (re.compile(r"^func\s+(?:\((?P<recv>[^)]+)\)\s+)?(?P<name>\w+)\s*(?P<sig>\([^)]*\))", re.M), "function"),
        (re.compile(r"^type\s+(?P<name>\w+)\s+(?:struct|interface)", re.M), "class"),
    ],
    "rust": [
        (re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?fn\s+(?P<name>\w+)\s*(?:<[^>]*>)?\s*(?P<sig>\([^)]*\))", re.M), "function"),
        (re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:struct|enum|trait)\s+(?P<name>\w+)", re.M), "class"),
    ],
    "ruby": [
        (re.compile(r"^\s*def\s+(?P<name>[\w.?!=\[\]]+)", re.M), "function"),
        (re.compile(r"^\s*(?:class|module)\s+(?P<name>[\w:]+)", re.M), "class"),
    ],
    "php": [
        (re.compile(r"^\s*(?:public|protected|private)?\s*(?:static\s+)?function\s+(?P<name>\w+)\s*(?P<sig>\([^)]*\))", re.M), "function"),
        (re.compile(r"^\s*(?:abstract\s+|final\s+)?(?:class|interface|trait)\s+(?P<name>\w+)", re.M), "class"),
    ],
}

IMPORT_PATTERNS = {
    "python": [re.compile(r"^\s*(?:from\s+(?P<mod>[\w.]+)\s+import|import\s+(?P<mod2>[\w.]+))", re.M)],
    "javascript": [re.compile(r"""(?:import\s+.*?from\s+|require\s*\(\s*)['"](?P<mod>[^'"]+)['"]""", re.M)],
    "typescript": [re.compile(r"""(?:import\s+.*?from\s+|require\s*\(\s*)['"](?P<mod>[^'"]+)['"]""", re.M)],
    "go": [re.compile(r'^\s*(?:import\s+)?"(?P<mod>[\w./-]+)"', re.M)],
    "java": [re.compile(r"^import\s+(?:static\s+)?(?P<mod>[\w.]+);", re.M)],
    "csharp": [re.compile(r"^using\s+(?P<mod>[\w.]+);", re.M)],
    "rust": [re.compile(r"^\s*use\s+(?P<mod>[\w:]+)", re.M)],
    "ruby": [re.compile(r"""^\s*require(?:_relative)?\s+['"](?P<mod>[^'"]+)['"]""", re.M)],
    "php": [re.compile(r"^use\s+(?P<mod>[\w\\]+)", re.M)],
}
SYMBOL_PATTERNS["typescript"] = SYMBOL_PATTERNS["javascript"] + [
    (re.compile(r"^\s*(?:export\s+)?(?:interface|type|enum)\s+(?P<name>\w+)", re.M), "type"),
]


def make_line_at(text):
    """O(n) newline scan once, then O(log n) per lookup. The old shape —
    text.count("\\n", 0, idx) per match — re-scanned the whole prefix for
    every match, O(text × matches) on big files. Parity: makeLineAt (Node)."""
    offs = []
    find = text.find
    i = find("\n")
    while i != -1:
        offs.append(i)
        i = find("\n", i + 1)
    return lambda idx: bisect_left(offs, idx) + 1  # newlines strictly before idx, + 1


def extract_symbols(lang, text):
    out = []
    line_at = make_line_at(text)
    for pattern, kind in SYMBOL_PATTERNS.get(lang, []):
        for m in pattern.finditer(text):
            sig = (m.groupdict().get("sig") or "").strip()[:200]
            out.append((m.group("name"), kind, line_at(m.start()), sig))
    return out


def extract_imports(lang, text):
    mods = set()
    for pattern in IMPORT_PATTERNS.get(lang, []):
        for m in pattern.finditer(text):
            mod = m.groupdict().get("mod") or m.groupdict().get("mod2")
            if mod:
                mods.add(mod)
    return mods


def build_import_index(all_paths):
    """Precomputed index for resolve_import: built ONCE per edge rebuild instead
    of scanning every path per import (the old O(imports × paths) hot spot).
    For a stem a/b/c it registers every segment-boundary suffix (c, b/c, a/b/c);
    the first path in iteration order claims a suffix, preserving first-match
    semantics. Boundary-only matching also stops the old false edges where tail
    "foo/bar" matched mid-segment inside "xfoo/bar". Parity: buildImportIndex."""
    by_suffix = {}
    for p in all_paths:
        segs = re.sub(r"\.[^.]+$", "", p).split("/")
        suf = ""
        for i in range(len(segs) - 1, -1, -1):
            suf = f"{segs[i]}/{suf}" if suf else segs[i]
            by_suffix.setdefault(suf, p)
    return {"paths": set(all_paths), "by_suffix": by_suffix}


def resolve_import(mod, src_path, index):
    """Heuristically resolve an import string to a file path in the repo."""
    if mod.startswith("."):  # relative import (js/ts/py styles)
        base = abs_path(src_path).parent
        raw = str((base / mod).resolve())
        for suffix in ("", ".py", ".js", ".ts", ".jsx", ".tsx", ".mjs",
                       "/index.js", "/index.ts", "/index.tsx", "/__init__.py"):
            for prefix, root in ROOT_BY_PREFIX.items():
                try:
                    rel = os.path.relpath(raw + suffix, root).replace("\\", "/")
                except ValueError:  # cross-drive on Windows
                    continue
                if rel.startswith(".."):
                    continue
                rel = f"{prefix}/{rel}" if prefix else rel
                if rel in index["paths"]:
                    return rel
        return None
    # TS path aliases (@/x, ~/x) -> treat as repo-relative tails
    for prefix in ALIAS_PREFIXES:
        if mod.startswith(prefix):
            mod = mod[len(prefix):]
            break
    tail = mod.replace(".", "/").replace("::", "/").replace("\\", "/")
    return index["by_suffix"].get(tail) if tail else None

# ------------------------------------------------------------------ storage

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS files(
  id INTEGER PRIMARY KEY, path TEXT UNIQUE, lang TEXT, hash TEXT, lines INTEGER, indexed_at REAL);
CREATE TABLE IF NOT EXISTS symbols(
  id INTEGER PRIMARY KEY, file_id INTEGER REFERENCES files(id) ON DELETE CASCADE,
  name TEXT, kind TEXT, line INTEGER, signature TEXT, parent TEXT);
CREATE INDEX IF NOT EXISTS idx_symbols_name ON symbols(name);
CREATE INDEX IF NOT EXISTS idx_symbols_qname ON symbols(parent || '.' || name);
CREATE TABLE IF NOT EXISTS calls(
  src_symbol INTEGER REFERENCES symbols(id) ON DELETE CASCADE,
  callee TEXT, line INTEGER);
CREATE INDEX IF NOT EXISTS idx_calls_callee ON calls(callee);
CREATE TABLE IF NOT EXISTS msg_edges(
  file_id INTEGER REFERENCES files(id) ON DELETE CASCADE,
  system TEXT DEFAULT 'kafka', topic TEXT, direction TEXT,
  line INTEGER, resolved INTEGER, via TEXT);
CREATE INDEX IF NOT EXISTS idx_msg_topic ON msg_edges(topic);
-- topics DECLARED in application config: the seam's source of truth, so the
-- graph can validate code against it (declared-but-unused, hardcoded-literal)
CREATE TABLE IF NOT EXISTS msg_topics(
  file_id INTEGER REFERENCES files(id) ON DELETE CASCADE,
  topic TEXT, config_key TEXT, line INTEGER);
CREATE INDEX IF NOT EXISTS idx_msgtopics_topic ON msg_topics(topic);
CREATE INDEX IF NOT EXISTS idx_msgtopics_file ON msg_topics(file_id);
CREATE TABLE IF NOT EXISTS db_defs(
  file_id INTEGER REFERENCES files(id) ON DELETE CASCADE,
  tbl TEXT, op TEXT, line INTEGER, changeset TEXT);
CREATE TABLE IF NOT EXISTS db_access(
  file_id INTEGER REFERENCES files(id) ON DELETE CASCADE,
  tbl TEXT, kind TEXT, mode TEXT, line INTEGER, detail TEXT);
CREATE INDEX IF NOT EXISTS idx_dbdefs_tbl ON db_defs(tbl);
CREATE INDEX IF NOT EXISTS idx_dbaccess_tbl ON db_access(tbl);
CREATE TABLE IF NOT EXISTS http_endpoints(
  file_id INTEGER REFERENCES files(id) ON DELETE CASCADE,
  method TEXT, path TEXT, norm TEXT, line INTEGER, detail TEXT);
CREATE TABLE IF NOT EXISTS http_calls(
  file_id INTEGER REFERENCES files(id) ON DELETE CASCADE,
  method TEXT, path TEXT, norm TEXT, line INTEGER, client TEXT);
CREATE INDEX IF NOT EXISTS idx_http_ep ON http_endpoints(norm);
CREATE INDEX IF NOT EXISTS idx_http_call ON http_calls(norm);
CREATE TABLE IF NOT EXISTS assertions(
  id INTEGER PRIMARY KEY, kind TEXT, payload TEXT, file_path TEXT, line INTEGER,
  evidence TEXT, confidence TEXT, author TEXT, source_hash TEXT, created_at REAL);
CREATE TABLE IF NOT EXISTS decisions(
  id TEXT PRIMARY KEY, title TEXT, status TEXT, decided_at TEXT,
  valid_until TEXT, superseded_by TEXT, source_path TEXT, summary TEXT);
CREATE TABLE IF NOT EXISTS decision_links(decision_id TEXT, kind TEXT, target TEXT);
CREATE INDEX IF NOT EXISTS idx_dlinks ON decision_links(target);
-- Prose memory. Rows are derived from docs/insights.json, exactly like
-- assertions and ADRs; owning the DDL here is what makes that true (it used
-- to be CREATE-IF-NOT-EXISTS'd lazily in enrich and the server instead).
-- One module hash per index, not one per explain() call. Single source of truth
-- for staleness: the server, enrich, and annotate all read it instead of each
-- recomputing (three implementations is how they drifted before).
CREATE TABLE IF NOT EXISTS module_hashes(module TEXT PRIMARY KEY, hash TEXT, files INTEGER);
CREATE TABLE IF NOT EXISTS insights(
  target TEXT PRIMARY KEY, kind TEXT, hash TEXT, summary TEXT,
  model TEXT, generated_at REAL, source TEXT);
CREATE TABLE IF NOT EXISTS extract_cache(
  path TEXT PRIMARY KEY, hash TEXT, constants TEXT, entities TEXT);
CREATE TABLE IF NOT EXISTS test_cases(
  id INTEGER PRIMARY KEY, file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
  name TEXT NOT NULL, line INTEGER);
CREATE TABLE IF NOT EXISTS edges(
  src INTEGER REFERENCES files(id) ON DELETE CASCADE,
  dst INTEGER REFERENCES files(id) ON DELETE CASCADE,
  kind TEXT DEFAULT 'import', UNIQUE(src, dst, kind));
-- FK indexes: every child table is cascade-deleted per changed file on every
-- reindex; without these each DELETE FROM files full-scans each child table,
-- making incremental reindex quadratic in changed files. edges(dst) also
-- carries blast_radius/hotspots/imported_by, which BFS over reverse deps.
CREATE INDEX IF NOT EXISTS idx_symbols_file ON symbols(file_id);
CREATE INDEX IF NOT EXISTS idx_calls_src ON calls(src_symbol);
CREATE INDEX IF NOT EXISTS idx_msg_file ON msg_edges(file_id);
CREATE INDEX IF NOT EXISTS idx_dbdefs_file ON db_defs(file_id);
CREATE INDEX IF NOT EXISTS idx_dbaccess_file ON db_access(file_id);
CREATE INDEX IF NOT EXISTS idx_httpep_file ON http_endpoints(file_id);
CREATE INDEX IF NOT EXISTS idx_httpcall_file ON http_calls(file_id);
CREATE INDEX IF NOT EXISTS idx_testcases_file ON test_cases(file_id);
CREATE INDEX IF NOT EXISTS idx_edges_dst ON edges(dst);
"""

# FTS, external content (schema v6): the corpus lives ONCE in chunk_text; the
# chunks FTS table holds only the trigram index and reads row content through
# content= on demand (snippet()/rank keep working) — roughly halving index.db.
# Per-file chunk deletes become a plain B-tree DELETE on chunk_text (the
# triggers emit the FTS 'delete' ops). Parity: connect() (Node edition).
CHUNK_SCHEMA = """
CREATE TABLE IF NOT EXISTS chunk_text(
  id INTEGER PRIMARY KEY, path TEXT, start_line INTEGER, content TEXT);
CREATE INDEX IF NOT EXISTS idx_chunktext_path ON chunk_text(path);
CREATE VIRTUAL TABLE IF NOT EXISTS chunks USING fts5(
  path, start_line UNINDEXED, content, tokenize='trigram',
  content='chunk_text', content_rowid='id');
CREATE TRIGGER IF NOT EXISTS chunk_text_ai AFTER INSERT ON chunk_text BEGIN
  INSERT INTO chunks(rowid, path, start_line, content) VALUES (new.id, new.path, new.start_line, new.content);
END;
CREATE TRIGGER IF NOT EXISTS chunk_text_ad AFTER DELETE ON chunk_text BEGIN
  INSERT INTO chunks(chunks, rowid, path, start_line, content) VALUES('delete', old.id, old.path, old.start_line, old.content);
END;
"""


def _rotate_log():
    try:
        lp = DB_DIR / "index.log"
        if lp.exists() and lp.stat().st_size > 5 * 1024 * 1024:
            tail = lp.read_bytes()[-512 * 1024:]
            lp.write_bytes(b"[log rotated]\n" + tail)
    except OSError:
        pass


if not _IS_CHILD:
    _rotate_log()


def connect(for_indexing=False):
    try:
        con = sqlite3.connect(DB_PATH, timeout=10)
        con.execute("PRAGMA quick_check")
    except sqlite3.DatabaseError as e:
        msg = str(e).lower()
        if "malformed" in msg or "not a database" in msg or "corrupt" in msg:
            # Destructive recovery is an INDEXING decision. A read-only open
            # (--status on a corrupt DB) used to rotate the file aside and hand
            # the caller a fresh empty index — report instead, keep the evidence.
            if not for_indexing:
                try:
                    con.close()
                except Exception:  # noqa: BLE001
                    pass
                raise RuntimeError(
                    f"Index at {DB_PATH} is corrupt ({e}). Run --rebuild (or --incremental) to recover.") from e
            aside = str(DB_PATH) + f".corrupt-{int(time.time())}"
            try:
                con.close()
            except Exception:  # noqa: BLE001
                pass
            try:
                os.replace(DB_PATH, aside)
            except OSError:
                pass
            for sfx in ("-wal", "-shm"):
                try:
                    os.remove(str(DB_PATH) + sfx)
                except OSError:
                    pass
            log.warning("Index was corrupt, moved to %s; rebuilding fresh", Path(aside).name)
            con = sqlite3.connect(DB_PATH, timeout=10)
        else:
            raise
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA busy_timeout=5000")
    con.execute("PRAGMA foreign_keys=ON")
    # This is a rebuildable derived index: NORMAL is durable across app crashes and
    # much faster. The rest are pure speed.
    con.execute("PRAGMA synchronous=NORMAL")
    con.execute("PRAGMA cache_size=-64000")
    con.execute("PRAGMA temp_store=MEMORY")
    con.execute("PRAGMA mmap_size=268435456")
    con.executescript(SCHEMA)
    try:
        con.execute("ALTER TABLE symbols ADD COLUMN parent TEXT")
    except sqlite3.OperationalError:
        pass  # column exists
    for col, typ in (("size", "INTEGER"), ("mtime", "REAL")):
        try:
            con.execute(f"ALTER TABLE files ADD COLUMN {col} {typ}")
        except sqlite3.OperationalError:
            pass
    # dirty-state provenance: 0 = committed at last_sha, 1 = tracked with
    # uncommitted changes, 2 = untracked. The worktree union (batch 18) made
    # in-flight work visible; this column makes it DISTINGUISHABLE — an agent
    # can tell which facts rest on its own uncommitted edits.
    try:
        con.execute("ALTER TABLE files ADD COLUMN wt_state INTEGER DEFAULT 0")
    except sqlite3.OperationalError:
        pass
    # provenance: 'static' (parsed) vs 'asserted:<author>' (derived). Never silently mixed.
    for t in ("msg_edges", "db_access", "http_endpoints", "http_calls"):
        try:
            con.execute(f"ALTER TABLE {t} ADD COLUMN source TEXT DEFAULT 'static'")
        except sqlite3.OperationalError:
            pass
    # `source` answers WHO derived a fact (parser vs author); is_test answers WHERE
    # the code lives (production vs test). Orthogonal axes: a parsed edge in a test
    # file stays source='static'. Never write test provenance into `source`.
    added_is_test = False
    try:
        con.execute("ALTER TABLE files ADD COLUMN is_test INTEGER DEFAULT 0")
        added_is_test = True
    except sqlite3.OperationalError:
        pass
    if added_is_test:
        # one-time in-process backfill (SQLite has no regex); new rows classify on insert
        for fid, p in con.execute("SELECT id, path FROM files").fetchall():
            if is_test_path(p):
                con.execute("UPDATE files SET is_test=1 WHERE id=?", (fid,))
    row = con.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
    if row and int(row[0]) > SCHEMA_VERSION:
        raise SystemExit(f"Index schema v{row[0]} is newer than this indexer (v{SCHEMA_VERSION}). Update the toolkit.")
    # ---- schema v6: FTS external content. The old contentful chunks table is
    # detected by its DDL, migrated only when actually INDEXING (a --status open
    # of a pre-v6 DB must not wipe the search index), and the migration forces a
    # one-time full rebuild: chunks are derived data, rebuild IS the migration.
    global CHUNKS_MIGRATED
    cs = con.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='chunks'").fetchone()
    old_chunks = bool(cs and cs[0]) and "content='chunk_text'" not in cs[0]
    if old_chunks and not for_indexing:
        return con  # read-side open of a pre-v6 DB: leave shapes and version alone
    if old_chunks:
        con.execute("DROP TABLE chunks")
        CHUNKS_MIGRATED = True
        log.info("Index schema v%s -> v%d: chunks move to FTS external content; one-time full rebuild",
                 row[0] if row else "?", SCHEMA_VERSION)
    con.executescript(CHUNK_SCHEMA)
    con.execute("INSERT OR REPLACE INTO meta VALUES('schema_version', ?)", (str(SCHEMA_VERSION),))
    return con


def acquire_lock():
    try:
        fd = os.open(LOCK_PATH, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.write(fd, str(os.getpid()).encode())
        os.close(fd)
        return True
    except FileExistsError:
        try:
            if time.time() - LOCK_PATH.stat().st_mtime > 600:  # stale >10min
                LOCK_PATH.unlink()
                return acquire_lock()
        except OSError:
            pass
        return False


def release_lock():
    try:
        LOCK_PATH.unlink()
    except OSError:
        pass

# ----------------------------------------------------------------- indexing


def repo_files():
    for root in ROOTS:
        prefix = root.name if MULTI else ""
        # -z: NUL separators and no C-quoting — a café.java arrives verbatim
        # instead of as "caf\303\251.java", whose quoted suffix missed
        # LANG_BY_EXT and silently dropped the file from the graph.
        # --others --exclude-standard: untracked-but-not-ignored files. A file
        # an agent just created enters the graph NOW, not at the next `git add`.
        for args in (["git", "ls-files", "-z"],
                     ["git", "ls-files", "-z", "--others", "--exclude-standard"]):
            r = subprocess.run(args, capture_output=True, text=True, cwd=root)
            for line in r.stdout.split("\0"):
                if not line:
                    continue
                p = Path(line)
                if any(part in SKIP_DIRS for part in p.parts):
                    continue
                if p.suffix.lower() in LANG_BY_EXT:
                    yield f"{prefix}/{line}" if prefix else line


def porcelain_entries(root):
    """One entry per dirty path (renames yield the NEW path; the origin token is
    consumed alongside). Shared by the incremental union and the worktree
    signature, so the two can never disagree about what "dirty" means."""
    r = subprocess.run(["git", "status", "--porcelain", "-z"],
                       capture_output=True, text=True, cwd=root)
    out = []
    toks = r.stdout.split("\0")
    i = 0
    while i < len(toks):
        e = toks[i]
        i += 1
        if len(e) < 4:
            continue
        st = e[:2]
        if st == "!!":  # ignored
            continue
        rel = e[3:]
        # The index writing itself must never count as dirt (index.db/-wal
        # mtimes move on every run) — or freshness could not converge in
        # single-root repos that keep .ariadne unignored.
        if rel == ".ariadne" or rel.startswith(".ariadne/") or "/.ariadne/" in rel:
            if "R" in st or "C" in st:
                i += 1
            continue
        origin = None
        if "R" in st or "C" in st:
            origin = toks[i] if i < len(toks) else None
            i += 1
        out.append((st, rel, origin))
    return out


def worktree_sig_from(root, ents):
    """Content-sensitive fingerprint of the uncommitted state: HEAD alone cannot
    answer "is the index fresh?" once the worktree is indexed too. Format is
    shared byte-for-byte with the Node edition (sorted "st|rel|size|mtime_ms"
    lines, sha1) so a runtime switch on a shared DB never fakes staleness.
    Clean tree = ""."""
    if not ents:
        return ""
    lines = []
    for st, rel, _origin in ents:
        try:
            stt = (Path(root) / rel).stat()
            lines.append(f"{st}|{rel}|{stt.st_size}|{int(stt.st_mtime * 1000)}")
        except OSError:
            lines.append(f"{st}|{rel}|gone")
    return hashlib.sha1("\n".join(sorted(lines)).encode()).hexdigest()


# ------------------------------------------------------------- file pipeline
# Split on the single-writer boundary: compute_file does I/O + hash + parse +
# extract with NO database access (so it can run in worker processes), and
# apply_file owns every write. The sequential path and the process pool share
# compute_file, so parallel mode cannot drift from sequential mode.
def compute_file(relpath, prev, force=False):
    """prev = (hash, size, mtime) from the files table, or None."""
    full = abs_path(relpath)
    if not full.exists():
        return None
    st = full.stat()
    if st.st_size > MAX_FILE_BYTES:
        return None
    # fast path 1: identical stat -> nothing to do (PDFs seen once stay seen)
    if not force and prev and prev[1] == st.st_size and prev[2] == st.st_mtime:
        return {"relpath": relpath, "status": "unchanged"}
    try:
        buf = full.read_bytes()
    except OSError:
        return None
    # fast path 2: raw-byte checksum, BEFORE any extraction, a touched-but-identical
    # file (incl. PDFs) is caught here without paying extraction cost
    h = hashlib.sha1(buf).hexdigest()
    if not force and prev and prev[0] == h:
        return {"relpath": relpath, "status": "statOnly", "size": st.st_size, "mtime": st.st_mtime}
    if full.suffix.lower() == ".pdf":
        try:
            import io
            from pypdf import PdfReader
            text = "\n".join((pg.extract_text() or "") for pg in PdfReader(io.BytesIO(buf)).pages)
            if not text.strip():
                return None
        except Exception as e:  # noqa: BLE001
            log.debug("pdf skip %s: %s", relpath, e)
            return None
    else:
        text = buf.decode("utf-8", errors="replace")
    lang = LANG_BY_EXT.get(full.suffix.lower(), "other")
    is_test = 1 if is_test_path(relpath) else 0

    ast_result = None
    if lang in AST_LANGS and AST_EXTRACT is None and not globals().get("_ast_tried"):
        globals()["_ast_tried"] = True          # lazy: skip WASM/grammar load on docs-only commits (per process)
        from ast_extract import get_ast_extractor
        globals()["AST_EXTRACT"] = get_ast_extractor()
    if AST_EXTRACT is not None:
        try:
            ast_result = AST_EXTRACT(lang, full.suffix.lower(), text)
        except Exception as e:  # noqa: BLE001 - AST must never break indexing
            log.debug("AST failed for %s: %s", relpath, e)
    if ast_result:
        symbols = [(s_["name"], s_["kind"], s_["line"], s_.get("sig", ""), s_.get("parent"))
                   for s_ in ast_result["symbols"]]
        calls = [(c["caller"], c["callee"], c["line"]) for c in ast_result["calls"]]
    else:
        symbols = [(name, kind, line, sig, None) for name, kind, line, sig in extract_symbols(lang, text)]
        calls = []

    test_cases = []
    if is_test:
        # behaviors, not helpers: annotation-gated for JUnit, so a @KafkaListener
        # method inside a test class never lands here
        if lang in ("java", "kotlin"):
            tc_re = re.compile(r"@(?:Test|ParameterizedTest|RepeatedTest|TestFactory)\b[\s\S]{0,300}?(?:void|fun)\s+(\w+)\s*\(")
        elif lang in ("typescript", "javascript"):
            tc_re = re.compile(r"""\b(?:it|test)(?:\.each\([^)]*\))?\s*\(\s*[`'"]([^`'"]{1,200})[`'"]""")
        elif lang == "python":
            tc_re = re.compile(r"^\s*def\s+(test_\w+)\s*\(", re.M)
        else:
            tc_re = None
        if tc_re:
            line_at = make_line_at(text)
            test_cases = [(m.group(1), line_at(m.start())) for m in tc_re.finditer(text)]

    lines = text.splitlines()
    chunk_rows = []
    for start in range(0, len(lines), CHUNK_LINES):
        chunk = "\n".join(lines[start:start + CHUNK_LINES])
        if chunk.strip():
            chunk_rows.append((start + 1, chunk))
    return {"relpath": relpath, "status": "indexed", "hash": h, "size": st.st_size, "mtime": st.st_mtime,
            "lang": lang, "is_test": is_test, "line_count": text.count("\n") + 1,
            "symbols": symbols, "calls": calls, "test_cases": test_cases, "chunks": chunk_rows,
            "imports": list(extract_imports(lang, text))}


def apply_file(con, r):
    if r["status"] == "statOnly":
        con.execute("UPDATE files SET size=?, mtime=? WHERE path=?", (r["size"], r["mtime"], r["relpath"]))
        return None
    relpath = r["relpath"]
    # v6 external content: deletes ride a plain B-tree index on chunk_text
    # (exact by construction); the AFTER DELETE trigger emits the FTS ops.
    con.execute("DELETE FROM chunk_text WHERE path=?", (relpath,))
    old = con.execute("SELECT id FROM files WHERE path=?", (relpath,)).fetchone()
    # The file-row swap below cascade-deletes every edge touching the old id;
    # carry them ALL to the new id. Outgoing import edges are cleared and
    # rebuilt from fresh imports by rebuild_edges right after; INCOMING import
    # edges (their src file unchanged, so still valid) have no other owner —
    # the old `kind != 'import'` filter dropped them, so every incremental
    # quietly thinned reverse dependencies for any file that got reindexed.
    kept_edges = []
    if old:
        kept_edges = con.execute(
            "SELECT src, dst, kind FROM edges WHERE src=? OR dst=?",
            (old[0], old[0])).fetchall()
        con.execute("DELETE FROM files WHERE id=?", (old[0],))
    cur = con.execute(
        "INSERT INTO files(path, lang, hash, lines, indexed_at, size, mtime, is_test) VALUES(?,?,?,?,?,?,?,?)",
        (relpath, r["lang"], r["hash"], r["line_count"], time.time(), r["size"], r["mtime"], r["is_test"]))
    fid = cur.lastrowid
    if kept_edges:
        con.executemany("INSERT OR IGNORE INTO edges(src, dst, kind) VALUES(?,?,?)",
                        [(fid if src == old[0] else src, fid if dst == old[0] else dst, kind)
                         for src, dst, kind in kept_edges])
    # executemany: the row loop runs in C, one statement compile
    con.executemany("INSERT INTO symbols(file_id, name, kind, line, signature, parent) VALUES(?,?,?,?,?,?)",
                    [(fid, name, kind, line, sig, parent) for name, kind, line, sig, parent in r["symbols"]])
    if r["calls"]:
        id_by_name = {}
        for sid, name in con.execute("SELECT id, name FROM symbols WHERE file_id=? ORDER BY id", (fid,)):
            id_by_name.setdefault(name, sid)  # first inserted id per name, as before
        call_rows = []
        for caller, callee, line in r["calls"]:
            sid = id_by_name.get(caller) if caller else None
            if sid:
                call_rows.append((sid, callee, line))
        if call_rows:
            con.executemany("INSERT INTO calls(src_symbol, callee, line) VALUES(?,?,?)", call_rows)
    if r["test_cases"]:
        con.executemany("INSERT INTO test_cases(file_id, name, line) VALUES(?,?,?)",
                        [(fid, name, line) for name, line in r["test_cases"]])
    if r["chunks"]:
        con.executemany("INSERT INTO chunk_text(path, start_line, content) VALUES(?,?,?)",
                        [(relpath, start, chunk) for start, chunk in r["chunks"]])
    return (fid, relpath, r["imports"])


def _compute_task(t):
    rel, prev, force = t
    return compute_file(rel, prev, force)


def _compute_chunk(tasks):
    """One IPC round-trip per 16 files (the old chunksize), computed in a worker."""
    return [_compute_task(t) for t in tasks]



WORKERS_FLAG = None  # set by main() from --workers


def _decide_workers(n_files):
    explicit = WORKERS_FLAG if WORKERS_FLAG is not None else _cfg.get("workers")
    explicit = max(1, int(explicit)) if explicit is not None else None
    auto = max(1, min((os.cpu_count() or 2) - 1, 8))
    n = explicit if explicit is not None else auto
    if n <= 1:
        return 1
    # pool startup (an interpreter + parser set per process) beats its win on
    # small batches; an EXPLICIT --workers/config value engages regardless
    # (the suite relies on it)
    if explicit is None and n_files < 100:
        return 1
    return n


def compute_and_apply(con, files, force, apply_cb):
    """Compute every file — in worker PROCESSES when it pays (py-tree-sitter
    holds the GIL during parse, so threads would serialize) — and apply results
    on THIS process in submission order: the single-writer rule and
    deterministic insertion order both survive parallelism. A pool failure
    degrades to sequential for the unapplied remainder — correctness never
    depends on the pool. Parity: computeAndApply (Node, worker_threads there)."""
    prev = {r[0]: (r[1], r[2], r[3]) for r in con.execute("SELECT path, hash, size, mtime FROM files")}
    n = _decide_workers(len(files))
    if n <= 1 or not files:
        for rel in files:
            apply_cb(compute_file(rel, prev.get(rel), force))
        return
    log.info("Parallel extract: %d workers over %d files", n, len(files))
    from collections import deque
    from concurrent.futures import ProcessPoolExecutor
    applied = 0
    # Chunked like ex.map(chunksize=16) was, but with a BOUNDED submit window:
    # ex.map submits everything up front, so one slow first file buffered the
    # whole corpus's compute output in the executor. At most 4·workers chunks
    # are in flight; results still apply strictly in submission order.
    chunks = [files[i:i + 16] for i in range(0, len(files), 16)]
    try:
        with ProcessPoolExecutor(max_workers=n) as ex:
            window = deque()
            nxt = 0
            while nxt < len(chunks) or window:
                while nxt < len(chunks) and len(window) < 4 * n:
                    ch = chunks[nxt]
                    window.append(ex.submit(_compute_chunk, [(rel, prev.get(rel), force) for rel in ch]))
                    nxt += 1
                for rec in window.popleft().result():
                    apply_cb(rec)
                    applied += 1
    except Exception as e:  # noqa: BLE001 - pool infrastructure failure only
        log.warning("parallel extract failed (%s); finishing sequentially", e)
        for rel in files[applied:]:
            apply_cb(compute_file(rel, prev.get(rel), force))


def rebuild_edges(con, touched):
    """(Re)build import edges for the given file records (fid, relpath, imports)."""
    all_paths = [r[0] for r in con.execute("SELECT path FROM files")]
    id_by_path = {r[1]: r[0] for r in con.execute("SELECT id, path FROM files")}
    index = build_import_index(all_paths)  # once per rebuild, not per import
    # only import edges are ours to clear; kind='ref' rows belong to scip_ingest
    con.executemany("DELETE FROM edges WHERE src=? AND kind='import'",
                    [(fid,) for fid, _rel, _imp in touched])
    edge_rows = []
    for fid, relpath, imports in touched:
        for mod in imports:  # precomputed by compute_file (possibly in a worker)
            dst = resolve_import(mod, relpath, index)
            if dst and dst != relpath and dst in id_by_path:
                edge_rows.append((fid, id_by_path[dst]))
    if edge_rows:
        con.executemany("INSERT OR IGNORE INTO edges(src, dst, kind) VALUES(?,?,'import')", edge_rows)


def _load_extractors():
    ext = DB_DIR / "extensions"
    out = []
    if not ext.exists():
        return out
    import importlib.util
    from trust import approved_files
    for name in approved_files(ext, r"\.extract\.py$", log):
        f = ext / name
        try:
            spec = importlib.util.spec_from_file_location(f.stem.replace(".", "_").replace("-", "_"), f)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            if hasattr(mod, "extractors"):
                out.append((f.name, _normalize_hooks(mod.extractors)))
        except Exception as e:  # noqa: BLE001
            log.warning("extractor %s failed to load: %s", f.name, e)
    return out


def _normalize_hooks(extractors):
    """A hook is a bare callable (runs over the default java/kotlin set), a dict
    {"fn": fn, "files": r"\\.go$"}, or a tuple (fn, r"\\.go$") — the latter two are
    FILE-SCOPED and run over every tracked file the regex matches. This is what
    lets a Go/Rails/TS-only stack feed the native tables through the same
    extractor contract. Normalized shape: hook -> (fn, compiled_regex_or_None)."""
    norm = {}
    for hook, v in extractors.items():
        if callable(v):
            norm[hook] = (v, None)
        elif isinstance(v, dict) and callable(v.get("fn")):
            norm[hook] = (v["fn"], re.compile(v["files"]) if v.get("files") else None)
        elif isinstance(v, tuple) and len(v) == 2 and callable(v[0]):
            norm[hook] = (v[0], re.compile(v[1]) if v[1] else None)
    return norm


def kafka_pass(con, scope_prefixes=None):
    import json as _json
    EXTRACTORS = _load_extractors()

    def run_x(hook, args, insert):
        for name, x in EXTRACTORS:
            fn, files = x.get(hook) or (None, None)
            if not callable(fn) or files:  # file-scoped hooks run via run_x_filtered
                continue
            try:
                for row in fn(*args) or []:
                    insert(row)
            except Exception as e:  # noqa: BLE001
                log.warning("extractor %s.%s: %s", name, hook, e)

    # Files claimed by file-scoped hooks join the extraction candidates below, so
    # scoping, per-file deletes, and the extract cache all apply to them too.
    ext_file_res = [files for _, x in EXTRACTORS for (_fn, files) in x.values() if files]

    def in_ext_files(p):
        return any(r.search(p) for r in ext_file_res)
    from kafka_extract import load_config_map, load_constants, extract_kafka_edges, extract_broker_edges
    from db_extract import (is_changelog, extract_changelog, is_schema_file, extract_schema_defs,
                            extract_entities, extract_db_access, extract_generic_db_access,
                            extract_lombok_symbols)
    from http_extract import extract_java_http, extract_ts_http, extract_ts_endpoints, extract_py_http, extract_grpc, extract_proto_services
    tracked = list(repo_files())
    cfg = load_config_map(REPO_ROOT, tracked, log)
    rows = con.execute("SELECT id, path, hash FROM files").fetchall()
    id_by_path = {r[1]: r[0] for r in rows}
    hash_by_path = {r[1]: r[2] for r in rows}
    # One-time hygiene for DBs written before the files-row guards below existed:
    # orphan NULL-fid rows never matched a per-file delete (file_id IN (...)
    # skips NULL), so duplicates accumulated unprunably and poisoned drift math.
    for t in ("msg_edges", "msg_topics", "db_defs", "db_access", "http_endpoints", "http_calls"):
        con.execute(f"DELETE FROM {t} WHERE file_id IS NULL")  # noqa: S608 - fixed table list

    cfg_paths = sorted(p for p in tracked if re.search(r"(^|/)(application|bootstrap)[^/]*\.(ya?ml|properties)$", p))
    cfg_fp = hashlib.sha1("|".join(f"{p}:{hash_by_path.get(p,'')}" for p in cfg_paths).encode()).hexdigest()
    prev = con.execute("SELECT value FROM meta WHERE key='config_fp'").fetchone()
    maps_changed = (not prev) or prev[0] != cfg_fp
    con.execute("INSERT OR REPLACE INTO meta VALUES('config_fp', ?)", (cfg_fp,))

    # ---- config-delta scoping: a semantic change used to widen extraction to
    # EVERY candidate file (one edited topic constant re-extracted a whole 50k
    # repo). Instead, collect the changed KEYS — config keys, constant names,
    # entity names — and widen only to files whose text mentions one, plus the
    # hash-changed files themselves. Falls back to the full widen when the
    # changed-key set is large (>50) or the previous config map is unknown, so
    # correctness never depends on the optimization. Parity: kafkaPass (Node).
    changed_tokens = set()
    widen = False
    if maps_changed:
        prev_map_row = con.execute("SELECT value FROM meta WHERE key='config_map'").fetchone()
        if prev_map_row:
            try:
                prev_map = _json.loads(prev_map_row[0])
                cur_map = dict(cfg)
                for k in set(prev_map) | set(cur_map):
                    if prev_map.get(k) != cur_map.get(k):
                        changed_tokens.add(k)
            except Exception:  # noqa: BLE001
                widen = True
        else:
            widen = True  # no previous map to diff against (first v6 run)
    map_json = _json.dumps(dict(cfg), sort_keys=True)
    if len(map_json) <= 200_000:
        con.execute("INSERT OR REPLACE INTO meta VALUES('config_map', ?)", (map_json,))
    else:
        con.execute("DELETE FROM meta WHERE key='config_map'")
        if maps_changed:
            widen = True

    # Only files that HAVE a files row participate: a tracked file over
    # maxFileBytes (or unreadable) has no row, so extracting it could only
    # produce orphan NULL-fid rows — and re-reading a skipped 100MB dump every
    # run is pure waste. (Parity: Node applies the same guard.)
    javaish = [p for p in tracked if p in id_by_path and p.endswith((".java", ".kt", ".kts"))]
    # Snapshot of what we last EXTRACTED, taken before the map loop updates it. Files whose
    # content hash has moved on are the ones needing re-extraction. Reindexing a file cascades
    # its correlation rows away, so this set must be exact.
    extracted_at = {r[0]: r[1] for r in con.execute("SELECT path, hash FROM extract_cache")}
    constants, entity_tables = {}, {}
    # LRU-bounded text cache. Unbounded (the old shape), the whole tracked corpus
    # lives in RSS for the entire pass — a 100 MB SQL dump included. Over the cap,
    # the least-recently-used texts fall out and are re-read on next use.
    TEXT_MEMO_CAP = 64 * 1024 * 1024  # chars ≈ bytes for code
    text_memo = {}
    memo_chars = 0

    def read_text(rel):
        nonlocal memo_chars
        if rel in text_memo:
            t = text_memo.pop(rel)
            text_memo[rel] = t  # refresh recency (dicts keep insertion order)
            return t
        try:
            t = abs_path(rel).read_text(encoding="utf-8", errors="replace")
        except OSError:
            t = None
        text_memo[rel] = t
        memo_chars += len(t) if t else 0
        while memo_chars > TEXT_MEMO_CAP and len(text_memo) > 1:
            k = next(iter(text_memo))  # oldest = least recently used
            v = text_memo.pop(k)
            memo_chars -= len(v) if v else 0
        return t

    for rel in javaish:
        fh = hash_by_path.get(rel)
        c = con.execute("SELECT hash, constants, entities FROM extract_cache WHERE path=?", (rel,)).fetchone()
        if c and fh and c[0] == fh:
            consts, ents = _json.loads(c[1]), _json.loads(c[2])
        else:
            text = read_text(rel)
            if text is None:
                continue
            consts = load_constants([(rel, text)])
            ents = extract_entities(text)
            cj, ej = _json.dumps(consts, sort_keys=True), _json.dumps(ents, sort_keys=True)
            if not c or c[1] != cj or c[2] != ej:
                maps_changed = True
                # the changed KEYS drive token-scoped widening below
                old_c = _json.loads(c[1]) if c else {}
                old_e = _json.loads(c[2]) if c else {}
                for k in set(old_c) | set(consts):
                    if old_c.get(k) != consts.get(k):
                        changed_tokens.add(k)
                for k in set(old_e) | set(ents):
                    if old_e.get(k) != ents.get(k):
                        changed_tokens.add(k)
            con.execute("INSERT OR REPLACE INTO extract_cache(path, hash, constants, entities) VALUES(?,?,?,?)",
                        (rel, fh or "", cj, ej))
        # test files are cached like any other (the semantic-delta trigger stays
        # byte-identical) but never merge into the global maps: a test constant or
        # @Entity must not shadow a prod mapping
        if is_test_path(rel):
            continue
        for k, v in consts.items():
            constants.setdefault(k, v)
        entity_tables.update(ents)
    # Deleted definitions are semantic deltas too: removing Topics.java (sole
    # definition of ORDERS_TOPIC) must re-extract every file that MENTIONED the
    # key, or dependents keep their stale resolved edges forever. Diff the
    # doomed cache rows into changed_tokens BEFORE pruning them; an unparseable
    # row widens fully rather than guessing.
    for row in con.execute("SELECT constants, entities FROM extract_cache "
                           "WHERE path NOT IN (SELECT path FROM files)").fetchall():
        try:
            keys = list(_json.loads(row[0]).keys()) + list(_json.loads(row[1]).keys())
            if keys:
                maps_changed = True
                changed_tokens.update(keys)
        except (ValueError, TypeError):
            maps_changed = True
            widen = True
    con.execute("DELETE FROM extract_cache WHERE path NOT IN (SELECT path FROM files)")
    for k, v in _cfg.get("tableNameOverrides", {}).items():
        entity_tables[k] = str(v).lower()

    candidates = [p for p in tracked if p in id_by_path
                  if re.search(r"\.(java|kts?|xml|ya?ml|sql|ts|tsx|js|jsx|mjs|py|rb|prisma)$", p) or in_ext_files(p)]
    # token-scoped: a semantic change with a small, known key set widens only to
    # files that MENTION a changed key — extraction output for a file that never
    # references any changed constant/entity/config key is invariant under the
    # map change, so it keeps its rows and its cache stamp
    token_scoped = maps_changed and not widen and len(changed_tokens) <= 50
    full_widen = maps_changed and not token_scoped
    dirty = {p for p in candidates if extracted_at.get(p) != hash_by_path.get(p)}
    if full_widen:
        dirty = set(candidates)
    elif token_scoped and changed_tokens:
        toks = list(changed_tokens)
        for p in candidates:
            if p in dirty:
                continue
            t = read_text(p)
            if t is not None and any(k in t for k in toks):
                dirty.add(p)
        log.info("Config-delta scoping: %d changed key(s) widened extraction to %d/%d files",
                 len(changed_tokens), len(dirty), len(candidates))

    def in_scope(rel):
        return rel in dirty

    def scoped_delete(table):
        if full_widen:
            con.execute(f"DELETE FROM {table}")
        else:
            for p in dirty:
                con.execute(f"DELETE FROM {table} WHERE file_id IN (SELECT id FROM files WHERE path=?)", (p,))
    if not full_widen and len(dirty) < len(candidates):
        log.info("Extraction scoped to %d/%d changed files", len(dirty), len(candidates))

    # a test file's own constants/entities overlay the global maps (own wins): a
    # test-local ORDERS_TOPIC resolves to the test's literal, never to the prod
    # mapping; anything the file doesn't define itself stays resolved=0
    def overlay(global_map, rel, col):
        if not is_test_path(rel):
            return global_map
        own = con.execute(f"SELECT {col} FROM extract_cache WHERE path=?", (rel,)).fetchone()
        return {**global_map, **_json.loads(own[0] if own and own[0] else "{}")}

    # file-scoped hooks: run each (fn, files) extractor over every in-scope
    # tracked file its regex matches — the unlock that makes non-JVM stacks
    # first-class citizens of message_flow/db_map/http_map and the drift math
    def run_x_filtered(hook, mk_ctx, insert):
        for name, x in EXTRACTORS:
            fn, files = x.get(hook) or (None, None)
            if not callable(fn) or not files:
                continue
            for rel in tracked:
                if not files.search(rel) or not in_scope(rel):
                    continue
                text = read_text(rel)
                fid = id_by_path.get(rel)
                if not fid or text is None:
                    continue
                try:
                    for row in fn(text, mk_ctx(rel)) or []:
                        insert(row, fid)
                except Exception as e:  # noqa: BLE001
                    log.warning("extractor %s.%s on %s: %s", name, hook, rel, e)

    scoped_delete("msg_edges")
    # config-DECLARED topics: application config is the seam's source of truth;
    # recording declarations lets tools flag topics declared but never used and
    # code that hardcodes a name its config already declares
    scoped_delete("msg_topics")
    for rel in cfg_paths:
        if not in_scope(rel):
            continue
        fid = id_by_path.get(rel)
        text = read_text(rel)
        if not fid or text is None:
            continue
        for key, value in load_config_map(REPO_ROOT, [rel], log).items():
            if not re.search(r"topic|queue|destination|subject", key, re.I) or not value:
                continue
            tail = re.escape(key.split(".")[-1])
            lm = re.search(rf"(?:^|\n)[^\n]*{tail}\s*[:=][^\n]*", text)
            line = text.count("\n", 0, lm.start() + 1) + 1 if lm else 1
            con.execute("INSERT INTO msg_topics(file_id, topic, config_key, line) VALUES(?,?,?,?)",
                        (fid, str(value), key, line))
    n = 0
    for rel in javaish:
        if not in_scope(rel):
            continue
        text = read_text(rel)
        fid = id_by_path.get(rel)
        if not fid or text is None or not any(k in text for k in
                                              ("Kafka", "ProducerRecord", ".send(", "subscribe",
                                               "convertAndSend", "RabbitListener", "JmsListener")):
            continue
        for e in extract_kafka_edges(text, cfg, overlay(constants, rel, "constants")):
            con.execute("INSERT INTO msg_edges(file_id, topic, direction, line, resolved, via, system) VALUES(?,?,?,?,?,?,?)",
                        (fid, e["topic"], e["direction"], e["line"], 1 if e["resolved"] else 0, e["via"],
                         e.get("system", "kafka")))
            n += 1
    # broker clients outside the JVM: amqplib/pika/boto3/nats in TS/JS/Python
    for rel in tracked:
        if not re.search(r"\.(ts|tsx|js|jsx|mjs|py)$", rel) or not in_scope(rel):
            continue
        text = read_text(rel)
        fid = id_by_path.get(rel)
        if not fid or text is None or not re.search(
                r"sendToQueue|assertQueue|basic_publish|basic_consume|QueueUrl|amqplib|amqp://|\bnats\b|import\s+pika", text):
            continue
        for e in extract_broker_edges(text):
            con.execute("INSERT INTO msg_edges(file_id, topic, direction, line, resolved, via, system) VALUES(?,?,?,?,?,?,?)",
                        (fid, e["topic"], e["direction"], e["line"], 1, e["via"], e["system"]))
            n += 1
    for rel in javaish:
        if not in_scope(rel):
            continue
        text = read_text(rel)
        fid = id_by_path.get(rel)
        if not fid or text is None:
            continue
        def _ins_kafka(e, fid=fid):
            nonlocal n
            con.execute("INSERT INTO msg_edges(file_id, topic, direction, line, resolved, via, system) VALUES(?,?,?,?,?,?,?)",
                        (fid, e["topic"], e["direction"], e["line"],
                         0 if e.get("resolved") is False else 1, e.get("via"), e.get("system", "kafka")))
            n += 1
        run_x("kafka", (text, {"config": cfg, "constants": constants, "relpath": rel}), _ins_kafka)

    def _ins_kafka_f(e, fid):
        nonlocal n
        con.execute("INSERT INTO msg_edges(file_id, topic, direction, line, resolved, via, system) VALUES(?,?,?,?,?,?,?)",
                    (fid, e["topic"], e["direction"], e["line"],
                     0 if e.get("resolved") is False else 1, e.get("via"), e.get("system", "kafka")))
        n += 1
    run_x_filtered("kafka", lambda rel: {"config": cfg, "constants": constants, "relpath": rel}, _ins_kafka_f)
    if n:
        log.info("Messaging: %d edges", n)

    scoped_delete("db_defs")
    scoped_delete("db_access")
    defs = accs = lombok = 0
    for rel in tracked:
        if not rel.endswith((".xml", ".yml", ".yaml", ".sql")) or not in_scope(rel):
            continue
        text = read_text(rel)
        if text is None or not is_changelog(rel, text):
            continue
        fid = id_by_path.get(rel)
        for d in extract_changelog(rel, text):
            con.execute("INSERT INTO db_defs(file_id, tbl, op, line, changeset) VALUES(?,?,?,?,?)",
                        (fid, d["table"], d["op"], d["line"], d["changeset"]))
            defs += 1
    # schema definitions beyond Liquibase/Flyway: Prisma, Rails, Alembic
    for rel in tracked:
        if not rel.endswith((".prisma", ".rb", ".py")) or not in_scope(rel):
            continue
        text = read_text(rel)
        if text is None or not is_schema_file(rel, text):
            continue
        fid = id_by_path.get(rel)
        for d in extract_schema_defs(rel, text):
            con.execute("INSERT INTO db_defs(file_id, tbl, op, line, changeset) VALUES(?,?,?,?,?)",
                        (fid, d["table"], d["op"], d["line"], d["changeset"]))
            defs += 1
    # DB access beyond the JVM: SQLAlchemy models + literal driver SQL
    for rel in tracked:
        if not re.search(r"\.(py|ts|tsx|js|jsx|mjs|rb)$", rel) or not in_scope(rel):
            continue
        text = read_text(rel)
        fid = id_by_path.get(rel)
        if not fid or text is None or not re.search(
                r"__tablename__|\bTable\s*\(|execute|exec_driver_sql|\.query\s*\(|\.raw\s*\(", text):
            continue
        for a in extract_generic_db_access(text):
            con.execute("INSERT INTO db_access(file_id, tbl, kind, mode, line, detail) VALUES(?,?,?,?,?,?)",
                        (fid, a["table"], a["kind"], a["mode"], a["line"], a["detail"]))
            accs += 1
    for rel in javaish:
        if not in_scope(rel):
            continue
        text = read_text(rel)
        fid = id_by_path.get(rel)
        if not fid or text is None:
            continue
        if re.search(r"@Entity|Repository|@Query|[Jj]dbc|Template|com\.querydsl|JPAQueryFactory", text):
            for a in extract_db_access(text, overlay(entity_tables, rel, "entities"), overlay(constants, rel, "constants")):
                con.execute("INSERT INTO db_access(file_id, tbl, kind, mode, line, detail) VALUES(?,?,?,?,?,?)",
                            (fid, a["table"], a["kind"], a["mode"], a["line"], a["detail"]))
                accs += 1
        if re.search(r"@(?:Data|Value|Getter|Setter|(?:Super)?Builder)\b", text):
            con.execute("DELETE FROM symbols WHERE file_id=? AND signature LIKE '%Lombok-generated%'", (fid,))
            for sy in extract_lombok_symbols(text):
                con.execute("INSERT INTO symbols(file_id, name, kind, line, signature, parent) VALUES(?,?,?,?,?,?)",
                            (fid, sy["name"], sy["kind"], sy["line"], sy["sig"], sy["parent"]))
                lombok += 1
        def _ins_acc(r, fid=fid):
            nonlocal accs
            con.execute("INSERT INTO db_access(file_id, tbl, kind, mode, line, detail) VALUES(?,?,?,?,?,?)",
                        (fid, r["table"], r.get("kind", "sql"), r.get("mode", "rw"), r["line"], r.get("detail", "extension")))
            accs += 1
        run_x("dbAccess", (text, {"entity_tables": entity_tables, "constants": constants, "relpath": rel}), _ins_acc)

    def _ins_acc_f(r, fid):
        nonlocal accs
        con.execute("INSERT INTO db_access(file_id, tbl, kind, mode, line, detail) VALUES(?,?,?,?,?,?)",
                    (fid, r["table"], r.get("kind", "sql"), r.get("mode", "rw"), r["line"], r.get("detail", "extension")))
        accs += 1
    run_x_filtered("dbAccess", lambda rel: {"entity_tables": entity_tables, "constants": constants, "relpath": rel}, _ins_acc_f)
    if defs or accs:
        log.info("DB: %d schema ops, %d access sites, %d entities", defs, accs, len(entity_tables))
    if lombok:
        log.info("Lombok: %d generated members synthesized", lombok)

    scoped_delete("http_endpoints")
    scoped_delete("http_calls")
    eps = hcalls = 0
    for rel in javaish:
        if not in_scope(rel):
            continue
        text = read_text(rel)
        fid = id_by_path.get(rel)
        if not fid or text is None or not re.search(r"Mapping|RestTemplate|WebClient|FeignClient", text):
            continue
        e_list, c_list = extract_java_http(text)
        for e in e_list:
            con.execute("INSERT INTO http_endpoints(file_id, method, path, norm, line, detail) VALUES(?,?,?,?,?,?)",
                        (fid, e["method"], e["path"], e["norm"], e["line"], e["detail"]))
            eps += 1
        for c in c_list:
            con.execute("INSERT INTO http_calls(file_id, method, path, norm, line, client) VALUES(?,?,?,?,?,?)",
                        (fid, c["method"], c["path"], c["norm"], c["line"], c["client"]))
            hcalls += 1
        def _ins_ep(e2, fid=fid):
            nonlocal eps
            con.execute("INSERT INTO http_endpoints(file_id, method, path, norm, line, detail) VALUES(?,?,?,?,?,?)",
                        (fid, e2["method"], e2["path"], e2.get("norm", e2["path"]), e2["line"], e2.get("detail", "extension")))
            eps += 1
        def _ins_call(c2, fid=fid):
            nonlocal hcalls
            con.execute("INSERT INTO http_calls(file_id, method, path, norm, line, client) VALUES(?,?,?,?,?,?)",
                        (fid, c2["method"], c2["path"], c2.get("norm", c2["path"]), c2["line"], c2.get("client", "extension")))
            hcalls += 1
        run_x("httpEndpoints", (text, {"relpath": rel}), _ins_ep)
        run_x("httpCalls", (text, {"relpath": rel}), _ins_call)

    def _ins_ep_f(e2, fid):
        nonlocal eps
        con.execute("INSERT INTO http_endpoints(file_id, method, path, norm, line, detail) VALUES(?,?,?,?,?,?)",
                    (fid, e2["method"], e2["path"], e2.get("norm", e2["path"]), e2["line"], e2.get("detail", "extension")))
        eps += 1

    def _ins_call_f(c2, fid):
        nonlocal hcalls
        con.execute("INSERT INTO http_calls(file_id, method, path, norm, line, client) VALUES(?,?,?,?,?,?)",
                    (fid, c2["method"], c2["path"], c2.get("norm", c2["path"]), c2["line"], c2.get("client", "extension")))
        hcalls += 1
    run_x_filtered("httpEndpoints", lambda rel: {"relpath": rel}, _ins_ep_f)
    run_x_filtered("httpCalls", lambda rel: {"relpath": rel}, _ins_call_f)
    for rel in tracked:
        if not re.search(r"\.(ts|tsx|js|jsx|mjs)$", rel) or not in_scope(rel):
            continue
        text = read_text(rel)
        fid = id_by_path.get(rel)
        if not fid or text is None:
            continue
        if re.search(r"fetch\s*\(|axios|\.(get|post|put|delete|patch)\s*(<[^>]*>)?\s*\(\s*[\x60'\"]", text):
            for c in extract_ts_http(text):
                con.execute("INSERT INTO http_calls(file_id, method, path, norm, line, client) VALUES(?,?,?,?,?,?)",
                            (fid, c["method"], c["path"], c["norm"], c["line"], c["client"]))
                hcalls += 1
        # Express/Fastify/Router registrations + Nest controllers as ENDPOINTS
        if re.search(r"\b(?:app|router|server|fastify)\s*\.\s*(?:get|post|put|delete|patch|head|all)\s*\(|@Controller", text):
            for e in extract_ts_endpoints(text):
                con.execute("INSERT INTO http_endpoints(file_id, method, path, norm, line, detail) VALUES(?,?,?,?,?,?)",
                            (fid, e["method"], e["path"], e["norm"], e["line"], e["detail"]))
                eps += 1
    # Python HTTP seam: Flask/FastAPI endpoints + requests/httpx calls
    for rel in tracked:
        if not rel.endswith(".py") or not in_scope(rel):
            continue
        text = read_text(rel)
        fid = id_by_path.get(rel)
        if not fid or text is None or not re.search(
                r"@\w+\.(?:route|get|post|put|delete|patch|head)\s*\(|requests\.|httpx", text):
            continue
        py_eps, py_calls = extract_py_http(text)
        for e in py_eps:
            con.execute("INSERT INTO http_endpoints(file_id, method, path, norm, line, detail) VALUES(?,?,?,?,?,?)",
                        (fid, e["method"], e["path"], e["norm"], e["line"], e["detail"]))
            eps += 1
        for c in py_calls:
            con.execute("INSERT INTO http_calls(file_id, method, path, norm, line, client) VALUES(?,?,?,?,?,?)",
                        (fid, c["method"], c["path"], c["norm"], c["line"], c["client"]))
            hcalls += 1
    # gRPC seam: service implementations are endpoints, stub calls are callers, in the
    # same tables (method GRPC, path /Service/Rpc). Mirror of the gRPC block in indexer.mjs.
    # shortcut: an edited .proto doesn't re-extract unchanged client files, so a renamed
    # rpc's callers refresh on their next edit or a --full run; widen on .proto change if it bites.
    proto_rpcs = {}
    for rel in tracked:
        if not rel.endswith(".proto"):
            continue
        text = read_text(rel)
        if text is not None:
            for svc, rpcs in extract_proto_services(text):
                proto_rpcs[svc] = {r.lower() for r in rpcs}
    grpc_n = 0
    for rel in tracked:
        if not rel.endswith((".java", ".py")) or not in_scope(rel):
            continue
        text = read_text(rel)
        fid = id_by_path.get(rel)
        if not fid or text is None or not re.search(r"Grpc\.|_pb2_grpc|Servicer\b", text):
            continue
        g_eps, g_calls = extract_grpc(text, "py" if rel.endswith(".py") else "java", proto_rpcs)
        for e in g_eps:
            con.execute("INSERT INTO http_endpoints(file_id, method, path, norm, line, detail) VALUES(?,?,?,?,?,?)",
                        (fid, e["method"], e["path"], e["norm"], e["line"], e["detail"]))
            eps += 1
            grpc_n += 1
        for c in g_calls:
            con.execute("INSERT INTO http_calls(file_id, method, path, norm, line, client) VALUES(?,?,?,?,?,?)",
                        (fid, c["method"], c["path"], c["norm"], c["line"], c["client"]))
            hcalls += 1
            grpc_n += 1
    if grpc_n:
        log.info("gRPC: %d service methods and stub calls", grpc_n)
    if eps or hcalls:
        log.info("HTTP: %d endpoints, %d client calls", eps, hcalls)
    for p in dirty:
        h = hash_by_path.get(p)
        if h:
            con.execute(
                "INSERT OR REPLACE INTO extract_cache(path, hash, constants, entities) VALUES(?,?,"
                "COALESCE((SELECT constants FROM extract_cache WHERE path=?),'{}'),"
                "COALESCE((SELECT entities FROM extract_cache WHERE path=?),'{}'))", (p, h, p, p))

    # ---- Assertions: facts an assistant derived where static analysis is blind ----
    from http_extract import normalize_path as _np
    con.execute("DELETE FROM assertions")
    for t in ("msg_edges", "db_access", "http_endpoints", "http_calls"):
        con.execute(f"DELETE FROM {t} WHERE source LIKE 'asserted%'")
    # Parent AND every root. In a multi-root workspace the parent is not a git
    # repo, so an assertion written there is loaded but never actually versioned
    # or shared -- the "committed and reviewable" promise silently absent exactly
    # where there are the most repos. Writers now anchor to the repo owning the
    # evidence file; reading both keeps older placements working.
    alist = []
    _seen_a = set()
    for _root in [REPO_ROOT, *ROOTS]:
        af = _root / "docs" / "graph-assertions.json"
        if af in _seen_a or not af.exists():
            continue
        _seen_a.add(af)
        try:
            part = json.loads(af.read_text(encoding="utf-8"))
        except Exception as e:  # noqa: BLE001
            log.warning("%s is not valid JSON (%s); its assertions stay out of the graph until it is fixed", af, e)
            continue
        if isinstance(part, list):
            alist.extend(part)
        else:
            log.warning("%s is not a JSON array; skipped", af)
    if isinstance(alist, list) and alist:
        loaded = stale = 0
        # Same rule as insights: docs/graph-assertions.json is committed, so its
        # contents are attacker-controlled in any repo that takes PRs. An entry
        # must not be able to write author="parser" and be displayed as a parsed
        # fact -- provenance is stamped here, from a clamped token, and every
        # asserted row is already tagged 'asserted:' in the source column.
        _RESERVED = {"parser", "ariadne", "ariadne-parser", "scip", "tree-sitter", "indexer"}

        def _safe_author(x):
            a = re.sub(r"[^\w.:@-]", "", str(x if x is not None else "assistant"))[:40] or "assistant"
            return f"claimed-{a}" if a.lower() in _RESERVED else a

        for a in alist:
            fr = con.execute("SELECT id, hash FROM files WHERE path=?", (a.get("file"),)).fetchone()
            author = _safe_author(a.get("author"))
            conf = a.get("confidence") if a.get("confidence") in ("high", "medium", "low") else "medium"
            src = f"asserted:{author}"
            ev = a.get("evidence")
            con.execute("INSERT INTO assertions(kind, payload, file_path, line, evidence, confidence, author, source_hash, created_at) "
                        "VALUES(?,?,?,?,?,?,?,?,?)",
                        (a.get("kind"), json.dumps(a), a.get("file"), a.get("line"),
                         None if ev is None else str(ev)[:2000],
                         conf, author, a.get("source_hash"), time.time()))
            if a.get("source_hash") and fr and fr[1] != a["source_hash"]:
                stale += 1
            if not fr:
                continue
            k = a.get("kind")
            if k == "kafka" and a.get("topic") and a.get("direction"):
                con.execute("INSERT INTO msg_edges(file_id, topic, direction, line, resolved, via, source) VALUES(?,?,?,?,1,?,?)",
                            (fr[0], a["topic"], a["direction"], a.get("line", 0), "assertion", src))
            elif k == "db" and a.get("table"):
                con.execute("INSERT INTO db_access(file_id, tbl, kind, mode, line, detail, source) VALUES(?,?,?,?,?,?,?)",
                            (fr[0], a["table"], "sql", a.get("mode", "rw"), a.get("line", 0), "assertion", src))
            elif k == "http_endpoint" and a.get("path"):
                con.execute("INSERT INTO http_endpoints(file_id, method, path, norm, line, detail, source) VALUES(?,?,?,?,?,?,?)",
                            (fr[0], a.get("method", "GET"), a["path"], _np(a["path"]), a.get("line", 0), "assertion", src))
            elif k == "http_call" and a.get("path"):
                con.execute("INSERT INTO http_calls(file_id, method, path, norm, line, client, source) VALUES(?,?,?,?,?,?,?)",
                            (fr[0], a.get("method", "GET"), a["path"], _np(a["path"]), a.get("line", 0), "assertion", src))
            loaded += 1
        log.info("Assertions: %d loaded into the graph%s", loaded,
                 f", {stale} STALE (evidence file changed since)" if stale else "")

    # ---- Module hashes: derived once, read by explain/enrich/annotate ----
    _mods: dict[str, list[str]] = {}
    for _p, _h in con.execute("SELECT path, hash FROM files"):
        seg = str(_p).split("/")[0]
        if seg:
            _mods.setdefault(seg, []).append(_h or "")
    con.execute("DELETE FROM module_hashes")
    for _name, _hs in _mods.items():
        con.execute("INSERT OR REPLACE INTO module_hashes(module, hash, files) VALUES(?,?,?)",
                    (_name, hashlib.sha1("|".join(sorted(_hs)).encode()).hexdigest(), len(_hs)))

    # ---- Insights: prose memory an assistant or enrichment derived ----
    # Source of truth is docs/insights.json, committed and reviewed in PRs, same
    # contract as assertions and ADRs. Before this the only copy lived in
    # index.db, which is gitignored, so pull-index.sh and corruption recovery
    # both destroyed it silently -- the failure save_decision already guards
    # against for ADRs.
    # Older indexes predate the source column; add it before the first write.
    if not [r for r in con.execute("PRAGMA table_info(insights)") if r[1] == "source"]:
        con.execute("ALTER TABLE insights ADD COLUMN source TEXT")
    # docs/insights.json is committed, so its contents are attacker-controlled in
    # any repo that takes PRs. Two rules follow. (1) Provenance is ours, not the
    # file's: an entry cannot claim to be a parsed fact by writing
    # model="ariadne-parser", because every row loaded here is stamped
    # source='file' and its model string is clamped to a display-safe token.
    # (2) Volume is bounded, so a single commit cannot bloat the index or the
    # model's context.
    MAX_INSIGHTS, MAX_SUMMARY = MAX_INSIGHTS_CFG, 4000

    def _safe_model(m):
        return re.sub(r"[^\w.:@-]", "", str(m if m is not None else "assistant"))[:40] or "unknown"

    ins_loaded = ins_dropped = 0
    # REPO_ROOT as well as each root: in a multi-root workspace REPO_ROOT is the
    # parent, which is where assert_edge and the graph view have always put
    # docs/graph-assertions.json. Reading both means a file placed either way
    # still loads; the writers prefer a git-versioned root.
    seen = set()
    for root in [REPO_ROOT, *ROOTS]:
        inf = root / "docs" / "insights.json"
        if inf in seen or not inf.exists():
            continue
        seen.add(inf)
        try:
            items = json.loads(inf.read_text(encoding="utf-8"))
        except Exception as e:
            log.warning("%s is not valid JSON (%s); its insights stay out of the graph until it is fixed", inf, e)
            continue
        if not isinstance(items, list):
            log.warning("%s is not a JSON array; skipped", inf)
            continue
        for i in items:
            if not isinstance(i, dict) or not i.get("target") or not i.get("summary"):
                continue
            try:
                gen = float(i.get("generated_at") or 0) or time.time()
            except (TypeError, ValueError):
                gen = time.time()
            # annotate.py also writes topic/table notes; collapsing them to
            # "module" would make explain compute a module hash for a topic
            if ins_loaded >= MAX_INSIGHTS:
                ins_dropped += 1
                continue
            kind = i.get("kind") if i.get("kind") in ("module", "file", "topic", "table") else "module"
            con.execute("INSERT OR REPLACE INTO insights(target, kind, hash, summary, model, generated_at, source) "
                        "VALUES(?,?,?,?,?,?,'file')",
                        (str(i["target"])[:300], kind, str(i.get("hash", ""))[:64],
                         str(i["summary"])[:MAX_SUMMARY], _safe_model(i.get("model")), gen))
            ins_loaded += 1
    if ins_loaded:
        log.info("Insights: %d loaded from docs/insights.json (provenance: file)", ins_loaded)
    if ins_dropped:
        log.warning("Insights: %d entries past the %d cap were ignored; split or prune docs/insights.json",
                    ins_dropped, MAX_INSIGHTS)

    # ---- Mnemosyne: decision memory from ADR files ----
    con.execute("DELETE FROM decisions")
    con.execute("DELETE FROM decision_links")
    topics_all = {r[0] for r in con.execute("SELECT DISTINCT topic FROM msg_edges")}
    tables_all = {r[0] for r in con.execute("SELECT DISTINCT tbl FROM db_defs UNION SELECT DISTINCT tbl FROM db_access")}
    modules_all = {p.split("/")[0] for p in tracked}
    recs = []
    for rel in tracked:
        if not (re.search(r"(^|/)adr/.*\.md$", rel, re.I) or re.search(r"ADR-[\w-]+\.md$", rel, re.I)):
            continue
        text = read_text(rel)
        if text is None:
            continue
        idm = re.search(r"(ADR-[\w.]+?)(?:[-_][\w-]*)?\.md$", rel, re.I) or re.search(r"#\s*(ADR-[\w.]+)", text, re.I)
        if not idm:
            continue
        did = idm.group(1).upper()
        tm = re.search(r"^#\s*ADR-[\w.]+\s*[:, -]\s*(.+)$", text, re.M) or re.search(r"^#\s*(.+)$", text, re.M)
        title = (tm.group(1) if tm else did).strip()
        sm = re.search(r"^\s*Status\s*:\s*(\w+)", text, re.I | re.M)
        status = (sm.group(1) if sm else "accepted").lower()
        dm = re.search(r"^\s*Date\s*:\s*(\d{4}-\d{2}-\d{2})", text, re.I | re.M)
        decided = dm.group(1) if dm else None
        if not decided:
            try:
                import datetime
                decided = datetime.date.fromtimestamp(abs_path(rel).stat().st_mtime).isoformat()
            except OSError:
                decided = None
        sup = re.search(r"Supersedes\s*:?\s*(ADR-[\w.]+)", text, re.I)
        supersedes = sup.group(1).upper() if sup else None
        sm2 = re.search(r"^\s*(?:##\s*)?Decision\s*:?\s*\n+([\s\S]{0,400}?)(?:\n#|\n\n#|$)", text, re.I | re.M)
        summary = re.sub(r"\s+", " ", (sm2.group(1) if sm2 else " ".join(text.split("\n")[1:5]))).strip()[:400]
        links = [("topic", t) for t in topics_all if t and t in text]
        links += [("table", t) for t in tables_all if t and re.search(rf"\b{re.escape(t)}\b", text, re.I)]
        links += [("module", m) for m in modules_all if m and m in text]
        recs.append({"id": did, "title": title, "status": status, "decided": decided,
                     "supersedes": supersedes, "rel": rel, "summary": summary, "links": links,
                     "valid_until": None, "superseded_by": None})
    by_id = {r["id"]: r for r in recs}
    for r in recs:
        old = by_id.get(r["supersedes"]) if r["supersedes"] else None
        if old:
            old["valid_until"] = r["decided"]
            old["superseded_by"] = r["id"]
            if old["status"] == "accepted":
                old["status"] = "superseded"
    for r in recs:
        con.execute("INSERT OR REPLACE INTO decisions(id, title, status, decided_at, valid_until, superseded_by, source_path, summary) VALUES(?,?,?,?,?,?,?,?)",
                    (r["id"], r["title"], r["status"], r["decided"], r["valid_until"], r["superseded_by"], r["rel"], r["summary"]))
        for k, t in r["links"]:
            con.execute("INSERT INTO decision_links(decision_id, kind, target) VALUES(?,?,?)", (r["id"], k, t))
    if recs:
        log.info("Mnemosyne: %d decisions (%d active)", len(recs), sum(1 for r in recs if not r["valid_until"]))

    # ---- plugin passes: .ariadne/extensions/*.pass.py with run(ctx) ----
    ext = DB_DIR / "extensions"
    if ext.exists():
        import importlib.util
        from trust import approved_files
        for name in approved_files(ext, r"\.pass\.py$", log):
            f = ext / name
            try:
                spec = importlib.util.spec_from_file_location(f.stem.replace(".", "_"), f)
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                if hasattr(mod, "run"):
                    mod.run({"con": con, "tracked": tracked, "read_text": read_text,
                             "id_by_path": id_by_path, "in_scope": in_scope, "log": log})
                    log.info("extension pass: %s", f.name)
            except Exception as e:  # noqa: BLE001
                log.warning("extension %s failed: %s", f.name, e)


def current_sha(root=None):
    return subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True,
                          text=True, cwd=root or ROOTS[0]).stdout.strip()


def stamp_all(con):
    con.execute("UPDATE files SET wt_state=0 WHERE wt_state != 0")
    for root in ROOTS:
        prefix = root.name if MULTI else ""
        key = f"last_sha:{prefix or '.'}"
        con.execute("INSERT OR REPLACE INTO meta VALUES(?, ?)", (key, current_sha(root)))
        # What the worktree looked like when this index was built. index_status
        # compares it with the live signature: `fresh` can no longer say true
        # while an agent's uncommitted edit sits outside the graph.
        ents = porcelain_entries(root)
        con.execute("INSERT OR REPLACE INTO meta VALUES(?, ?)",
                    (f"worktree_sig:{prefix or '.'}", worktree_sig_from(root, ents)))
        # per-file dirty provenance rides the same porcelain pass
        for st, rel, _origin in ents:
            con.execute("UPDATE files SET wt_state=? WHERE path=?",
                        (2 if st == "??" else 1, f"{prefix}/{rel}" if prefix else rel))
    con.execute("INSERT OR REPLACE INTO meta VALUES('last_sha', ?)", (current_sha(),))


def full_index(con, rebuild=False):
    t0 = time.time()
    if rebuild:
        # Deleting files cascade-wipes every correlation row, so the extraction cache
        # must go too, otherwise the passes compare hashes, conclude "nothing changed",
        # and rebuild into an empty graph.
        con.execute("DELETE FROM files")
        con.execute("DELETE FROM chunk_text")
        try:
            con.execute("DELETE FROM extract_cache")
            con.execute("DELETE FROM meta WHERE key='config_fp'")
            # Only --rebuild wipes insights: it makes docs/insights.json exactly
            # authoritative (deletions in the file propagate). A normal index is
            # additive so an un-exported local enrich run isn't destroyed.
            con.execute("DELETE FROM insights")
        except sqlite3.OperationalError:
            pass
    files = list(repo_files())
    # A transient git failure (held index.lock, timeout, git missing) makes
    # repo_files() yield nothing — without this guard the prune loop below would
    # silently delete every row in the index. --rebuild still forces through.
    if not files and not rebuild:
        existing = con.execute("SELECT COUNT(*) FROM files").fetchone()[0]
        if existing:
            log.warning("git returned 0 tracked files but the index holds %d; "
                        "refusing to prune (transient git failure?). Run --rebuild to force.", existing)
            return
    tracked = set(files)
    removed = 0
    for (p,) in con.execute("SELECT path FROM files").fetchall():
        if p not in tracked:
            con.execute("DELETE FROM files WHERE path=?", (p,))
            con.execute("DELETE FROM chunk_text WHERE path=?", (p,))
            removed += 1
    touched, skipped = [], 0

    def _apply(rec):
        nonlocal skipped
        if not rec:
            return
        if rec["status"] == "unchanged":
            skipped += 1
        elif rec["status"] == "statOnly":
            apply_file(con, rec)
            skipped += 1
        else:
            touched.append(apply_file(con, rec))
    compute_and_apply(con, files, rebuild, _apply)
    rebuild_edges(con, touched)
    kafka_pass(con, None)
    stamp_all(con)
    if len(touched) > 200:
        # merge FTS b-trees after a bulk load; per-file inserts leave many small
        # segments that slow every MATCH until merged
        try:
            con.execute("INSERT INTO chunks(chunks) VALUES('optimize')")
        except sqlite3.Error:
            pass  # never fatal
    con.execute("INSERT OR REPLACE INTO meta VALUES('last_run', ?)", (str(time.time()),))
    con.commit()
    # after commit (a checkpoint inside a tx is a no-op): the bulk transaction
    # balloons the -wal file to ~DB size and it then sits on disk indefinitely
    try:
        con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    except sqlite3.Error:
        pass  # never fatal
    log.info("Full index: %d (re)indexed, %d unchanged (cached), %d removed of %d tracked in %dms",
             len(touched), skipped, removed, len(files), int((time.time() - t0) * 1000))


def incremental_index(con):
    changed, deleted = [], []
    for root in ROOTS:
        prefix = root.name if MULTI else ""
        key = f"last_sha:{prefix or '.'}"
        row = con.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone() \
            or con.execute("SELECT value FROM meta WHERE key='last_sha'").fetchone()
        if not row or not row[0]:
            return full_index(con)
        # -z: NUL-separated STATUS, path[, path] records — no C-quoting, so
        # non-ASCII/tab/newline paths survive (they used to miss LANG_BY_EXT).
        r = subprocess.run(["git", "diff", "--name-status", "-z", row[0], "HEAD"],
                           capture_output=True, text=True, cwd=root)
        if r.returncode != 0:
            return full_index(con)
        pref = (lambda x: f"{prefix}/{x}" if prefix else x)
        toks = r.stdout.split("\0")
        i = 0
        while i < len(toks):
            status = toks[i]
            i += 1
            if not status:
                continue
            if status[0] in "RC" and i + 1 < len(toks):
                deleted.append(pref(toks[i])); changed.append(pref(toks[i + 1])); i += 2
            elif status.startswith("D") and i < len(toks):
                deleted.append(pref(toks[i])); i += 1
            elif i < len(toks):
                changed.append(pref(toks[i])); i += 1
        # Working-tree union: the commit diff sees only committed work. An
        # agent's in-flight edit (tracked, modified or staged) and brand-new
        # untracked files land here via porcelain; a file deleted on disk but
        # not yet committed is a real deletion for the graph. False positives
        # are free — the hash fast-path no-ops files whose bytes didn't change.
        for st, rel, origin in porcelain_entries(root):
            if origin:
                deleted.append(pref(origin))
            if "D" in st and not (root / rel).exists():
                deleted.append(pref(rel))
            else:
                changed.append(pref(rel))
    changed = [p for p in dict.fromkeys(changed) if Path(p).suffix.lower() in LANG_BY_EXT
               and not any(s in Path(p).parts for s in SKIP_DIRS)]
    if len(changed) > max(50, 0.4 * (con.execute("SELECT COUNT(*) FROM files").fetchone()[0] or 1)):
        return full_index(con)
    # Reconcile against the live universe: an UNTRACKED file that was indexed
    # and then deleted appears in neither the commit diff nor porcelain (a
    # vanished untracked path has no status at all) — set-diff the files table
    # against repo_files() so its rows can't outlive it.
    present = set(repo_files())
    deleted.extend(r[0] for r in con.execute("SELECT path FROM files") if r[0] not in present)
    # Deletion wins whenever the path is gone from disk (worktree delete of a
    # file the commit-diff also touched); a path that exists and is queued for
    # reindex just gets reindexed — its row swap needs no prior delete.
    gone = [p for p in dict.fromkeys(deleted)
            if p not in changed or not abs_path(p).exists()]
    for p in gone:
        con.execute("DELETE FROM files WHERE path=?", (p,))
        con.execute("DELETE FROM chunk_text WHERE path=?", (p,))
    touched = []

    def _apply(rec):
        if not rec or rec["status"] == "unchanged":
            return
        if rec["status"] == "statOnly":
            apply_file(con, rec)
        else:
            touched.append(apply_file(con, rec))
    compute_and_apply(con, changed, False, _apply)
    rebuild_edges(con, touched)
    changed_prefixes = {(p.split("/")[0] if MULTI else "") for p in (changed + deleted)}
    kafka_pass(con, changed_prefixes)
    stamp_all(con)
    con.execute("INSERT OR REPLACE INTO meta VALUES('last_run', ?)", (str(time.time()),))
    con.commit()
    log.info("Incremental index: %d changed, %d deleted.", len(changed), len(gone))


def status(con):
    f = con.execute("SELECT COUNT(*) FROM files").fetchone()[0]
    s = con.execute("SELECT COUNT(*) FROM symbols").fetchone()[0]
    e = con.execute("SELECT COUNT(*) FROM edges").fetchone()[0]
    sha = (con.execute("SELECT value FROM meta WHERE key='last_sha'").fetchone() or ["-"])[0]
    print(f"files={f} symbols={s} edges={e} last_sha={sha[:12]} db={DB_PATH}")


def main():
    """Console entry point (aegis-ariadne-index) and script entry alike."""
    ap = argparse.ArgumentParser()
    ap.add_argument("--full", action="store_true")
    ap.add_argument("--incremental", action="store_true")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--rebuild", action="store_true")
    ap.add_argument("--approve-extensions", action="store_true")
    ap.add_argument("--workers", type=int, default=None,
                    help="parallel extract processes (default: auto; 1 = sequential)")
    args = ap.parse_args()
    global WORKERS_FLAG
    WORKERS_FLAG = args.workers
    if args.approve_extensions:
        from trust import approve_all, LOCK_NAME
        r = approve_all(DB_DIR / "extensions")
        if r["approved"]:
            delta = f" ({len(r['changed'])} new/changed: {', '.join(r['changed'])})" if r["changed"] else " (no changes)"
            print(f"Approved {len(r['approved'])} extension file(s){delta}. "
                  f"Commit .ariadne/{LOCK_NAME} to share the approval.")
        else:
            print("No extension files found in .ariadne/extensions/.")
        sys.exit(0)
    if MULTI:
        log.info("Workspace mode: %d repos: %s", len(ROOTS), ", ".join(r.name for r in ROOTS))
    if args.full or args.incremental or args.rebuild:
        pass  # AST engine is initialized lazily, on the first code file that needs it
        if not acquire_lock():
            log.info("Another indexer run is in progress; exiting cleanly.")
            sys.exit(0)
        try:
            con = connect(True)
            if CHUNKS_MIGRATED:
                full_index(con, rebuild=True)  # derived index: rebuild IS the migration
            else:
                incremental_index(con) if args.incremental else full_index(con, rebuild=args.rebuild)
            # keep the query planner's stats current as the graph grows
            try:
                con.execute("PRAGMA optimize")
            except sqlite3.Error:
                pass  # never fatal
        except Exception:
            log.exception("Indexing failed")
            sys.exit(1)
        finally:
            release_lock()
    else:
        status(connect())


if __name__ == "__main__":
    main()
