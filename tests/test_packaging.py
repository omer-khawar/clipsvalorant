"""What has to be inside the wheel for the package to open a database at all.

`schema_shared.sql` was added to the package and not to `package-data`, so
every `pip install .` produced a copy whose `init_schema` raises
FileNotFoundError on the first database it opens. It hid for as long as it did
because the deployed image copies the source tree to /app as well, and
`python -m clipsvalorant` from there imports that complete copy rather than
the installed one -- so the app worked and anything run from another directory
did not. On the Fly Machine it surfaced as

    FileNotFoundError: .../site-packages/clipsvalorant/schema_shared.sql

eight seconds into a scan, with no account database written.

The contract is therefore about the manifest, not about one filename: any
non-Python file the package reads at runtime has to be declared, and the test
has to notice the next one rather than this one.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PACKAGE = ROOT / "clipsvalorant"


def _declared() -> set[str]:
    with (ROOT / "pyproject.toml").open("rb") as fh:
        data = tomllib.load(fh)
    listed = data["tool"]["setuptools"]["package-data"]["clipsvalorant"]
    return set(listed)


def test_every_sql_file_in_the_package_is_shipped_with_it():
    """A schema the installed copy cannot read is a package that cannot start.

    Globbed rather than listed, so adding `schema_whatever.sql` fails here
    until it is declared, which is the only version of this test that would
    have caught the one that shipped.
    """
    on_disk = {p.name for p in PACKAGE.glob("*.sql")}
    assert on_disk, "no .sql files found - has the package moved?"
    missing = sorted(on_disk - _declared())
    assert not missing, (
        f"these are read at runtime but would not be installed: {missing}"
    )


def test_nothing_is_declared_that_does_not_exist():
    """The other direction, which goes stale silently.

    A stale entry does not break an install, so nothing would ever report it;
    it just makes the manifest a worse description of the package than the
    directory listing is.
    """
    stale = sorted(n for n in _declared() if not (PACKAGE / n).exists())
    assert not stale, f"declared in pyproject.toml but not present: {stale}"


def test_the_schema_files_are_the_ones_db_actually_reads():
    """Tying the manifest to the code, not to a remembered pair of names.

    If `db.py` starts reading a third file the glob above covers it only
    because it happens to end in .sql. This asserts the two paths the module
    resolves are both inside the package directory, which is the assumption
    `package-data` is there to satisfy.
    """
    from clipsvalorant import db

    for path in (db._SCHEMA_PATH, db._SHARED_SCHEMA_PATH):
        assert path.parent == PACKAGE, f"{path} is not inside the package"
        assert path.exists(), f"{path} is missing from the checkout"
        assert path.name in _declared(), f"{path.name} is not in package-data"
