"""get_tectonic_map — discover the logical module topology of a codebase.

Tectonic Analysis fuses three independent coupling signals — structural
(import edges), behavioral (shared lowercased imported names and import-specifier stems), and temporal
(git co-churn) — into a single weighted file graph, then partitions it
via Louvain modularity clustering (#668) to reveal the *actual* module boundaries hiding
inside the codebase.

Every discovered plate includes:
  - An **anchor** file (highest weighted degree within the plate).
  - A **cohesion** score (intra-plate edge density).
  - A **coupling map** to other plates (inter-plate edge weight).
  - **Drifters**: files whose directory doesn't match their plate majority,
    indicating the physical layout has diverged from the logical structure.
  - **Nexus alerts**: plates coupled to ≥4 others (god-module risk).

Requires locally indexed repo (source_root) for temporal signal.
Falls back gracefully to structural+behavioral when git is unavailable.

No external dependencies — runs on the existing index data with pure
Python graph algorithms.
"""

from __future__ import annotations

import logging
import subprocess
import time
from collections import defaultdict
from typing import Optional

from ..parser.imports import specifier_stem
from ..storage import IndexStore
from ._git_history import history_coverage, history_coverage_is_complete
from ._git_log_paths import GIT_LOG_PATH_FORMAT, parse_changed_path_commits
from ._utils import resolve_repo
from .get_dependency_graph import _build_adjacency
from ..git_read import git_env, git_read, renames_note, why_not_read

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Signal weights (normalised to sum to 1.0)
# ---------------------------------------------------------------------------
W_STRUCTURAL = 0.40  # import edges
W_BEHAVIORAL = 0.30  # shared lowercased imported names and import-specifier stems
W_TEMPORAL = 0.30    # git co-churn


# ---------------------------------------------------------------------------
# Signal extraction
# ---------------------------------------------------------------------------

def _structural_edges(fwd: dict[str, list[str]]) -> dict[tuple[str, str], float]:
    """Weight = number of import edges between the two files (bidirectional max)."""
    counts: dict[tuple[str, str], int] = defaultdict(int)
    for src, targets in fwd.items():
        for tgt in targets:
            key = (min(src, tgt), max(src, tgt))
            counts[key] += 1
    if not counts:
        return {}
    max_val = max(counts.values())
    return {k: v / max_val for k, v in counts.items()} if max_val else {}


def _behavioral_edges(
    index, *, group_filtering: Optional[dict[str, int]] = None,
) -> dict[tuple[str, str], float]:
    """Couple files sharing lowercased imported names or import-specifier stems.

    These are lexical groups. A Rust stem is the last ``::`` segment, so
    ``crate::pricing::compute_fee`` becomes ``compute_fee``. Otherwise it is
    the last path component with its final extension removed: ``os.path``
    becomes ``os``, ``auth.a2`` becomes ``auth``, and ``com.foo.Bar`` becomes
    ``com.foo``. Each retained group adds one to every member pair, even when
    different keys have the same members.
    """
    # Build: lexical key -> set of files that import it
    symbol_importers: dict[str, set[str]] = defaultdict(set)
    for src_file, file_imports in (index.imports or {}).items():
        for imp in file_imports:
            for name in imp.get("names", []):
                symbol_importers[name.lower()].add(src_file)
            # Also count the specifier stem
            spec = imp.get("specifier", "")
            if spec:
                stem = specifier_stem(spec.replace("\\", "/")).lower()
                if stem:
                    symbol_importers[stem].add(src_file)

    max_group_files = 30
    largest_group_files = 0
    groups_excluded_by_size = 0
    # For each lexical group, weight the pair
    pair_counts: dict[tuple[str, str], int] = defaultdict(int)
    for _sym, files in symbol_importers.items():
        file_list = sorted(files)
        # Cap pairwise expansion: skip groups imported by >30 files
        largest_group_files = max(largest_group_files, len(file_list))
        if len(file_list) > max_group_files:
            groups_excluded_by_size += 1
            continue
        for i in range(len(file_list)):
            for j in range(i + 1, len(file_list)):
                key = (file_list[i], file_list[j])
                pair_counts[key] += 1

    max_val = max(pair_counts.values(), default=0)
    edges = {k: v / max_val for k, v in pair_counts.items()} if max_val else {}
    if group_filtering is not None:
        group_filtering.update({
            "max_group_files": max_group_files,
            "largest_group_files": largest_group_files,
            "groups_excluded_by_size": groups_excluded_by_size,
        })
    return edges


def _temporal_edges(
    source_root: str, source_files: frozenset, days: int = 90,
    *, group_filtering: Optional[dict[str, int]] = None,
) -> dict[tuple[str, str], float]:
    """Files that change in the same commit are temporally coupled (co-churn).

    Uses a single `git log --name-only` pass, then counts co-occurrence
    per commit for all file pairs.

    The shared NUL framing keeps commit boundaries separate from literal
    pathname data, including names Git would quote for display.
    ⚠ `--relative`: `--name-only` prints paths from the git TOP LEVEL, the
    index holds them from `source_root`, and an index rooted in a
    subdirectory would miss every name and return `{}` by a second route.
    ⚠ A non-zero git is a WARNING with git's stderr: a silent `{}` reads
    exactly like a repository with no co-changes.
    """
    max_group_files = 20
    try:
        # Signature diagnostics are unrelated stdout, not pathname records.
        r = subprocess.run(
            git_read(source_root, "log", "--no-show-signature", f"--since={days} days ago", "--relative", "--name-only", "-z", GIT_LOG_PATH_FORMAT), env=git_env(),
            cwd=source_root, capture_output=True,
            timeout=60, stdin=subprocess.DEVNULL,
        )
        if r.returncode != 0:
            logger.warning(
                "tectonic temporal signal unavailable: git log exited %s in %s: %s",
                r.returncode, source_root, r.stderr.decode("utf-8", errors="replace").strip()[:500],
            )
            return {}
        if not r.stdout:
            if group_filtering is not None:
                group_filtering.update({
                    "max_group_files": max_group_files,
                    "largest_group_files": 0,
                    "groups_excluded_by_size": 0,
                })
            return {}
    except Exception:
        logger.warning("tectonic temporal signal unavailable: git co-churn extraction failed", exc_info=True)
        return {}

    largest_group_files = 0
    groups_excluded_by_size = 0
    pair_counts: dict[tuple[str, str], int] = defaultdict(int)
    for paths in parse_changed_path_commits(r.stdout):
        files_in_commit = [path for path in paths if path in source_files]
        largest_group_files = max(largest_group_files, len(files_in_commit))
        # Cap: skip huge commits (merges, bulk renames)
        if len(files_in_commit) > max_group_files:
            groups_excluded_by_size += 1
            continue
        if len(files_in_commit) < 2:
            continue
        files_in_commit.sort()
        for i in range(len(files_in_commit)):
            for j in range(i + 1, len(files_in_commit)):
                key = (files_in_commit[i], files_in_commit[j])
                pair_counts[key] += 1

    max_val = max(pair_counts.values(), default=0)
    edges = {k: v / max_val for k, v in pair_counts.items()} if max_val else {}
    if group_filtering is not None:
        group_filtering.update({
            "max_group_files": max_group_files,
            "largest_group_files": largest_group_files,
            "groups_excluded_by_size": groups_excluded_by_size,
        })
    return edges


# ---------------------------------------------------------------------------
# Signal fusion → weighted graph
# ---------------------------------------------------------------------------

def _fuse_signals(
    structural: dict[tuple[str, str], float],
    behavioral: dict[tuple[str, str], float],
    temporal: dict[tuple[str, str], float],
) -> dict[tuple[str, str], float]:
    """Combine three normalised edge-weight dicts into one weighted graph."""
    all_edges: set[tuple[str, str]] = set()
    all_edges.update(structural)
    all_edges.update(behavioral)
    all_edges.update(temporal)

    fused: dict[tuple[str, str], float] = {}
    for edge in all_edges:
        w = (
            W_STRUCTURAL * structural.get(edge, 0.0)
            + W_BEHAVIORAL * behavioral.get(edge, 0.0)
            + W_TEMPORAL * temporal.get(edge, 0.0)
        )
        if w > 0.01:  # prune negligible edges
            fused[edge] = round(w, 6)
    return fused


# ---------------------------------------------------------------------------
# Community detection: Louvain (modularity), deterministic
# ---------------------------------------------------------------------------

def _partition(
    nodes: list[str],
    edges: dict[tuple[str, str], float],
    resolution: float = 1.0,
    max_levels: int = 20,
    max_passes: int = 50,
) -> dict[str, int]:
    """Weighted Louvain (Blondel et al., 2008). Returns {node: community_id}.

    ⚠⚠ (#668) This replaced label propagation, which adopts the heaviest
    neighbouring label and so floods a graph through a HUB: a file every
    module imports links every module to every other. On most of the local
    corpora it was measured on, one plate held a majority of the graph, and on
    some all of it (the table is in CHANGELOG and #668; no count is copied here). Louvain moves a node only when it
    raises modularity, which charges a community for the total degree it
    absorbs, so a hub cannot pull the modules into one plate.
    ⚠ Deterministic without a seed: nodes and candidate communities are
    visited in sorted order, so the same graph gives the same plates in any
    input order and under any PYTHONHASHSEED. Label propagation's seeded RNG
    did not make it so: the fused edge dict's order follows string hashing,
    and one corpus's largest plate moved between runs of the same index.
    """
    adj: dict[str, dict[str, float]] = {n: defaultdict(float) for n in nodes}
    for (a, b), w in edges.items():
        adj.setdefault(a, defaultdict(float))
        adj.setdefault(b, defaultdict(float))
        if a == b:
            adj[a][a] += w
        else:
            adj[a][b] += w
            adj[b][a] += w
    member: dict[str, str] = {n: n for n in adj}  # original node -> supernode
    for _level in range(max_levels):
        m2 = sum(sum(nb.values()) for nb in adj.values())
        if m2 <= 0:
            break
        degree = {n: sum(nb.values()) for n, nb in adj.items()}
        comm = {n: n for n in adj}
        total = dict(degree)
        moved_any = False
        for _pass in range(max_passes):
            moved = 0
            for n in sorted(adj):
                current = comm[n]
                links: dict[str, float] = defaultdict(float)
                for nb, w in adj[n].items():
                    if nb != n:
                        links[comm[nb]] += w
                total[current] -= degree[n]
                best = current
                best_gain = links.get(current, 0.0) - resolution * total[current] * degree[n] / m2
                for c in sorted(links):
                    gain = links[c] - resolution * total[c] * degree[n] / m2
                    if gain > best_gain + 1e-12:
                        best, best_gain = c, gain
                total[best] = total.get(best, 0.0) + degree[n]
                if best != current:
                    comm[n] = best
                    moved += 1
            if not moved:
                break
            moved_any = True
        if not moved_any:
            break
        aggregated: dict[str, dict[str, float]] = {}
        for n, nb in adj.items():
            row = aggregated.setdefault(comm[n], defaultdict(float))
            for other, w in nb.items():
                row[comm[other]] += w
        member = {orig: comm[sup] for orig, sup in member.items()}
        if len(aggregated) == len(adj):
            break
        adj = aggregated
    ids = {c: i for i, c in enumerate(sorted(set(member.values())))}
    return {n: ids[member[n]] for n in nodes}


# ---------------------------------------------------------------------------
# Plate analysis
# ---------------------------------------------------------------------------

def _majority_directory(files: list[str]) -> str:
    """Return the most common first directory segment among files."""
    dir_counts: dict[str, int] = defaultdict(int)
    for f in files:
        parts = f.replace("\\", "/").split("/")
        # Use the first two segments for better granularity, or just one if flat
        if len(parts) >= 3:
            dir_key = "/".join(parts[:2])
        elif len(parts) >= 2:
            dir_key = parts[0]
        else:
            dir_key = "."
        dir_counts[dir_key] += 1
    return max(dir_counts, key=dir_counts.get) if dir_counts else "."


def _analyze_plates(
    labels: dict[str, int],
    edges: dict[tuple[str, str], float],
    adj_fwd: dict[str, list[str]],
) -> list[dict]:
    """Analyze each plate: anchor, cohesion, coupling, drifters, nexus."""
    # Group files by plate
    plates: dict[int, list[str]] = defaultdict(list)
    for node, label in labels.items():
        plates[label].append(node)

    # Sort by plate size descending
    plate_ids = sorted(plates, key=lambda pid: -len(plates[pid]))

    # Build per-node weighted degree within plate
    node_plate = labels
    intra_degree: dict[str, float] = defaultdict(float)
    inter_plate_weights: dict[tuple[int, int], float] = defaultdict(float)

    for (a, b), w in edges.items():
        pa, pb = node_plate.get(a), node_plate.get(b)
        if pa is None or pb is None:
            continue
        if pa == pb:
            intra_degree[a] += w
            intra_degree[b] += w
        else:
            key = (min(pa, pb), max(pa, pb))
            inter_plate_weights[key] += w

    results = []
    for pid in plate_ids:
        members = sorted(plates[pid])
        if not members:
            continue

        # Anchor: highest intra-plate weighted degree
        anchor = max(members, key=lambda f: intra_degree.get(f, 0.0))

        # Cohesion: actual intra-edges / possible edges
        intra_edge_weight = sum(
            w for (a, b), w in edges.items()
            if node_plate.get(a) == pid and node_plate.get(b) == pid
        )
        possible_edges = len(members) * (len(members) - 1) / 2
        cohesion = round(intra_edge_weight / possible_edges, 4) if possible_edges > 0 else 1.0

        # Coupling to other plates
        coupling: dict[int, float] = {}
        for (pa, pb), w in inter_plate_weights.items():
            if pa == pid:
                coupling[pb] = round(w, 4)
            elif pb == pid:
                coupling[pa] = round(w, 4)

        # Drifters: files whose directory doesn't match plate majority
        majority_dir = _majority_directory(members)
        drifters = []
        for f in members:
            parts = f.replace("\\", "/").split("/")
            if len(parts) >= 3:
                file_dir = "/".join(parts[:2])
            elif len(parts) >= 2:
                file_dir = parts[0]
            else:
                file_dir = "."
            if file_dir != majority_dir:
                drifters.append(f)

        # Nexus alert
        is_nexus = len(coupling) >= 4

        plate_entry: dict = {
            "plate_id": pid,
            "anchor": anchor,
            "file_count": len(members),
            "cohesion": cohesion,
            "files": members,
            "majority_directory": majority_dir,
        }
        if drifters:
            plate_entry["drifters"] = sorted(drifters)
            plate_entry["drifter_count"] = len(drifters)
        if coupling:
            # Convert plate IDs to anchor names for readability
            plate_entry["coupled_to"] = {
                str(other_pid): weight
                for other_pid, weight in sorted(coupling.items(), key=lambda x: -x[1])
            }
        if is_nexus:
            plate_entry["nexus_alert"] = True
            plate_entry["nexus_coupling_count"] = len(coupling)

        results.append(plate_entry)

    return results


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def get_tectonic_map(
    repo: str,
    days: int = 90,
    min_plate_size: int = 2,
    storage_path: Optional[str] = None,
) -> dict:
    """Discover the logical module topology of a codebase.

    Fuses three coupling signals — structural (imports), behavioral
    (shared lowercased imported names and import-specifier stems), and temporal (git co-churn), then
    partitions the weighted file graph by Louvain modularity clustering.

    Args:
        repo:            Repository identifier (owner/repo or bare name).
        days:            Git co-churn look-back window in days (default 90).
        min_plate_size:  Minimum files per plate to include (default 2).
                         Singletons are grouped under ``isolated_files``.
        storage_path:    Optional index storage path override.

    Returns:
        {
          "repo": str,
          "plate_count": int,
          "file_count": int,
          "plates": [{
            "plate_id": int,
            "anchor": str,             # highest-degree file (the plate's core)
            "file_count": int,
            "cohesion": float,         # 0.0–1.0 intra-plate density
            "files": [str],
            "majority_directory": str,
            "drifters": [str],         # files misplaced vs. majority dir
            "drifter_count": int,
            "coupled_to": {plate_id: weight},
            "nexus_alert": bool,       # True if coupled to ≥4 other plates
          }],
          "isolated_files": [str],     # files below min_plate_size
          "signals_used": [str],       # which signals contributed
          "evidence_filtering": {channel: {  # successfully evaluated channels only
            "max_group_files": int,
            "largest_group_files": int,  # includes groups above the cap
            "groups_excluded_by_size": int,  # upper-cap exclusions only
          }},                         # failed/withheld temporal facts are omitted
          "signals_withheld": {name: {reason, ...}},  # only when a signal could not be trusted (#667)
          "drifter_summary": [{        # top misplaced files across all plates
            "file": str,
            "current_directory": str,
            "belongs_with": str,       # plate majority directory
            "plate_anchor": str,
          }],
          "_meta": {timing_ms, methodology, signal_weights}
        }
    """
    t0 = time.perf_counter()

    try:
        owner, name = resolve_repo(repo, storage_path)
    except ValueError as e:
        return {"error": str(e)}

    store = IndexStore(base_path=storage_path)
    index = store.load_index(owner, name)
    if index is None:
        return {"error": f"No index found for {repo!r}. Run index_folder first."}

    if not index.imports:
        return {
            "error": "No import data available. Re-index with jcodemunch-mcp >= 1.3.0 to enable tectonic analysis."
        }

    source_files = frozenset(index.source_files)
    alias_map = getattr(index, "alias_map", None)
    psr4_map = getattr(index, "psr4_map", None)

    # --- Build the three signals ---
    signals_used = []
    signals_withheld: dict[str, dict] = {}
    evidence_filtering: dict[str, dict[str, int]] = {}

    # 1. Structural (always available if imports exist)
    fwd = _build_adjacency(index.imports, source_files, alias_map, psr4_map, partial_types=True)
    structural = _structural_edges(fwd)
    if structural:
        signals_used.append("structural")

    # 2. Behavioral
    behavioral_filtering: dict[str, int] = {}
    behavioral = _behavioral_edges(index, group_filtering=behavioral_filtering)
    if behavioral_filtering:
        evidence_filtering["behavioral"] = behavioral_filtering
    if behavioral:
        signals_used.append("behavioral")

    # 3. Temporal (requires local git)
    temporal: dict[tuple[str, str], float] = {}
    if index.source_root:
        try:
            r = subprocess.run(
                git_read(index.source_root, "rev-parse", "--git-dir"), env=git_env(),
                cwd=index.source_root, capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=5, stdin=subprocess.DEVNULL,
            )
            if r.returncode == 0:
                # ⚠⚠ Ask the authority whether the window is covered BEFORE
                # trusting it. Each signal is normalised against its own
                # maximum, so a shallow clone would not weaken co-churn, it
                # would RESCALE it: one co-change in three commits scores 1.0
                # like four hundred in full history. Withheld and NAMED in the
                # answer (never `_meta`, which a default install strips).
                coverage = history_coverage(index.source_root, days)
                if history_coverage_is_complete(coverage):
                    temporal_filtering: dict[str, int] = {}
                    temporal = _temporal_edges(
                        index.source_root, source_files, days, group_filtering=temporal_filtering,
                    )
                    if temporal_filtering:
                        evidence_filtering["temporal"] = temporal_filtering
                    if temporal:
                        signals_used.append("temporal")
                    elif not temporal_filtering and (why := why_not_read(index.source_root)):
                        signals_withheld["temporal"] = {"reason": why}  # Git failed: it is not "no co-changes"
                else:
                    signals_withheld["temporal"] = coverage
        except Exception:
            logger.debug("git availability check failed for tectonic", exc_info=True)

    if not structural and not behavioral:
        return {
            "error": "Insufficient coupling data for tectonic analysis. "
                     "Ensure the repo has import relationships between files.",
            "evidence_filtering": evidence_filtering,
        }

    # --- Fuse signals ---
    fused = _fuse_signals(structural, behavioral, temporal)

    # Only include files that participate in at least one edge
    active_nodes = set()
    for a, b in fused:
        active_nodes.add(a)
        active_nodes.add(b)
    active_nodes = sorted(active_nodes)

    if len(active_nodes) < 2:
        return {
            "repo": f"{owner}/{name}",
            "plate_count": 0,
            "file_count": len(source_files),
            "plates": [],
            "isolated_files": sorted(source_files),
            "signals_used": signals_used,
            "evidence_filtering": evidence_filtering,
            **({"signals_withheld": signals_withheld} if signals_withheld else {}),
            "drifter_summary": [],
            "_meta": {
                "timing_ms": round((time.perf_counter() - t0) * 1000, 1),
                "methodology": "tectonic_louvain",
            },
        }

    # --- Community detection (Louvain, #668) ---
    labels = _partition(active_nodes, fused)

    # --- Analyze plates ---
    raw_plates = _analyze_plates(labels, fused, fwd)

    # Separate small plates into isolated_files
    plates = []
    isolated = []
    for p in raw_plates:
        if p["file_count"] >= min_plate_size:
            plates.append(p)
        else:
            isolated.extend(p["files"])

    # Add files with no edges at all
    all_plated = set()
    for p in raw_plates:
        all_plated.update(p["files"])
    for f in sorted(source_files):
        if f not in all_plated:
            isolated.append(f)
    isolated = sorted(set(isolated))

    # Build plate_id → anchor lookup for readable coupling references
    plate_anchor_map = {p["plate_id"]: p["anchor"] for p in plates}

    # Rewrite coupled_to keys from plate_id to anchor file name
    for p in plates:
        if "coupled_to" in p:
            readable_coupling = {}
            for pid_str, weight in p["coupled_to"].items():
                pid = int(pid_str)
                anchor_name = plate_anchor_map.get(pid, f"plate_{pid}")
                readable_coupling[anchor_name] = weight
            p["coupled_to"] = readable_coupling

    # Drifter summary: top misplaced files across all plates
    drifter_summary = []
    for p in plates:
        for drifter in p.get("drifters", []):
            parts = drifter.replace("\\", "/").split("/")
            if len(parts) >= 3:
                current_dir = "/".join(parts[:2])
            elif len(parts) >= 2:
                current_dir = parts[0]
            else:
                current_dir = "."
            drifter_summary.append({
                "file": drifter,
                "current_directory": current_dir,
                "belongs_with": p["majority_directory"],
                "plate_anchor": p["anchor"],
            })
    # Sort by how far the file drifted (different directory = interesting)
    drifter_summary.sort(key=lambda d: d["file"])

    elapsed = (time.perf_counter() - t0) * 1000
    return {
        "repo": f"{owner}/{name}",
        "plate_count": len(plates),
        "file_count": len(source_files),
        "plates": plates,
        "isolated_files": isolated,
        "signals_used": signals_used,
        "evidence_filtering": evidence_filtering,
        **({"signals_withheld": signals_withheld} if signals_withheld else {}),
        "drifter_summary": drifter_summary[:30],  # cap for readability
        **(renames_note(index.source_root) if "temporal" in signals_used else {}),
        "_meta": {
            "timing_ms": round(elapsed, 1),
            "methodology": "tectonic_louvain",
            "signal_weights": {
                "structural": W_STRUCTURAL,
                "behavioral": W_BEHAVIORAL,
                "temporal": W_TEMPORAL,
            },
            "active_files": len(active_nodes),
            "edge_count": len(fused),
        },
    }
