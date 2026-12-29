#!/usr/bin/env python3
"""Detect `sed -i` / `--in-place` in a shell command, for redirect-guard.sh.

Words are split with shlex, so quotes and backslashes resolve the way the
shell resolves them: `"-i"`, `\\-i`, `-"i"`, `\\sed` and `s"ed"` all count,
while a read-only `sed -n 1p dish-incident-log.md; git log --oneline` does
not. Only options after a `sed` word in the same simple command are checked;
an unquoted newline ends a command like `;` does. Heredoc bodies are not
recognized and are parsed as commands.

Exit 0 when an in-place sed is found (or the command mentions sed but
can't be parsed), 1 when not.
Usage: sed_in_place.py <command>
"""
import io
import os
import re
import shlex
import sys

SEPARATORS = set(";&|()\n")
IN_PLACE = re.compile(r"^(-[a-zA-Z]*i|--i)")


class CommandText(io.StringIO):
    """shlex skips a comment with readline(); keep the newline that ends it."""

    def readline(self, *args):
        line = super().readline(*args)
        if line.endswith("\n"):
            self.seek(self.tell() - 1)
        return line


def has_in_place_sed(command):
    command = command.replace("\\\n", "")  # line continuations
    lexer = shlex.shlex(CommandText(command), posix=True, punctuation_chars="();<>|&\n")
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    try:
        words = list(lexer)
    except ValueError:
        # Unbalanced quoting: fail closed, but only if sed could be involved.
        return re.search(r"\bsed\b", re.sub(r"[\"'\\]", "", command)) is not None
    in_sed = False
    for word in words:
        if word and set(word) <= SEPARATORS:
            in_sed = False
        elif os.path.basename(word.lstrip("$")) == "sed":
            in_sed = True
        elif in_sed and IN_PLACE.match(word):
            return True
    return False


if __name__ == "__main__":
    sys.exit(0 if has_in_place_sed(sys.argv[1] if len(sys.argv) > 1 else "") else 1)
