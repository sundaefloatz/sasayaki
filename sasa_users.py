"""sasa_users - the admin CLI for Sasayaki's login: accounts and machine tokens.

There is no sign-up form and no first-visitor setup page. An account exists because
someone with a shell on the gateway made it here. In Docker:
    docker exec -it sasayaki-gateway python /app/sasa_users.py add <name> --admin

    add <name> [--admin]          create an account (password prompted twice)
    passwd <name>                 set a new password; every session of the account ends
    list                          accounts
    disable <name> / enable <name>
    role <name> admin|user
    logout <name>                 end every session of the account
    delete <name> [--yes]         delete the account, its sessions and its tokens
    sessions <name>               the account's live sessions
    token add <name> --owner <user> --scope "<METHOD[,METHOD...]> <path>" [--scope ...]
    token list
    token revoke <id>

Auth directory: --auth-dir DIR (before or after the command), else env SASAYAKI_AUTH_DIR,
else exit 2 - there is no default (docs/2026-10-02-login-design.md section 1). The
directory is never created here: a mistyped path must fail, not start an empty store.

Passwords are typed at a prompt that does not echo, twice, and are never taken from an
argument or an environment variable (both end up in shell history and process lists).
With no terminal on stdin the password commands refuse; under docker the -it matters.
Nothing secret is printed, with one exception: 'token add' prints the new token, once.

Exit status: 0 done, 1 refused (a rule said no, or the store failed; one line on stderr),
2 cannot run as asked (usage, no auth directory, no terminal for a prompt or a confirm).
Times are printed in UTC.
"""
from __future__ import annotations

import argparse
import getpass
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sasa_auth
from sasa_auth import AuthError, AuthStore

PROG = "sasa_users.py"
ENV_DIR = "SASAYAKI_AUTH_DIR"
NO_TERMINAL = ("stdin is not a terminal, so %s cannot be typed here. Run it with "
               "'docker exec -it sasayaki-gateway python /app/sasa_users.py ...' (the -it "
               "matters; under Git Bash prefix the command with winpty).")

_USERNAME = re.compile(sasa_auth.USERNAME_RE)
_UNPRINTABLE = re.compile(r"[\x00-\x1f\x7f-\x9f]")


class Usage(Exception):
    """The command cannot run as asked (exit 2). Nothing was changed."""


class Refused(Exception):
    """A rule said no (exit 1). Nothing was changed."""


# ------------------------------------------------------------------------- helpers

def _out(text=""):
    print(text)


def _err(text):
    print("%s: %s" % (PROG, text), file=sys.stderr)


def _when(ts):
    if not isinstance(ts, (int, float)) or isinstance(ts, bool) or not ts:
        return "-"
    try:
        return time.strftime("%Y-%m-%d %H:%M", time.gmtime(ts))
    except (OverflowError, OSError, ValueError):
        return "-"


def _cell(value):
    """One table cell as safe plain text: a user agent or token name is caller-supplied,
    so control characters (an ESC sequence would reach the admin's terminal) become '?'."""
    text = "" if value is None else str(value)
    return _UNPRINTABLE.sub("?", text) or "-"


def _table(rows):
    """Print rows of cells in columns as wide as their widest cell."""
    rows = [[_cell(value) for value in row] for row in rows]
    widths = [max(len(row[i]) for row in rows) for i in range(len(rows[0]))]
    for row in rows:
        _out("  ".join(cell.ljust(width) for cell, width in zip(row, widths)).rstrip())


def _canonical(name):
    return name.strip().lower()


def _interactive():
    """Is there a terminal on stdin to type at? (docker exec without -i hands us None.)
    On Windows the NUL device claims isatty() too, and getpass would then wait forever
    for console keys that never come - so there it must also be a real console."""
    try:
        if sys.stdin is None or not sys.stdin.isatty():
            return False
        if os.name == "nt":
            return _windows_console(sys.stdin.fileno())
        return True
    except (AttributeError, ValueError, OSError):
        return False


def _windows_console(fd):
    """GetConsoleMode succeeds only on a console handle (not on NUL, a file or a pipe).
    Where ctypes cannot ask, the isatty() answer stands."""
    try:
        import ctypes
        import msvcrt
        from ctypes import wintypes
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        get_mode = kernel32.GetConsoleMode
        get_mode.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
        get_mode.restype = wintypes.BOOL
        handle = msvcrt.get_osfhandle(fd)
    except (ImportError, AttributeError, OSError):
        return True
    return bool(get_mode(handle, ctypes.byref(wintypes.DWORD())))


def resolve_auth_dir(arg, environ=None):
    """--auth-dir, else env SASAYAKI_AUTH_DIR, else Usage. The directory must exist."""
    environ = os.environ if environ is None else environ
    directory = arg or environ.get(ENV_DIR) or ""
    if not directory.strip():
        raise Usage("no auth directory: pass --auth-dir DIR or set %s (there is no default; "
                    "in Docker it is /auth in the gateway container)" % ENV_DIR)
    if not os.path.isdir(directory):
        raise Usage("auth directory %r does not exist or is not a directory (it is never "
                    "created here, so a typo cannot start an empty store)" % directory)
    return directory


def _explain(code, args, directory):
    """One readable line for an AuthError code, in the words of the command that hit it."""
    name = getattr(args, "name", None)
    owner = getattr(args, "owner", None)
    if code == "bad_username":
        return ("%r is not a valid username: 1-32 characters of a-z, 0-9, '.', '_' or '-', "
                "starting with a letter or digit" % name)
    if code == "reserved":
        return "%r is a reserved name; pick another" % _canonical(name)
    if code == "exists":
        return "an account named %r already exists" % _canonical(name)
    if code == "weak_password":
        return ("the password must be %d to %d characters long; nothing was changed"
                % (sasa_auth.PASSWORD_MIN, sasa_auth.PASSWORD_MAX))
    if code == "not_found":
        who = owner if args.command == "token" else name
        return "there is no account named %r" % _canonical(who or "")
    if code == "last_admin":
        return ("refused: %r is the only enabled admin; make another account an admin first"
                % _canonical(name))
    if code == "bad_role":
        return "the role must be admin or user"
    if code == "bad_scope":
        return ("bad --scope: each one is '<METHOD[,METHOD...]> <path>' with an upper-case "
                "method list and a canonical path, e.g. 'GET /library.json' or "
                "'GET,HEAD /worker/' ('*' is not allowed)")
    if code == "store_unreadable":
        return ("the auth store in %s cannot be read or written (a file does not parse, the "
                "lock stayed busy or the directory is read-only); see auth.log there"
                % directory)
    return "refused (%s)" % code


def _find(store, name):
    """The account row for name, checked BEFORE any prompt. An empty listing from a store
    that has users means users.json does not parse - not 'no such account'."""
    rows = store.list_users()
    if not rows and store.has_users():
        raise AuthError("store_unreadable")
    canonical = _canonical(name)
    for row in rows:
        if row["username"] == canonical:
            return row
    raise AuthError("not_found")


def _read_password(prompt, username):
    """The new password, typed twice. Refuses a bad length before asking for the retype."""
    try:
        first = prompt("New password for %s: " % username)
        if not sasa_auth.PASSWORD_MIN <= len(first) <= sasa_auth.PASSWORD_MAX:
            raise AuthError("weak_password")
        again = prompt("Type it again: ")
    except (EOFError, KeyboardInterrupt):
        raise Refused("cancelled; nothing was changed") from None
    if again != first:
        raise Refused("the two passwords do not match; nothing was changed")
    return first


# ------------------------------------------------------------------------ commands

def cmd_add(store, args, io):
    name = _canonical(args.name)
    if not _USERNAME.fullmatch(name):
        raise AuthError("bad_username")
    if name in sasa_auth.RESERVED:
        raise AuthError("reserved")
    try:
        _find(store, name)
        raise AuthError("exists")
    except AuthError as exc:
        if exc.code != "not_found":
            raise
    password = _read_password(io.password(), name)
    user = store.create_user(name, password, "admin" if args.admin else "user")
    _out("added %s (%s)" % (user["username"], user["role"]))
    if not any(row["role"] == "admin" and not row["disabled"] for row in store.list_users()):
        _err("note: there is no enabled admin account yet; add one with "
             "'%s add <name> --admin'" % PROG)


def cmd_passwd(store, args, io):
    name = _find(store, args.name)["username"]
    password = _read_password(io.password(), name)
    ended = len(store.list_sessions(name))
    store.set_password(name, password)
    _out("password changed for %s; %d session(s) ended" % (name, ended))


def cmd_list(store, args, io):
    users = store.list_users()
    if not users:
        if store.has_users():
            raise AuthError("store_unreadable")
        _out("no accounts yet; create the first admin with: %s add <name> --admin" % PROG)
        return
    rows = [("username", "role", "state", "sessions", "created (UTC)", "id")]
    for user in users:
        rows.append((user["username"], user["role"],
                     "disabled" if user["disabled"] else "enabled",
                     str(user["sessions"]), _when(user["created"]), user["id"]))
    _table(rows)


def cmd_disable(store, args, io):
    name = _find(store, args.name)["username"]
    ended = len(store.list_sessions(name))
    store.set_disabled(name, True)
    _out("disabled %s; %d session(s) ended" % (name, ended))


def cmd_enable(store, args, io):
    name = _find(store, args.name)["username"]
    store.set_disabled(name, False)
    _out("enabled %s" % name)


def cmd_role(store, args, io):
    name = _find(store, args.name)["username"]
    store.set_role(name, args.role)
    _out("%s is now %s" % (name, args.role))


def cmd_logout(store, args, io):
    name = _find(store, args.name)["username"]
    ended = len(store.list_sessions(name))
    store.logout_all(name)
    _out("signed %s out everywhere; %d session(s) ended" % (name, ended))


def cmd_delete(store, args, io):
    row = _find(store, args.name)
    name = row["username"]
    if not args.yes:
        tokens = sum(1 for token in store.list_tokens() if token["owner_id"] == row["id"])
        ask = io.confirm()
        try:
            typed = ask("Delete account %s, its %d live session(s) and %d token(s)? This "
                        "cannot be undone. Type the username to confirm: "
                        % (name, row["sessions"], tokens))
        except (EOFError, KeyboardInterrupt):
            typed = ""
        if _canonical(typed) != name:
            raise Refused("not confirmed; %s was not deleted" % name)
    store.delete_user(name)
    _out("deleted %s" % name)


def cmd_sessions(store, args, io):
    name = _find(store, args.name)["username"]
    sessions = store.list_sessions(name)
    if not sessions:
        _out("%s has no live session" % name)
        return
    rows = [("opened (UTC)", "last seen", "ends", "remember", "browser")]
    for rec in sessions:
        if rec["remember"]:
            idle, absolute = sasa_auth.IDLE_SECONDS, sasa_auth.ABSOLUTE_SECONDS
        else:
            idle, absolute = sasa_auth.SHORT_IDLE_SECONDS, sasa_auth.SHORT_ABSOLUTE_SECONDS
        ends = min(rec["last_seen"] + idle, rec["created"] + absolute)
        rows.append((_when(rec["created"]), _when(rec["last_seen"]), _when(ends),
                     "yes" if rec["remember"] else "no", (rec["user_agent"] or "-")[:60]))
    _table(rows)


def cmd_token_add(store, args, io):
    _find(store, args.owner)
    token_id, raw = store.create_token(args.name, args.owner, args.scope)
    # stdout carries the token alone, so it can be piped straight into a password manager
    _out(raw)
    print("token %s for %s (%s): shown this once and never again - only its hash is kept, "
          "so store it now; revoke with '%s token revoke %s'"
          % (token_id, _canonical(args.owner), "; ".join(args.scope), PROG, token_id),
          file=sys.stderr)


def cmd_token_list(store, args, io):
    tokens = store.list_tokens()
    if not tokens:
        _out("no machine tokens")
        return
    rows = [("id", "name", "owner", "scopes", "created (UTC)", "last used")]
    for token in tokens:
        rows.append((token["id"], token["name"], token["owner"] or "(account gone)",
                     "; ".join(token["scopes"]), _when(token["created"]),
                     _when(token["last_used"]) if token["last_used"] else "never"))
    _table(rows)


def cmd_token_revoke(store, args, io):
    if not store.revoke_token(args.id):
        raise Refused("there is no token with id %r" % args.id)
    _out("revoked token %s" % args.id)


# -------------------------------------------------------------------------- parser

def _parser():
    # no abbreviations: '--adm' must not quietly mean --admin, and nothing may grow into
    # a '--password'
    where = argparse.ArgumentParser(add_help=False)
    where.add_argument("--auth-dir", metavar="DIR", default=argparse.SUPPRESS,
                       help="the auth state directory (default: $%s; there is no other)"
                            % ENV_DIR)
    ap = argparse.ArgumentParser(prog=PROG, allow_abbrev=False,
                                 description="Accounts and machine tokens of Sasayaki's login.")
    ap.add_argument("--auth-dir", metavar="DIR", default=None,
                    help="the auth state directory (default: $%s; there is no other)" % ENV_DIR)
    sub = ap.add_subparsers(dest="command", metavar="command", required=True)

    def command(parent, name, run, help, *names):
        p = parent.add_parser(name, help=help, parents=[where], allow_abbrev=False)
        for positional in names:
            p.add_argument(positional)
        p.set_defaults(run=run)
        return p

    command(sub, "add", cmd_add, "create an account (password prompted twice)", "name") \
        .add_argument("--admin", action="store_true", help="make it an admin")
    command(sub, "passwd", cmd_passwd, "set a password; every session of the account ends",
            "name")
    command(sub, "list", cmd_list, "list accounts")
    command(sub, "disable", cmd_disable, "disable an account; its sessions end", "name")
    command(sub, "enable", cmd_enable, "re-enable an account", "name")
    command(sub, "role", cmd_role, "make an account admin or user", "name") \
        .add_argument("role", choices=sasa_auth.ROLES)
    command(sub, "logout", cmd_logout, "end every session of an account", "name")
    command(sub, "delete", cmd_delete, "delete an account, its sessions and its tokens",
            "name").add_argument("--yes", action="store_true", help="do not ask to confirm")
    command(sub, "sessions", cmd_sessions, "list an account's live sessions", "name")
    token = sub.add_parser("token", help="machine tokens (add, list, revoke)",
                           allow_abbrev=False)
    tsub = token.add_subparsers(dest="token_command", metavar="token-command", required=True)
    p = command(tsub, "add", cmd_token_add, "create a scoped machine token (printed once)",
                "name")
    p.add_argument("--owner", required=True, metavar="USER",
                   help="the account the token acts as")
    p.add_argument("--scope", required=True, action="append", metavar='"METHODS PATH"',
                   help="e.g. 'GET /library.json' or 'GET,HEAD /worker/'; repeatable")
    command(tsub, "list", cmd_token_list, "list machine tokens")
    command(tsub, "revoke", cmd_token_revoke, "revoke a machine token", "id")
    return ap


class _Prompts:
    """Where passwords and confirmations come from. Injected functions are the caller's
    business; the real ones need a terminal, checked before anything is asked."""

    def __init__(self, getpass_fn, input_fn):
        self._getpass, self._input = getpass_fn, input_fn

    def password(self):
        if self._getpass is not None:
            return self._getpass
        if not _interactive():
            raise Usage(NO_TERMINAL % "a password")
        return getpass.getpass

    def confirm(self):
        if self._input is not None:
            return self._input
        if not _interactive():
            raise Usage((NO_TERMINAL % "a confirmation") + " Or pass --yes.")
        return input


def main(argv=None, getpass_fn=None, input_fn=None):
    """Run one command -> exit status (0 done, 1 refused, 2 cannot run as asked).
    getpass_fn / input_fn replace the terminal prompts (tests); with them no terminal is
    needed. A password is never read from argv or the environment."""
    try:
        args = _parser().parse_args(argv)
    except SystemExit as exc:            # argparse already printed the usage line
        return exc.code if isinstance(exc.code, int) else 2
    directory = None
    try:
        directory = resolve_auth_dir(getattr(args, "auth_dir", None))
        store = AuthStore(directory)
        args.run(store, args, _Prompts(getpass_fn, input_fn))
    except Usage as exc:
        _err(str(exc))
        return 2
    except Refused as exc:
        _err(str(exc))
        return 1
    except AuthError as exc:
        _err(_explain(exc.code, args, directory))
        return 1
    except OSError as exc:
        _err("%s%s" % (exc.strerror or exc.__class__.__name__,
                       ": %s" % exc.filename if exc.filename else ""))
        return 1
    return 0


if __name__ == "__main__":
    for _stream in (sys.stdout, sys.stderr):
        try:
            _stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass
    sys.exit(main())
