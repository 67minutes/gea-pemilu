"""Read the committee's voter spreadsheet: NIM, Password and optional Nama columns, .xlsx or .csv."""
import csv
import io
import re

from django.utils.translation import gettext as _

HEADERS = {"nim": "nim", "password": "password", "nama": "name", "name": "name", "display_name": "name"}
MAX_VOTERS = 10000


class SpreadsheetError(Exception):
    """A problem with the uploaded file; the message is shown to the committee."""


def read_rows(handle, filename):
    """Yield (sheet, line, {nim, name, password}) from an .xlsx (every sheet) or a UTF-8 .csv."""
    if filename.lower().endswith(".csv"):
        try:
            text = handle.read().decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise SpreadsheetError(_("Save the CSV as UTF-8.")) from exc
        yield from _rows(filename, list(csv.reader(io.StringIO(text))))
        return
    if not filename.lower().endswith(".xlsx"):
        raise SpreadsheetError(_("Upload an .xlsx or .csv file."))
    import openpyxl

    try:
        workbook = openpyxl.load_workbook(handle, read_only=True, data_only=True)
    except Exception as exc:
        raise SpreadsheetError(_("The spreadsheet could not be read. Save it again as .xlsx or .csv.")) from exc
    try:
        for sheet in workbook.worksheets:
            yield from _rows(sheet.title, [list(row) for row in sheet.iter_rows(values_only=True)])
    finally:
        workbook.close()


def _rows(sheet, table):
    table = [row for row in table if any(cell not in (None, "") for cell in row)]
    if not table:
        return
    columns = {HEADERS[str(cell).strip().lower()]: i for i, cell in enumerate(table[0])
               if cell is not None and str(cell).strip().lower() in HEADERS}
    if not {"nim", "password"} <= columns.keys():
        raise SpreadsheetError(_("Sheet %(sheet)s needs NIM and Password columns.") % {"sheet": repr(sheet)})
    for line, row in enumerate(table[1:], 2):
        def cell(key):
            value = row[columns[key]] if key in columns and columns[key] < len(row) else None
            if isinstance(value, float) and value.is_integer():
                value = int(value)
            return "" if value is None else str(value).strip()
        yield sheet, line, {"nim": cell("nim"), "name": cell("name"), "password": cell("password")}


def check_voter(nim, name, where):
    if not re.fullmatch(r"[0-9]{8}", nim):
        raise SpreadsheetError(_("Invalid NIM on %(where)s.") % {"where": where})
    if len(name) > 150:
        raise SpreadsheetError(_("Name longer than 150 characters on %(where)s.") % {"where": where})


def parse_file(handle, filename):
    """Returns ({nim: {nim, name, password}}, {sheet: count}); raises SpreadsheetError naming the bad line."""
    rows, per_sheet = {}, {}
    for sheet, line, row in read_rows(handle, filename):
        where = _("%(sheet)s line %(line)s") % {"sheet": sheet, "line": line}
        check_voter(row["nim"], row["name"], where)
        if not row["password"]:
            raise SpreadsheetError(_("Missing password on %(where)s.") % {"where": where})
        if row["nim"] in rows:
            raise SpreadsheetError(_("NIM %(nim)s appears twice (again on %(where)s).") % {"nim": row["nim"], "where": where})
        rows[row["nim"]] = row
        per_sheet[sheet] = per_sheet.get(sheet, 0) + 1
        if len(rows) > MAX_VOTERS:
            raise SpreadsheetError(_("The file has more than 10,000 voters."))
    if not rows:
        raise SpreadsheetError(_("The file has no voters."))
    return rows, per_sheet
