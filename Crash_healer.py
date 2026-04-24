import os
import json
import subprocess
import sys
import time
import psutil
from datetime import datetime


TREE_FILE = "patchplus_tree.json"


def find_file_in_tree(tree, target_file):
    """Robust search in the full project tree created by app_broker.py"""
    def _search(node):
        node_path = node.get("path", "")
        if not node_path:
            return None

        # Match by filename or relative/absolute path suffix
        if (os.path.basename(node_path) == os.path.basename(target_file) or
            target_file.replace("\\", "/").endswith(node_path.replace("\\", "/")) or
            node_path.replace("\\", "/").endswith(target_file.replace("\\", "/"))):
            return node_path

        for child in node.get("children", []):
            result = _search(child)
            if result:
                return result
        return None

    return _search(tree)


def load_tree(tree_file=TREE_FILE):
    if not os.path.exists(tree_file):
        raise FileNotFoundError(f"patchplus_tree.json not found. Run app_broker.py first.")
    with open(tree_file, "r", encoding="utf-8") as f:
        return json.load(f)


def get_project_root(tree):
    """Root is stored at the top level by app_broker.py"""
    return tree.get("path", os.getcwd())


def run_error_fixer(file_path: str, project_root: str):
    """Call error.py — exactly the same way app_broker does"""
    print(f"\n🔧 Sending to error.py → {os.path.basename(file_path)}")
    try:
        result = subprocess.run(
            [sys.executable, "error.py", file_path, project_root],
            cwd=project_root,
            capture_output=False,   # error.py prints rich output
            text=True,
            timeout=90
        )
        return result.returncode
    except subprocess.TimeoutExpired:
        print("❌ error.py timed out after 90s")
        return 1
    except Exception as e:
        print(f"❌ Failed to launch error.py: {e}")
        return 1


def restart_app(cmdline, project_root):
    print(f"\n🔄 Restarting Mario: {' '.join(cmdline)}")
    try:
        proc = subprocess.Popen(cmdline, cwd=project_root)
        print(f"✅ Restarted with PID {proc.pid}")
        return proc
    except Exception as e:
        print(f"❌ Restart failed: {e}")
        return None


def heal(crash_report: dict, cmdline: list):
    print("\n" + "="*80)
    print("🚨 CRASH HEALER ACTIVATED")
    print(f"   Time   : {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    print(f"   File   : {crash_report.get('file')}")
    print(f"   Error  : {crash_report.get('error_type')}: {crash_report.get('message')}")
    print(f"   Line   : {crash_report.get('line')}")
    print("="*80)

    try:
        tree = load_tree()
    except FileNotFoundError as e:
        print(f"❌ {e}")
        return

    project_root = get_project_root(tree)
    crashed_file = crash_report.get("file", "")

    relative_path = find_file_in_tree(tree, crashed_file)
    if not relative_path:
        print(f"❌ Could not find '{crashed_file}' in patchplus_tree.json")
        return

    absolute_path = os.path.join(project_root, relative_path)
    if not os.path.exists(absolute_path):
        print(f"❌ File exists in tree but not on disk: {absolute_path}")
        return

    print(f"✅ Located: {relative_path}")

    # Kill stale process
    pid = crash_report.get("pid")
    if pid:
        try:
            p = psutil.Process(pid)
            if p.is_running():
                p.terminate()
                time.sleep(0.6)
                print(f"🔴 Terminated stale PID {pid}")
        except:
            pass

    # Let error.py do its magic (same as broker)
    exit_code = run_error_fixer(absolute_path, project_root)

    if exit_code == 0:
        print(f"✅ error.py completed successfully on {relative_path}")
    else:
        print(f"⚠️ error.py exited with code {exit_code}")

    # Restart the game
    restart_app(cmdline, project_root)


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Usage: python crash_healer.py <crashed_file>")
        sys.exit(1)

    test_report = {
        "pid": None,
        "file": sys.argv[1],
        "error_type": "ManualTest",
        "message": "Direct test",
        "traceback": "",
        "line": None
    }
    cmdline = [sys.executable, "main.py"]
    heal(test_report, cmdline)