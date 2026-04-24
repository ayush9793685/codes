import os
import sys
import re
import json
import traceback
import ast
import copy
import textwrap  
import parso  
import subprocess
from io import StringIO
from contextlib import redirect_stdout
from difflib import SequenceMatcher
from enum import Enum
from typing import Optional, Tuple, Dict, List, Any

# FIX 1: Removed duplicate top-level import of ASTGenerator/LogicChecker.
# They are imported once inside the try/except block below, which is the
# correct pattern (sets PYTHON_SPECIFIC and handles ImportError gracefully).
from model_handler import query_all_models
from code_splitter import CodeSplitter

# FIX 2: Generator is only instantiated after the conditional import succeeds.
# Moved instantiation inside the try block so it is never created when the
# import fails (which would have caused a NameError at module load time).
try:
    from AST_TREE import ASTGenerator
    from logic_checker import LogicChecker
    generator = ASTGenerator()
    PYTHON_SPECIFIC = True
except ImportError:
    generator = None
    PYTHON_SPECIFIC = False
    print("Warning: Python-specific modules not available; Python fixes limited.")

# No initial config; all handled on-the-fly in query_all_models
print("Models will be queried on-demand; config errors caught per-model.")

# Import test_run.py for testing run_code
try:
    from test_run import run_tests
    TEST_AVAILABLE = True
except ImportError:
    TEST_AVAILABLE = False
    print("Warning: test_run.py not found; skipping tests if requested.")

# FIX 3: Removed the second duplicate `from model_handler import query_all_models`
# that appeared at line 42 of the original — it was redundant and could mask
# import errors on the first occurrence.


class Language(Enum):
    PYTHON = "python"
    C = "c"
    CPP = "cpp"
    JAVA = "java"


def detect_language(file_path: str):
    """Detect language from file extension."""
    ext = os.path.splitext(file_path)[1].lower()
    if ext == ".py":
        return Language.PYTHON
    elif ext == ".c":
        return Language.C
    elif ext in {".cpp", ".cxx", ".cc"}:
        return Language.CPP
    elif ext == ".java":
        return Language.JAVA
    else:
        raise ValueError(f"Unsupported file extension: {ext}")


def filter_non_stdlib_imports(full_code: str) -> str:
    """Preprocess code to REMOVE non-stdlib import statements ONLY.
    
    Used exclusively in the LLM prompt so the model focuses on logic/structure
    without seeing or trying to "fix" third-party imports (pygame, etc.).
    
    The actual execution test (subprocess) ALWAYS uses the FULL original code.
    """
    try:
        import sys
        stdlib_modules = set(sys.stdlib_module_names)
    except AttributeError:
        stdlib_modules = set()
        print("Warning: sys.stdlib_module_names not available; keeping all imports in prompt.")

    lines = full_code.splitlines()
    filtered_lines = []
    in_multiline = False
    current_import_modules = []

    for line in lines:
        stripped = line.strip()
        
        if in_multiline:
            current_import_modules.extend([m.strip() for m in stripped.split(',') if m.strip()])
            if ')' in stripped:
                in_multiline = False
                current_import_modules = []
                continue
            continue
        
        if stripped.startswith('import ') or stripped.startswith('from '):
            if stripped.startswith('import '):
                modules = [m.strip().split('.')[0] for m in stripped[7:].split(',')]
            else:
                parts = stripped.split(' import ')
                modules = [parts[0][5:].strip().split('.')[0]] if len(parts) == 2 else []
            
            if '(' in stripped and ')' not in stripped:
                in_multiline = True
                current_import_modules = modules
                continue
            
            if all(m in stdlib_modules for m in modules):
                filtered_lines.append(line)
            else:
                # Keep as a comment so the LLM knows what types/names are available
                # (e.g. Vec2D, pygame) without being asked to "fix" the import path.
                filtered_lines.append("# (external import) " + line.strip())
            continue
        
        filtered_lines.append(line)
    
    return '\n'.join(filtered_lines)




def resolve_import_from_tree(import_name: str, tree_json_path: str = "patchplus_tree.json") -> Optional[str]:
    """
    Cross-check an unresolved import against the patchplus_tree.json.
    Returns the real absolute path of the file if found, else None.
    """
    if not os.path.exists(tree_json_path):
        return None
    try:
        with open(tree_json_path, "r", encoding="utf-8") as f:
            tree = json.load(f)
    except Exception:
        return None

    parts = import_name.strip().split(".")
    target_file = parts[-1] + ".py"
    folder_hint = parts[-2].lower() if len(parts) >= 2 else ""

    def search(node):
        path = node.get("path", "")
        name = node.get("name", "")
        if name == target_file:
            if not folder_hint or folder_hint in path.lower().replace("\\", "/"):
                return path
        for child in node.get("children", []):
            result = search(child)
            if result:
                return result
        return None

    return search(tree)


def inject_syspath_and_retry(file_path: str, project_root: str, tree_json_path: str = "patchplus_tree.json") -> Tuple[bool, str, Optional[int]]:
    """
    If a file fails due to ImportError/ModuleNotFoundError:
    1. Inject sys.path fix and retry.
    2. If still failing, parse which module failed and cross-check
       patchplus_tree.json to find its real path — then inject that
       specific path and retry once more.
    """
    syspath_block = (
        "import sys as _sys, os as _os\n"
        "_sys.path.insert(0, _os.path.abspath(_os.path.join(_os.path.dirname(__file__), '..')))\n"
        "del _sys, _os\n"
    )

    with open(file_path, 'r', encoding='utf-8') as f:
        original = f.read()

    def run_patched(content: str) -> Tuple[bool, str]:
        with open(file_path, 'w', encoding='utf-8') as f:
            f.write(content)
        run_cwd = project_root if project_root and os.path.isdir(project_root) else os.path.dirname(os.path.abspath(file_path))
        result = subprocess.run(
            ["python", os.path.abspath(file_path)],
            capture_output=True, text=True, cwd=run_cwd
        )
        return result.returncode == 0, result.stderr

    try:
        print("  [sys.path fix] Injecting parent-dir path patch — retrying...")
        ok, err = run_patched(syspath_block + original)
        if ok:
            print("  [sys.path fix] Retry succeeded — import error was a path issue.")
            return True, "", None

        failed_module_match = re.search(r"No module named '([^']+)'", err)
        if failed_module_match and os.path.exists(tree_json_path):
            failed_module = failed_module_match.group(1)
            print(f"  [tree fallback] Module '{failed_module}' not found — checking patchplus_tree.json...")
            real_path = resolve_import_from_tree(failed_module, tree_json_path)

            if real_path:
                real_abs = os.path.normpath(
                    os.path.join(os.path.dirname(os.path.abspath(tree_json_path)), real_path)
                )
                real_dir = os.path.dirname(real_abs)
                print(f"  [tree fallback] Found at: {real_abs}")

                tree_syspath_block = (
                    "import sys as _sys\n"
                    f"_sys.path.insert(0, r'{real_dir}')\n"
                    f"_sys.path.insert(0, r'{project_root}')\n"
                    "del _sys\n"
                )
                ok2, err2 = run_patched(tree_syspath_block + original)
                if ok2:
                    print("  [tree fallback] Retry succeeded using tree-resolved path.")
                    return True, "", None
                else:
                    print("  [tree fallback] Still failing — real logic error exists.")
                    return False, err2, None
            else:
                print(f"  [tree fallback] '{failed_module}' not found in tree either — real error.")

        return False, err, None

    finally:
        with open(file_path, 'w', encoding='utf-8') as f:
            f.write(original)


def run_code(file_path: str, lang: Language = Language.PYTHON, project_root: str = None) -> Tuple[bool, str, Optional[int]]:
    """Run the code file for the given language and capture output/error with line info.

    project_root: the top-level directory that contains the package folders
    (e.g. the folder that has classes/, entities/, etc.).  When supplied, it is
    used as cwd so that absolute package imports like `from classes.Maths import
    Vec2D` resolve correctly.  Falls back to the file's own directory when not
    supplied (preserves behaviour for C/C++/Java and standalone scripts).
    """
    if not os.path.isfile(file_path):
        return False, f"File not found: {file_path}", None

    if lang == Language.PYTHON:
        try:
            abs_path = os.path.abspath(file_path)
            # Use project_root as cwd when available so package imports resolve.
            # Running from inside classes/ would make `from classes.X import Y`
            # fail with ModuleNotFoundError because Python looks for classes/
            # relative to cwd — which is already inside classes/.
            run_cwd = project_root if project_root and os.path.isdir(project_root) else os.path.dirname(abs_path)
            result = subprocess.run(
                ["python", abs_path],
                capture_output=True,
                text=True,
                cwd=run_cwd
            )
            
            if result.returncode == 0:
                print("Code ran successfully. No errors.")
                if result.stdout.strip():
                    print("Output:", result.stdout)
                return True, "", None
            else:
                error_output = result.stderr

                # Auto-retry with sys.path fix if it's an import error.
                is_import_error = any(
                    e in error_output for e in ("ImportError", "ModuleNotFoundError")
                )
                if is_import_error and project_root:
                    print("  [sys.path fix] Import error detected — attempting path fix...")
                    retry_ok, retry_err, _ = inject_syspath_and_retry(file_path, project_root)
                    if retry_ok:
                        # Real error was just a path issue — skip LLM, mark clean.
                        print("  [sys.path fix] File is clean after path fix. Skipping LLM.")
                        return True, "", None
                    else:
                        print("  [sys.path fix] Still failing after path fix — real error exists.")
                        error_output = retry_err  # Use the real error for LLM.

                print("Error occurred during execution:")
                print(error_output)

                line_match = re.search(r'line (\d+)', error_output)
                line_num = int(line_match.group(1)) if line_match else 1

                return False, error_output, line_num
                
        except Exception as e:
            error_output = str(e)
            print("Subprocess execution failed:")
            print(error_output)
            return False, error_output, 1

    elif lang in {Language.C, Language.CPP}:
        compiler = "gcc" if lang == Language.C else "g++"
        base_name = os.path.splitext(os.path.basename(file_path))[0]
        out_file = f"./temp_{base_name}"
        compile_cmd = [compiler, file_path, "-o", out_file]
        compile_result = subprocess.run(compile_cmd, capture_output=True, text=True, cwd=os.path.dirname(file_path))
        if compile_result.returncode != 0:
            error_output = compile_result.stderr
            line_match = re.search(r':(\d+):(\d+): (error|warning): (.*)', error_output, re.MULTILINE)
            line_num = int(line_match.group(1)) if line_match else 1
            error_msg = line_match.group(4) if line_match else error_output.strip()
            print("Compilation error:")
            print(error_output)
            if os.path.exists(out_file):
                os.remove(out_file)
            return False, error_msg, line_num
        run_result = subprocess.run([out_file], capture_output=True, text=True, cwd=os.path.dirname(file_path))
        os.remove(out_file)
        if run_result.returncode != 0:
            error_output = run_result.stderr
            line_match = re.search(r'line (\d+)', error_output)
            line_num = int(line_match.group(1)) if line_match else 1
            error_msg = error_output.strip()
            print("Runtime error:")
            print(error_output)
            return False, error_msg, line_num
        print("Code ran successfully. No errors.")
        if run_result.stdout.strip():
            print("Output:", run_result.stdout)
        return True, "", None

    elif lang == Language.JAVA:
        base_name = os.path.splitext(os.path.basename(file_path))[0]
        class_file = f"{base_name}.class"
        compile_cmd = ["javac", file_path]
        compile_result = subprocess.run(compile_cmd, capture_output=True, text=True, cwd=os.path.dirname(file_path))
        if compile_result.returncode != 0:
            error_output = compile_result.stderr
            line_match = re.search(r'(\d+): (error): (.*)', error_output, re.MULTILINE)
            line_num = int(line_match.group(1)) if line_match else 1
            error_msg = line_match.group(3) if line_match else error_output.strip()
            print("Compilation error:")
            print(error_output)
            if os.path.exists(class_file):
                os.remove(class_file)
            return False, error_msg, line_num
        run_result = subprocess.run(["java", base_name], capture_output=True, text=True, cwd=os.path.dirname(file_path))
        os.remove(class_file)
        if run_result.returncode != 0:
            error_output = run_result.stderr
            line_match = re.search(r'at .*?(\d+)', error_output)
            line_num = int(line_match.group(1)) if line_match else 1
            error_msg = error_output.strip()
            print("Runtime error:")
            print(error_output)
            return False, error_msg, line_num
        print("Code ran successfully. No errors.")
        if run_result.stdout.strip():
            print("Output:", run_result.stdout)
        return True, "", None
    else:
        return False, f"Unsupported language: {lang.value}", None


def parse_error(error_output: str, line_num: int) -> tuple[str | None, str | None]:
    """Parse the error output to extract error type and message."""
    error_type_match = re.search(r'^(.*?Error):', error_output, re.MULTILINE)
    error_type = error_type_match.group(1) if error_type_match else "Exception"
    return error_type, error_output.strip()


def call_ast_generator(file_path: str, line_num: int) -> tuple[bool, str, str | None]:
    # FIX 4: Guard against generator being None when PYTHON_SPECIFIC is False.
    if generator is None:
        print("AST generator not available (Python-specific modules missing).")
        return False, "AST generator unavailable", None

    output_path = os.path.join(os.path.dirname(file_path), "ast_output.json")

    try:
        output_capture = StringIO()
        with redirect_stdout(output_capture):
            success = generator.generate_ast(file_path, output_path, line_num)
        
        captured_output = output_capture.getvalue()
        if success:
            print("AST generation and error analysis successful.")
            print(captured_output)
            
            problematic_line, def_block = generator.get_code_context(file_path, line_num)
            print(f"\nProblematic line: {problematic_line}")
            if def_block:
                print(f"\nEnclosing def: \n{def_block}")
            
            return True, problematic_line, def_block
        else:
            print("Error in AST generation.")
            print(captured_output)
            return False, "AST generation failed", None
    except Exception as e:
        print(f"Error calling ASTGenerator: {str(e)}")
        return False, "AST generation failed", None


def get_splitter_context(file_path: str, line_num: int) -> dict:
    """Use CodeSplitter alongside ASTGenerator to provide richer context."""
    result = {
        "containing_part": None,
        "prev_part": None,
        "next_part": None,
        "all_part_names": [],
        "error": None,
    }
    try:
        splitter = CodeSplitter(file_path)
        parts = splitter.split()

        result["all_part_names"] = [
            f"[Part {p['part_id']}] {p['kind'].upper()}"
            + (f" — {p['name']}" if p["name"] else "")
            + f"  (lines {p['start_line']}–{p['end_line']})"
            for p in parts
        ]

        for idx, part in enumerate(parts):
            if part["start_line"] <= line_num <= part["end_line"]:
                result["containing_part"] = part
                if idx > 0:
                    result["prev_part"] = parts[idx - 1]
                if idx < len(parts) - 1:
                    result["next_part"] = parts[idx + 1]
                break

        if result["containing_part"] is None and parts:
            if line_num > parts[-1]["end_line"]:
                result["containing_part"] = parts[-1]
                print(f"[CodeSplitter] Line {line_num} exceeds file; using LAST part [{parts[-1]['kind'].upper()}] {parts[-1]['name'] or '(unnamed)'} (lines {parts[-1]['start_line']}–{parts[-1]['end_line']})")
            else:
                closest = min(parts, key=lambda p: abs(p["start_line"] - line_num))
                result["containing_part"] = closest
                print(f"[CodeSplitter] No exact part for line {line_num}; closest: {closest['name']} (lines {closest['start_line']}–{closest['end_line']})")

        if result["containing_part"]:
            cp = result["containing_part"]
            print(f"[CodeSplitter] Error is inside: [{cp['kind'].upper()}] {cp['name']}  (lines {cp['start_line']}–{cp['end_line']})")

    except Exception as e:
        result["error"] = str(e)
        print(f"[CodeSplitter] Warning: could not split file — {e}")

    return result


def build_fix_prompt(error_type: str, error_msg: str, line_num: int, problematic_line: str, def_block: str | None, file_path: str, splitter_ctx: dict = None) -> str:
    """Build structured prompt for multi-LLM fix."""
    if problematic_line.strip() in ("Invalid line number.", ""):
        print("Invalid line number from AST — skipping LLM fix")
        return None

    with open(file_path, 'r', encoding='utf-8') as f:
        full_code = f.read()
    
    filtered_code = filter_non_stdlib_imports(full_code)
    print("Filtered code for LLM prompt (non-stdlib imports ignored):")
    print(filtered_code)
    
    enclosing = f"Enclosing Function: {def_block}" if def_block else "Enclosing Function: None (top-level)"

    splitter_section = ""
    if splitter_ctx and not splitter_ctx.get("error"):
        parts_summary = "\n".join(f"  {name}" for name in splitter_ctx.get("all_part_names", []))

        cp = splitter_ctx.get("containing_part")
        containing_block = ""
        if cp:
            containing_block = (
                f"Containing Part  : [{cp['kind'].upper()}] {cp['name'] or '(unnamed)'}  "
                f"(lines {cp['start_line']}–{cp['end_line']})\n"
                f"Containing Source:\n{cp['source']}"
            )

        prev_block = ""
        pp = splitter_ctx.get("prev_part")
        if pp:
            prev_block = (
                f"\nPrevious Part    : [{pp['kind'].upper()}] {pp['name'] or '(unnamed)'}  "
                f"(lines {pp['start_line']}–{pp['end_line']})\n"
                f"Previous Source  :\n{pp['source']}"
            )

        next_block = ""
        np_ = splitter_ctx.get("next_part")
        if np_:
            next_block = (
                f"\nNext Part        : [{np_['kind'].upper()}] {np_['name'] or '(unnamed)'}  "
                f"(lines {np_['start_line']}–{np_['end_line']})\n"
                f"Next Source      :\n{np_['source']}"
            )

        splitter_section = f"""
CodeSplitter Context (logical structure of the file):
File Parts Overview:
{parts_summary}

{containing_block}{prev_block}{next_block}
"""

    return f"""You are an expert Python code fixer in a DevSecOps tool. Analyze the following code snippet with an error and generate a minimal patch.

Code Snippet (user logic with non-stdlib imports removed for focus):
{filtered_code}

Error Details:
- Type: {error_type}
- Message: {error_msg}
- Location: Line {line_num}

AST Context:
- Problematic Line: {problematic_line}
{enclosing}
{splitter_section}
Task:
- Identify the issue based on the error and context.
- Propose a fix: Apply the smallest change to resolve the error without altering intended behavior.
- Ensure: No new vulnerabilities; compatible with Python 3.x; minimal impact.

Output Format (JSON only):
{{
  "original_code": "{problematic_line}",
  "fixed_code": "Your fixed line here",
  "explanation": "Brief reason (1-2 sentences)",
  "impact": "Minimal",
  "confidence": 0.95  // Float 0-1
}}"""


def compute_consensus(responses: dict, problematic_line: str, exclude_model=None) -> dict:
    responses_copy = copy.deepcopy(responses)
    
    valid_responses = {k: v for k, v in responses_copy.items() if 'error' not in v}
    if exclude_model:
        valid_responses = {k: v for k, v in valid_responses.items() if k != exclude_model}
    if not valid_responses:
        return {"error": "No valid responses", "responses": responses_copy, "original_code": problematic_line}
    
    candidates = [(model, resp['fixed_code']) for model, resp in valid_responses.items() if 'fixed_code' in resp and resp['fixed_code'] != problematic_line]
    if not candidates:
        candidates = [('no_fix', problematic_line)]
    
    filtered_candidates = [(model, fixed_code) for model, fixed_code in candidates 
                           if not fixed_code.strip().startswith(("import ", "from "))]
    candidates = filtered_candidates if filtered_candidates else [('no_fix', problematic_line)]
    
    delta_L = []
    orig_lines = problematic_line.splitlines()
    for _, fixed_code in candidates:
        fix_lines = fixed_code.splitlines()
        similarity = SequenceMatcher(None, problematic_line, fixed_code).ratio()
        change_proxy = (1 - similarity) * max(len(orig_lines), len(fix_lines))
        delta_L.append(change_proxy)
    
    max_delta_L = max(delta_L) if delta_L else 1
    s_func_scores = [SequenceMatcher(None, problematic_line, fixed_code).ratio() for _, fixed_code in candidates]
    
    alpha = 0.6
    beta = 0.4
    scores = []
    for i, (model, fixed_code) in enumerate(candidates):
        normalized_change = 1.0 if max_delta_L == 0 else 1 - (delta_L[i] / max_delta_L)
        score = alpha * normalized_change + beta * s_func_scores[i]
        scores.append((score, fixed_code, model))
    
    best_score, consensus_fix, best_model = max(scores)
    
    consensus = {
        "original_code": problematic_line,
        "consensus_fixed_code": consensus_fix,
        "best_model": best_model,
        "selection_score": round(best_score, 3),
        "alpha_beta_weights": {"alpha": alpha, "beta": beta},
        "deltas_L": delta_L,
        "max_delta_L": round(max_delta_L, 3),
        "s_func_scores": [round(s, 3) for s in s_func_scores],
        "individual_responses": responses_copy
    }
    
    return consensus


def auto_fix_indent(temp_file: str, line_num: int, def_block: str | None, consensus_fixed_code: str) -> bool:
    if not def_block:
        print("No def_block for indent fix; skipping.")
        return False
    lines = def_block.splitlines()
    base_indent = 0
    for line in lines[1:]:
        if line.strip():
            base_indent = len(line) - len(line.lstrip())
            break
    print(f"Base indent from def: {base_indent} spaces")
    variants = [0, 4, 8, -4]
    for shift in variants:
        new_indent = max(0, base_indent + shift)
        indented_fix = ' ' * new_indent + consensus_fixed_code.rstrip() + '\n'
        with open(temp_file, 'r') as f:
            full_lines = f.readlines()
        full_lines[line_num - 1] = indented_fix
        test_code = ''.join(full_lines)
        try:
            ast.parse(test_code)
            with open(temp_file, 'w') as f:
                f.write(test_code)
            print(f"Auto-fixed indent with {new_indent} spaces (shift +{shift}).")
            return True
        except SyntaxError:
            continue
    print("Auto-indent failed after tries; keeping original.")
    return False


def create_structure(original_file: str, structure_path: str = 'structure.json'):
    cmd = ['python', 'code_structure.py', original_file, '--output', structure_path]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        print(f"Error creating structure: {result.stderr}")
        sys.exit(1)
    print(f"Structure created: {structure_path}")


def save_structure(structure: list, structure_path: str):
    with open(structure_path, 'w', encoding='utf-8') as f:
        json.dump(structure, f, indent=2, default=str)
    print(f"Updated structure saved to: {structure_path}")


def apply_fix_via_structure(structure_path: str, line_num: int, consensus_fixed_code: str, temp_file: str, target_indent: int = None):
    with open(structure_path, 'r') as f:
        structure = json.load(f)
    structure = replace_line_in_structure(structure, line_num, consensus_fixed_code, target_indent)
    save_structure(structure, structure_path)
    code = rebuild_code_from_structure(structure)
    with open(temp_file, 'w') as f:
        f.write(code)
    print(f"Applied structure fix to line {line_num} in {temp_file}")


def replace_line_in_structure(structure: list, line_num: int, fixed_text: str, target_indent: int = None) -> list:
    def recurse(nodes):
        for node in nodes:
            if node['line_num'] == line_num:
                dedented = fixed_text.lstrip()
                if target_indent is not None:
                    node['indent'] = target_indent
                    node['text'] = ' ' * target_indent + dedented.rstrip('\n')
                else:
                    node['text'] = fixed_text.rstrip('\n')
                return True
            if recurse(node.get('children', [])):
                return True
        return False
    recurse(structure)
    return structure


def rebuild_code_from_structure(structure: list) -> str:
    lines = []
    def flatten(nodes):
        for node in nodes:
            lines.append(node['text'] + '\n')
            flatten(node.get('children', []))
    flatten(structure)
    return ''.join(lines).rstrip('\n')


def main():
    if len(sys.argv) < 2:
        print("Usage: python error.py <path_to_source_file> [project_root] [--test]")
        sys.exit(1)

    run_tests_flag = "--test" in sys.argv
    if run_tests_flag:
        if not TEST_AVAILABLE:
            print("Error: test_run.py not found. Cannot run tests.")
            sys.exit(1)
        print("Running tests from test_run.py...")
        test_results = run_tests()
        print("\nTest Results:")
        for result in test_results:
            print(result)
        if any("FAIL" in result or "EXCEPTION" in result for result in test_results):
            print("Some tests failed. Aborting main execution.")
            sys.exit(1)
        print("All tests passed. Proceeding with main execution.")

    # Collect positional (non-flag) arguments.
    # argv layout: error.py <file> [project_root] [--test]
    non_flag_args = [a for a in sys.argv[1:] if not a.startswith("--")]
    if not non_flag_args:
        print("Error: No source file provided.")
        sys.exit(1)

    original_file = non_flag_args[0]

    # Optional second positional arg is the project root passed by app_broker.py.
    # When present it is used as cwd for subprocess execution so that package-level
    # imports like `from classes.Maths import Vec2D` resolve correctly.
    project_root = non_flag_args[1] if len(non_flag_args) > 1 else None
    if project_root and not os.path.isdir(project_root):
        print(f"Warning: supplied project_root '{project_root}' is not a directory; ignoring.")
        project_root = None

    if not os.path.isfile(original_file):
        print(f"Error: '{original_file}' is not a valid file.")
        sys.exit(1)

    # ── Backup original file ONCE before any modifications ──
    # All iterations run against the original file directly (in-place).
    # If all iterations are exhausted or the LLM gives up, the backup is restored.
    backup_path = original_file + ".bak"
    try:
        with open(original_file, 'r', encoding='utf-8') as f:
            original_content = f.read()
        with open(backup_path, 'w', encoding='utf-8') as f:
            f.write(original_content)
        print(f"✅ Backup of original file saved to: {backup_path}")
    except Exception as e:
        print(f"Warning: Could not create backup: {e}")
        original_content = None

    lang = detect_language(original_file)
    print(f"Detected language: {lang.value}")

    abs_original_file = os.path.abspath(original_file)
    print(f"Absolute path: {abs_original_file}")

    # structure.json lives beside the source file
    structure_path = os.path.join(os.path.dirname(abs_original_file), 'structure.json')
    create_structure(abs_original_file, structure_path)

    # Rebuild the working file from the structure — written back to the ORIGINAL
    # path so every iteration executes the actual project file in its real location.
    with open(structure_path, 'r') as f:
        structure = json.load(f)
    initial_code = rebuild_code_from_structure(structure)
    with open(abs_original_file, 'w') as f:
        f.write(initial_code)
    print(f"Working in-place on: {abs_original_file}")
    print(f"Project root (cwd for execution): {project_root or os.path.dirname(abs_original_file)}")

    max_iterations = 20
    iteration = 0
    has_issues = True
    error_history = []

    while has_issues and iteration < max_iterations:
        iteration += 1
        print(f"\nIteration {iteration}: Checking {abs_original_file}")

        # Run the original file directly from the project root so package imports
        # like `from classes.Maths import Vec2D` resolve correctly.
        success, error_output, line_num = run_code(abs_original_file, lang, project_root)
        if not success:
            error_type, error_msg = parse_error(error_output, line_num)
            if not error_type:
                print("Could not parse error details.")
                break

            print(f"\nError Type: {error_type}")
            print(f"Error Message: {error_msg}")
            print(f"Line Number: {line_num}")

            context_success, problematic_line, enclosing = call_ast_generator(abs_original_file, line_num)
            if context_success:
                splitter_ctx = get_splitter_context(abs_original_file, line_num)

                prompt = build_fix_prompt(error_type, error_msg, line_num, problematic_line, enclosing, abs_original_file, splitter_ctx)

                if prompt is None:
                    has_issues = False
                    continue

                print("\nQuerying multi-LLM for error fix...")
                responses = query_all_models(prompt)
                exclude_model = None
                if len(error_history) >= 1:
                    curr_key = f"{error_msg} | {problematic_line}"
                    for hist_key, _, _, hist_model in error_history:
                        if SequenceMatcher(None, curr_key, hist_key).ratio() > 0.9:
                            exclude_model = hist_model
                            print(f"Repeating error detected; excluding model: {exclude_model}")
                            break
                consensus = compute_consensus(responses, problematic_line, exclude_model)

                print("\nMulti-LLM Consensus for Error Fix (JSON):")
                print(json.dumps(consensus, indent=2))

                if "consensus_fixed_code" in consensus:
                    consensus_fixed_code = consensus['consensus_fixed_code']
                    target_indent = None
                    if lang == Language.PYTHON and enclosing:
                        if problematic_line.strip().startswith('def '):
                            target_indent = 0
                            print("Detected def header fix; forcing top-level indent (0).")
                        else:
                            first_line = enclosing.splitlines()[0]
                            base = len(first_line) - len(first_line.lstrip())
                            target_indent = base + 4
                            print(f"Body line fix; target indent: {target_indent} (base {base} +4).")

                    # Apply fix in-place to the original file
                    apply_fix_via_structure(structure_path, line_num, consensus_fixed_code, abs_original_file, target_indent)

                    if lang == Language.PYTHON and any(keyword in error_msg.lower() for keyword in ['indent', 'expected an indented block', 'return outside function']):
                        auto_fix_indent(abs_original_file, line_num, enclosing, consensus_fixed_code)

                    error_key = f"{error_msg} | {problematic_line}"
                    error_history.append((error_key, line_num, problematic_line, consensus.get('best_model', 'unknown')))
                    if len(error_history) > 2:
                        error_history = error_history[-2:]
                else:
                    print("No fix generated; breaking loop.")
                    break
            else:
                print("Failed to analyze error with context.")
                break
        else:
            print("\nNo runtime errors; starting logical check...")
            # Guard against LogicChecker being unavailable when PYTHON_SPECIFIC is False.
            if not PYTHON_SPECIFIC:
                print("Logic check unavailable (Python-specific modules missing); marking as done.")
                has_issues = False
                continue

            logic_result = LogicChecker.full_logic_check(abs_original_file)

            print("\nLogic Check Results (JSON):")
            print(json.dumps(logic_result, indent=2))

            has_logic_issues = len(logic_result.get('flagged_nodes', [])) > 0 or len(logic_result.get('re_check_issues', [])) > 0
            if has_logic_issues:
                fixed_code = logic_result.get('fixed_code', '')
                if fixed_code:
                    with open(abs_original_file, 'w') as f:
                        f.write(fixed_code)
                    print(f"Applied logic fixes to {abs_original_file}")
                else:
                    print("No fixed_code from logic check; skipping.")
            else:
                has_issues = False
                print("No logic issues found; file is clean.")

    # ── All iterations done ──
    if has_issues and original_content is not None:
        # Could not fully fix — restore the original so the project isn't left broken
        print(f"\n⚠ Could not fully fix after {max_iterations} iterations. Restoring original from backup.")
        with open(abs_original_file, 'w', encoding='utf-8') as f:
            f.write(original_content)
    else:
        print(f"\n✅ Final fixed code written in-place to: {abs_original_file}")


if __name__ == "__main__":
    main()