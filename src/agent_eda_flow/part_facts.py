"""Local hardware requirements ledger, selection session, reusable part facts & datasheet slicer.

Author: Jeason Liu · GitHub: @linxi27667
Zero external runtime dependencies. Persists human-readable JSON files strictly inside `run_dir`
(and reusable part facts under `~/.agent-eda/part_facts/`).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .studio_meta import AUTHOR_NAME

DEFAULT_PART_FACTS_DIR = Path.home() / ".agent-eda" / "part_facts"


def _utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}")
    tmp.write_bytes(raw)
    os.replace(tmp, path)
    return hashlib.sha256(raw).hexdigest()[:16]


def _slugify(text: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", (text or "").strip())
    return cleaned.strip("._-").lower() or "part_fact"


class RequirementsLedger:
    """Revisioned project requirements ledger separating confirmed facts from AI assumptions."""

    SCHEMA = "agent-eda-flow/requirements-ledger/v1"

    def __init__(self, run_dir: Path) -> None:
        self.path = Path(run_dir) / "requirements_ledger.json"

    def load(self) -> dict[str, Any]:
        if not self.path.is_file():
            return {
                "schema": self.SCHEMA,
                "rev": 0,
                "updated_at": _utc_now(),
                "target_summary": "",
                "constraints": [],
                "prohibitions": [],
                "confirmed_items": [],
                "assumed_items": [],
                "open_questions": [],
            }
        return json.loads(self.path.read_text(encoding="utf-8"))

    def update(
        self,
        *,
        target_summary: str | None = None,
        constraints: list[dict[str, Any] | str] | None = None,
        prohibitions: list[str] | None = None,
        confirmed_items: list[str] | None = None,
        assumed_items: list[str] | None = None,
        open_questions: list[str] | None = None,
        merge: bool = True,
    ) -> dict[str, Any]:
        cur = self.load()
        if target_summary is not None:
            cur["target_summary"] = str(target_summary).strip()
        if constraints is not None:
            cur["constraints"] = list(constraints) if not merge else _merge_unique(cur["constraints"], constraints)
        if prohibitions is not None:
            cur["prohibitions"] = list(prohibitions) if not merge else _merge_unique(cur["prohibitions"], prohibitions)
        if confirmed_items is not None:
            cur["confirmed_items"] = list(confirmed_items) if not merge else _merge_unique(cur["confirmed_items"], confirmed_items)
        if assumed_items is not None:
            cur["assumed_items"] = list(assumed_items) if not merge else _merge_unique(cur["assumed_items"], assumed_items)
        # Always drop assumed items once promoted into confirmed_items
        confirmed_set = {str(x) for x in cur["confirmed_items"]}
        cur["assumed_items"] = [x for x in cur["assumed_items"] if str(x) not in confirmed_set]
        if open_questions is not None:
            cur["open_questions"] = list(open_questions)
        cur["rev"] = int(cur.get("rev") or 0) + 1
        cur["updated_at"] = _utc_now()
        _atomic_write_json(self.path, cur)
        return cur


class SelectionSession:
    """Tracks selected parts, pinout/connector checks, and rejected alternatives with reasons."""

    SCHEMA = "agent-eda-flow/selection-session/v1"

    def __init__(self, run_dir: Path) -> None:
        self.path = Path(run_dir) / "selection_session.json"

    def load(self) -> dict[str, Any]:
        if not self.path.is_file():
            return {
                "schema": self.SCHEMA,
                "rev": 0,
                "updated_at": _utc_now(),
                "decisions": [],
                "rejected_alternatives": [],
            }
        return json.loads(self.path.read_text(encoding="utf-8"))

    def update(
        self,
        *,
        decisions: list[dict[str, Any]] | None = None,
        rejected_alternatives: list[dict[str, Any]] | None = None,
        merge: bool = True,
    ) -> dict[str, Any]:
        cur = self.load()
        if decisions is not None:
            if not merge:
                cur["decisions"] = list(decisions)
            else:
                by_mod = {str(d.get("module") or d.get("mpn") or i): d for i, d in enumerate(cur["decisions"])}
                for d in decisions:
                    key = str(d.get("module") or d.get("mpn") or "")
                    if key:
                        by_mod[key] = dict(d)
                cur["decisions"] = list(by_mod.values())
        if rejected_alternatives is not None:
            if not merge:
                cur["rejected_alternatives"] = list(rejected_alternatives)
            else:
                by_mpn = {
                    f"{str(r.get('module') or '')}::{str(r.get('mpn') or '')}": r
                    for r in cur["rejected_alternatives"]
                }
                for r in rejected_alternatives:
                    key = f"{str(r.get('module') or '')}::{str(r.get('mpn') or '')}"
                    by_mpn[key] = dict(r)
                cur["rejected_alternatives"] = list(by_mpn.values())
        cur["rev"] = int(cur.get("rev") or 0) + 1
        cur["updated_at"] = _utc_now()
        _atomic_write_json(self.path, cur)
        return cur


def _merge_unique(existing: list[Any], incoming: list[Any]) -> list[Any]:
    seen = {json.dumps(x, ensure_ascii=False, sort_keys=True) for x in existing}
    out = list(existing)
    for item in incoming:
        sig = json.dumps(item, ensure_ascii=False, sort_keys=True)
        if sig not in seen:
            seen.add(sig)
            out.append(item)
    return out


class PartFactsStore:
    """Reusable cross-project verified part facts repository (JSON files on local disk)."""

    SCHEMA = "agent-eda-flow/part-fact/v1"

    def __init__(self, store_dir: Path | None = None) -> None:
        self.store_dir = Path(store_dir) if store_dir else DEFAULT_PART_FACTS_DIR

    def save_fact(self, record: dict[str, Any]) -> dict[str, Any]:
        mpn = str(record.get("mpn") or "").strip()
        lcsc = str(record.get("lcsc") or "").strip().upper()
        if not mpn and not lcsc:
            raise ValueError("Part fact requires at least 'mpn' or 'lcsc'")
        slug = _slugify(mpn or lcsc)
        doc = {
            "schema": self.SCHEMA,
            "mpn": mpn,
            "lcsc": lcsc,
            "category": str(record.get("category") or "general").strip(),
            "voltage_limits": str(record.get("voltage_limits") or "").strip(),
            "pinout_notes": str(record.get("pinout_notes") or "").strip(),
            "capacitance_or_dielectric_notes": str(
                record.get("capacitance_or_dielectric_notes") or ""
            ).strip(),
            "footprint_pitfalls": str(record.get("footprint_pitfalls") or "").strip(),
            "source_ref": str(record.get("source_ref") or "").strip(),
            "verified_at": _utc_now(),
            "author": str(record.get("author") or AUTHOR_NAME).strip(),
        }
        out_path = self.store_dir / f"{slug}.json"
        _atomic_write_json(out_path, doc)
        return {"ok": True, "path": str(out_path), "fact": doc}

    def list_facts(self, limit: int = 100) -> list[dict[str, Any]]:
        if not self.store_dir.is_dir():
            return []
        facts: list[dict[str, Any]] = []
        for fp in sorted(self.store_dir.glob("*.json")):
            try:
                data = json.loads(fp.read_text(encoding="utf-8"))
            except Exception:
                continue
            if isinstance(data, dict):
                facts.append(data)
            if len(facts) >= limit:
                break
        return facts

    def query_facts(self, query: str, limit: int = 10) -> list[dict[str, Any]]:
        q = (query or "").strip().lower()
        all_facts = self.list_facts(limit=500)
        if not q:
            return all_facts[:limit]
        tokens = [t for t in re.split(r"\s+", q) if t]
        scored: list[tuple[int, dict[str, Any]]] = []
        for fact in all_facts:
            hay = " ".join(
                str(fact.get(k) or "")
                for k in (
                    "mpn",
                    "lcsc",
                    "category",
                    "voltage_limits",
                    "pinout_notes",
                    "capacitance_or_dielectric_notes",
                    "footprint_pitfalls",
                    "source_ref",
                )
            ).lower()
            score = sum(3 if t in str(fact.get("mpn") or "").lower() or t in str(fact.get("lcsc") or "").lower() else (1 if t in hay else 0) for t in tokens)
            if score > 0:
                scored.append((score, fact))
        scored.sort(key=lambda pair: pair[0], reverse=True)
        return [pair[1] for pair in scored[:limit]]


def slice_local_datasheet(
    doc_path: str | Path,
    keywords: list[str],
    *,
    max_pages: int = 4,
    max_chars: int = 4000,
) -> dict[str, Any]:
    """Extract only relevant pages/paragraphs from a local datasheet file to save LLM tokens.

    Honest 3-state semantics: if a `.pdf` is provided and no local extractor (`pypdf` / `pdftotext`)
    is installed, returns `verdict: "UNMEASURED"` instead of fabricating content or dumping raw bytes.
    """
    path = Path(doc_path)
    if not path.is_file():
        return {
            "verdict": "FAIL",
            "reason": "FILE_NOT_FOUND",
            "path": str(path),
            "matches": [],
        }
    kw_list = [k.strip() for k in keywords if k and k.strip()]
    kw_lower = [k.lower() for k in kw_list]
    file_sha = hashlib.sha256(path.read_bytes()).hexdigest()[:16]

    def _pick_pages(pages: list[tuple[int, str]]) -> dict[str, Any]:
        scored: list[tuple[int, int, str]] = []
        for page_no, txt in pages:
            low = txt.lower()
            hits = sum(low.count(kw) for kw in kw_lower) if kw_lower else 1
            if hits > 0:
                scored.append((hits, page_no, txt))
        scored.sort(key=lambda x: (-x[0], x[1]))
        selected = []
        used_chars = 0
        for hits, page_no, txt in scored[:max_pages]:
            snippet = _extract_snippet(txt, kw_lower, max(400, max_chars // max(1, max_pages)))
            if used_chars + len(snippet) > max_chars:
                snippet = snippet[: max(0, max_chars - used_chars)]
            if not snippet:
                continue
            used_chars += len(snippet)
            selected.append({"page": page_no, "hits": hits, "excerpt": snippet})
        return {
            "verdict": "PASS" if selected else "UNMEASURED",
            "reason": None if selected else "NO_KEYWORD_MATCH",
            "path": str(path),
            "sha256_prefix": file_sha,
            "keywords": kw_list,
            "total_pages_scanned": len(pages),
            "matches": selected,
        }

    suffix = path.suffix.lower()
    if suffix in {".txt", ".md", ".csv", ".json"}:
        text = path.read_text(encoding="utf-8", errors="replace")
        chunks = [c.strip() for c in re.split(r"\n{2,}", text) if c.strip()]
        return _pick_pages(list(enumerate(chunks, start=1)))

    if suffix == ".pdf":
        # Option 1: optional pypdf if installed in host environment
        try:
            import pypdf  # type: ignore[import-not-found]

            reader = pypdf.PdfReader(str(path))
            pages = [(i + 1, page.extract_text() or "") for i, page in enumerate(reader.pages)]
            return _pick_pages(pages)
        except Exception:
            pass

        # Option 2: host `pdftotext` CLI (Poppler)
        pdftotext_bin = shutil.which("pdftotext")
        if pdftotext_bin:
            try:
                proc = subprocess.run(
                    [pdftotext_bin, "-layout", str(path), "-"],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=30,
                    check=True,
                )
                raw_pages = proc.stdout.split("\x0c")
                pages = [(i + 1, p) for i, p in enumerate(raw_pages) if p.strip()]
                return _pick_pages(pages)
            except Exception:
                pass

        return {
            "verdict": "UNMEASURED",
            "reason": "PDF_EXTRACTOR_UNAVAILABLE",
            "path": str(path),
            "sha256_prefix": file_sha,
            "guidance": "未检测到可选 PDF 提取器（pypdf 或 pdftotext）。请将关键页导出为 .txt/.md 摘要后重读，或在本机安装 pypdf/poppler。",
            "matches": [],
        }

    return {
        "verdict": "UNMEASURED",
        "reason": f"UNSUPPORTED_EXTENSION:{suffix}",
        "path": str(path),
        "matches": [],
    }


def _extract_snippet(text: str, kw_lower: list[str], budget: int) -> str:
    compact = re.sub(r"\s+", " ", text).strip()
    if len(compact) <= budget or not kw_lower:
        return compact[:budget]
    low = compact.lower()
    pos = min((p for kw in kw_lower if (p := low.find(kw)) >= 0), default=0)
    start = max(0, pos - budget // 4)
    return compact[start : start + budget]
