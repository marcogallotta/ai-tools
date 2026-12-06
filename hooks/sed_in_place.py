#!/usr/bin/env python3
"""Detect `sed -i` / `--in-place` in a shell command line, for redirect-guard.sh.

Words are split with shlex, so quotes and backslashes resolve the way the
shell resolves them: `"-i"`, `\\-i`, `-"i"`, `\\sed` and `s"ed"` all count,
while a read-only `sed -n 1p dish-incident-log.md; git log --oneline` does
not. Only options after a `sed` word in the same simple command are checked.

Exit 0 when an in-place sed is found (or the line can't be parsed), 1 when not.
Usage: sed_in_place.py <command-line>
"""
import os
import re
import shlex
import sys

SEPARATORS = set(";&|()")
IN_PLACE = re.compile(r"^(-[a-zA-Z]*i|--i)")


def has_in_place_sed(line):
    lexer = shlex.shlex(line, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    try:
        words = list(lexer)
    except ValueError:
        return True  # unbalanced quoting: fail closed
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
