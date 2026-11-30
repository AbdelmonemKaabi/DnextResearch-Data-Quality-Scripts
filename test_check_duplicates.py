"""Tests (script autonome, sans framework ni Snowflake) pour check_duplicates.py.

Usage : python test_check_duplicates.py
Sort avec le code 1 si une assertion echoue.
"""

from __future__ import annotations

import datetime as dt

import pandas as pd

from check_duplicates import ID_COLUMNS, add_identity, build_query, check_dataset, finalize, selected_months, summarize
from dnext_catalog import catalog_frame, with_labels

MAY = dt.date(2026, 5, 1)


def test_mois_selectionnes() -> None:
    assert selected_months([], [], None, None) is None, "Rien de choisi : tout l'historique"
    assert selected_months(["2026-05", "2026-03", "2026-05"], [], None, None) == [dt.date(2026, 3, 1), MAY]
    assert len(selected_months([], ["2025"], None, None)) == 12
    assert selected_months([], [], "2025-11", "2026-01") == [dt.date(2025, 11, 1), dt.date(2025, 12, 1), dt.date(2026, 1, 1)]
    try:
        selected_months([], [], None, "2026-01")
        raise AssertionError("--to sans --from refuse")
    except ValueError:
        pass
    print("OK  test_mois_selectionnes")


def test_requete() -> None:
    sql, params = build_query("ds-x", ["Cut-Off Date", "Port", 'Odd"Name'], [MAY])
    assert '"Cut-Off Date", "Port", "Odd""Name", COUNT(*) AS row_count' in sql, sql
    assert 'FROM "ds-x"' in sql and "IN (TO_DATE(%(m0)s))" in sql and params == {"m0": "2026-05-01"}, sql
    sql_all, params_all = build_query("ds-x", ["Port"], None)
    assert "WHERE" not in sql_all and params_all == {}, "Sans mois : pas de filtre de date"
    print("OK  test_requete")


def test_statut_et_pourcentages() -> None:
    raw = pd.DataFrame([
        {"Month": "2026-05-01", "Trade Direction": "Import", "currencies": "USD", "total_rows": 100, "unique_rows": 80,
         "duplicate_rows": 20, "value_before": 1000.0, "value_after": 875.0, "duplicated_value": 125.0},
        {"Month": "2026-05-01", "Trade Direction": "Export", "currencies": "USD", "total_rows": 50, "unique_rows": 50,
         "duplicate_rows": 0, "value_before": 0.0, "value_after": 0.0, "duplicated_value": 0.0},
    ])
    detail = finalize(raw, "ds")
    assert detail["Trade Direction"].tolist() == ["Export", "Import"], "Trie par mois puis sens"
    imp = detail.iloc[1]
    assert imp["status"] == "DUPLICATES FOUND" and imp["duplicate_rows_pct"] == 20.0 and imp["duplicated_value_pct"] == 12.5, imp
    exp = detail.iloc[0]
    assert exp["status"] == "NO DUPLICATES" and exp["duplicate_rows_pct"] == 0.0 and pd.isna(exp["duplicated_value_pct"]), exp
    summary = summarize("ds", detail)
    assert summary["status"] == "DUPLICATES FOUND" and summary["duplicate_rows"] == 20 and summary["total_rows"] == 150, summary
    assert summary["duplicate_rows_pct"] == 13.33 and summary["notes"] == "2026-05 Import", summary
    print("OK  test_statut_et_pourcentages")


def _item(code, name, location, labels, active=True):
    return {"code": code, "name": name, "active": active, "location": location,
            "labels": [{"name": label, "type": "dataset"} for label in labels]}


def test_catalogue_labels_et_pays() -> None:
    """'all' = datasets actifs avec les deux labels ; pays et nom ajoutes en tete, vides si inconnus."""
    catalog = catalog_frame([
        _item("ds-per", " Peru customs ", {"code": "PER", "name": "Peru"}, ["All HS codes", "Customs", "to fix"]),
        _item("ds-meat", "Meat", {"code": "BRA", "name": "Brazil"}, ["Customs"]),
        _item("ds-old", "Old", None, ["All HS codes", "Customs"], active=False),
    ])
    assert with_labels(catalog)["Dataset"].tolist() == ["ds-per"], catalog
    df = add_identity(pd.DataFrame([{"Dataset": "ds-per", "status": "NO DUPLICATES"}, {"Dataset": "ds-x", "status": "erreur"}]), catalog)
    assert list(df.columns[:4]) == ID_COLUMNS, df.columns
    assert df.loc[0, ["Country", "Country name", "Dataset name"]].tolist() == ["PER", "Peru", "Peru customs"], df
    assert df.loc[1, ["Country", "Dataset name"]].isna().all(), "Dataset hors catalogue : pays et nom vides"
    print("OK  test_catalogue_labels_et_pays")


def test_colonnes_manquantes() -> None:
    detail, summary = check_dataset("ds", ["Cut-Off Date", "Value"], None)
    assert detail is None and summary["status"] == "colonnes_manquantes" and "Date Reporter" in summary["notes"], summary
    print("OK  test_colonnes_manquantes")


if __name__ == "__main__":
    tests = [test_mois_selectionnes, test_requete, test_statut_et_pourcentages, test_catalogue_labels_et_pays, test_colonnes_manquantes]
    failures = []
    for test in tests:
        try:
            test()
        except AssertionError as exc:
            failures.append(test.__name__)
            print(f"FAIL {test.__name__}: {exc}")
    print(f"\n{len(tests) - len(failures)}/{len(tests)} tests passes")
    if failures:
        raise SystemExit(1)
