
from code_splitter import CodeSplitter, print_parts
from llama_handler import query_openrouter
import json

# ─────────────────────────────────────────────
# STEP 1: Split the file into AST-based parts
# ─────────────────────────────────────────────
FILE = "orderer.py"   # ← change to any .py file you want to analyze

print("=" * 60)
print(f"  Splitting: {FILE}")
print("=" * 60)

splitter = CodeSplitter(FILE)
parts = splitter.split()

print(f"\n✅ Found {len(parts)} parts:\n")
for p in parts:
    label = f"[Part {p['part_id']}] {p['kind'].upper()}"
    if p['name']:
        label += f" — {p['name']}"
    label += f"  (lines {p['start_line']}–{p['end_line']})"
    if p['decorators']:
        label += f"  @{', @'.join(p['decorators'])}"
    print(label)

# ─────────────────────────────────────────────
# STEP 2: Filter to only function parts
# ─────────────────────────────────────────────
functions = [p for p in parts if p['kind'] == 'function']
print(f"\n🔍 Analyzing {len(functions)} function(s) with LLaMA...\n")

# ─────────────────────────────────────────────
# STEP 3: Send each function to LLaMA for review
# ─────────────────────────────────────────────
results = []

for fn in functions:
    print("─" * 60)
    print(f"📦 Reviewing: {fn['name']}  (lines {fn['start_line']}–{fn['end_line']})")
    print()

    # Build a targeted prompt using the extracted source
    prompt = f"""You are a senior Python code reviewer.

Review the following Python function and give:
1. A one-line summary of what it does
2. Any bugs or issues you spot
3. One suggestion to improve it

Function:
```python
{fn['source']}
```"""

    response = query_openrouter(prompt)
    print(response)
    print()

    results.append({
        "function": fn['name'],
        "lines": f"{fn['start_line']}–{fn['end_line']}",
        "review": response
    })

# ─────────────────────────────────────────────
# STEP 4: Save all reviews to a JSON file
# ─────────────────────────────────────────────
output_file = "reviews.json"
with open(output_file, "w", encoding="utf-8") as f:
    json.dump(results, f, indent=2)

print("=" * 60)
print(f"✅ All reviews saved to: {output_file}")
print("=" * 60)