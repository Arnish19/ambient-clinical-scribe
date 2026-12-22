from pathlib import Path

import pandas as pd

from app.exceptions.custom_exceptions import ICDCatalogUnavailable

CATALOG_PATH = Path(__file__).resolve().parents[1] / "data" / "icd10.csv"
CATALOG_COLUMNS = (
    "category",
    "code_suffix",
    "code",
    "description",
    "long_description",
    "category_description",
)


class ICDCache:
    """Load the local ICD-10-CM catalog on first use."""

    _dataframe = None

    @classmethod
    def get_dataframe(cls) -> pd.DataFrame:
        if cls._dataframe is None:
            try:
                dataframe = pd.read_csv(CATALOG_PATH, header=None, dtype=str).fillna("")
            except (
                OSError,
                UnicodeError,
                pd.errors.ParserError,
                pd.errors.EmptyDataError,
            ):
                raise ICDCatalogUnavailable() from None
            if dataframe.shape[1] != len(CATALOG_COLUMNS):
                raise ICDCatalogUnavailable()
            dataframe.columns = list(CATALOG_COLUMNS)
            cls._dataframe = dataframe
        return cls._dataframe
