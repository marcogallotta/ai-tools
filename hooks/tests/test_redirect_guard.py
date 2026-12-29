"""redirect-guard.sh: blocks shell writes that should use Write/Edit."""
import json
import subprocess

import pytest

from conftest import HOOKS_DIR


def decision(command):
    payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": command}})
    out = subprocess.run(
        [str(HOOKS_DIR / "redirect-guard.sh")], input=payload, capture_output=True, text=True, check=True
    ).stdout
    return json.loads(out)["hookSpecificOutput"]["permissionDecision"] if out.strip() else "allow"


@pytest.mark.parametrize("command", [
    "sed -i 's/a/b/' file",
    "sed -Ei 's/a/b/' file",
    "sed -i.bak 's/a/b/' file",
    "sed --in-place 's/a/b/' file",
    "sed --in-place=.bak 's/a/b/' file",
    "sed 's/a;b/c/' -i file",
    "sed -n 1p f && sed -i 's/a/b/' f",
    "cd /tmp; sed -i 's/a/b/' file",
    "sed --in s/a/b/ f",
    "sed --i s/a/b/ f",
    "sed --in-pl s/a/b/ f",
    "'sed' -i s/a/b/ f",
    '"sed" -i s/a/b/ f',
    """sed "s/it's/its/" -i f; echo 'done'""",
    "sed s/a/\\&b/ -i f",
    "sed s/x\\;/y/ -i f",
    'sed s/a/b/ "-i" f',
    "sed s/a/b/ '-i' f",
    'sed "-i" s/a/b/ f',
    "sed '-i.bak' s/a/b/ f",
    'sed s/a/b/ "--in-place" f',
    "sed s/a/b/ \\-i f",
    "\\sed -i s/a/b/ f",
    'sed -"i" s/a/b/ f',
    'sed "-"i s/a/b/ f',
    "sed -\\i s/a/b/ f",
    'sed --"in-place" s/a/b/ f',
    's"ed" -i s/a/b/ f',
    "se'd' -i s/a/b/ f",
    "s\\ed -i s/a/b/ f",
    "s''ed -i s/a/b/ f",
    "echo $(sed -i s/a/b/ f)",
    "ls | xargs sed -i s/a/b/",
    "find . -name x -exec sed -i s/a/b/ {} \\;",
    "/usr/bin/sed -i s/a/b/ f",
    "sed 's/unbalanced -i f",
    "s'ed s/unbalanced/ -i f",
    "echo hi\nsed -i s/a/b/ f",
    "echo hi # note\nsed -i s/a/b/ f",
    "sed \\\n-i s/a/b/ f",
    "git-commit a -m 'Subject\n\nBody' && sed -i s/a/b/ f",
])
def test_blocks_in_place_sed(command):
    assert decision(command) == "deny"


@pytest.mark.parametrize("command", [
    "sed -n 1,5p foo; git log --oneline",
    "sed -n 1,5p foo && ls -li",
    "sed -n 1p foo; grep -i x bar",
    "sed -n 1p dish-incident-log.md",
    "sed -n 1p ~/x/multi-line.md",
    "sed -n 's/-i/x/p' file",
    "sed -n 1p foo | grep -i x",
    "find . -exec sed -n 1p {} \\; -o -iname x",
    "git log --oneline -1",
    "sed -n 1p foo\ngrep -i x bar",
    "sed -n 1p foo # note\ngrep -i x bar",
    "# don't edit\nsed -n 1p foo",
])
def test_allows_read_only_sed(command):
    assert decision(command) == "allow"


@pytest.mark.parametrize("command", [
    'git-commit a.md -m "Subject\n\nBody"',
    'git-commit a.md -m "Subject\n\nExplain why sed -i is blocked"',
    "cat <<EOF\ndon't\nEOF",
    "cat <<'EOF'\nIt's based on parsed data\nEOF",
])
def test_allows_multiline_command_without_sed(command):
    assert decision(command) == "allow"
