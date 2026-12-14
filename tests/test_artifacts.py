"""What counts as a deliverable: the watcher, the runner, and the viewer agree.

`artifacts.KINDS` gates `is_artifact()`, which `watcher._handle()` and
`runner._wrote_anything()` both check; `api.TEXT_SUFFIXES` decides what the
asset viewer renders as text. A suffix in one list and not the other means a
task's deliverable either fires no asset event or cannot be opened.
"""

from pathlib import Path

from dex.api import TEXT_SUFFIXES
from dex.artifacts import KINDS, is_artifact


def test_every_text_suffix_the_viewer_renders_is_an_artifact():
    """DEX-445: `.sql`, `.sh`, `.yaml`, `.cfg` … deliverables fired no watcher
    event and counted as writing nothing, because KINDS missed what
    TEXT_SUFFIXES already rendered as text."""
    missing = TEXT_SUFFIXES - KINDS.keys()
    assert not missing, f"api.TEXT_SUFFIXES has suffixes KINDS rejects: {sorted(missing)}"


def test_code_and_config_suffixes_are_recognised():
    assert KINDS[".sql"] == "code"
    assert KINDS[".sh"] == "code"
    assert KINDS[".yaml"] == "manifest"
    assert KINDS[".srt"] == "captions"
    assert is_artifact(Path("mail/mail-rag-evaluation/schema.sql"))
    assert is_artifact(Path("construction/dex-sql-api/role.sql"))
    assert is_artifact(Path("traduceri/xunixingheqianli-c0005/pipeline/build.sh"))
    # Scratch beside a deliverable is still not a deliverable.
    assert not is_artifact(Path("algorithms/merge-sort/media/videos/schema.sql.tmp"))