#!/usr/bin/env python3
"""PreToolUse hook: stop git commands that break the repo's rules.

Permission rules can't express "force-push, but only with a lease", and the
docs tell contributors to re-sign their own branch with --force-with-lease.
This hook allows that and blocks a bare --force, skipped hooks and changes
to commit signing. Pushes to main are the pre-push hook's (tools/verify.py),
which knows the remote and every ref, so a push waits until `just setup` has
installed it. Like the permission rules it reads command text, so it is an
accident guard, not a security boundary.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

CONFIG_OPTIONS_WITH_VALUE = {"-f", "--file", "--blob", "-t", "--type", "--default", "--comment"}
READ_ONLY = {"grep", "log", "show", "diff", "blame", "shortlog"}  # may search for any text
SIGNING_KEYS = re.compile(r"^(commit|tag|rebase)\.gpgsign$|^gpg\.|^user\.signingkey$", re.I)
SIGNING_SECTIONS = re.compile(r"^(commit|tag|rebase|gpg|user)(\.|$)", re.I)
HOOKS_KEY = re.compile(r"^core\.hookspath$", re.I)
# Environment that turns hooks or signing off for the git command it is set on:
# git's own config variables, and pre-commit's SKIP.
RISKY_ENV = re.compile(
    r"^(GIT_CONFIG_(COUNT|KEY_\d+|VALUE_\d+|PARAMETERS|GLOBAL|SYSTEM|NOSYSTEM)|SKIP)(=|$)"
)
# Short options of git commit that take a value, so a cluster like -nm stops there.
COMMIT_VALUE_SHORT = set("mFcCtSu")
# Options whose value is the next word, which may look like a flag: -m "-nm is caught".
OPTIONS_WITH_VALUE = {
    "commit": {"-m", "--message", "-F", "--file", "-C", "--reuse-message", "-c",
               "--reedit-message", "-t", "--template", "--author", "--date", "--trailer",
               "--fixup", "--squash", "--cleanup"},
    "push": {"-o", "--push-option", "--repo", "--receive-pack", "--exec"},
}  # fmt: skip


# Commands that run the rest of their words as a command, and the options of
# theirs that take a value.
WRAPPERS = {
    "env": {"-u", "--unset", "-C", "--chdir", "-S", "--split-string"},
    "timeout": {"-s", "--signal", "-k", "--kill-after"},
    "nice": {"-n", "--adjustment"},
    "nohup": set(),
    "command": set(),
    "exec": set(),
    "time": set(),
    "sudo": {"-u", "-g", "-C", "-D", "-h", "-p", "-U"},
    "xargs": {"-I", "-J", "-L", "-R", "-S", "-n", "-P", "-s", "-d", "-E", "-a", "--delimiter",
              "--arg-file", "--max-args", "--max-lines", "--max-procs", "--max-chars", "--eof",
              "--replace"},
    "watch": {"-n", "--interval"},
}  # fmt: skip
SHELLS = {"sh", "bash", "zsh", "dash"}
KEYWORDS = {"if", "then", "else", "elif", "do", "while", "until", "!", "{"}  # if x; then git ...
SHELL_C_RE = re.compile(r"^-[a-zA-Z]*c[a-zA-Z]*$")  # -c, and clusters like -lc or -xc


def unwrap(words: list[str]) -> list[list[str]]:
    """Strip wrappers like `timeout 60`; open up `sh -c '...'`.

    Env assignments (FOO=bar git ...) stay in front of the command they apply to.
    """
    assigned: list[str] = []
    while words:
        name = os.path.basename(words[0])
        if re.match(r"^\w+=", words[0]):
            assigned.append(words[0])
            words = words[1:]
        elif words[0] in KEYWORDS:  # if x; then git ...
            words = words[1:]
        elif name in WRAPPERS:
            rest, with_value = words[1:], WRAPPERS[name]
            while rest and (rest[0].startswith("-") or re.match(r"^\w+=", rest[0])):
                if re.match(r"^\w+=", rest[0]):
                    assigned.append(rest[0])
                rest = rest[2:] if rest[0] in with_value else rest[1:]
            if name == "timeout" and rest:
                rest = rest[1:]  # the duration
            words = rest
        elif name == "eval":
            return segments(" ".join(words[1:]))
        elif name in SHELLS and (
            flag := next((i for i, w in enumerate(words[1:-1], 1) if SHELL_C_RE.match(w)), 0)
        ):
            return segments(words[flag + 1])
        else:
            return [[*assigned, name, *words[1:]]]
    return []


OPERATORS = "();<>|&\n"


# A heredoc start: <<EOF, <<-EOF, <<'EOF' or <<"EOF". Its body is text, but
# substitutions in it still run unless the delimiter is quoted.
HEREDOC_RE = re.compile(r"<<-?[ \t]*(['\"]?)([A-Za-z_]\w*)\1")
PIPE_TO_SHELL_RE = re.compile(r"\|\s*(?:\S+=\S*\s+)*(?:\S*/)?(?:sh|bash|zsh|dash)(?:\s+-\w+)*\s*$")


def substitutions(
    command: str, closing: str = "", *, text: bool = False
) -> tuple[str, list[str], int]:
    """Replace each $(...) and `...` outside single quotes with one word.

    Returns the command with those words, the commands that were inside (each
    is checked on its own, so the outer command keeps its arguments), and
    where the scan stopped: at an unmatched `closing` (")" or "`") or the end.
    Quoted text, comments and quoted heredoc bodies are never read as commands.
    With text (an unquoted heredoc body) quotes and # are plain characters.
    """
    out: list[str] = []
    inner: list[str] = []
    quote, depth, i = "", 0, 0
    heredocs: list[tuple[str, bool, bool]] = []
    while i < len(command):
        char = command[i]
        if quote == "'":
            quote = "" if char == "'" else quote
        elif char == "\\":
            out.append(command[i : i + 2])
            i += 2
            continue
        elif char == "'" and not quote and not text:
            quote = "'"
        elif char == '"' and not text:
            quote = "" if quote else '"'
        elif char == closing == "`" or (char == closing == ")" and not quote and not depth):
            break
        elif char in "()" and not quote:
            depth += 1 if char == "(" else -1
        elif (
            char == "#"
            and not quote
            and not text
            and (i == 0 or command[i - 1] in " \t" + OPERATORS)
        ):
            end = command.find("\n", i)
            i = len(command) if end < 0 else end
            continue
        elif (
            not quote
            and not text
            and command[i - 1 : i] != "<"
            and (heredoc := HEREDOC_RE.match(command, i))
        ):
            # bash <<'EOF' runs its body: that body is commands, whatever the quoting.
            command_words = re.split(r"[;|&(\n]", "".join(out))[-1].split()
            script = any(
                next((x for x in w if not re.match(r"^\w+=", x)), "") in SHELLS
                for w in unwrap(command_words)
            )
            heredocs.append((heredoc.group(2), bool(heredoc.group(1)), script))
            out.append(heredoc.group(0))
            i = heredoc.end()
            continue
        elif char == "\n" and not quote and heredocs:
            out.append(char)
            i += 1
            line_text = "".join(out).rsplit("\n", 2)[-2]
            piped = bool(PIPE_TO_SHELL_RE.search(line_text))  # cat <<'EOF' | bash
            for delimiter, quoted, script in heredocs:  # each body, up to its delimiter line
                script = script or piped
                body: list[str] = []
                while i < len(command):
                    end = command.find("\n", i)
                    end = len(command) if end < 0 else end
                    line, i = command[i:end], end + 1
                    if line.lstrip("\t") == delimiter:
                        break
                    body.append(line)
                if script:
                    inner.append("\n".join(body))
                elif not quoted:
                    inner += substitutions("\n".join(body), text=True)[1]
            heredocs = []
            continue
        elif command.startswith("$((", i):  # arithmetic: 1<<b in it is no heredoc
            start = i + 3
            arithmetic, subs, length = substitutions(command[start:], ")", text=True)
            inner += subs
            out.append(f"$(({arithmetic}))")
            i = start + length + 2
            continue
        elif char == "`" or command.startswith("$(", i):
            start = i + (1 if char == "`" else 2)
            length = substitutions(command[start:], "`" if char == "`" else ")")[2]
            inner.append(command[start : start + length])
            out.append("_sub_")
            i = start + length + 1
            continue
        out.append(char)
        i += 1
    return "".join(out), inner, i


def segments(command: str) -> list[list[str]]:
    """Split a shell command into simple commands, as word lists."""
    command = re.sub(r"(?<!\\)((?:\\\\)*)\\\r?\n", r"\1", command)  # line continuations
    command, inner, _ = substitutions(command)
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=OPERATORS)
        lexer.whitespace, lexer.whitespace_split = " \t\r", True
        lexer.commenters = ""  # substitutions() already dropped the comments
        tokens = list(lexer)
    except ValueError:  # unbalanced quotes: split on the operators and words
        tokens = re.split(r"([;|&()\n]+)|\s+", command)
    words: list[list[str]] = []
    current: list[str] = []
    before: list[list[str]] = []  # the command's substitutions
    target = False  # the next word is a redirection's file, not an argument
    herestring = False  # the next word is a here-string's text
    echoed: list[str] = []  # what echo or printf wrote into a pipe
    for token in [*tokens, ";"]:
        if not token:
            continue
        if set(token) <= set(OPERATORS):
            if set(token) & set(";|()\n") or token in ("&", "&&"):
                simple = unwrap(current)
                if echoed and any(bare_shell(w) for w in simple):  # echo '...' | bash
                    simple += segments(" ".join(echoed))
                piped = simple[-1:] if token == "|" else []
                echoed = piped[0][1:] if piped and piped[0][:1] in (["echo"], ["printf"]) else []
                words += before + simple
                before, current = [], []
            elif current and current[-1].isdigit():  # the 2 of 2>&1 is no argument
                current.pop()
            # <( and >( start a command (process substitution), not a file name.
            target = bool(set(token) & set("<>")) and not set(token) & set("()")
            herestring = token == "<<<"
            continue
        for _ in range(min(token.count("_sub_"), len(inner))):
            before += segments(inner.pop(0))
        if target:
            if herestring and any(bare_shell(w) for w in unwrap(current)):  # bash <<< '...'
                before += segments(token)
            target = herestring = False
            continue
        current.append(token)
    return words + [w for sub in inner for w in segments(sub)]


def bare_shell(words: list[str]) -> bool:
    """Whether this runs a shell that reads its commands from stdin."""
    words = [w for w in words if not re.match(r"^\w+=", w)]
    return bool(words) and words[0] in SHELLS and all(w.startswith("-") for w in words[1:])


def positional(args: list[str], with_value: set[str]) -> list[str]:
    """Return the arguments that are not options or option values."""
    out, skip = [], False
    for arg in args:
        if skip:
            skip = False
        elif arg in with_value:
            skip = True
        elif not arg.startswith("-"):
            out.append(arg)
    return out


def short_flag(arg: str, flag: str, with_value: set[str]) -> bool:
    """Whether a short option cluster such as -anm holds flag before any option with a value."""
    if not re.match(r"^-[a-zA-Z]", arg):
        return False
    for char in arg[1:]:
        if char == flag:
            return True
        if char in with_value:
            return False
    return False


def options(args: list[str], with_value: set[str]) -> list[str]:
    """Return the option words of args, skipping the values of with_value options, up to --."""
    out, skip = [], False
    for arg in args:
        if skip:
            skip = False
        elif arg == "--":
            break
        elif arg.startswith("-"):
            out.append(arg)
            # -m msg, and a short cluster that ends in a value option, like -am msg
            skip = arg in with_value or bool(
                re.match(r"^-[a-zA-Z]+$", arg) and f"-{arg[-1]}" in with_value
            )
    return out


def pre_push_installed(cwd: str | None) -> bool:
    """Whether this ha-nanit checkout has the pre-push hook from `just setup`.

    True outside ha-nanit, and outside a repo, where git push has its own answer.
    """

    def git(*args: str) -> str:
        result = subprocess.run(
            ["git", *args], cwd=cwd, capture_output=True, text=True, check=False
        )
        return result.stdout.strip() if result.returncode == 0 else ""

    top = git("rev-parse", "--show-toplevel")
    if not top or not (Path(top) / "tools" / "verify.py").is_file():
        return True
    hook = Path(cwd or os.getcwd(), git("rev-parse", "--git-path", "hooks"), "pre-push")
    return hook.is_file() and "verify.py pre-push" in hook.read_text(errors="replace")


def problem(words: list[str], cwd: str | None = None) -> str | None:
    """Why this git command is not allowed, or None."""
    assigned = []
    while words and re.match(r"^\w+=", words[0]):
        assigned.append(words[0])
        words = words[1:]
    exported = words[:1] in (["export"], ["declare"], ["typeset"])
    risky = next((a for a in assigned + words[1:] if RISKY_ENV.match(a)), None)
    if exported and risky:
        return f"Exporting `{risky.split('=')[0]}` would skip hooks or change signing for git."
    if not words or words[0] != "git":
        return None
    args = words[1:]
    configs = []
    while args and args[0].startswith("-"):  # git -C dir -c key=value <subcommand>
        option = args.pop(0)
        if option in ("-C", "-c", "--config-env") and args:
            value = args.pop(0)
            if option == "-C":
                cwd = os.path.join(cwd or os.getcwd(), value)
            else:
                configs.append(value)
        elif option.startswith("--config-env="):
            configs.append(option.split("=", 1)[1])
    if not args:
        return None
    sub, rest = args[0], args[1:]
    if sub in READ_ONLY:
        return None

    if risky := next((a for a in assigned if RISKY_ENV.match(a)), None):
        return f"`{risky.split('=')[0]}` would skip hooks or change signing for git."
    for value in configs:
        key = value.split("=", 1)[0]
        if SIGNING_KEYS.search(key):
            return f"`-c {value}` changes commit signing. Commits must stay signed."
        if HOOKS_KEY.search(key):
            return f"`-c {value}` skips the repo's git hooks."

    if sub == "config":
        words_ = positional(rest, CONFIG_OPTIONS_WITH_VALUE)
        actions = ("set", "unset", "get", "list", "remove-section", "rename-section", "edit")
        action = words_.pop(0) if words_ and words_[0] in actions else ""
        reads = {"--get", "--get-all", "--get-regexp", "--get-urlmatch", "--list", "-l"}
        writes = not reads & set(rest) and (
            action in ("set", "unset", "remove-section", "rename-section", "edit")
            or (not action and len(words_) > 1)
            or "-e" in rest
            or any(a.startswith(("--unset", "--replace-all", "--add", "--rename-section",
                                 "--remove-section", "--edit")) for a in rest)
        )  # fmt: skip
        sections = action.endswith("-section") or any(
            a.startswith(("--remove-section", "--rename-section")) for a in rest
        )
        signing = SIGNING_SECTIONS if sections else SIGNING_KEYS
        if writes and (not words_ or signing.search(words_[0])):
            return "Changing signing config is not allowed. Use the host's signing as it is."
        unsets = action == "unset" or any(a.startswith("--unset") for a in rest)
        if writes and not unsets and words_ and HOOKS_KEY.search(words_[0]):
            return "Changing core.hooksPath skips the repo's git hooks."
    flags = options(rest, OPTIONS_WITH_VALUE.get(sub, set()))
    # git takes any unique prefix of a long option: --no-veri is --no-verify.
    if any(len(a) >= len("--no-veri") and "--no-verify".startswith(a) for a in flags) or (
        sub == "commit" and any(short_flag(a, "n", COMMIT_VALUE_SHORT) for a in flags)
    ):
        return "Skipping git hooks is not allowed; fix what the hook reports."
    if any(len(a) >= len("--no-g") and "--no-gpg-sign".startswith(a) for a in flags):
        return "Commits must be signed; drop --no-gpg-sign."
    if sub == "push":
        bare = "--force" in flags or any(re.match(r"^-[a-zA-Z]*f", a) for a in flags)
        plus = any(a.startswith("+") for a in rest if not a.startswith("-"))
        if bare or plus:
            return "Use --force-with-lease, and only on a branch you created."
        if {"--all", "--mirror", "--branches"} & set(flags):
            return "Push one branch at a time; --all and --mirror push main too."
        if not pre_push_installed(cwd):
            return (
                "Run `just setup` first: its pre-push hook checks that every commit is signed "
                "and stops pushes to main."
            )
    return None


def main() -> int:
    """Exit 2 with the reason on stderr to block the command.

    Only exit 2 blocks, so a crash would let the command through: block then too.
    """
    try:
        data = json.load(sys.stdin)
        command = data.get("tool_input", {}).get("command", "")
        cwd, reason = data.get("cwd"), None
        for words in segments(command):
            if reason := problem(words, cwd):
                break
    except Exception as err:  # noqa: BLE001
        reason = f"the check itself failed ({err!r}), so the command is blocked to be safe."
    if reason:
        sys.stderr.write(f"Blocked by .claude/hooks/guard-git.py: {reason}\n")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
