import ast
import os
import json
import re
import yaml
import fnmatch
from llama_handler import query_openrouter
import subprocess


class PatchPlusAgent:
    def __init__(self, root_path=".", config_file="patchplus_config.yaml"):
        self.root_path = os.path.abspath(root_path)
        self.config = self.load_config(config_file)
        self.entrypoints = self.config.get("entrypoints", [])
        if not self.entrypoints:
            raise ValueError("No entrypoints defined in patchplus_config.yaml")
        
        self.exclude_dirs = self.config.get("exclude_dirs", ["__pycache__", ".git", "venv", "tests", "migrations"])
        self.exclude_files = self.config.get("exclude_files", ["test_*.py", "*_test.py"])
        
        self.tree = {"name": "Project Root", "path": self.root_path, "children": []}
        self.file_contents = {}
        self.visited = set()
        self.node_map = {}
        self.categorized_imports = None

        # Real project root (directory containing the entrypoint(s))
        # Used for absolute imports like "classes.Font", "entities.Mario", etc.
        self.project_root = self.root_path  # Will be overridden in build_tree

    def load_config(self, config_file):
        if not os.path.exists(config_file):
            raise FileNotFoundError(f"Config file not found: {config_file}")
        with open(config_file, "r", encoding="utf-8") as f:
            config = yaml.safe_load(f) or {}
        print(f"Patch-Plus: Config loaded from {config_file}")
        return config

    def is_excluded(self, path):
        rel = os.path.relpath(path, self.root_path)
        parts = rel.split(os.sep)
        if any(ex in parts for ex in self.exclude_dirs):
            return True
        filename = os.path.basename(path)
        if any(fnmatch.fnmatch(filename, pattern) for pattern in self.exclude_files):
            return True
        return False

    def find_entrypoint_files(self):
        found = []
        for entry in self.entrypoints:
            full_path = os.path.join(self.root_path, entry)
            if os.path.exists(full_path):
                found.append(full_path)
                print(f"✓ Found entrypoint: {entry}")
            else:
                print(f"✗ Entrypoint not found: {entry}")
        if not found:
            raise FileNotFoundError("None of the specified entrypoints exist.")
        return found

    def extract_imports(self, file_path):
        try:
            with open(file_path, "r", encoding="utf-8") as f:
                content = f.read()
            tree = ast.parse(content)
        except (OSError, SyntaxError, UnicodeDecodeError):
            print(f"Warning: Could not parse {file_path}")
            return []
        
        imports = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imports.append((alias.name, 0))
            elif isinstance(node, ast.ImportFrom):
                module = node.module or ""
                imports.append((module, node.level))
        return imports

    def resolve_import_relative(self, imp_info, current_file_dir):
        """Resolve import to a real file path.
        - level == 0 (absolute imports) → start from project_root
        - level > 0 (relative imports) → start from current_file_dir
        """
        imp_name, level = imp_info
        if level == 0:
            base_dir = self.project_root
        else:
            base_dir = current_file_dir
            for _ in range(level - 1):
                base_dir = os.path.dirname(base_dir)
                if base_dir == os.path.dirname(base_dir):
                    return None

        parts = imp_name.split('.') if imp_name else []
        current = base_dir

        for i, part in enumerate(parts):
            # Try as a .py file
            candidate_file = os.path.join(current, part + ".py")
            if os.path.exists(candidate_file) and not self.is_excluded(candidate_file):
                if i == len(parts) - 1:
                    return candidate_file
                # FIX: was os.path.dirname(candidate_file) which stayed in the
                # same directory; must descend INTO the subdirectory named `part`.
                current = os.path.join(current, part)
                continue

            # Try as a package (directory with __init__.py)
            candidate_package = os.path.join(current, part)
            candidate_init = os.path.join(candidate_package, "__init__.py")
            if os.path.exists(candidate_init) and not self.is_excluded(candidate_init):
                current = candidate_package
                if i == len(parts) - 1:
                    return candidate_init
                continue

            return None  # No match

        # Handle "from . import ..." style (no parts)
        if not parts:
            candidate_init = os.path.join(base_dir, "__init__.py")
            if os.path.exists(candidate_init) and not self.is_excluded(candidate_init):
                return candidate_init
        return None

    def build_tree(self):
        entry_files = self.find_entrypoint_files()

        # Compute the real project root from the entrypoint(s)
        if entry_files:
            entry_dirs = [os.path.dirname(f) for f in entry_files]
            self.project_root = os.path.commonpath(entry_dirs)
            print(f"Patch-Plus: Project root for import resolution set to: {self.project_root}")

        for entry in entry_files:
            rel_path = os.path.relpath(entry, self.root_path)
            entry_node = {
                "name": os.path.basename(entry),
                "path": rel_path,
                "type": "file",
                "imports": [],
                "children": []
            }
            self.tree["children"].append(entry_node)
            self.node_map[rel_path] = entry_node
            self._process_file(entry, entry_node)

        with open("patchplus_tree.json", "w", encoding="utf-8") as f:
            json.dump(self.tree, f, indent=2)

        total_files = len(self.file_contents)
        print(f"\nPatch-Plus: Hierarchical tree built!")
        print(f"Total files mapped: {total_files}")
        print("Tree saved to patchplus_tree.json")

    def _process_file(self, file_path, current_node):
        if file_path in self.visited:
            return
        self.visited.add(file_path)

        rel_path = os.path.relpath(file_path, self.root_path)
        print(f"Mapping → {rel_path}")

        with open(file_path, "r", encoding="utf-8") as f:
            content = f.read()
        self.file_contents[rel_path] = content

        current_node["imports"] = self.extract_imports(file_path)

        current_dir = os.path.dirname(file_path)
        for imp in current_node["imports"]:
            target_path = self.resolve_import_relative(imp, current_dir)
            if target_path:
                target_rel = os.path.relpath(target_path, self.root_path)
                if target_rel not in self.node_map:
                    target_node = {
                        "name": os.path.basename(target_path),
                        "path": target_rel,
                        "type": "file",
                        "imports": [],
                        "children": []
                    }
                    self.node_map[target_rel] = target_node
                else:
                    target_node = self.node_map[target_rel]

                if target_node not in current_node["children"]:
                    current_node["children"].append(target_node)

                self._process_file(target_path, target_node)

    def categorize_imports_with_llama(self):
        all_imports = set()
        for content in self.file_contents.values():
            try:
                tree = ast.parse(content)
                for node in ast.walk(tree):
                    if isinstance(node, ast.Import):
                        for alias in node.names:
                            all_imports.add(alias.name.split('.')[0])
                    elif isinstance(node, ast.ImportFrom):
                        if node.module:
                            all_imports.add(node.module.split('.')[0])
            except Exception:
                continue

        if not all_imports:
            print("No imports found.")
            self.categorized_imports = {"project_internal": [], "public": []}
            return

        prompt = f"""
You are a Python expert. Categorize each imported module into exactly one category:

- 'project_internal': Custom code in this project (e.g., sqli, dao, utils, views, routes)
- 'public_stdlib': Built-in Python standard library (e.g., os, sys, json, logging, ast)
- 'public_thirdparty': External pip packages (e.g., aiohttp, jinja2, yaml, requests, trafaret, aiopg)

Modules: {', '.join(sorted(all_imports))}

Respond with ONLY the JSON object. No extra text.

{{
  "categorization": {{
    "module_name": "category"
  }}
}}
"""

        print("Querying Llama for import categorization...")
        try:
            response = query_openrouter(prompt, temperature=0.0)
        except Exception as e:
            print(f"LLM query failed: {e}")
            self.categorized_imports = {"project_internal": [], "public": []}
            return

        try:
            match = re.search(r'\{.*\}', response, re.DOTALL)
            if not match:
                raise ValueError("No JSON found")
            json_str = match.group(0)
            data = json.loads(json_str)
            categorization = data.get("categorization", {})
        except Exception as e:
            print(f"LLM parsing failed: {e}")
            print("Raw response:", response)
            categorization = {m: "unknown" for m in all_imports}

        result = {
            "total_unique_imports": len(all_imports),
            "categorization": categorization,
            "project_internal": [m for m, c in categorization.items() if c == "project_internal"],
            "public": [m for m, c in categorization.items() if c != "project_internal"]
        }
        self.categorized_imports = result

        with open("patchplus_categorized_imports.json", "w") as f:
            json.dump(result, f, indent=2)

        print("\nCategorization complete!")
        print(f"Project internal modules: {len(result['project_internal'])}")
        print(f"Public/external modules: {len(result['public'])}")

    def collect_file_paths(self):
        paths = set()
        def traverse(node):
            if "type" in node and node["type"] == "file":
                paths.add(node["path"])
            for child in node.get("children", []):
                traverse(child)
        traverse(self.tree)
        return sorted(paths)


if __name__ == "__main__":
    agent = PatchPlusAgent(".", "patchplus_config.yaml")
    agent.build_tree()
    agent.categorize_imports_with_llama()

    # Hand off to error.py — broker's job is done (architect only)
    file_rel_paths = agent.collect_file_paths()
    print("\nChecklist of files from tree:")
    for idx, rel_path in enumerate(file_rel_paths, 1):
        print(f"{idx}. {rel_path}")
    
    print("\nHanding off to error.py for runtime execution, auditing, and fixing...")
    for rel_path in file_rel_paths:
        full_path = os.path.join(agent.root_path, rel_path)
        if not os.path.exists(full_path):
            print(f"Warning: File not found: {full_path}. Skipping.")
            continue
        
        print(f"\n→ Processing {rel_path} with error.py")
        try:
            # Pass agent.root_path as a second positional arg so error.py uses it
            # as cwd when running the file — this makes package-level imports like
            # `from classes.Maths import Vec2D` resolve correctly.
            subprocess.run(
                ["python", "error.py", full_path, agent.root_path],
                check=False,
                cwd=os.path.dirname(os.path.abspath(__file__))  # error.py's own dir
            )
        except Exception as e:
            print(f"Failed to run error.py on {full_path}: {e}")
    
    print("\nAll files handed off. Broker complete.")