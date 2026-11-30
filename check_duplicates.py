"""Lignes en double dans les datasets customs (tables Snowflake brutes), par mois et par sens.

Une ligne est en double quand une autre ligne de la meme table a exactement les memes valeurs sur
toutes les colonnes de la table (Cut-Off Date, Data Source, Country Reporter, Country Partner,
Trade Direction, Product, Quantity..., HS Code, et les colonnes propres aux tables extrafields
comme Port ou HS Code Description). Les colonnes sont lues dans INFORMATION_SCHEMA pour chaque table.

'all' = les datasets actifs de la plateforme DNext qui portent les labels "All HS codes" et
"Customs" (dnext_catalog.py), hors TOO_LARGE. Chaque ligne porte le nom du dataset et son pays,
lus dans le meme catalogue.

Pour chaque (mois, sens) : nombre de lignes, de lignes uniques, de doublons, valeur avant et apres
suppression des doublons, valeur dupliquee, et les memes en pourcentage (deja x100 : 12.5 = 12,5 %).
Les valeurs sont multipliees par "Value Unit multiplier", en devise d'origine (colonne currencies).

Usage :
    python check_duplicates.py dnexr-dnexr-all-vnm-tf-customs-bilateral-monthly --month 2026-05
    python check_duplicates.py ds1 ds2 --year 2026                # plusieurs datasets, annee complete
    python check_duplicates.py all --from 2025-01 --to 2025-06    # datasets "All HS codes" + "Customs"
    python check_duplicates.py ds1 --month 2026-03 2026-05        # plusieurs mois
    python check_duplicates.py ds1                                # tout l'historique
TOO_LARGE (Eurostat, UN Comtrade : plus d'un milliard de lignes chacun) ne sont verifies que s'ils
sont nommes explicitement, comme toute table customs du schema.
Sorties : duplicates_result.xlsx (feuilles Resume et Detail) et les tables SQL Server
customs_duplicates / customs_duplicates_summary (voir results_db.py).
"""

from __future__ import annotations

import argparse
import datetime as dt
from concurrent.futures import ThreadPoolExecutor

import pandas as pd

from compare_aggregated_sources import _SAFE_DATASET_NAME_RE
from compare_dataset_vs_tradingeconomics import month_range, parse_period
from dnext_catalog import fetch_catalog, with_labels
from results_db import save_run
from snowflake_client import run_query

OUTPUT_FILE = "duplicates_result.xlsx"
DB_TABLE = "customs_duplicates"
DB_SUMMARY_TABLE = "customs_duplicates_summary"
# Datasets multi-pays de plus d'un milliard de lignes : exclus de 'all'.
TOO_LARGE = (
    "dnexr-eurostat-all-eur-tf-customs-bilateral-monthly",
    "dnexr-un-comtrade-all-all-tf-customs-bilateral-weekly",
    "dnexr-un-comtrade-all-all-tf-customs-extrafields-monthly",
)
# Colonnes d'identification, en tete du detail et du resume.
ID_COLUMNS = ["Country", "Country name", "Dataset name", "Dataset"]
# Requetes Snowflake en parallele (une connexion par dataset).
MAX_WORKERS = 4

COLUMNS_QUERY = """
SELECT TABLE_NAME, COLUMN_NAME
FROM INFORMATION_SCHEMA.COLUMNS
WHERE TABLE_SCHEMA = CURRENT_SCHEMA() AND TABLE_NAME IN ({placeholders})
ORDER BY TABLE_NAME, ORDINAL_POSITION
"""

# Les colonnes OBJECT (Trade Direction, Currency) portent leur code dans la cle Code ; une colonne
# texte est prise telle quelle.
_CODE_EXPR = "COALESCE(GET(TRY_PARSE_JSON(TO_VARCHAR({col})), 'Code')::STRING, NULLIF(TRIM(TO_VARCHAR({col})), ''), 'N/A')"

DUPLICATES_QUERY = """
WITH duplicate_groups AS (
    SELECT {columns}, COUNT(*) AS row_count
    FROM "{table}"
    {where}
    GROUP BY ALL
)
SELECT
    DATE_TRUNC('MONTH', "Date Reporter"::DATE) AS "Month",
    {direction} AS "Trade Direction",
    LISTAGG(DISTINCT {currency}, ', ') WITHIN GROUP (ORDER BY {currency}) AS "currencies",
    SUM(row_count) AS "total_rows",
    COUNT(*) AS "unique_rows",
    SUM(row_count - 1) AS "duplicate_rows",
    SUM("Value" * COALESCE("Value Unit multiplier", 1) * row_count) AS "value_before",
    SUM("Value" * COALESCE("Value Unit multiplier", 1)) AS "value_after",
    SUM("Value" * COALESCE("Value Unit multiplier", 1) * (row_count - 1)) AS "duplicated_value"
FROM duplicate_groups
GROUP BY 1, 2
"""

COUNT_COLUMNS = ["total_rows", "unique_rows", "duplicate_rows"]
VALUE_COLUMNS = ["value_before", "value_after", "duplicated_value"]
DETAIL_COLUMNS = (
    ID_COLUMNS + ["Month", "Trade Direction", "status"] + COUNT_COLUMNS + VALUE_COLUMNS
    + ["duplicate_rows_pct", "duplicated_value_pct", "currencies"]
)


def _quote(column: str) -> str:
    return '"' + column.replace('"', '""') + '"'


def selected_months(months: list[str], years: list[str], start: str | None, end: str | None) -> list[dt.date] | None:
    """Mois demandes (--month, --year, --from/--to), tries et sans doublon ; None = tout l'historique."""
    wanted = {m for value in months + years for m in parse_period(value)}
    if start or end:
        if not start:
            raise ValueError("--to sans --from : indiquer le premier mois de l'intervalle")
        wanted.update(month_range(start, end))
    return sorted(wanted) or None


def fetch_columns(datasets: list[str]) -> dict[str, list[str]]:
    """Colonnes de chaque table, dans leur ordre ; une table absente du schema n'est pas dans le dict."""
    placeholders = ", ".join(f"%(t{i})s" for i in range(len(datasets)))
    df = run_query(COLUMNS_QUERY.format(placeholders=placeholders), params={f"t{i}": ds for i, ds in enumerate(datasets)})
    return {table: group["COLUMN_NAME"].tolist() for table, group in df.groupby("TABLE_NAME", sort=False)}


def build_query(table: str, columns: list[str], months: list[dt.date] | None) -> tuple[str, dict]:
    """Requete des doublons de `table` par (mois, sens), et ses parametres."""
    params, where = {}, ""
    if months:
        params = {f"m{i}": m.isoformat() for i, m in enumerate(months)}
        where = "WHERE DATE_TRUNC('MONTH', \"Date Reporter\"::DATE) IN (" + ", ".join(f"TO_DATE(%(m{i})s)" for i in range(len(months))) + ")"
    sql = DUPLICATES_QUERY.format(
        columns=", ".join(_quote(c) for c in columns),
        table=table,
        where=where,
        direction=_CODE_EXPR.format(col='"Trade Direction"'),
        currency=_CODE_EXPR.format(col='"Currency"'),
    )
    return sql, params


def finalize(df: pd.DataFrame, dataset: str) -> pd.DataFrame:
    """Ajoute le dataset, le statut et les pourcentages (x100) au resultat brut d'un dataset."""
    df = df.copy()
    df["Month"] = pd.to_datetime(df["Month"]).dt.date
    for column in COUNT_COLUMNS:
        df[column] = pd.to_numeric(df[column]).astype("int64")
    for column in VALUE_COLUMNS:
        df[column] = pd.to_numeric(df[column]).astype("float64")
    df["Dataset"] = dataset
    df["status"] = df["duplicate_rows"].gt(0).map({True: "DUPLICATES FOUND", False: "NO DUPLICATES"})
    df["duplicate_rows_pct"] = (df["duplicate_rows"] * 100 / df["total_rows"].where(df["total_rows"] != 0)).round(2)
    before = df["value_before"].where(df["value_before"] != 0)
    df["duplicated_value_pct"] = (df["duplicated_value"].abs() * 100 / before.abs()).round(2)
    columns = [c for c in DETAIL_COLUMNS if c not in ID_COLUMNS or c == "Dataset"]  # pays et nom : add_identity
    return df[columns].sort_values(["Month", "Trade Direction"]).reset_index(drop=True)


def summarize(dataset: str, detail: pd.DataFrame | None, status: str = "", note: str = "") -> dict:
    """Une ligne de resume par dataset."""
    if detail is None or detail.empty:
        return {"Dataset": dataset, "status": status or "aucune_ligne", "notes": note}
    found = detail[detail["duplicate_rows"] > 0]
    total_rows, duplicate_rows = int(detail["total_rows"].sum()), int(detail["duplicate_rows"].sum())
    value_before = detail["value_before"].sum()
    months = ", ".join(f"{m:%Y-%m} {d}" for m, d in zip(found["Month"], found["Trade Direction"]))
    return {
        "Dataset": dataset,
        "status": "DUPLICATES FOUND" if duplicate_rows else "NO DUPLICATES",
        "first_month": detail["Month"].min(),
        "last_month": detail["Month"].max(),
        "months_checked": detail["Month"].nunique(),
        "month_directions_with_duplicates": len(found),
        "total_rows": total_rows,
        "duplicate_rows": duplicate_rows,
        "duplicate_rows_pct": round(duplicate_rows * 100 / total_rows, 2) if total_rows else None,
        "duplicated_value": detail["duplicated_value"].sum(),
        "duplicated_value_pct": round(abs(detail["duplicated_value"].sum()) * 100 / abs(value_before), 2) if value_before else None,
        "notes": (months[:1000] + " ...") if len(months) > 1000 else months,
    }


def check_dataset(dataset: str, columns: list[str], months: list[dt.date] | None) -> tuple[pd.DataFrame | None, dict]:
    """Doublons d'un dataset : (detail par mois/sens ou None, ligne de resume)."""
    missing = {"Date Reporter", "Trade Direction", "Value", "Value Unit multiplier", "Currency"} - set(columns)
    if missing:
        return None, summarize(dataset, None, "colonnes_manquantes", ", ".join(sorted(missing)))
    sql, params = build_query(dataset, columns, months)
    raw = run_query(sql, params=params)
    if raw.empty:
        return None, summarize(dataset, None, "aucune_ligne", "aucune ligne sur la periode demandee")
    detail = finalize(raw, dataset)
    return detail, summarize(dataset, detail)


def add_identity(df: pd.DataFrame, catalog: pd.DataFrame) -> pd.DataFrame:
    """Ajoute (ou remplace) pays et nom du dataset, lus dans le catalogue, en tete des colonnes.
    Un dataset absent du catalogue garde ces colonnes vides."""
    names = catalog[ID_COLUMNS].drop_duplicates("Dataset")
    df = df.drop(columns=[c for c in ID_COLUMNS if c != "Dataset" and c in df.columns]).merge(names, on="Dataset", how="left")
    return df[ID_COLUMNS + [c for c in df.columns if c not in ID_COLUMNS]]


def save_excel(detail: pd.DataFrame, summary: pd.DataFrame, path: str) -> None:
    """Feuilles Resume et Detail : filtres, en-tete fige, separateurs de milliers, largeurs ajustees."""
    from openpyxl.utils import get_column_letter

    number_formats = {c: "#,##0" for c in COUNT_COLUMNS + VALUE_COLUMNS}
    number_formats.update({"duplicate_rows_pct": "0.00", "duplicated_value_pct": "0.00"})
    with pd.ExcelWriter(path, engine="openpyxl") as writer:
        for name, df in (("Resume", summary), ("Detail", detail)):
            df.to_excel(writer, index=False, sheet_name=name)
            ws = writer.sheets[name]
            ws.freeze_panes = "A2"
            ws.auto_filter.ref = ws.dimensions
            for i, column in enumerate(df.columns, start=1):
                letter = get_column_letter(i)
                width = max([len(str(column))] + [len(str(v)) for v in df[column].head(500) if pd.notna(v)])
                ws.column_dimensions[letter].width = min(width + 2, 80)
                if column in number_formats:
                    ws.column_dimensions[letter].width = max(ws.column_dimensions[letter].width, 16)
                    for cell in ws[letter][1:]:
                        cell.number_format = number_formats[column]


def main() -> None:
    parser = argparse.ArgumentParser(description="Lignes en double dans les datasets customs, par mois et par sens.")
    parser.add_argument("datasets", nargs="+", help="Un ou plusieurs datasets (tables Snowflake), ou 'all'.")
    parser.add_argument("--month", nargs="+", default=[], metavar="AAAA-MM", help="Mois a verifier (un ou plusieurs).")
    parser.add_argument("--year", nargs="+", default=[], metavar="AAAA", help="Annee(s) complete(s).")
    parser.add_argument("--from", dest="start", metavar="AAAA-MM", help="Premier mois de l'intervalle (AAAA = janvier).")
    parser.add_argument("--to", dest="end", metavar="AAAA-MM", help="Dernier mois (AAAA = decembre ; defaut : mois en cours).")
    parser.add_argument("--output", default=OUTPUT_FILE, help=f"Classeur Excel de sortie (defaut : {OUTPUT_FILE}).")
    args = parser.parse_args()

    try:
        months = selected_months(args.month, args.year, args.start, args.end)
    except ValueError as exc:
        raise SystemExit(str(exc))
    catalog = fetch_catalog()
    if [d.lower() for d in args.datasets] == ["all"]:
        datasets = [ds for ds in with_labels(catalog)["Dataset"] if ds not in TOO_LARGE]
    else:
        datasets = list(dict.fromkeys(args.datasets))
    invalid = [ds for ds in datasets if not _SAFE_DATASET_NAME_RE.match(ds)]
    if invalid:
        raise SystemExit(f"Nom(s) de dataset invalide(s) : {invalid}")
    period = "tout l'historique" if not months else (
        f"{months[0]:%Y-%m}" if len(months) == 1 else f"{len(months)} mois, {months[0]:%Y-%m} -> {months[-1]:%Y-%m}")
    print(f"{len(datasets)} dataset(s), {period}")

    columns = fetch_columns(datasets)
    details, summaries = [], {}
    for ds in datasets:
        if ds not in columns:
            summaries[ds] = summarize(ds, None, "table_introuvable", "table absente du schema Snowflake")

    def run(ds: str) -> tuple[str, pd.DataFrame | None, dict]:
        try:
            return ds, *check_dataset(ds, columns[ds], months)
        except Exception as exc:
            error = str(exc).splitlines()[0][:300] if str(exc) else type(exc).__name__
            return ds, None, summarize(ds, None, "erreur", error)

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        for ds, detail, summary in pool.map(run, [ds for ds in datasets if ds in columns]):
            summaries[ds] = summary
            if detail is not None:
                details.append(detail)
            extra = f"{summary.get('duplicate_rows', 0):,} ligne(s) en double" if detail is not None else summary["notes"]
            print(f"  {summary['status']:<17} {ds} : {extra}")

    summary_df = add_identity(pd.DataFrame([summaries[ds] for ds in datasets]), catalog)
    detail_df = add_identity(pd.concat(details, ignore_index=True), catalog) if details else pd.DataFrame(columns=DETAIL_COLUMNS)
    save_excel(detail_df, summary_df, args.output)
    print(f"\nClasseur Excel (feuilles Resume et Detail) : {args.output}")
    save_run({DB_TABLE: detail_df, DB_SUMMARY_TABLE: summary_df})


if __name__ == "__main__":
    main()
