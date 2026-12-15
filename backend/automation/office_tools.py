"""Safe Excel/CSV processing and basic report generation for SHADOW."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from backend.automation.pc_controller import PCController


def _json_safe(val: Any) -> Any:
    """Convert non-finite floats (NaN/Inf) and numpy scalars to valid JSON values."""
    if isinstance(val, dict):
        return {str(k): _json_safe(v) for k, v in val.items()}
    if isinstance(val, list):
        return [_json_safe(v) for v in val]
    if hasattr(val, "item") and callable(val.item):
        try:
            val = val.item()
        except Exception:
            pass
    if isinstance(val, float) and (math.isnan(val) or math.isinf(val)):
        return None
    return val


class OfficeTools:
    """Process CSV and XLSX files strictly within PCController approved roots."""

    def __init__(self, controller: PCController | None = None) -> None:
        self.controller = controller or PCController()

    def run(
        self,
        operation: str,
        path: str,
        dest_path: str | None = None,
    ) -> dict[str, Any]:
        op = operation.lower().strip()
        src = self.controller.validate_safe_path(path, must_exist=True)
        ext = src.suffix.lower()
        if ext not in {".csv", ".xlsx", ".xlsm"}:
            raise ValueError(f"Unsupported spreadsheet extension {ext!r}; use .csv or .xlsx.")

        # Lazy-import pandas/openpyxl so server startup & idle RAM stay lean on 8 GB PCs.
        import pandas as pd

        if op == "inspect":
            if ext == ".csv":
                df = pd.read_csv(src, nrows=20)
                return {
                    "ok": True,
                    "operation": op,
                    "path": str(src),
                    "columns": [str(c) for c in df.columns],
                    "preview_rows": len(df),
                    "head": _json_safe(df.head(5).to_dict(orient="records")),
                }
            import openpyxl

            wb = openpyxl.load_workbook(src, read_only=True, data_only=True)
            try:
                sheets = list(wb.sheetnames)
                df = pd.read_excel(src, nrows=20)
            finally:
                wb.close()
            return {
                "ok": True,
                "operation": op,
                "path": str(src),
                "sheets": sheets,
                "columns": [str(c) for c in df.columns],
                "preview_rows": len(df),
                "head": _json_safe(df.head(5).to_dict(orient="records")),
            }

        if op == "summary":
            df = pd.read_csv(src) if ext == ".csv" else pd.read_excel(src)
            numeric_cols = list(df.select_dtypes(include="number").columns)
            stats = (
                _json_safe(df[numeric_cols].describe().round(4).to_dict())
                if numeric_cols
                else {}
            )
            return {
                "ok": True,
                "operation": op,
                "path": str(src),
                "rows": int(len(df)),
                "cols": int(len(df.columns)),
                "columns": [str(c) for c in df.columns],
                "numeric_summary": stats,
            }

        if op == "to_csv":
            if not dest_path:
                raise ValueError("to_csv requires dest_path.")
            dst = self.controller.validate_safe_path(dest_path, must_exist=False)
            if dst.suffix.lower() != ".csv":
                raise ValueError("dest_path for to_csv must end with .csv.")
            df = pd.read_csv(src) if ext == ".csv" else pd.read_excel(src)
            # Immediate canonical revalidation right before write
            safe_dst = self.controller.validate_safe_path(dst, must_exist=False)
            safe_dst.parent.mkdir(parents=True, exist_ok=True)
            df.to_csv(safe_dst, index=False, encoding="utf-8")
            return {
                "ok": True,
                "operation": op,
                "src": str(src),
                "dest": str(safe_dst),
                "rows_written": int(len(df)),
            }

        raise ValueError(f"Unsupported office operation: {operation!r}")
