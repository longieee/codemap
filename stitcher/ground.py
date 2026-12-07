#!/usr/bin/env python3
"""
codemap stitcher — Serena LSP grounding oracle (generalized from spike92/ground_serena.py).

Given a project and a set of candidate call-site symbols, drives Serena headless (MCP stdio)
to: (1) confirm each call-site's enclosing symbol RESOLVES (drop dead-code false positives),
and (2) attribute the enabling condition across the one call-graph hop via
find_referencing_symbols (the guard lives in the dispatcher, not the call-site method — the
§9.2 make-or-break). Returns grounding facts the emitter folds into edge conditions.

Serena is run via `uvx --from serena-agent serena start-mcp-server --transport stdio`.
"""
import json, subprocess, sys, threading, time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import freshness


class OracleUnavailable(RuntimeError):
    """The grounding oracle could not be started or did not complete its handshake.

    Raised rather than returning empty facts, because an oracle that answers nothing and an oracle
    that is not running are indistinguishable in the output — and the second one silently disables
    the false-positive control the whole design leans on. Callers must treat this as fatal unless
    the operator has explicitly opted out of grounding.
    """


class SerenaOracle:
    def __init__(self, project_path, serena_cmd=None, settle_s=1.0):
        self.project = str(project_path)
        self.settle_s = settle_s
        self.cmd = serena_cmd or [
            "uvx", "--from", "serena-agent", "serena", "start-mcp-server",
            "--transport", "stdio", "--project", self.project,
            "--context", "agent", "--mode", "editing",
        ]
        self.proc = None
        self._resp = {}
        self._lock = threading.Lock()
        self._id = 0

    def __enter__(self):
        try:
            self.proc = subprocess.Popen(self.cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                         stderr=subprocess.DEVNULL, text=True, bufsize=1)
        except (FileNotFoundError, OSError) as e:
            raise OracleUnavailable(
                f"cannot start the grounding oracle ({self.cmd[0]!r} not executable): {e}. "
                f"Install it, or run with grounding explicitly disabled.") from e
        threading.Thread(target=self._reader, daemon=True).start()
        hello = self._rpc("initialize", {"protocolVersion": "2024-11-05", "capabilities": {},
                                         "clientInfo": {"name": "codemap", "version": "0"}}, timeout=120)
        # A handshake that timed out or errored means every later `resolves` would be False for the
        # wrong reason — indistinguishable from genuine dead code. Fail here instead.
        if not isinstance(hello, dict) or "result" not in hello:
            raise OracleUnavailable(
                f"grounding oracle did not complete the MCP handshake: {hello!r}")
        self._notify("notifications/initialized")
        if self.settle_s > 0:
            time.sleep(self.settle_s)
        return self

    def __exit__(self, *a):
        try:
            self.proc.terminate()
        except Exception:
            pass

    def _reader(self):
        for line in self.proc.stdout:
            line = line.strip()
            if line.startswith("{"):
                try:
                    m = json.loads(line)
                except Exception:
                    continue
                if "id" in m:
                    with self._lock:
                        self._resp[m["id"]] = m

    def _send(self, method, params=None, notify=False):
        with self._lock:
            self._id += 1; mid = self._id
        obj = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            obj["params"] = params
        if not notify:
            obj["id"] = mid
        self.proc.stdin.write(json.dumps(obj) + "\n"); self.proc.stdin.flush()
        return mid

    def _notify(self, method, params=None):
        self._send(method, params, notify=True)

    def _rpc(self, method, params=None, timeout=90):
        mid = self._send(method, params)
        t0 = time.time()
        while time.time() - t0 < timeout:
            with self._lock:
                if mid in self._resp:
                    return self._resp.pop(mid)
            time.sleep(0.15)
        return {"error": "timeout"}

    def call(self, tool, args):
        r = self._rpc("tools/call", {"name": tool, "arguments": args})
        if "result" in r:
            return "".join(x.get("text", "") for x in r["result"].get("content", [])
                           if x.get("type") == "text")
        return None

    def referencing(self, name_path, relative_path):
        """find_referencing_symbols → list of caller name_paths + guard text, or None on oracle tool error."""
        out = self.call("find_referencing_symbols",
                        {"name_path": name_path, "relative_path": relative_path})
        if out is None:
            return None
        txt = out.strip()
        if not txt:
            return None
        try:
            data = json.loads(txt)
        except Exception:
            return None
        if not isinstance(data, dict):
            return None
        refs = []
        for _file, kinds in data.items():
            if not isinstance(kinds, dict):
                continue
            for _kind, entries in kinds.items():
                if not isinstance(entries, list):
                    continue
                for e in entries:
                    if isinstance(e, dict):
                        refs.append({"caller": e.get("name_path"),
                                     "context": e.get("content_around_reference", "")})
        return refs


def _extract_sites(edge):
    """Return [(symbol, rel_file, framework_entry), ...] for Python symbols groundable via LSP."""
    if edge.get("grounding_sites"):
        return [(g["symbol"], g["file"], g.get("framework_entry") or "") for g in edge["grounding_sites"]
                if g.get("symbol") and g.get("file") and str(g["file"]).endswith(".py")
                and g["symbol"] not in ("<module>", "service-registry")]
    sym = edge.get("src_symbol")
    rel = edge.get("src_file_in_project")
    if sym and rel and str(rel).endswith(".py") and sym not in ("<module>", "service-registry"):
        return [(sym, rel, "")]
    py_files = []
    for cs in edge.get("call_sites") or []:
        fp = str(cs).rsplit(":", 1)[0]
        if fp.endswith(".py") and fp not in py_files:
            py_files.append(fp)
    syms = [s for s in (edge.get("symbols") or []) if s and s not in ("<module>", "service-registry")]
    return [(s, f, "") for s in syms for f in py_files]


def _resolve_repo_root(project_root: Path, rel_file: str) -> tuple[Path, str]:
    """If rel_file sits inside a child git repo under project_root, scope the LSP oracle to that repo."""
    parts = Path(rel_file).parts
    if len(parts) >= 2:
        cand = project_root / parts[0]
        if (cand / ".git").exists():
            return cand, str(Path(*parts[1:]))
    return project_root, rel_file


def ground_edges(project_path, edges, oracle_factory=None):
    """For each edge with Python symbol site(s), attach {resolves: bool, callers, guard_hints}.
    guard_hints = flag names seen in the caller context (the dispatcher-level condition)."""
    import re
    proj = Path(project_path)
    factory = oracle_factory or (lambda p: SerenaOracle(p))

    by_repo: dict[Path, list[tuple[str, str, str]]] = {}
    edge_sites: dict[str, list[tuple[Path, str, str, str]]] = {}
    for e in edges:
        sites = _extract_sites(e)
        if not sites:
            continue
        eid = e["id"]
        edge_sites[eid] = []
        for sym, rel, fw in sites:
            rroot, sub_rel = _resolve_repo_root(proj, rel)
            edge_sites[eid].append((rroot, sym, sub_rel, fw))
            if not fw:
                by_repo.setdefault(rroot, []).append((eid, sym, sub_rel))

    probe_cache: dict[tuple[Path, str, str], list | None] = {}
    for rroot, reqs in by_repo.items():
        with factory(rroot) as s:
            for _eid, sym, sub_rel in reqs:
                key = (rroot, sym, sub_rel)
                if key not in probe_cache:
                    probe_cache[key] = s.referencing(sym, sub_rel)

    facts = {}
    for eid, quads in edge_sites.items():
        fw_entries = [fw for _r, _s, _sr, fw in quads if fw]
        lsp_results = [probe_cache[(rroot, sym, sub_rel)] for rroot, sym, sub_rel, fw in quads if not fw]
        valid = [r for r in lsp_results if r is not None]
        if not valid and not fw_entries:
            continue
        all_refs = [ref for r in valid for ref in r]
        flags = set()
        for r in all_refs:
            lines = r["context"].split("\n")
            ref_i = next((i for i, l in enumerate(lines) if l.strip().startswith(">")), len(lines) - 1)
            for l in reversed(lines[:ref_i + 1]):
                mm = re.search(r"\bif\b.*?\b(use_[a-z_]+|[A-Z_]+_TARGET)\b", l)
                if mm:
                    flags.add(mm.group(1)); break
        callers = [r["caller"] for r in all_refs] + fw_entries
        facts[eid] = {
            "resolves": bool(all_refs or fw_entries),
            "callers": callers,
            "guard_hints": sorted(flags),
        }
    return facts


GROUNDING_SCHEMA = 2   # 1 = bare {edge_id: facts}; 2 = {"_meta": {...}, "facts": {...}}


def write_grounding(path, facts, project, ok=True, note=None):
    """Write the grounding file in schema 2.

    The `_meta.ok` flag is the load-bearing part: schema 1 was a bare fact map, in which "the
    oracle ran and found nothing" and "the oracle never ran" serialize to the same empty object.
    A consumer enforcing a grounding gate cannot tell those apart, so it cannot enforce anything.
    """
    doc = {"_meta": {"schema": GROUNDING_SCHEMA, "oracle": "serena", "project": str(project),
                     "ok": bool(ok), "edges_grounded": len(facts),
                     "at": freshness.now_iso(), "note": note},
           "facts": facts}
    Path(path).write_text(json.dumps(doc, indent=2))
    return doc


def read_grounding(path):
    """Load a grounding file of either schema → (facts, meta). meta is None for schema 1."""
    doc = json.loads(Path(path).read_text())
    if isinstance(doc, dict) and "facts" in doc and "_meta" in doc:
        return doc["facts"], doc["_meta"]
    return doc, None


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--project", required=True)
    ap.add_argument("--edges", required=True, help="candidates.json from derive.py")
    ap.add_argument("--out", default="grounding.json")
    a = ap.parse_args()
    edges = json.loads(Path(a.edges).read_text()).get("logical_edges", [])
    try:
        facts = ground_edges(a.project, edges)
    except OracleUnavailable as e:
        # Exit non-zero AND record the failure, so a pipeline that ignores exit codes still cannot
        # read this file as a successful grounding pass.
        write_grounding(a.out, {}, a.project, ok=False, note=str(e))
        print(f"grounding FAILED (oracle unavailable): {e}", file=sys.stderr)
        sys.exit(2)
    write_grounding(a.out, facts, a.project, ok=True)
    print(f"grounded {len(facts)} edges; wrote {a.out}", file=sys.stderr)
