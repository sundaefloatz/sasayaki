#!/usr/bin/env python3
"""check_auth_vendor.py - report drift between sasa_auth.py and the house auth core.

The handoff (docs/2026-10-02-login-handoff.md) planned for Sasayaki to vendor the hub's stdlib
auth core, ..\\another-project\\hub\\auth.py, with a drift check - the house pattern of
another-project\\corpus\\_vendor\\check_vendor.py. That file did not exist when the login was
built, so sasa_auth.py was written here to the handoff's contract (design doc section 0) and is
NOT a copy. A line diff between two independent implementations says nothing useful, so this
compares what matters if the two are ever meant to converge or share an account store:

  - the public surface: top-level functions, classes, public methods and UPPER_CASE constants,
    present on both sides / only here / only in the hub;
  - for names on both sides: the parameter list and, for constants, the literal value (a
    re.compile(...) constant compares by its pattern string);
  - the password-hash schemes each file names (scrypt$ / pbkdf2_sha256$ / ...), which decide
    whether one side can verify the other's stored hashes.

Neither file is imported (hub/auth.py is parsed with ast, never executed).

  python check_auth_vendor.py                 # verdict, exit 0 when the shared surface matches
  python check_auth_vendor.py --hub PATH      # another copy of hub/auth.py
  python check_auth_vendor.py --names         # also list every name found on one side only

Exit: 0 in sync (or the hub file does not exist yet at the default path - nothing to compare),
1 drift reported, 2 cannot compare (an explicit --hub path is missing, or a file does not parse).
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
LOCAL = os.path.join(HERE, "sasa_auth.py")
DEFAULT_HUB = os.path.normpath(os.path.join(HERE, "..", "another-project", "hub", "auth.py"))
ENV_HUB = "SASAYAKI_HUB_AUTH"
_SCHEME = re.compile(r"\b(scrypt|pbkdf2_sha(?:1|256|512)|argon2(?:id|i|d)?|bcrypt)\$")


def _params(fn):
    """'name, *, kw=..' shape of a def: names in order, '*' before keyword-only, '=' on defaults."""
    a = fn.args
    positional = a.posonlyargs + a.args
    first_default = len(positional) - len(a.defaults)
    out = [p.arg + ("=" if i >= first_default else "") for i, p in enumerate(positional)
           if p.arg not in ("self", "cls")]
    if a.vararg:
        out.append("*" + a.vararg.arg)
    elif a.kwonlyargs:
        out.append("*")
    out += [k.arg + ("=" if d is not None else "") for k, d in zip(a.kwonlyargs, a.kw_defaults)]
    if a.kwarg:
        out.append("**" + a.kwarg.arg)
    return "(" + ", ".join(out) + ")"


def _const(node):
    """A comparable rendering of a constant's value: the literal, a re.compile pattern, or the
    source text when it is an expression (e.g. 30 * 86400 is evaluated when it is pure arithmetic)."""
    if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
            and node.func.attr == "compile" and node.args):
        try:
            return "re:" + repr(ast.literal_eval(node.args[0]))
        except ValueError:
            pass
    try:
        return repr(ast.literal_eval(node))
    except ValueError:
        pass
    text = ast.unparse(node)
    if re.fullmatch(r"[0-9\s+*\-/().]+", text) and "**" not in text:    # no huge powers
        try:
            return repr(eval(text, {"__builtins__": {}}, {}))     # arithmetic only, checked above
        except Exception:
            pass
    return "expr:" + text


def surface(path):
    """{name: description} for the public surface of one module, parsed (never imported)."""
    with open(path, encoding="utf-8") as fh:
        source = fh.read()
    tree = ast.parse(source, filename=path)
    out = {}
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and not node.name.startswith("_"):
            out[node.name] = "def " + _params(node)
        elif isinstance(node, ast.ClassDef) and not node.name.startswith("_"):
            out[node.name] = "class"
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and (
                        not item.name.startswith("_") or item.name == "__init__"):
                    out[node.name + "." + item.name] = "def " + _params(item)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            value = node.value
            if value is None:
                continue
            for target in targets:
                names = target.elts if isinstance(target, ast.Tuple) else [target]
                values = value.elts if (isinstance(target, ast.Tuple) and isinstance(value, ast.Tuple)
                                        and len(value.elts) == len(names)) else None
                for i, name in enumerate(names):
                    if isinstance(name, ast.Name) and name.id.isupper() and not name.id.startswith("_"):
                        out[name.id] = "= " + _const(values[i] if values is not None else value)
    schemes = sorted(set(_SCHEME.findall(source)))
    return out, schemes, hashlib.sha256(source.encode("utf-8")).hexdigest()


def compare(local_path, hub_path):
    """-> (report lines, drift bool, only_local, only_hub)."""
    mine, my_schemes, _ = surface(local_path)
    hub, hub_schemes, hub_sha = surface(hub_path)
    both = sorted(set(mine) & set(hub))
    lines = ["hub:   %s" % hub_path, "       sha256 %s" % hub_sha, ""]
    differ = [name for name in both if mine[name] != hub[name]]
    for name in both:
        if mine[name] == hub[name]:
            lines.append("  same     %-28s %s" % (name, mine[name]))
    for name in differ:
        lines.append("  DIFFERS  %-28s here %s" % (name, mine[name]))
        lines.append("           %-28s hub  %s" % ("", hub[name]))
    only_local = sorted(set(mine) - set(hub))
    only_hub = sorted(set(hub) - set(mine))
    lines.append("")
    lines.append("  %d name(s) on both sides, %d differ; %d only in sasa_auth.py, %d only in the hub"
                 % (len(both), len(differ), len(only_local), len(only_hub)))
    lines.append("  hash schemes: sasa_auth.py %s, hub %s"
                 % ("/".join(my_schemes) or "none found", "/".join(hub_schemes) or "none found"))
    shared = set(my_schemes) & set(hub_schemes)
    if my_schemes and hub_schemes and not shared:
        lines.append("  NO shared hash scheme: neither side can verify the other's stored passwords")
    drift = bool(differ or only_local or only_hub or set(my_schemes) != set(hub_schemes))
    return lines, drift, only_local, only_hub


def main(argv=None):
    ap = argparse.ArgumentParser(prog="check_auth_vendor.py",
                                 description="Report drift between sasa_auth.py and hub/auth.py.")
    ap.add_argument("--hub", default=None,
                    help="path of hub/auth.py (default: $%s, else %s)" % (ENV_HUB, DEFAULT_HUB))
    ap.add_argument("--local", default=LOCAL, help=argparse.SUPPRESS)
    ap.add_argument("--names", action="store_true", help="list the names found on one side only")
    a = ap.parse_args(argv)
    explicit = a.hub or os.environ.get(ENV_HUB)
    hub_path = explicit or DEFAULT_HUB
    if not os.path.isfile(hub_path):
        if explicit:
            print("check_auth_vendor: %s does not exist" % hub_path, file=sys.stderr)
            return 2
        print("hub/auth.py not found at %s - nothing to compare yet (sasa_auth.py is the only copy)"
              % hub_path)
        return 0
    try:
        lines, drift, only_local, only_hub = compare(a.local, hub_path)
    except (OSError, SyntaxError, UnicodeDecodeError) as exc:
        print("check_auth_vendor: cannot parse: %s" % exc, file=sys.stderr)
        return 2
    print("local: %s" % a.local)
    for line in lines:
        print(line)
    if a.names:
        for title, names in (("only in sasa_auth.py", only_local), ("only in the hub", only_hub)):
            print("\n  %s:" % title)
            for name in names:
                print("    " + name)
    if not drift:
        print("\nin sync: the public surface and hash schemes match.")
        return 0
    print("\nDRIFT: sasa_auth.py and hub/auth.py are separate implementations of the handoff "
          "contract. Before vendoring the hub core (or sharing one account store), reconcile the "
          "names above; re-run with --names for the full one-sided lists.")
    return 1


if __name__ == "__main__":
    sys.exit(main())
