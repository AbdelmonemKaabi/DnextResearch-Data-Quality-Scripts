"""Catalogue des datasets de la plateforme DNext : code, nom, pays et labels.

Lit GET /data/datasets de l'API (section `dnext` de cred.yaml) avec les relations `labels` et
`location`. Authentification par cle d'API (variable DNEXT_API_KEY ou cle `api_key` de la section
`dnext`), sinon par email/mot de passe de la section `dnext` (POST /auth/custom-login).
Ni la cle, ni le mot de passe, ni le jeton ne sont affiches.
"""

from __future__ import annotations

import os

import pandas as pd
import requests
import yaml

CRED_FILE = "cred.yaml"
# Labels de la plateforme qui designent un dataset customs complet (tous les codes HS).
CUSTOMS_LABELS = ("All HS codes", "Customs")
CATALOG_COLUMNS = ["Dataset", "Dataset name", "Country", "Country name", "labels", "active"]


def _session(path: str = CRED_FILE) -> tuple[requests.Session, str]:
    """Session authentifiee sur l'API DNext, et son URL de base."""
    with open(path, encoding="utf-8") as f:
        cfg = yaml.safe_load(f)["dnext"]
    base = cfg["base_url"].rstrip("/")
    session = requests.Session()
    session.headers.update({"Origin": cfg["origin"], "Referer": cfg["referer"], "Content-Type": "application/json"})
    api_key = os.environ.get("DNEXT_API_KEY") or cfg.get("api_key")
    if api_key:
        response = session.post(f"{base}/auth/api-key/exchange", json={"organization": cfg["org"]},
                                headers={"X-API-Key": api_key}, timeout=30)
    else:
        response = session.post(f"{base}/auth/custom-login", params={"org": cfg["org"]},
                                json={"email": cfg["email"], "password": cfg["password"], "organization": cfg["org"]}, timeout=30)
    if not response.ok:
        raise RuntimeError(f"Connexion a l'API DNext refusee (HTTP {response.status_code})")
    session.headers["Authorization"] = f"Bearer {response.json()['token']}"
    return session, base


def catalog_frame(items: list[dict]) -> pd.DataFrame:
    """Une ligne par dataset : code, nom, pays (code ISO3 et nom) et labels separes par ' | '."""
    rows = [
        {
            "Dataset": item["code"],
            "Dataset name": (item.get("name") or "").strip(),
            "Country": (item.get("location") or {}).get("code"),
            "Country name": (item.get("location") or {}).get("name"),
            "labels": " | ".join(label["name"] for label in item.get("labels") or []),
            "active": item.get("active"),
        }
        for item in items
    ]
    return pd.DataFrame(rows, columns=CATALOG_COLUMNS)


def fetch_catalog(path: str = CRED_FILE) -> pd.DataFrame:
    """Tous les datasets de la plateforme (voir catalog_frame)."""
    session, base = _session(path)
    response = session.get(f"{base}/data/datasets", params={"relation": "labels,location"}, timeout=180)
    response.raise_for_status()
    return catalog_frame(response.json()["result"])


def with_labels(catalog: pd.DataFrame, labels=CUSTOMS_LABELS) -> pd.DataFrame:
    """Datasets actifs qui portent tous les `labels`."""
    wanted = set(labels)
    has_all = catalog["labels"].fillna("").map(lambda text: wanted <= set(text.split(" | ")))
    return catalog[has_all & catalog["active"].fillna(False).astype(bool)].reset_index(drop=True)
