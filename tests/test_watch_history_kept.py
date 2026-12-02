"""The bot never deletes a viewer's dated watch history.

`points_watchtime_converted` says how many watched minutes were already paid in
points, and it is also the only dated record of when someone watched, which the
dashboard's GET /api/v1/watchtime/user sums for a streamer's site. The startup
merge of cross-platform balances and /updatekick both used to delete rows from it.

bot.py connects to Discord and a database on import, so it is read, not imported;
the merge is compiled out of it and run against a recording connection.
"""

import ast
import pathlib
import re
from contextlib import contextmanager
from unittest.mock import MagicMock

SOURCE = (pathlib.Path(__file__).resolve().parent.parent / "bot.py").read_text(encoding="utf-8")
LEDGER = "points_watchtime_converted"


def function_source(name):
    for node in ast.walk(ast.parse(SOURCE)):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return ast.get_source_segment(SOURCE, node)
    raise AssertionError(f"{name} is not in bot.py")


def test_nothing_in_the_bot_deletes_ledger_rows():
    assert not re.search(rf"(DELETE\s+FROM|TRUNCATE(\s+TABLE)?|DROP\s+TABLE(\s+IF\s+EXISTS)?)\s+{LEDGER}", SOURCE, re.I)


def test_the_startup_merge_folds_balances_and_leaves_the_ledger_alone():
    statements = []

    class Conn:
        def execute(self, sql, params=None):
            flat = " ".join(sql.split())
            statements.append(flat)
            result = MagicMock()
            result.fetchall.return_value = [(4242, 111, ["zed", "abe"])] if "FROM links" in flat else []
            result.fetchone.return_value = (30, 40, 10)
            return result

    class Engine:
        @contextmanager
        def begin(self):
            yield Conn()

    logger = MagicMock()
    scope = {"engine": Engine(), "text": lambda sql: sql, "logger": logger}
    exec(function_source("_merge_cross_platform_points"), scope)  # nosec B102
    scope["_merge_cross_platform_points"]()

    logger.warning.assert_not_called()  # a failure inside is only logged
    assert any(s.startswith("UPDATE user_points SET points = points + :p") for s in statements)
    assert any(s.startswith("DELETE FROM user_points") for s in statements)
    assert not any(LEDGER in s for s in statements)


def test_a_rename_always_moves_the_ledger_with_the_minutes():
    rename = next(
        ast.get_source_segment(SOURCE, n)
        for n in ast.walk(ast.parse(SOURCE))
        if isinstance(n, ast.AsyncFunctionDef) and f"UPDATE {LEDGER}" in (ast.get_source_segment(SOURCE, n) or "")
    )
    step = rename.split("# 7. ")[1].split("# 8. ")[0]
    assert f"UPDATE {LEDGER}" in step
    # Not only when the new name has no rows of its own.
    assert "else:" not in step and "SELECT COUNT" not in step
