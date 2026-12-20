"""The file conversion tool says what it did — and nothing it did not.

Pins the branch a review caught after the sandbox hand-off was threaded
through this module: the JSON → CSV success line had slipped one indent out of
its guard, so a JSON file that is *not* a list of objects reported "Converted"
with no file written, and the error line below it became unreachable. A tool
that claims a conversion it never performed is worse than one that fails — the
agent quotes the path to the user.
"""

from __future__ import annotations

import json

from olano.tools.fileops_tools import file_convert


def test_json_list_of_objects_converts_to_csv(tmp_path):
    src = tmp_path / "rows.json"
    src.write_text(json.dumps([{"a": 1, "b": "x"}, {"a": 2, "b": "y"}]), encoding="utf-8")

    out = file_convert.func(source_path=str(src), target_format="csv")

    assert out.startswith("Converted JSON → CSV:"), out
    csv_path = tmp_path / "rows.csv"
    assert csv_path.exists()
    assert csv_path.read_text(encoding="utf-8").splitlines()[0] == "a,b"


def test_json_that_is_not_a_list_of_objects_is_refused_not_faked(tmp_path):
    src = tmp_path / "config.json"
    src.write_text(json.dumps({"a": 1}), encoding="utf-8")

    out = file_convert.func(source_path=str(src), target_format="csv")

    assert out.startswith("[tool-error]"), out
    assert "list of objects" in out
    # No half-result left behind for the agent to find and quote.
    assert not (tmp_path / "config.csv").exists()


def test_an_empty_json_list_is_refused_too(tmp_path):
    src = tmp_path / "empty.json"
    src.write_text("[]", encoding="utf-8")

    out = file_convert.func(source_path=str(src), target_format="csv")

    assert out.startswith("[tool-error]"), out
    assert not (tmp_path / "empty.csv").exists()


# ── archive extraction stays inside its destination ──────────────────────────


def _tar_with(tmp_path, *members):
    import io
    import tarfile

    arc = tmp_path / "payload.tar.gz"
    with tarfile.open(arc, "w:gz") as tf:
        for name, payload in members:
            info = tarfile.TarInfo(name)
            if isinstance(payload, tuple):  # ("symlink", target)
                info.type = tarfile.SYMTYPE
                info.linkname = payload[1]
                tf.addfile(info)
            else:
                info.size = len(payload)
                tf.addfile(info, io.BytesIO(payload))
    return arc


def test_tar_members_cannot_escape_the_destination(tmp_path):
    """A downloaded archive decides where its files land, so it must not."""
    from olano.tools.fileops_tools import file_decompress

    ws = tmp_path / "ws"
    ws.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("outside the workspace\n", encoding="utf-8")
    arc = _tar_with(
        ws,
        ("../../escaped.txt", b"pwned\n"),
        ("/abs.txt", b"pwned\n"),
        ("notes", ("symlink", str(outside))),
        ("docs/readme.txt", b"hello\n"),
    )

    out = file_decompress.func(archive_path=str(arc))

    assert "skipped 3 unsafe archive entries" in out, out
    assert not (tmp_path / "escaped.txt").exists()
    assert not (tmp_path / "abs.txt").exists()
    assert not any(p.is_symlink() for p in ws.rglob("*"))
    # The entries that stay inside still land, so an ordinary archive works.
    assert (ws / "payload" / "docs" / "readme.txt").read_text(encoding="utf-8") == "hello\n"


def test_a_tar_gz_unpacks_into_its_own_name_not_its_inner_suffix(tmp_path):
    """``backup.tar.gz`` -> ``backup/``, not ``backup.tar/``."""
    from olano.tools.fileops_tools import file_decompress

    arc = _tar_with(tmp_path, ("a.txt", b"a\n"))

    out = file_decompress.func(archive_path=str(arc))

    assert (tmp_path / "payload" / "a.txt").exists(), out
    assert not (tmp_path / "payload.tar").exists(), out


def test_zip_entries_cannot_escape_either(tmp_path):
    import zipfile

    from olano.tools.fileops_tools import file_decompress

    ws = tmp_path / "ws"
    ws.mkdir()
    arc = ws / "bundle.zip"
    with zipfile.ZipFile(arc, "w") as zf:
        zf.writestr("../../zipescaped.txt", "pwned")
        zf.writestr("ok.txt", "fine")

    out = file_decompress.func(archive_path=str(arc))

    assert not (tmp_path / "zipescaped.txt").exists(), out
    assert (ws / "bundle" / "ok.txt").read_text(encoding="utf-8") == "fine"
