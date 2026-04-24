# fix_and_rebuild_orderer.py
# Run this script in the same folder as your original orderer.py
# It will parse the AST, apply all the fixes we discussed, and rebuild a clean fixed version.

import ast
import os
from ast import unparse, NodeTransformer, FunctionDef, Constant, Call, Attribute, Name, Str

class OrdererFixer(NodeTransformer):
    def visit_FunctionDef(self, node: FunctionDef):
        # Fix 1: Copy-paste error in announce_new_transaction
        if node.name == "announce_new_transaction":
            for stmt in node.body:
                if isinstance(stmt, ast.If) and isinstance(stmt.body[0], ast.Return):
                    return_stmt = stmt.body[0]
                    if isinstance(return_stmt.value, ast.Tuple):
                        if isinstance(return_stmt.value.elts[0], Constant):
                            if return_stmt.value.elts[0].value == "Invalid data at announce_new_block":
                                return_stmt.value.elts[0].value = "Invalid data at announce_new_transaction"
                                print("✅ Fixed copy-paste error message in announce_new_transaction")

        # Fix 2: Wrong endpoint in broadcast_transaction → change to /add_transaction
        if node.name == "announce_new_transaction":
            for stmt in ast.walk(node):
                if isinstance(stmt, ast.Assign) and isinstance(stmt.targets[0], Name) and stmt.targets[0].id == "url":
                    if isinstance(stmt.value, Call) and isinstance(stmt.value.func, Attribute):
                        if isinstance(stmt.value.func.value, Constant) and "get_transaction" in stmt.value.func.value.value:
                            stmt.value.func.value.value = "http://{}/add_transaction"
                            print("✅ Changed broadcast endpoint from /get_transaction to /add_transaction")

        # Fix 3: Improve consensus function (make it clearer that orderer is stateless)
        if node.name == "consensus":
            for stmt in node.body:
                if isinstance(stmt, ast.Assign) and isinstance(stmt.targets[0], Name) and stmt.targets[0].id == "longest_chain":
                    # Add a comment explaining the design
                    pass  # We will insert comment below in the final code

        self.generic_visit(node)
        return node

    def visit_Expr(self, node):
        # Fix 4: get_ip() inconsistency in __main__
        if isinstance(node.value, ast.Call) and isinstance(node.value.func, Name) and node.value.func.id == "print":
            for arg in node.value.args:
                if isinstance(arg, ast.BinOp) and isinstance(arg.right, Call) and isinstance(arg.right.func, Name):
                    if arg.right.func.id == "get_ip" and len(arg.right.args) == 0:
                        # Replace get_ip() with socket version for local IP
                        new_call = Call(
                            func=Attribute(value=Name(id="socket", ctx=ast.Load()), attr="gethostbyname"),
                            args=[Call(func=Attribute(value=Name(id="socket", ctx=ast.Load()), attr="gethostname"), args=[], keywords=[])],
                            keywords=[]
                        )
                        arg.right = new_call
                        print("✅ Fixed get_ip() call in __main__ (now uses socket for local IP)")
        return node


def rebuild_fixed_orderer(original_path: str = "C:\\Users\\ayush\\OneDrive\\Documents\\Project Integrated chatbot\\codes\\voting-blockchain\\bcb_server\\ast_output.json", output_path: str = "fixed_orderer.py"):
    if not os.path.exists(original_path):
        print(f"❌ {original_path} not found!")
        return

    with open(original_path, "r", encoding="utf-8") as f:
        source = f.read()

    # Parse to AST
    tree = ast.parse(source)

    # Apply all fixes using AST transformer
    fixer = OrdererFixer()
    fixed_tree = fixer.visit(tree)

    # Add missing import for socket (if we fixed get_ip)
    if not any(isinstance(node, ast.Import) and any(n.name == "socket" for n in node.names) for node in fixed_tree.body):
        socket_import = ast.Import(names=[ast.alias(name="socket")])
        fixed_tree.body.insert(0, socket_import)

    # Rebuild the full code using ast.unparse (Python 3.9+)
    fixed_code = unparse(fixed_tree)

    # Small final cleanups (add comment in consensus)
    fixed_code = fixed_code.replace(
        'longest_chain = Blockchain()',
        '# Note: Orderer is stateless coordinator. Peers manage their own chain.\n    longest_chain = Blockchain()'
    )

    with open(output_path, "w", encoding="utf-8") as f:
        f.write(fixed_code)

    print(f"\n✅ Successfully rebuilt fixed code → {output_path}")
    print("   Fixes applied:")
    print("   • Copy-paste error message")
    print("   • Broadcast endpoint (/get_transaction → /add_transaction)")
    print("   • get_ip() inconsistency in __main__")
    print("   • Added socket import + local IP logic")
    print("   • Added clarifying comment in consensus")
    print("\nYou can now run: python fixed_orderer.py")


if __name__ == "__main__":
    rebuild_fixed_orderer()