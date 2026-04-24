"""
code_splitter.py
----------------
Uses Python's AST to break a source file into logical parts:
  - Module-level imports
  - Top-level assignments / constants
  - Function definitions (with decorators)
  - Class definitions (with their methods broken out too)
  - Free-standing code blocks (everything else at module level)

Each "part" is a dict:
  {
      "part_id"   : int,          # sequential index
      "kind"      : str,          # "import" | "assignment" | "function" | "class" | "other"
      "name"      : str | None,   # function/class name if applicable
      "start_line": int,
      "end_line"  : int,
      "source"    : str,          # raw source lines for this part
      "decorators": list[str],    # decorator names (for functions/classes)
      "children"  : list[dict],   # for classes: their methods as sub-parts
  }

Usage
-----
  python code_splitter.py <source_file.py> [--json <output.json>] [--show]

  from code_splitter import CodeSplitter
  parts = CodeSplitter("orderer.py").split()
"""

import ast
import json
import os
import sys
import argparse
from typing import List, Dict, Optional


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _src(lines: List[str], start: int, end: int) -> str:
    """Return joined source lines [start, end] (1-based, inclusive)."""
    return "".join(lines[start - 1 : end])


def _decorator_names(node) -> List[str]:
    names = []
    for d in getattr(node, "decorator_list", []):
        if isinstance(d, ast.Name):
            names.append(d.id)
        elif isinstance(d, ast.Attribute):
            names.append(f"{ast.unparse(d)}")
        elif isinstance(d, ast.Call):
            names.append(ast.unparse(d))
    return names


def _effective_start(node, lines: List[str]) -> int:
    """Walk back from node.lineno to include decorators."""
    if hasattr(node, "decorator_list") and node.decorator_list:
        return node.decorator_list[0].lineno
    return node.lineno


def _node_end(node) -> int:
    return getattr(node, "end_lineno", node.lineno)


# ---------------------------------------------------------------------------
# Main class
# ---------------------------------------------------------------------------

class CodeSplitter:
    """
    Splits a Python source file into logical parts using the built-in `ast`
    module.  Falls back to parso for files with syntax errors.
    """

    def __init__(self, file_path: str):
        if not os.path.exists(file_path):
            raise FileNotFoundError(f"File not found: {file_path}")
        self.file_path = file_path
        with open(file_path, "r", encoding="utf-8") as fh:
            self.source = fh.read()
        self.lines: List[str] = self.source.splitlines(keepends=True)
        self._tree: Optional[ast.Module] = None
        self._parse_errors: List[str] = []

    # ------------------------------------------------------------------
    # Parsing
    # ------------------------------------------------------------------

    def _parse(self) -> ast.Module:
        try:
            return ast.parse(self.source)
        except SyntaxError as e:
            self._parse_errors.append(str(e))
            # Try partial parse with ast.parse(mode='exec') on each stmt — best-effort
            # For now re-raise so caller can decide
            raise

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def split(self) -> List[Dict]:
        """
        Parse the file and return a list of part dicts sorted by start_line.
        """
        try:
            tree = self._parse()
        except SyntaxError as e:
            print(f"[WARNING] SyntaxError: {e}. Attempting line-by-line splitting.")
            return self._fallback_split()

        parts: List[Dict] = []
        part_id = 0

        for node in ast.iter_child_nodes(tree):
            part_id += 1
            kind, name, children = self._classify(node)

            start = _effective_start(node, self.lines)
            end   = _node_end(node)

            part = {
                "part_id"   : part_id,
                "kind"      : kind,
                "name"      : name,
                "start_line": start,
                "end_line"  : end,
                "source"    : _src(self.lines, start, end),
                "decorators": _decorator_names(node),
                "children"  : children,
            }
            parts.append(part)

        return parts

    def split_classes_deep(self) -> List[Dict]:
        """
        Like split(), but class methods are also promoted to top-level parts
        (with their parent_class noted).
        """
        parts = self.split()
        flat: List[Dict] = []
        for p in parts:
            if p["kind"] == "class":
                flat.append({**p, "children": []})   # class header without children
                for child in p["children"]:
                    flat.append({**child, "parent_class": p["name"]})
            else:
                flat.append(p)
        # Re-number
        for i, p in enumerate(flat, 1):
            p["part_id"] = i
        return flat

    # ------------------------------------------------------------------
    # Classification
    # ------------------------------------------------------------------

    def _classify(self, node) -> tuple:
        """Return (kind, name, children_list)."""
        children = []

        if isinstance(node, (ast.Import, ast.ImportFrom)):
            kind = "import"
            name = None

        elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            kind = "assignment"
            name = self._assignment_name(node)

        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            kind = "function"
            name = node.name
            children = self._extract_methods(node)   # nested funcs if any

        elif isinstance(node, ast.ClassDef):
            kind = "class"
            name = node.name
            children = self._extract_methods(node)

        else:
            kind = "other"
            name = None

        return kind, name, children

    def _assignment_name(self, node) -> Optional[str]:
        if isinstance(node, ast.Assign):
            targets = node.targets
            if targets and isinstance(targets[0], ast.Name):
                return targets[0].id
        elif isinstance(node, ast.AnnAssign):
            if isinstance(node.target, ast.Name):
                return node.target.id
        return None

    def _extract_methods(self, parent_node) -> List[Dict]:
        """Extract immediate child FunctionDefs (methods) from a class or function."""
        methods = []
        mid = 0
        for node in ast.iter_child_nodes(parent_node):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                mid += 1
                start = _effective_start(node, self.lines)
                end   = _node_end(node)
                methods.append({
                    "part_id"   : mid,
                    "kind"      : "method",
                    "name"      : node.name,
                    "start_line": start,
                    "end_line"  : end,
                    "source"    : _src(self.lines, start, end),
                    "decorators": _decorator_names(node),
                    "children"  : [],
                })
        return methods

    # ------------------------------------------------------------------
    # Fallback (syntax errors)
    # ------------------------------------------------------------------

    def _fallback_split(self) -> List[Dict]:
        """
        Very simple line-based heuristic when AST parse fails completely.
        Groups consecutive lines that belong to the same def/class block.
        """
        parts: List[Dict] = []
        part_id = 0
        i = 0
        lines = self.lines

        while i < len(lines):
            raw = lines[i]
            stripped = raw.strip()

            if stripped.startswith(("def ", "async def ", "class ")):
                indent = len(raw) - len(raw.lstrip())
                start = i + 1
                j = i + 1
                while j < len(lines):
                    next_raw = lines[j]
                    if next_raw.strip() == "":
                        j += 1
                        continue
                    next_indent = len(next_raw) - len(next_raw.lstrip())
                    if next_indent <= indent and next_raw.strip():
                        break
                    j += 1
                end = j  # exclusive
                part_id += 1
                kind = "function" if "def " in stripped else "class"
                name = stripped.split("(")[0].split()[-1] if "(" in stripped else stripped.split()[-1]
                parts.append({
                    "part_id"   : part_id,
                    "kind"      : kind,
                    "name"      : name,
                    "start_line": start,
                    "end_line"  : end,
                    "source"    : "".join(lines[i:end]),
                    "decorators": [],
                    "children"  : [],
                })
                i = end
            else:
                i += 1

        return parts


# ---------------------------------------------------------------------------
# Pretty printer
# ---------------------------------------------------------------------------

def print_parts(parts: List[Dict], show_source: bool = True):
    sep = "=" * 70
    for p in parts:
        print(sep)
        header = (
            f"[Part {p['part_id']}] {p['kind'].upper()}"
            + (f" — {p['name']}" if p['name'] else "")
            + f"  (lines {p['start_line']}–{p['end_line']})"
        )
        if p.get("decorators"):
            header += f"  @{', @'.join(p['decorators'])}"
        print(header)
        if p.get("parent_class"):
            print(f"  ↳ member of class: {p['parent_class']}")

        if p.get("children"):
            print(f"  Methods ({len(p['children'])}):", ", ".join(c['name'] for c in p['children']))

        if show_source:
            print()
            for line in p["source"].splitlines():
                print("  " + line)
        print()


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="Split a Python source file into logical AST-based parts."
    )
    parser.add_argument("file", help="Path to the Python source file")
    parser.add_argument("--json", metavar="OUTPUT", help="Save parts as JSON to this file")
    parser.add_argument("--show", action="store_true", help="Print parts with source to stdout")
    parser.add_argument(
        "--deep", action="store_true",
        help="Flatten class methods to top-level parts (split_classes_deep)"
    )
    parser.add_argument(
        "--no-source", action="store_true",
        help="Omit source field from JSON output (smaller file)"
    )
    args = parser.parse_args()

    splitter = CodeSplitter(args.file)

    if args.deep:
        parts = splitter.split_classes_deep()
    else:
        parts = splitter.split()

    if args.show or not args.json:
        print_parts(parts, show_source=not args.no_source)

    if args.json:
        out_parts = parts
        if args.no_source:
            out_parts = [{k: v for k, v in p.items() if k != "source"} for p in parts]
        os.makedirs(os.path.dirname(os.path.abspath(args.json)), exist_ok=True)
        with open(args.json, "w", encoding="utf-8") as fh:
            json.dump(out_parts, fh, indent=2)
        print(f"\nParts saved to: {args.json}")

    return parts


if __name__ == "__main__":
    main()