"""Guard SQL forms that escaped no-write assertions even when the server tests passed."""

import pytest

from tests._helpers.statements import is_write_statement


@pytest.mark.parametrize(
    ("statement", "writes"),
    [
        ("CREATE TABLE sample (id INT)", True),
        ("DROP TABLE sample", True),
        ("INSERT INTO sample VALUES (1)", True),
        ("UPDATE sample SET id = 2", True),
        ("WITH ids AS (SELECT 1) UPDATE sample SET id = 2", True),
        ("WITH ids AS (SELECT 1) INSERT INTO sample SELECT * FROM ids", True),
        ("WITH gone AS (DELETE FROM sample RETURNING *) SELECT * FROM gone", True),
        (
            "WITH ids AS (SELECT 1) MERGE INTO sample USING ids ON false "
            "WHEN NOT MATCHED THEN INSERT VALUES (1)",
            True,
        ),
        ("-- schema maintenance\nCREATE TABLE sample (id INT)", True),
        ("/* request */ -- owner\nUPDATE sample SET id = 2", True),
        ("WITH ids AS (SELECT 1) SELECT * FROM ids", False),
        ("SELECT id FROM sample", False),
        ("WITH value AS (SELECT 'UPDATE sample SET id = 2') SELECT * FROM value", False),
        ("-- UPDATE sample\nWITH value AS (SELECT 1 /* DELETE */) SELECT * FROM value", False),
    ],
)
def test_write_classification_covers_sql_shapes(statement: str, writes: bool) -> None:
    assert is_write_statement(statement) is writes
