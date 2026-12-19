"""Direct-SQL readers for wings/rooms and the AGE knowledge graph — extracted
from main.py per #101 refactor (seventh slice).

Owns the read-only helpers the ``/graph`` route uses to bypass the MCP
fan-out (which serialises through the read semaphore and stalls under
load). All paths degrade gracefully — schema drift, missing tables,
connection failures return empty results so the route falls back to its
MCP composition path rather than 500ing.

Module layout:

- ``kg_path()`` / ``chroma_path()`` — sibling sqlite file paths inside
  the chroma-backend palace dir.
- ``read_wings_rooms_postgres()`` — two GROUP BY queries on
  ``mempalace_drawers`` for the postgres backend.
- ``read_wings_rooms_direct()`` — backend dispatcher (postgres → above,
  else GROUP BY on chroma sqlite).
- ``read_kg_postgres()`` — entities + RELATION triples + MENTIONS edges
  from AGE via ``KnowledgeGraphAGE._run_cypher``.
- ``read_kg_postgres_stats()`` — AGE backing-label-table counts
  (entities, triples, mentions) without running a Cypher graph walk.
- ``read_kg_stats_direct()`` — backend dispatcher for stats (postgres →
  above, chroma → None so the MCP path stays authoritative).
- ``read_kg_direct()`` — backend dispatcher for the entity/triple/
  mention lists (postgres → ``read_kg_postgres``, chroma → sqlite read).

main.py re-exports the names under their original ``_``-prefixed form so
existing call sites + tests that ``main._read_kg_*`` / ``main._kg_path``
keep working. Tests that ``patch.object(main, "_read_kg_*", …)`` need to
patch ``kg_reader.read_kg_*`` instead — same pattern as the postgres
slice. The intra-module dispatchers (``read_wings_rooms_direct``,
``read_kg_direct``, ``read_kg_stats_direct``) call their helpers via
this module's namespace, bypassing main's re-exports, so patches on the
``main._`` aliases would miss them.
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3

import class_only_errors as _class_only_errors

import class_only_errors


# ── Declared ontology (SME Category 8) ───────────────────────────────────────
#
# What the MemPalace project *claims* about its own structure, hand-extracted
# from the upstream README (github.com/milla-jovovich/mempalace). This is the
# same source SME's sme/corpora/implied_ontology_mempalace.yaml extracts — kept
# here so the daemon can surface its OWN declared-vs-effective drift via
# GET /ontology, rather than SME having to infer the drift externally (which
# scored Cat 8 introspection 0.0: the system couldn't self-report).
#
# These are the documented claims, not aspirations the daemon enforces. The
# effective vocabulary read from the live graph is compared against them so the
# drift report is honest in both directions: declared-but-absent (over-claim)
# and present-but-undeclared (under-documented).
DECLARED_ONTOLOGY = {
    "source": "readme",
    "source_repo": "github.com/milla-jovovich/mempalace",
    # README line 15: "organized into wings (people and projects), halls (types
    # of memory), and rooms (specific ideas)"; closets/drawers line 202;
    # tunnels line 204.
    "entity_types": ["wing", "hall", "room", "drawer", "closet", "tunnel"],
    # README line 240 (hall = within-wing room link), line 204 (tunnel =
    # cross-wing room link); member_of is the implicit drawer→room→wing edge.
    "edge_types": ["hall", "tunnel", "member_of"],
    # README lines 246-250: the five standard hall types.
    "hall_vocabulary": ["facts", "events", "discoveries", "preferences", "advice"],
    # README line 15: "organized hierarchically into wings > halls > rooms >
    # drawers". Operationalized by SME Cat 8e as modularity > 0.5 + power-law
    # degree distribution; the daemon reports the structure flag observed.
    "structure": "hierarchical",
}



# Only this module's new/reworked warnings use it; the other 14 root-logger
# sites in this file are #292's to route, not this PR's.
_log = logging.getLogger("palace-daemon.kg_reader")

def _config():
    """Lazy mempalace config accessor — avoids importing mempalace at module
    load time (matches the postgres.py / db_errors.py pattern)."""
    import mempalace.mcp_server as _mp
    return _mp._config


def kg_path() -> str:
    """KG sqlite path. Lives next to chroma.sqlite3 inside the palace dir."""
    return os.path.join(_config().palace_path, "knowledge_graph.sqlite3")


def chroma_path() -> str:
    """Chroma sqlite path inside the palace dir."""
    return os.path.join(_config().palace_path, "chroma.sqlite3")


def read_wings_rooms_postgres() -> tuple[dict[str, int], list[dict]]:
    """Read wings + rooms-per-wing directly from the postgres backend.

    Two cheap GROUP BY queries on the indexed `wing` / (`wing`,`room`)
    columns of `mempalace_drawers`. Measured at ~150ms each on the
    canonical 270K-drawer palace, well under the original chroma-sqlite
    direct read budget and small enough to compute live on every /graph
    call instead of caching.

    Returns ({}, []) on any failure so /graph degrades gracefully — the
    SME adapter falls back to MCP composition in that case.
    """
    cfg = _config()
    dsn = os.environ.get("MEMPALACE_POSTGRES_DSN") or getattr(
        cfg, "postgres_dsn", None
    )
    if not dsn:
        return {}, []

    wings: dict[str, int] = {}
    rooms_by_wing: dict[str, dict[str, int]] = {}
    try:
        import psycopg2
        # Short timeout — /graph is interactive; we'd rather degrade than
        # block the request behind a stuck planner.
        # #110: record OperationalError on connect before allowing the outer
        # except to swallow it for graceful degradation.
        try:
            conn = psycopg2.connect(dsn, connect_timeout=5)
        except psycopg2.OperationalError as e:
            import db_errors
            db_errors.record_db_error(e, secrets=_class_only_errors.dsn_secrets(lambda: dsn))
            raise
        with conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SET LOCAL statement_timeout = '10s'; "
                    "SELECT wing, COUNT(*) FROM mempalace_drawers GROUP BY wing"
                )
                for name, n in cur.fetchall():
                    if name:
                        wings[name] = n
            with conn.cursor() as cur:
                cur.execute(
                    "SET LOCAL statement_timeout = '10s'; "
                    "SELECT wing, room, COUNT(*) FROM mempalace_drawers "
                    "GROUP BY wing, room"
                )
                for wing, room, n in cur.fetchall():
                    if wing and room:
                        rooms_by_wing.setdefault(wing, {})[room] = n
    except Exception as e:
        # Schema drift, connection issue, statement timeout, anything —
        # degrade to empty rather than 500 the /graph request. Log so
        # the underlying failure is visible to journalctl (lesson from
        # palace-daemon#157 — silent swallows hide bugs for weeks).
        _log.warning("read_wings_rooms_postgres: query failed: %s", e)
        return {}, []

    all_wings = set(wings) | set(rooms_by_wing)
    rooms = [{"wing": w, "rooms": rooms_by_wing.get(w, {})} for w in sorted(all_wings)]
    return wings, rooms


def read_wings_rooms_direct() -> tuple[dict[str, int], list[dict]]:
    """Read wings + rooms directly from the live backend, off-loop.

    Bypasses the MCP fan-out (list_wings + list_rooms × N) which serializes
    through the read semaphore and stalls under load. Computes live on
    every call — both backends are fast enough that caching just creates
    staleness bugs (the chroma sqlite snapshot used to lag the live
    postgres backend by ~10× after the chroma → postgres migration; this
    was the original motivation for routing by backend here).

    - postgres: two GROUP BY queries on `mempalace_drawers` (~150ms each
      on the canonical 270K-drawer palace).
    - chroma:   GROUP BY on `embedding_metadata` in the persistent
      client's `chroma.sqlite3`. ~200× faster than the MCP fan-out on
      151K drawers (~0.4s vs 60-120s under contention).

    Schemas are internal to the respective backends — not part of
    mempalace's public API. Tolerated by catching OperationalError /
    psycopg2 errors; if the schema ever drifts, /graph degrades to empty
    wings/rooms (the SME adapter then falls back to its MCP composition
    path).
    """
    # Route by configured backend. The chroma sqlite path is a stale
    # snapshot under postgres (it was the pre-migration store and
    # receives no further writes), so reading it would return frozen
    # counts — exactly the "10× stale" bug this function exists to avoid.
    backend = getattr(_config(), "backend", None)
    if backend == "postgres":
        return read_wings_rooms_postgres()

    chroma = chroma_path()
    if not os.path.isfile(chroma):
        return {}, []
    try:
        conn = sqlite3.connect(f"file:{chroma}?mode=ro", uri=True, timeout=5)
    except sqlite3.OperationalError:
        return {}, []

    wings: dict[str, int] = {}
    rooms_by_wing: dict[str, dict[str, int]] = {}
    try:
        try:
            for name, n in conn.execute(
                "SELECT string_value, COUNT(*) FROM embedding_metadata "
                "WHERE key='wing' GROUP BY string_value"
            ):
                if name:
                    wings[name] = n
        except sqlite3.OperationalError:
            pass
        try:
            for wing, room, n in conn.execute(
                "SELECT em_w.string_value, em_r.string_value, COUNT(*) "
                "FROM embedding_metadata em_w "
                "JOIN embedding_metadata em_r ON em_w.id = em_r.id "
                "WHERE em_w.key='wing' AND em_r.key='room' "
                "GROUP BY em_w.string_value, em_r.string_value"
            ):
                if wing and room:
                    rooms_by_wing.setdefault(wing, {})[room] = n
        except sqlite3.OperationalError:
            pass
    finally:
        conn.close()

    # Iterate the union of wings + rooms_by_wing keys, not just `wings`,
    # so a partial schema-drift (wings query OperationalError-ed but the
    # rooms-per-wing query succeeded, or vice versa) doesn't silently
    # drop the half that worked.
    all_wings = set(wings) | set(rooms_by_wing)
    rooms = [{"wing": w, "rooms": rooms_by_wing.get(w, {})} for w in sorted(all_wings)]
    return wings, rooms


def read_kg_postgres(
    entity_limit: int = 500,
    triple_limit: int = 1000,
    mention_limit: int = 1000,
) -> tuple[list[dict], list[dict], list[dict]]:
    """Read entities, RELATION triples, and MENTIONS edges from AGE.

    Returns three lists because the live graph holds two semantically
    distinct edge types under the same `/graph` umbrella:

      * **RELATION** — classical semantic triples (entity→entity facts
        like "Alice — works_at — Anthropic"). The graph currently holds
        ~1 of these (a placeholder); the corpus has not yet been
        triple-extracted. Projected into ``kg_triples`` so consumers
        that ask "do we have any semantic facts?" get an honest answer.

      * **MENTIONS** — Drawer→Entity mention edges (5.66M as of
        2026-05-25). These are *not* semantic triples — they're an
        inverted-index artifact of the backfill saying "this drawer
        text mentioned this entity." Projected into ``kg_mentions`` so
        they stop being mislabeled as triples (pre-1.8.2 they lived in
        ``kg_triples``, which conflated the two).

    All three queries run via ``KnowledgeGraphAGE._run_cypher`` (the
    same path ``POST /cypher`` uses).

    Response shape:
      entity:   {id, name, type, properties}
      triple:   {subject, predicate, object, valid_from, valid_to,
                 confidence, source_file}  — RELATION, subject/object
                 are entity names, predicate is r.relation_type
      mention:  {subject, predicate, object, valid_from, valid_to,
                 confidence, source_file}  — MENTIONS, subject is
                 drawer id, object is entity name, predicate is
                 hard-coded "MENTIONS", source_file carries the etype
                 tag (PROPER_NOUN, TECH_IDENT, ...)

    Caps default to 500/1000/1000. Tight to bound /graph latency on the
    full palace; callers raise via the ``limit`` query parameter.
    """
    cfg = _config()
    dsn = getattr(cfg, "postgres_dsn", None) or os.environ.get(
        "MEMPALACE_POSTGRES_DSN"
    )
    if not dsn:
        return [], [], []

    try:
        from mempalace.knowledge_graph_age import KnowledgeGraphAGE

        kg = KnowledgeGraphAGE(dsn=dsn)
    except Exception as e:
        _log.warning("read_kg_postgres: KnowledgeGraphAGE init failed: %s", e)
        return [], [], []

    entities: list[dict] = []
    triples: list[dict] = []
    mentions: list[dict] = []
    # #160: AGE's Cypher engine materializes the full match set in postgres
    # shared memory before applying LIMIT, which exhausts shared_buffers on
    # production-scale corpora (1.86M RELATION + 6.4M MENTIONS triggered
    # `could not resize shared memory segment`). Replace the Cypher walks
    # with CTE-bounded direct SQL on the label tables. The CTE caps the
    # edge scan to the requested limit *before* joining to Entity/Drawer
    # for property lookups, so the working set stays small regardless of
    # corpus size.
    graph = getattr(kg, "GRAPH_NAME", "mempalace_kg")
    # Use a fresh psycopg2 connection so we can set ag_catalog in the
    # search_path (needed for the graphid `=` operator to resolve). The
    # KnowledgeGraphAGE client uses its own internal session and doesn't
    # expose that knob.
    import psycopg2 as _psycopg2
    try:
        conn = _psycopg2.connect(dsn, connect_timeout=3)
    except Exception as e:
        _log.warning("read_kg_postgres: connect failed, falling back to empty: %s", e)
        try:
            kg.close()
        except Exception:
            pass
        return [], [], []
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute("SET LOCAL search_path = ag_catalog, public")
                cur.execute("SET LOCAL statement_timeout = '10s'")

                try:
                    cur.execute(
                        f'''
                        SELECT (properties::json->>'name')::text AS name
                        FROM {graph}."Entity"
                        LIMIT %s
                        ''',
                        (int(entity_limit),),
                    )
                    for (name,) in cur.fetchall():
                        if name:
                            entities.append({
                                "id": name,
                                "name": name,
                                "type": "entity",
                                "properties": {},
                            })
                except Exception as e:
                    _log.warning("read_kg_postgres: Entity scan failed: %s", e)
                    conn.rollback()

                try:
                    cur.execute(
                        f'''
                        WITH rel_sample AS (
                            SELECT id, start_id, end_id, properties
                            FROM {graph}."RELATION"
                            LIMIT %s
                        )
                        SELECT
                            (a.properties::json->>'name')::text AS subject,
                            (r.properties::json->>'relation_type')::text AS predicate,
                            (b.properties::json->>'name')::text AS object,
                            r.properties::json->>'confidence' AS confidence
                        FROM rel_sample r
                        JOIN {graph}."Entity" a ON a.id = r.start_id
                        JOIN {graph}."Entity" b ON b.id = r.end_id
                        ''',
                        (int(triple_limit),),
                    )
                    for subj, pred, obj, conf in cur.fetchall():
                        if not (subj and obj):
                            continue
                        try:
                            confidence = float(conf) if conf is not None else None
                        except (TypeError, ValueError):
                            confidence = None
                        triples.append({
                            "subject": subj,
                            "predicate": pred or "RELATION",
                            "object": obj,
                            "valid_from": None,
                            "valid_to": None,
                            "confidence": confidence,
                            "source_file": None,
                        })
                except Exception as e:
                    _log.warning("read_kg_postgres: RELATION scan failed: %s", e)
                    conn.rollback()

                try:
                    cur.execute(
                        f'''
                        WITH men_sample AS (
                            SELECT id, start_id, end_id, properties
                            FROM {graph}."MENTIONS"
                            LIMIT %s
                        )
                        SELECT
                            (d.properties::json->>'id')::text AS subject,
                            (e.properties::json->>'name')::text AS object,
                            (m.properties::json->>'etype')::text AS etype,
                            m.properties::json->>'confidence' AS confidence
                        FROM men_sample m
                        JOIN {graph}."Drawer" d ON d.id = m.start_id
                        JOIN {graph}."Entity" e ON e.id = m.end_id
                        ''',
                        (int(mention_limit),),
                    )
                    for subj, obj, etype, conf in cur.fetchall():
                        if not (subj and obj):
                            continue
                        try:
                            confidence = float(conf) if conf is not None else None
                        except (TypeError, ValueError):
                            confidence = None
                        mentions.append({
                            "subject": subj,
                            "predicate": "MENTIONS",
                            "object": obj,
                            "valid_from": None,
                            "valid_to": None,
                            "confidence": confidence,
                            "source_file": etype,
                        })
                except Exception as e:
                    _log.warning("read_kg_postgres: MENTIONS scan failed: %s", e)
                    conn.rollback()
    finally:
        try:
            conn.close()
        except Exception:
            pass
        try:
            kg.close()
        except Exception:
            pass

    return entities, triples, mentions


def read_kg_postgres_stats(exact_mentions: bool = True) -> dict | None:
    """Live KG stats from Apache AGE — entity, RELATION, MENTIONS counts.

    Three counts straight off the AGE backing label tables (avoiding
    Cypher because ``MATCH ()-[r:MENTIONS]->() RETURN count(r)`` runs the
    full 5.66M-row scan through agtype and exhausts Postgres shared
    memory):

      * ``entities`` — vertex count from ``mempalace_kg."Entity"``
      * ``triples`` — RELATION edge count (real entity→entity semantic
        facts). Currently ~1 row; the corpus has not been triple-
        extracted yet.
      * ``mentions`` — MENTIONS edge count (Drawer→Entity mention
        links). 5.66M+ rows on the live palace.

    Pre-1.8.2 this field was named ``triples`` but counted MENTIONS,
    masking the fact that we have entities but ~zero semantic facts.

    ``exact_mentions=False`` replaces the MENTIONS ``count(*)`` with an
    ``EXISTS`` probe and omits the ``mentions`` key. Measured on the live
    palace 2026-09-18: that count is **51,539,744 rows and 27.6 s**, against
    40.7 ms for Entity and 247.5 ms for RELATION — it IS the cost of this
    function, and it exceeds the 30 s statement timeout under load, in which
    case the whole call fails and every count is lost. ``EXISTS`` is 0.5 ms.
    Callers that only need to know WHICH edge labels are populated (the
    ``relationship_types`` list) never needed the number. The key is omitted
    rather than zeroed so a caller that does need it fails loudly instead of
    reading a wrong count.

    Returns ``None`` when AGE is unreachable so the caller falls back to
    the MCP-derived payload (which is still correct under the chroma
    backend, where the sqlite KG holds RELATION-style triples in its
    ``triples`` table and has no MENTIONS concept).
    """
    cfg = _config()
    dsn = getattr(cfg, "postgres_dsn", None) or os.environ.get(
        "MEMPALACE_POSTGRES_DSN"
    )
    if not dsn:
        return None
    try:
        from mempalace.knowledge_graph_age import KnowledgeGraphAGE

        kg = KnowledgeGraphAGE(dsn=dsn)
    except Exception as e:
        # Same lesson as #160 — silent None hides KG init failures
        # behind /graph's empty kg_stats response.
        _log.warning("read_kg_postgres_stats: KnowledgeGraphAGE init failed: %s", e)
        return None
    try:
        graph = getattr(kg, "GRAPH_NAME", "mempalace_kg")
        entities = 0
        triples = 0
        mentions = 0
        mentions_present = False
        try:
            with kg._conn.cursor() as cur:
                cur.execute(f'SELECT count(*) FROM {graph}."Entity"')
                row = cur.fetchone()
                entities = int(row[0]) if row else 0
                cur.execute(f'SELECT count(*) FROM {graph}."RELATION"')
                row = cur.fetchone()
                triples = int(row[0]) if row else 0
                if exact_mentions:
                    cur.execute(f'SELECT count(*) FROM {graph}."MENTIONS"')
                    row = cur.fetchone()
                    mentions = int(row[0]) if row else 0
                    mentions_present = mentions > 0
                else:
                    # 0.5 ms vs 27.6 s — see the docstring. EXISTS stops at the
                    # first row; count(*) walks 51.5M of them to answer a
                    # question no caller on this path asks.
                    cur.execute(f'SELECT EXISTS(SELECT 1 FROM {graph}."MENTIONS")')
                    row = cur.fetchone()
                    mentions_present = bool(row[0]) if row else False
        except Exception as e:
            # RETURN None — do not fall through and build a payload from the
            # initialised zeros. A statement_timeout here used to produce
            # `entities: 10, triples: 0, mentions: 0`, which is
            # indistinguishable from a real graph that happens to look like
            # that, and #290 then cached it for a TTL. Removing the 27.6 s
            # trigger did not remove this mechanism.
            #
            # None is already this function's contract for "could not answer"
            # (see the docstring), and every caller handles it: the fast
            # intercept raises and /mcp falls to the slow path, /graph falls
            # back to the MCP-derived payload. Partial truth is NOT preserved
            # here any more, deliberately — a confident wrong number is worse
            # than an honest gap, and the previous behaviour had no way to say
            # which of its counts were real.
            #
            # Logged on the daemon's own logger, not root: this failure being
            # invisible in the stream anyone greps is why it survived. One of
            # #292's 19 sites, routed here because #290 needs it to surface.
            _log.warning("read_kg_postgres_stats: count queries failed, returning None: %s", e)
            try:
                kg._conn.rollback()
            except Exception:
                pass
            return None
    finally:
        try:
            kg.close()
        except Exception:
            pass
    # relationship_types reports only edge labels with nonzero rows so
    # consumers can branch on what's actually populated. RELATION is
    # excluded until/unless triple extraction lands.
    rel_types = [
        name for name, present in (("RELATION", triples > 0), ("MENTIONS", mentions_present)) if present
    ]
    out = {
        "entities": entities,
        "triples": triples,
        "relationship_types": rel_types,
    }
    if exact_mentions:
        # Only present when it was actually counted. Omitted rather than 0 on
        # the cheap path: a consumer that needs the number should raise a
        # KeyError, not silently read a wrong one (/ontology asserts it).
        out["mentions"] = mentions
    return out


# ── Full-graph structural stats (SME Cat 5/8) ────────────────────────────────


def compute_structural_stats(
    edges: list[tuple], total_entities: int, *, with_modularity: bool = True
) -> dict:
    """Pure WCC (+ optional modularity) over an explicit edge list. No DB.

    SME Cat 5 (connectivity / isolates) and Cat 8 (modularity / community
    structure) need the FULL knowledge graph, but a /graph sample is biased and
    limit-dependent (the ``other`` fraction alone drifts 47%→58% across sample
    sizes). This computes the exact stats over the whole RELATION edge set.

    ``edges`` is a list of ``(start_id, end_id)`` integer pairs (AGE graphids);
    ``total_entities`` is the full ``Entity`` count so isolates (entities with
    no RELATION edge — present in the graph but not in any edge) are counted
    against the true vertex universe, not just the edge endpoints.

    Connectivity (Cat 5) uses a dependency-free union-find — exact, ~O(E·α),
    no networkx — so the endpoint ships useful component/isolate stats with no
    new daemon dependency. Modularity (Cat 8) genuinely needs community
    detection: it is attempted via networkx Louvain when available and
    ``with_modularity`` is set, and degrades to ``modularity: None`` with a
    note otherwise (so a missing/declined networkx dep doesn't block the
    connectivity reading). Louvain over ~1.9M edges is the expensive part.

    Returns component_count, largest_component_size, largest_component_fraction,
    isolate_count, component_size_histogram (top sizes), edges, and modularity
    fields.
    """
    # --- Connectivity via union-find (no dependency) -------------------
    parent: dict = {}
    size: dict = {}

    def _find(x):
        root = x
        while parent[root] != root:
            root = parent[root]
        # Path compression.
        while parent[x] != root:
            parent[x], x = root, parent[x]
        return root

    def _add(x):
        if x not in parent:
            parent[x] = x
            size[x] = 1

    edge_count = 0
    for a, b in edges:
        if a is None or b is None:
            continue
        edge_count += 1
        _add(a)
        _add(b)
        ra, rb = _find(a), _find(b)
        if ra != rb:
            # Union by size.
            if size[ra] < size[rb]:
                ra, rb = rb, ra
            parent[rb] = ra
            size[ra] += size[rb]

    nodes_with_edges = len(parent)
    comp_sizes: dict = {}
    for node in parent:
        root = _find(node)
        comp_sizes[root] = comp_sizes.get(root, 0) + 1
    components = sorted(comp_sizes.values(), reverse=True)

    # Isolates = entities that exist but carry no RELATION edge: the full
    # vertex universe minus the entities that appear in at least one edge.
    isolate_count = max(int(total_entities) - nodes_with_edges, 0)
    # Fold edge-less isolates in as singleton components so the count +
    # histogram describe the whole entity universe, not just the edge subgraph.
    component_count = len(components) + isolate_count
    largest = components[0] if components else (1 if total_entities else 0)
    largest_fraction = largest / total_entities if total_entities else 0.0

    stats: dict = {
        "entities": int(total_entities),
        "edges": edge_count,
        "component_count": component_count,
        "largest_component_size": largest,
        "largest_component_fraction": largest_fraction,
        "isolate_count": isolate_count,
        "component_size_histogram": components[:20],
        "modularity": None,
        "modularity_communities": None,
        "modularity_note": None,
    }

    # --- Modularity via networkx Louvain (optional) --------------------
    if with_modularity and edge_count:
        try:
            import networkx as nx
            from networkx.algorithms.community import (
                louvain_communities,
                modularity,
            )
        except ImportError:
            stats["modularity_note"] = (
                "networkx not installed; modularity (Cat 8) not computed — "
                "connectivity stats (Cat 5) are exact and dependency-free"
            )
            return stats
        try:
            g = nx.Graph()
            for a, b in edges:
                if a is not None and b is not None:
                    g.add_edge(a, b)
            # Modularity over the largest WCC — a disconnected graph's
            # modularity is otherwise dominated by trivial singletons.
            largest_nodes = max(nx.connected_components(g), key=len)
            sub = g.subgraph(largest_nodes)
            communities = louvain_communities(sub, seed=42)
            stats["modularity"] = float(modularity(sub, communities))
            stats["modularity_communities"] = len(communities)
        except Exception as e:  # pragma: no cover - networkx variance
            stats["modularity_note"] = f"modularity computation failed ({class_only_errors.class_name(e)})"
            _log.warning("compute_structural_stats: modularity failed (%s)", class_only_errors.class_name(e))

    return stats


def read_structural_stats(*, with_modularity: bool = True) -> dict | None:
    """Full-graph Cat 5/8 stats over the live AGE RELATION graph.

    ⚠️ HEAVY: reads ALL ``(start_id, end_id)`` integer pairs from
    ``<graph>."RELATION"`` (≈1.9M rows / tens of MB on the canonical palace)
    and runs networkx WCC + Louvain in-process — a GB-RAM / seconds-to-minutes
    spike. This must NOT be called inline on the box serving the live palace;
    the route gates it behind the bench-lock + caches the result, and the
    one-time production run is scheduled off-peak. Build/validation runs
    against a scratch palace.

    Reads the endpoint integer columns directly (no agtype) so the scan
    doesn't OOM the way a Cypher ``MATCH ()-[r:RELATION]->()`` does (#160).
    Returns ``None`` under the chroma backend / unreachable AGE.
    """
    if getattr(_config(), "backend", None) != "postgres":
        return None
    cfg = _config()
    dsn = getattr(cfg, "postgres_dsn", None) or os.environ.get(
        "MEMPALACE_POSTGRES_DSN"
    )
    if not dsn:
        return None
    try:
        from mempalace.knowledge_graph_age import KnowledgeGraphAGE

        kg = KnowledgeGraphAGE(dsn=dsn)
        graph = getattr(kg, "GRAPH_NAME", "mempalace_kg")
        try:
            kg.close()
        except Exception:
            pass
    except Exception as e:
        _log.warning("read_structural_stats: KG init failed: %s", e)
        return None

    import psycopg2 as _psycopg2
    try:
        conn = _psycopg2.connect(dsn, connect_timeout=3)
    except Exception as e:
        _log.warning("read_structural_stats: connect failed: %s", e)
        return None

    edges: list[tuple] = []
    total_entities = 0
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute("SET LOCAL search_path = ag_catalog, public")
                # Generous timeout — this is the gated heavy path, not /graph.
                cur.execute("SET LOCAL statement_timeout = '600s'")
                cur.execute(f'SELECT count(*) FROM {graph}."Entity"')
                row = cur.fetchone()
                total_entities = int(row[0]) if row else 0
                # Endpoint integer pairs only — no agtype, no edge-object
                # materialization (the #160 OOM is from materializing r).
                cur.execute(
                    f'SELECT start_id, end_id FROM {graph}."RELATION"'
                )
                edges = [(r[0], r[1]) for r in cur.fetchall()]
    except Exception as e:
        _log.warning("read_structural_stats: RELATION scan failed: %s", e)
        try:
            conn.rollback()
        except Exception:
            pass
        return None
    finally:
        try:
            conn.close()
        except Exception:
            pass

    return compute_structural_stats(
        edges, total_entities, with_modularity=with_modularity
    )


def _read_effective_entity_kinds(sample_limit: int = 20000) -> dict[str, int] | None:
    """Effective entity-kind vocabulary from the MENTIONS ``etype`` tags.

    The AGE ``Entity`` label is untyped — every vertex's ``type`` is the
    literal string ``"entity"`` (see ``read_kg_postgres``), so the *declared*
    entity types (wing/hall/room/drawer/closet/tunnel) have no per-node
    counterpart at the KG layer. The closest thing the daemon actually
    distinguishes is the extractor's ``etype`` tag carried on each MENTIONS
    edge (``PROPER_NOUN``, ``TECH_IDENT``, ...). Reporting that distribution is
    the honest answer to "what kinds of entities do I really have?" — and it
    exposes the drift: none of these tags are the declared structural types.

    Samples up to ``sample_limit`` MENTIONS rows (the full 5.66M scan would
    exhaust shared memory, same constraint as ``read_kg_postgres_stats``).
    Returns a ``{etype: count}`` dict over the sample, or ``None`` when AGE is
    unreachable so the caller can degrade gracefully.
    """
    cfg = _config()
    dsn = getattr(cfg, "postgres_dsn", None) or os.environ.get(
        "MEMPALACE_POSTGRES_DSN"
    )
    if not dsn:
        return None
    try:
        from mempalace.knowledge_graph_age import KnowledgeGraphAGE

        kg = KnowledgeGraphAGE(dsn=dsn)
    except Exception as e:
        _log.warning("_read_effective_entity_kinds: KG init failed: %s", e)
        return None
    graph = getattr(kg, "GRAPH_NAME", "mempalace_kg")
    kinds: dict[str, int] = {}
    import psycopg2 as _psycopg2
    try:
        conn = _psycopg2.connect(dsn, connect_timeout=3)
    except Exception as e:
        _log.warning("_read_effective_entity_kinds: connect failed: %s", e)
        try:
            kg.close()
        except Exception:
            pass
        return None
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute("SET LOCAL search_path = ag_catalog, public")
                cur.execute("SET LOCAL statement_timeout = '10s'")
                # GROUP BY over a bounded sample — caps the working set so AGE
                # doesn't materialize the full 5.66M-edge scan.
                cur.execute(
                    f'''
                    WITH men_sample AS (
                        SELECT properties FROM {graph}."MENTIONS" LIMIT %s
                    )
                    SELECT
                        COALESCE((properties::json->>'etype')::text, 'UNTAGGED') AS etype,
                        count(*) AS n
                    FROM men_sample
                    GROUP BY 1
                    ''',
                    (int(sample_limit),),
                )
                for etype, n in cur.fetchall():
                    kinds[etype or "UNTAGGED"] = int(n)
    except Exception as e:
        _log.warning("_read_effective_entity_kinds: query failed: %s", e)
        try:
            conn.rollback()
        except Exception:
            pass
        return None
    finally:
        try:
            conn.close()
        except Exception:
            pass
        try:
            kg.close()
        except Exception:
            pass
    return dict(sorted(kinds.items(), key=lambda kv: -kv[1]))


def read_ontology_introspection(sample_limit: int = 20000) -> dict | None:
    """Self-report the daemon's declared-vs-effective ontology drift (Cat 8).

    Surfaces, from live AGE state:

      * ``declared`` — the documented MemPalace ontology (``DECLARED_ONTOLOGY``):
        6 entity types, 3 edge types, 5 halls, a "hierarchical" structure claim.
      * ``effective`` — what actually exists:
          - ``edge_types``: AGE relationship labels with nonzero rows
            (``RELATION``/``MENTIONS``), reusing the stats path.
          - ``entity_kinds``: the MENTIONS ``etype`` distribution — the only
            entity-kind vocabulary the daemon really distinguishes (the
            ``Entity`` label itself is untyped).
          - counts (entities / triples / mentions).
      * ``drift`` — the reconciliation:
          - ``declared_edge_types_absent`` / ``declared_edge_types_present``:
            which documented edge types map onto a populated AGE label.
            (``hall``/``tunnel``/``member_of`` are *structural* edges projected
            by the SME ``/graph`` adapter from wings/rooms/tunnels — they are
            NOT AGE relationship labels, so they read as absent at the KG layer.
            That asymmetry IS the drift, reported plainly rather than hidden.)
          - ``entity_kinds_undeclared``: effective etypes that match none of the
            declared structural types (expected: all of them).
          - ``structure_claim`` vs ``structure_observed``: the daemon does not
            compute modularity here (that is SME Cat 8e's job over ``/graph``);
            it reports ``"not_computed"`` so the claim is neither confirmed nor
            silently endorsed.
          - ``drift_score``: fraction of declared edge types with no populated
            AGE label, a cheap honesty signal in [0, 1].

    Returns ``None`` under the chroma backend / unreachable AGE so the route can
    answer 503 rather than fabricate an empty ontology.
    """
    if getattr(_config(), "backend", None) != "postgres":
        return None
    stats = read_kg_postgres_stats()
    if stats is None:
        return None

    populated_labels = stats.get("relationship_types", []) or []
    entity_kinds = _read_effective_entity_kinds(sample_limit=sample_limit) or {}

    declared_edges = DECLARED_ONTOLOGY["edge_types"]
    # A declared edge type is "present" at the KG layer iff a same-named AGE
    # relationship label is populated. None of hall/tunnel/member_of are AGE
    # labels (they are structural projections), so this is expected to be all-
    # absent on the current corpus — and that is exactly the drift to surface.
    label_lower = {x.lower() for x in populated_labels}
    edges_present = [e for e in declared_edges if e.lower() in label_lower]
    edges_absent = [e for e in declared_edges if e.lower() not in label_lower]

    declared_types_lower = {t.lower() for t in DECLARED_ONTOLOGY["entity_types"]}
    kinds_undeclared = [
        k for k in entity_kinds if k.lower() not in declared_types_lower
    ]

    drift_score = (
        len(edges_absent) / len(declared_edges) if declared_edges else 0.0
    )

    return {
        "declared": dict(DECLARED_ONTOLOGY),
        "effective": {
            "edge_types": populated_labels,
            "entity_kinds": entity_kinds,
            "entities": stats.get("entities", 0),
            "triples": stats.get("triples", 0),
            "mentions": stats.get("mentions", 0),
        },
        "drift": {
            "declared_edge_types_present": edges_present,
            "declared_edge_types_absent": edges_absent,
            "entity_kinds_undeclared": kinds_undeclared,
            "structure_claim": DECLARED_ONTOLOGY["structure"],
            "structure_observed": "not_computed",
            "drift_score": drift_score,
            "note": (
                "Declared edge types hall/tunnel/member_of are structural "
                "projections (wings/rooms/tunnels), not AGE relationship "
                "labels; absence at the KG layer is expected and reported. "
                "Structure (hierarchical) is verified by SME Cat 8e over "
                "/graph, not here."
            ),
        },
    }


def read_kg_stats_direct() -> dict | None:
    """Dispatcher mirroring `read_kg_direct`: AGE under postgres, else
    None so the `/graph` handler falls back to the MCP `kg_stats` call.

    Returning ``None`` for the chroma branch (rather than reading sqlite
    here) keeps the legacy MCP-tool path authoritative for chroma palaces
    — `read_kg_postgres_stats` is the only place the daemon needs to
    bypass the legacy RELATION counts that broke under postgres.
    """
    if getattr(_config(), "backend", None) == "postgres":
        return read_kg_postgres_stats()
    return None


def read_kg_direct(
    entity_limit: int = 500,
    triple_limit: int = 1000,
    mention_limit: int = 1000,
) -> tuple[list[dict], list[dict], list[dict]]:
    """Read-only snapshot of KG entities, semantic triples, and mention edges.

    Returns ``(entities, triples, mentions)``. The third slot is the
    1.8.2 split — pre-1.8.2 the postgres branch packed MENTIONS edges
    into the ``triples`` slot, conflating "Drawer mentions Entity"
    (5.66M atemporal mention links) with "Entity—predicate—Entity"
    (real semantic facts, currently ~1 placeholder).

    Under the chroma backend the KG lives in a sibling SQLite file
    (`knowledge_graph.sqlite3`); a read there does not cross the
    single-writer invariant. Schema differences (older palaces,
    in-progress migrations) are tolerated by catching OperationalError
    on each query. There is no MENTIONS concept in the chroma KG, so
    the third tuple element is always an empty list under chroma.

    Under the postgres backend the KG lives in AGE (the `mempalace_kg`
    graph). We dispatch to ``read_kg_postgres`` which runs three
    Cypher queries: entities via ``MATCH (e:Entity)``, semantic triples
    via ``MATCH (a:Entity)-[r:RELATION]->(b:Entity)``, mentions via
    ``MATCH (d:Drawer)-[r:MENTIONS]->(e:Entity)``. Limits bound /graph
    latency on the full palace; UI surfaces these as samples, not full
    exports.
    """
    if getattr(_config(), "backend", None) == "postgres":
        return read_kg_postgres(
            entity_limit=entity_limit,
            triple_limit=triple_limit,
            mention_limit=mention_limit,
        )
    path = kg_path()
    if not os.path.isfile(path):
        return [], [], []
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
    except sqlite3.OperationalError:
        return [], [], []

    entities: list[dict] = []
    triples: list[dict] = []
    try:
        try:
            for r in conn.execute(
                "SELECT id, name, type, properties FROM entities LIMIT ?",
                (int(entity_limit),),
            ):
                try:
                    props = json.loads(r["properties"] or "{}")
                except (TypeError, ValueError):
                    props = {}
                entities.append({
                    "id": r["id"],
                    "name": r["name"],
                    "type": r["type"] or "unknown",
                    "properties": props,
                })
        except sqlite3.OperationalError:
            pass
        try:
            for r in conn.execute(
                "SELECT subject, predicate, object, valid_from, valid_to, "
                "confidence, source_file FROM triples LIMIT ?",
                (int(triple_limit),),
            ):
                triples.append({
                    "subject": r["subject"],
                    "predicate": r["predicate"],
                    "object": r["object"],
                    "valid_from": r["valid_from"],
                    "valid_to": r["valid_to"],
                    "confidence": r["confidence"],
                    "source_file": r["source_file"],
                })
        except sqlite3.OperationalError:
            pass
    finally:
        conn.close()
    # chroma KG has no mention-edge concept — third slot is always []
    return entities, triples, []
