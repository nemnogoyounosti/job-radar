"""Локальная выгрузка всех вакансий в CSV и оформленный Excel (.xlsx)."""

from __future__ import annotations

import csv
import logging
from pathlib import Path
from typing import Any

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

logger = logging.getLogger(__name__)

COLUMNS = [
    ("created_at", "Дата сбора", 19),
    ("score", "Оценка", 10),
    ("source", "Источник", 14),
    ("title", "Вакансия", 36),
    ("company", "Компания", 22),
    ("salary", "Зарплата", 18),
    ("location", "Формат / город", 20),
    ("summary", "AI-выжимка", 42),
    ("pros", "Плюсы", 30),
    ("cons", "Нюансы", 30),
    ("cover_letter", "Черновик письма", 48),
    ("url", "Ссылка", 34),
]


def export_csv(rows: list[dict[str, Any]], output_path: Path) -> Path:
    with output_path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f, delimiter=";")
        writer.writerow([label for _, label, _ in COLUMNS])
        for row in rows:
            writer.writerow([row.get(key, "") for key, _, _ in COLUMNS])
    logger.info("CSV-отчёт обновлён: %s (%d строк)", output_path, len(rows))
    return output_path


def export_excel(rows: list[dict[str, Any]], output_path: Path) -> Path:
    wb = Workbook()
    ws = wb.active
    ws.title = "Вакансии AI-Радар"

    header_fill = PatternFill(start_color="1F4E78", end_color="1F4E78", fill_type="solid")
    header_font = Font(color="FFFFFF", bold=True, size=11)
    green_fill = PatternFill(start_color="D9EAD3", end_color="D9EAD3", fill_type="solid")
    yellow_fill = PatternFill(start_color="FFF2CC", end_color="FFF2CC", fill_type="solid")
    gray_fill = PatternFill(start_color="EFEFEF", end_color="EFEFEF", fill_type="solid")

    # Шапка таблицы
    for col_idx, (_, label, width) in enumerate(COLUMNS, start=1):
        cell = ws.cell(row=1, column=col_idx, value=label)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        ws.column_dimensions[get_column_letter(col_idx)].width = width
    ws.row_dimensions[1].height = 26
    ws.freeze_panes = "A2"

    # Строки с вакансиями
    for row_idx, row in enumerate(rows, start=2):
        score = int(row.get("score", 0))
        for col_idx, (key, _, _) in enumerate(COLUMNS, start=1):
            val = row.get(key, "")
            cell = ws.cell(row=row_idx, column=col_idx, value=val)
            cell.alignment = Alignment(vertical="top", wrap_text=True)

            if key == "score":
                cell.alignment = Alignment(horizontal="center", vertical="top")
                cell.font = Font(bold=True)
                if score >= 80:
                    cell.fill = green_fill
                elif score >= 65:
                    cell.fill = yellow_fill
                else:
                    cell.fill = gray_fill
            elif key == "url" and str(val).startswith("http"):
                cell.hyperlink = str(val)
                cell.font = Font(color="0563C1", underline="single")

    ws.auto_filter.ref = f"A1:{get_column_letter(len(COLUMNS))}{max(1, len(rows) + 1)}"
    wb.save(output_path)
    logger.info("Excel-отчёт обновлён: %s (%d строк)", output_path, len(rows))
    return output_path
