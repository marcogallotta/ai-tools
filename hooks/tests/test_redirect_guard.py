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


# Every real in-place edit found across review rounds of PR 530 that the
# original regex denied must stay denied.
@pytest.mark.parametrize("command", [
    "sed -i 's/a/b/' file",
    "sed -Ei 's/a/b/' file",
    "sed -i.bak 's/a/b/' file",
    "sed -i'' s/a/b/ f",
    "sed -ni s/a/b/ f",
    "sed -n -i s/a/b/ f",
    "sed --in-place 's/a/b/' file",
    "sed --in-place=.bak 's/a/b/' file",
    "sed --in s/a/b/ f",
    "sed --i s/a/b/ f",
    "sed 's/a;b/c/' -i file",
    """sed "s/it's/its/" -i f; echo 'done'""",
    "sed s/a/\\&b/ -i f",
    "sed s/x\\;/y/ -i f",
    'sed s/a/b/ "-i" f',
    "sed s/a/b/ '-i' f",
    "sed '-i.bak' s/a/b/ f",
    'sed s/a/b/ "--in-place" f',
    "sed s/a/b/ \\-i f",
    "\\sed -i s/a/b/ f",
    "'sed' -i s/a/b/ f",
    "sed${IFS}-i${IFS}s/a/b/${IFS}f",
    "s=sed; $s -i s/a/b/ f",
    "sed $(echo s/a/b/) -i f",
    "sed -n 1p f && sed -i 's/a/b/' f",
    "cd /tmp; sed -i 's/a/b/' file",
    "echo $(sed -i s/a/b/ f)",
    "ls | xargs sed -i s/a/b/",
    "find . -name x -exec sed -i s/a/b/ {} \\;",
    "/usr/bin/sed -i s/a/b/ f",
])
def test_blocks_in_place_sed(command):
    assert decision(command) == "deny"


@pytest.mark.parametrize("command", [
    "sed -n 1,5p foo; git log --oneline",
    "sed -n 1p dish-incident-log.md",
    "sed -n 1p ~/x/multi-line.md",
    "sed -n 257,380p destructive-op-guard; git -C ~/ai-tools log --oneline -5",
    "sed -n 1p foo | grep -i x",
    "git log --oneline -1",
])
def test_allows_read_only_sed(command):
    assert decision(command) == "allow"
