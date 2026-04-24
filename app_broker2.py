import ast
import os
import json
import re
import yaml
import fnmatch  # Added for proper glob matching
from llama_handler import query_openrouter
import subprocess  # Added for running error.py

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
        self.categorized_imports = None  # To store results from categorization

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
                    imports.append((alias.name, 0))  # (name, level)
            elif isinstance(node, ast.ImportFrom):
                module = node.module or ""
                imports.append((module, node.level))
        return imports

    def resolve_import_relative(self, imp_info, current_file_dir):
        imp_name, level = imp_info
        if level == 0:
            base_dir = self.root_path  # Absolute imports search from root
        else:
            base_dir = current_file_dir
            for _ in range(level - 1):
                base_dir = os.path.dirname(base_dir)
                if base_dir == os.path.dirname(base_dir):  # Reached system root
                    return None
        
        parts = imp_name.split('.') if imp_name else []
        current = base_dir
        for i, part in enumerate(parts):
            candidate_file = os.path.join(current, part + ".py")
            if os.path.exists(candidate_file) and not self.is_excluded(candidate_file):
                if i == len(parts) - 1:
                    return candidate_file
                current = os.path.dirname(candidate_file)  # Wait, dirname? No, for modules, stay in dir
                continue
            
            candidate_package = os.path.join(current, part)
            candidate_init = os.path.join(candidate_package, "__init__.py")
            if os.path.exists(candidate_init) and not self.is_excluded(candidate_init):
                current = candidate_package
                if i == len(parts) - 1:
                    return candidate_init
                continue
            
            return None  # No match
        
        # If no parts (e.g., from . import dir), check for __init__.py in base_dir
        if not parts:
            candidate_init = os.path.join(base_dir, "__init__.py")
            if os.path.exists(candidate_init) and not self.is_excluded(candidate_init):
                return candidate_init
        return None

    def build_tree(self):
        entry_files = self.find_entrypoint_files()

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
            # More robust: find the largest JSON block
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

    def analyze_internal_code_with_llama(self):
        if self.categorized_imports is None:
            self.categorize_imports_with_llama()  # Run if not done
        
        # Select internal files dynamically based on categorization
        internal_modules = self.categorized_imports.get("project_internal", [])
        internal_files = []
        for rel_path, content in self.file_contents.items():
            # Check if path or imports suggest internal
            if any(mod in rel_path.lower() for mod in internal_modules) or len(internal_modules) == 0:  # Fallback to all if none categorized
                internal_files.append({"path": rel_path, "content": content})

        if not internal_files:
            print("No internal project files found to analyze.")
            return

        print(f"\nAnalyzing {len(internal_files)} internal project files with Llama (one by one)...")

        results = []
        for file in internal_files:  # Process one by one
            path = file["path"]
            full_content = file["content"]
            chunks = self._split_content_for_analysis(full_content)  # Handle large files

            file_issues = []
            for idx, chunk in enumerate(chunks):
                print(f"Analyzing {path} (chunk {idx+1}/{len(chunks)})...")
                
                prompt = f"""
You are a senior Python security auditor for web applications.
Analyze this code for security vulnerabilities, bad practices, and logic bugs.

File: {path} (chunk {idx+1})
Code:
{chunk}

Focus on SQL injection, XSS, CSRF, session issues, weak crypto, hardcoded secrets.

Respond ONLY in JSON:
{{
  "file": "{path}",
  "issues": [
    {{
      "type": "vulnerability|bad_practice|logic_bug",
      "severity": "high|medium|low",
      "description": "clear explanation",
      "line_range": "lines X-Y",
      "suggestion": "how to fix"
    }}
  ],
  "summary": "one-sentence summary"
}}
"""

                try:
                    response = query_openrouter(prompt, temperature=0.2)
                except Exception as e:
                    print(f"LLM query failed for {path}: {e}")
                    continue

                try:
                    match = re.search(r'\{.*\}', response, re.DOTALL)
                    if not match:
                        raise ValueError("No JSON found")
                    analysis = json.loads(match.group(0))
                    file_issues.extend(analysis.get("issues", []))
                except Exception as e:
                    print(f"Analysis parsing failed for {path}: {e}")
                    analysis = {"file": path, "issues": [], "summary": "Parsing failed"}

            # Combine chunks' issues
            combined_analysis = {
                "file": path,
                "issues": file_issues,
                "summary": "Combined analysis from chunks." if chunks else analysis.get("summary", "")
            }
            results.append(combined_analysis)
            
            # Optional: Here you could integrate a "broker" (e.g., queue the next file via RabbitMQ or a simple list) for distributed processing
            # Example: import queue; q.put(next_file)  # If you want to "send" to another "error file" process

        with open("patchplus_vuln_analysis.json", "w", encoding="utf-8") as f:
            json.dump(results, f, indent=2)

        high = sum(1 for r in results for i in r.get("issues", []) if i.get("severity") == "high")
        print(f"\nAnalysis complete! Found {high} high-severity issues across {len(internal_files)} files.")
        print("Full report saved to patchplus_vuln_analysis.json")

    def _split_content_for_analysis(self, content, max_length=15000):
        if len(content) <= max_length:
            return [content]
        
        try:
            tree = ast.parse(content)
            chunks = []
            current_chunk = []
            current_length = 0
            lines = content.splitlines()
            
            for node in ast.iter_child_nodes(tree):
                start = node.lineno - 1
                end = node.end_lineno
                chunk_lines = '\n'.join(lines[start:end])
                if current_length + len(chunk_lines) > max_length:
                    if current_chunk:
                        chunks.append('\n'.join(current_chunk))
                    current_chunk = [chunk_lines]
                    current_length = len(chunk_lines)
                else:
                    current_chunk.append(chunk_lines)
                    current_length += len(chunk_lines)
            
            if current_chunk:
                chunks.append('\n'.join(current_chunk))
            return chunks
        except Exception:
            # Fallback to simple split
            return [content[i:i+max_length] for i in range(0, len(content), max_length)]

    # New method to collect file paths from tree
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
    agent.analyze_internal_code_with_llama()
    
    # Create checklist
    file_rel_paths = agent.collect_file_paths()
    print("\nChecklist of files from tree:")
    for idx, rel_path in enumerate(file_rel_paths, 1):
        print(f"{idx}. {rel_path}")
    
    # Process each file with error.py
    for rel_path in file_rel_paths:
        full_path = os.path.join(agent.root_path, rel_path)
        if not os.path.exists(full_path):
            print(f"Warning: File not found: {full_path}. Skipping.")
            continue
        
        print(f"\nProcessing {rel_path} with error.py...")
        try:
            result = subprocess.run(["python", "error.py", full_path], capture_output=True, text=True)
            print("error.py output:")
            print(result.stdout)
            if result.stderr:
                print("Errors:")
                print(result.stderr)
            
            # Check for fixed file
            basename = os.path.basename(full_path)
            fixed_file = os.path.join(os.path.dirname(full_path), f"fixed_{basename}")
            if os.path.exists(fixed_file):
                print(f"Fixed file created: {fixed_file}")
        except Exception as e:
            print(f"Failed to run error.py on {full_path}: {e}")
    
    print("\nAll files processed.")