# pipeline/excel_translation_pipeline.py  By AI-Transtools
# Unified Excel translation pipeline supporting openpyxl, xlwings, and bilingual modes
import os
import json
import re
import shutil
from datetime import datetime
from zipfile import ZipFile, ZIP_DEFLATED
from lxml import etree

# User-supplied XML: disable entity resolution / DTD / network access (XXE)
_SAFE_PARSER = etree.XMLParser(resolve_entities=False, load_dtd=False, no_network=True)
from typing import Dict, List
from openpyxl import load_workbook
from openpyxl.cell.cell import MergedCell
from openpyxl.cell.rich_text import CellRichText, TextBlock
from openpyxl.styles import Alignment
from openpyxl.utils import range_boundaries
from .skip_pipeline import should_translate
from core.log_config import app_logger


def _excel_shrink_enabled():
    """Config 'excel_shrink_to_fit' (default OFF): when on, a longer translation gets
    Excel's native 'shrink to fit' so it auto-scales down to the column width instead
    of being clipped/hidden. Off by default — spreadsheets are laid out deliberately,
    so this is opt-in."""
    try:
        from core.paths import SYSTEM_CONFIG
        with open(SYSTEM_CONFIG, encoding="utf-8") as f:
            return bool(json.load(f).get("excel_shrink_to_fit", False))
    except Exception:  # noqa: BLE001
        return False


def _excel_sheet_names_enabled():
    """Config 'excel_translate_sheet_names' (default ON): translate worksheet tab
    names. Cross-sheet references (formulas, defined names, charts, validation,
    hyperlinks) are rewritten to the new names by _rewrite_sheet_refs, so a
    rename no longer leaves #REF! behind."""
    try:
        from core.paths import SYSTEM_CONFIG
        with open(SYSTEM_CONFIG, encoding="utf-8") as f:
            return bool(json.load(f).get("excel_translate_sheet_names", True))
    except Exception:  # noqa: BLE001
        return True


def _rewrite_sheet_refs(result_path, renames):
    """Point cross-sheet references at the translated sheet names. openpyxl's
    rename only changes the tab: formulas, defined names, chart series, data
    validation, conditional formatting, hyperlinks and pivot sources still say
    the old name and Excel shows #REF! / a repair prompt. Rewrites `Old!` and
    `'Old'!` only inside formula-bearing XML elements (never inside cell text)
    across the whole package, which also covers the chart/drawing parts restored
    verbatim from the original file.
    # ponytail: VBA Sheets("Old"), external links and 3-D refs (A:B!) are not
    # rewritten — rare, and the file still opens."""
    from html import unescape                 # also decodes the &#NNNN; refs openpyxl emits
    from xml.sax.saxutils import escape
    renames = {o: n for o, n in renames.items() if o != n}
    if not renames:
        return
    subs = []
    for old, new in renames.items():
        new_q = "'" + new.replace("'", "''") + "'!"
        subs.append((re.compile("'" + re.escape(old.replace("'", "''")) + "'!"), new_q))
        subs.append((re.compile(r"(?<![\w.'!:])" + re.escape(old) + "!"), new_q))

    def _fix(text, attr=False):
        plain = unescape(text)
        t = plain
        for pat, rep in subs:
            t = pat.sub(lambda _m, rep=rep: rep, t)
        return text if t == plain else escape(t, {'"': "&quot;"} if attr else {})

    tag_re = re.compile(r'(<((?:\w+:)?(?:f|definedName|formula[12]?|sqref))\b[^>]*>)(.*?)(</\2>)', re.S)
    attr_re = re.compile(r'(<(?:hyperlink|worksheetSource)\b[^>]*?\b(location|sheet)=")([^"]*)"')
    rels_re = re.compile(r'(Target="#)([^"]*)"')      # internal hyperlink stored as a relationship

    def _attr(m):
        val = m.group(3)
        if m.group(2) == "sheet":          # pivot source: bare name, no '!'
            plain = unescape(val)
            val = escape(renames[plain], {'"': "&quot;"}) if plain in renames else val
        else:
            val = _fix(val, attr=True)
        return m.group(1) + val + '"'

    with ZipFile(result_path, "r") as z:
        parts = {n: z.read(n) for n in z.namelist()}
    touched = False
    for n, b in parts.items():
        # Only XML parts: embedded images (xl/media/*.png) are not UTF-8.
        if not n.startswith("xl/") or n.startswith("xl/sharedStrings") or not n.endswith((".xml", ".rels")):
            continue
        s = b.decode("utf-8")
        if n.endswith(".rels"):
            t = rels_re.sub(lambda m: m.group(1) + _fix(m.group(2), attr=True) + '"', s)
        else:
            t = tag_re.sub(lambda m: m.group(1) + _fix(m.group(3)) + m.group(4), s)
            t = attr_re.sub(_attr, t)
        if t != s:
            parts[n] = t.encode("utf-8")
            touched = True
    if not touched:
        return
    tmp = result_path + ".refs.tmp"
    with ZipFile(tmp, "w", ZIP_DEFLATED) as zout:
        for n, b in parts.items():
            zout.writestr(n, b)
    shutil.move(tmp, result_path)
    app_logger.info(f"Rewrote cross-sheet references for renamed sheets: {renames}")


_STRUCT_REF_RE = re.compile(r"(?<![\w.\\!])([A-Za-z_\\][\w.\\]*)\[")
_STRUCT_ITEM_RE = re.compile(r"\[((?:'.|[^\]'])*)\]", re.S)


def _rename_structured_refs(formula, renames):
    """Rewrite column names inside structured references (`Tbl[Col]`,
    `Tbl[[#This Row],[Col]]`). Excel stores them fully qualified in the file;
    `[`, `]`, `#`, `'` inside a name are escaped with a leading `'`.
    renames: {table_name_lower: {old_col_lower: new_col}}.
    # ponytail: `Tbl[` inside a string literal is rewritten too — harmless and rare."""
    out, pos = [], 0
    for m in _STRUCT_REF_RE.finditer(formula):
        cols = renames.get(m.group(1).lower())
        if m.start() < pos or not cols:
            continue
        i, depth = m.end(), 1
        while i < len(formula) and depth:
            c = formula[i]
            if c == "'":
                i += 2
                continue
            depth += {"[": 1, "]": -1}.get(c, 0)
            i += 1
        body = formula[m.end():i - 1]

        def swap(item):
            if item.startswith("#"):
                return item
            new = cols.get(re.sub(r"'(.)", r"\1", item, flags=re.S).lower())
            return item if new is None else re.sub(r"([\[\]#'])", r"'\1", new)

        if body.startswith("["):
            body = _STRUCT_ITEM_RE.sub(lambda im: "[" + swap(im.group(1)) + "]", body)
        else:
            body = swap(body)
        out.append(formula[pos:m.end()] + body + "]")
        pos = i
    return "".join(out) + formula[pos:] if out else formula


def _sync_table_columns(workbook):
    """Make every Excel Table (ListObject) consistent with its translated cells.
    Excel requires each <tableColumn name> to equal its header cell text (unique,
    case-insensitive; line breaks stored as _x000a_) and totalsRowLabel to equal
    the totals-row cell — otherwise it 'repairs' the file and reverts the headers.
    Mirrors Excel: a duplicate header gets a numeric suffix in both the cell and
    the column name. Structured references to renamed columns are rewritten.
    Table name/displayName are identifiers and stay untouched."""
    def xs(text):    # ST_Xstring escape, as Excel writes table column names
        return text.replace("\r", "_x000d_").replace("\n", "_x000a_")

    def unxs(text):
        return re.sub(r"_x([0-9A-Fa-f]{4})_", lambda m: chr(int(m.group(1), 16)), text)

    renames = {}
    for ws in workbook.worksheets:
        for table in ws.tables.values():
            min_col, min_row, _max_col, max_row = range_boundaries(table.ref)
            has_header = table.headerRowCount is None or table.headerRowCount > 0
            used, cols = set(), {}
            for idx, col in enumerate(table.tableColumns):
                if col.totalsRowLabel is not None and table.totalsRowCount:
                    label = ws.cell(row=max_row, column=min_col + idx).value
                    if label is not None:
                        col.totalsRowLabel = xs(str(label))
                if not has_header:
                    continue
                old = unxs(col.name or "")
                cell = ws.cell(row=min_row, column=min_col + idx)
                base = "" if cell.value is None else str(cell.value)
                base = base or old or f"Column{idx + 1}"
                name, n = base, 2
                while name.lower() in used:
                    name, n = f"{base}{n}", n + 1
                used.add(name.lower())
                if cell.value != name:
                    cell.value = name
                col.name = xs(name)
                if old != name:
                    cols[old.lower()] = name
            if cols:
                renames[table.displayName.lower()] = cols
                if table.name and table.name != table.displayName:
                    renames[table.name.lower()] = cols
    if not renames:
        return

    def fix(f):
        return _rename_structured_refs(f, renames) if isinstance(f, str) else f

    from openpyxl.worksheet.formula import ArrayFormula
    for ws in workbook.worksheets:
        for cell in ws._cells.values():
            v = cell.value
            if isinstance(v, str) and v.startswith("="):
                cell.value = fix(v)
            elif isinstance(v, ArrayFormula):
                v.text = fix(v.text)
        for table in ws.tables.values():
            for col in table.tableColumns:
                for tf in (col.calculatedColumnFormula, col.totalsRowFormula):
                    if tf is not None:
                        tf.attr_text = fix(tf.attr_text)
        for dn in ws.defined_names.values():
            dn.attr_text = fix(dn.attr_text)
        # Validation / CF can only reach table columns via INDIRECT("Tbl[Col]").
        for dv in ws.data_validations.dataValidation:
            dv.formula1, dv.formula2 = fix(dv.formula1), fix(dv.formula2)
        for cf in ws.conditional_formatting:
            for rule in cf.rules:
                rule.formula = [fix(f) for f in (rule.formula or [])]
        # Pivot caches match source columns by name; stale names empty the pivot on refresh.
        for pt in ws._pivots:
            src = pt.cache.cacheSource.worksheetSource
            cols = src is not None and src.name and renames.get(src.name.lower())
            for fld in (pt.cache.cacheFields if cols else ()):
                fld.name = cols.get(fld.name.lower(), fld.name)
    for dn in workbook.defined_names.values():
        dn.attr_text = fix(dn.attr_text)
    app_logger.info(f"Synced Excel table column names with translated headers: {renames}")


def _apply_shrink_to_fit(cell, original_text, translated_value):
    """Set 'shrink to fit' on a cell whose translation is longer than the source, so
    it scales down to the column width. Skips cells set to wrap (Excel makes shrink &
    wrap mutually exclusive) and preserves the cell's other alignment attributes."""
    try:
        if len(str(translated_value or "")) <= len(str(original_text or "")):
            return
        al = cell.alignment
        if al is not None and al.wrap_text:
            return
        cell.alignment = Alignment(
            horizontal=al.horizontal if al else None,
            vertical=al.vertical if al else None,
            text_rotation=al.text_rotation if al else 0,
            indent=al.indent if al else 0,
            wrap_text=False, shrink_to_fit=True)
    except Exception:  # noqa: BLE001 — formatting is best-effort
        pass


def extract_excel_content_to_json(file_path, temp_dir, use_xlwings=False):
    """
    Extract content from Excel file to JSON.

    Args:
        file_path: Path to the Excel file
        temp_dir: Temporary directory for processing
        use_xlwings: If True, use xlwings for extraction (requires Excel installed)
    """
    if use_xlwings:
        return _extract_with_xlwings(file_path, temp_dir)
    else:
        return _extract_with_openpyxl(file_path, temp_dir)


def write_translated_content_to_excel(file_path, original_json_path, translated_json_path,
                                       result_dir, use_xlwings=False, bilingual_mode=False, src_lang=None, dst_lang=None):
    """
    Write translated content back to Excel file.

    Args:
        file_path: Path to the original Excel file
        original_json_path: Path to the original JSON data
        translated_json_path: Path to the translated JSON data
        result_dir: Directory to save the result
        use_xlwings: If True, use xlwings for writing (requires Excel installed)
        bilingual_mode: If True, format content as bilingual (original + translated)
        src_lang: Source language code (e.g., 'zh')
        dst_lang: Target language code (e.g., 'ja')
    """
    if use_xlwings:
        return _write_with_xlwings(file_path, original_json_path, translated_json_path,
                                   result_dir, bilingual_mode, src_lang, dst_lang)
    else:
        return _write_with_openpyxl(file_path, original_json_path, translated_json_path,
                                    result_dir, bilingual_mode, src_lang, dst_lang)


# ============================================================================
# SHARED UTILITIES
# ============================================================================

_ILLEGAL_XLSX_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def _safe_cell_value(value):
    """Make a translated string safe to write into an Excel cell.

    - Strips control characters openpyxl rejects (would raise IllegalCharacterError
      and abort the whole save).
    - Space-prefixes a value starting with '=' / '+' / '-' / '@' so Excel treats
      it as literal text, not a formula (formula injection). We skip formula
      cells on extraction, but a *translation* may legitimately start this way.
    """
    if not isinstance(value, str):
        return value
    value = _ILLEGAL_XLSX_CHARS.sub("", value)
    if value[:1] in ("=", "+", "-", "@"):
        value = " " + value
    return value


def sanitize_sheet_name(sheet_name):
    """
    Clean sheet name by removing/replacing invalid characters.
    Excel doesn't allow these characters in sheet names: / \\ ? * [ ] :
    """
    invalid_chars = ['/', '\\', '?', '*', '[', ']', ':']
    sanitized_name = sheet_name
    for char in invalid_chars:
        sanitized_name = sanitized_name.replace(char, '-')

    # Excel sheet names are limited to 31 characters
    if len(sanitized_name) > 31:
        sanitized_name = sanitized_name[:31]

    # Ensure the sheet name is not empty
    if not sanitized_name.strip():
        sanitized_name = "Sheet"

    return sanitized_name


def _format_bilingual_text(original_text: str, translated_text: str, content_type: str = "cell") -> str:
    """
    Format original and translated text for bilingual display.

    Args:
        original_text: The original text
        translated_text: The translated text
        content_type: Type of content ('cell', 'textbox', 'smartart', 'sheet_name', 'drawing')

    Returns:
        Formatted bilingual text
    """
    # Clean up text by restoring line breaks
    original_clean = original_text.replace("␊", "\n").replace("␍", "\r")
    translated_clean = translated_text.replace("␊", "\n").replace("␍", "\r")

    # Format based on content type
    if content_type == "sheet_name":
        # For sheet names, use "Original (Translation)" format
        if original_clean.strip() == translated_clean.strip():
            return original_clean  # No need for duplication if they're the same
        return f"{original_clean} ({translated_clean})"

    elif content_type in ["cell", "textbox", "smartart", "drawing"]:
        # For cells, textboxes, SmartArt, and drawings, use line-separated format
        if original_clean.strip() == translated_clean.strip():
            return original_clean  # No need for duplication if they're the same

        # Use simple line-separated format for all content
        return f"{original_clean}\n{translated_clean}"

    else:
        # Default format
        return f"{original_clean}\n{translated_clean}"


# ============================================================================
# OPENPYXL MODE - EXTRACTION
# ============================================================================

def _extract_with_openpyxl(file_path, temp_dir):
    """Extract Excel content using openpyxl library."""
    workbook = load_workbook(file_path, rich_text=True)   # else every rich-text cell is flattened on save
    cell_data = []
    count = 0

    _translate_sheet_names = _excel_sheet_names_enabled()

    # Add sheet names to the extraction process (only when enabled)
    for sheet_name in workbook.sheetnames:
        # Add sheet name as a special entry only when enabled AND translatable.
        if _translate_sheet_names and should_translate(sheet_name):
            count += 1
            sheet_info = {
                "count_src": count,
                "sheet": "SHEET_NAME",  # Special marker to identify sheet names
                "row": 0,               # Use 0 to indicate it's a sheet name, not a cell
                "column": 0,            # Use 0 to indicate it's a sheet name, not a cell
                "value": sheet_name,
                "is_merged": False,
                "is_sheet_name": True   # Flag to identify this as a sheet name entry
            }
            cell_data.append(sheet_info)

        sheet = workbook[sheet_name]
        # (column, row) of the top-left cell of every merged range, once per
        # sheet. Scanning all ranges for each cell cost 2.39 µs per check:
        # 100,000 cells x 20,000 merged ranges = 80 minutes.
        merged_top_lefts = {range_boundaries(str(merged_range))[:2]
                            for merged_range in sheet.merged_cells.ranges}

        for row in sheet.iter_rows():
            for cell in row:
                # Skip cells with no value
                if cell.value is None:
                    continue

                # Skip datetime objects
                if isinstance(cell.value, datetime):
                    continue

                # Skip formulas (cells that start with '=')
                if isinstance(cell.value, str) and cell.value.strip().startswith('='):
                    continue

                # Skip cells that shouldn't be translated
                if not should_translate(str(cell.value)):
                    continue

                # Skip merged cells (except the top-left cell of the merge)
                if isinstance(cell, MergedCell):
                    continue

                is_merged_cell = (cell.column, cell.row) in merged_top_lefts

                # Convert datetime values to string
                cell_value = str(cell.value).replace("\n", "␊").replace("\r", "␍")
                if isinstance(cell_value, datetime):
                    cell_value = cell_value.isoformat()

                count += 1
                cell_info = {
                    "count_src": count,
                    "sheet": sheet_name,
                    "row": cell.row,
                    "column": cell.column,
                    "value": cell_value,
                    "is_merged": is_merged_cell,
                    "is_sheet_name": False  # Regular cell, not a sheet name
                }
                cell_data.append(cell_info)

        # Data-validation input-message / error-alert popups. These are
        # user-visible text but live on the validation object, not in a cell.
        for dv_index, dv in enumerate(sheet.data_validations.dataValidation):
            for field in ("promptTitle", "prompt", "errorTitle", "error"):
                text = getattr(dv, field, None)
                if not text or not str(text).strip() or not should_translate(str(text)):
                    continue
                count += 1
                cell_data.append({
                    "count_src": count,
                    "type": "excel_datavalidation",
                    "sheet": sheet_name,
                    "dv_index": dv_index,
                    "field": field,
                    "value": str(text).replace("\n", "␊").replace("\r", "␍"),
                })

    # openpyxl's object model exposes only worksheet cells -- it cannot see the
    # DrawingML parts (xl/drawings, xl/diagrams) that hold textboxes, shapes and
    # SmartArt. Without this, any such text is silently dropped. The helpers read
    # the .xlsx ZIP directly, so they work without Excel/xlwings installed.
    try:
        count = _extract_smartart_from_excel(file_path, cell_data, count)
    except Exception as e:
        app_logger.error(f"Error extracting SmartArt from Excel (openpyxl path): {str(e)}")
    try:
        count = _extract_drawing_content_from_excel(file_path, cell_data, count)
    except Exception as e:
        app_logger.error(f"Error extracting drawing content from Excel (openpyxl path): {str(e)}")
    try:
        count = _extract_excel_charts(file_path, cell_data, count)
    except Exception as e:
        app_logger.error(f"Error extracting charts from Excel (openpyxl path): {str(e)}")
    try:
        count = _extract_excel_comments(file_path, cell_data, count)
    except Exception as e:
        app_logger.error(f"Error extracting comments from Excel (openpyxl path): {str(e)}")
    try:
        count = _extract_excel_drawing_alttext(file_path, cell_data, count)
    except Exception as e:
        app_logger.error(f"Error extracting drawing alt-text from Excel (openpyxl path): {str(e)}")
    try:
        count = _extract_excel_threaded_comments(file_path, cell_data, count)
    except Exception as e:
        app_logger.error(f"Error extracting threaded comments from Excel (openpyxl path): {str(e)}")
    try:
        count = _extract_excel_header_footer(file_path, cell_data, count)
    except Exception as e:
        app_logger.error(f"Error extracting header/footer from Excel (openpyxl path): {str(e)}")

    filename = os.path.splitext(os.path.basename(file_path))[0]
    temp_folder = os.path.join(temp_dir, filename)
    os.makedirs(temp_folder, exist_ok=True)
    json_path = os.path.join(temp_folder, "src.json")

    with open(json_path, "w", encoding="utf-8") as json_file:
        json.dump(cell_data, json_file, ensure_ascii=False, indent=4)

    return json_path


# ============================================================================
# OPENPYXL MODE - WRITING
# ============================================================================

def _write_with_openpyxl(file_path, original_json_path, translated_json_path, result_dir, bilingual_mode=False, src_lang=None, dst_lang=None):
    """Write translated content using openpyxl library."""
    workbook = load_workbook(file_path, rich_text=True)   # else every rich-text cell is flattened on save

    # Load original JSON data
    with open(original_json_path, "r", encoding="utf-8") as original_file:
        original_data = json.load(original_file)

    # Load translated JSON data
    with open(translated_json_path, "r", encoding="utf-8") as translated_file:
        translated_data = json.load(translated_file)

    # Convert translations to a dictionary {count: translated_value}
    translations = {str(item["count_src"]): item["translated"] for item in translated_data}
    shrink_to_fit = _excel_shrink_enabled()   # opt-in: auto-shrink long translations

    # Track sheet name translations to apply at the end
    sheet_name_translations = {}

    # First pass: Collect sheet name translations
    for cell_info in original_data:
        count = str(cell_info["count_src"])  # Ensure count is a string
        if cell_info.get("is_sheet_name", False):
            original_sheet_name = cell_info["value"]
            translated_sheet_name = translations.get(count)
            if translated_sheet_name:
                if bilingual_mode:
                    sheet_name_translations[original_sheet_name] = _format_bilingual_text(
                        original_sheet_name, translated_sheet_name, "sheet_name")
                else:
                    sheet_name_translations[original_sheet_name] = translated_sheet_name.replace("␊", "\n").replace("␍", "\r")

    # Collect drawing / SmartArt / chart / comment items for ZIP-level
    # write-back after save (openpyxl cannot touch these parts).
    smartart_items = [c for c in original_data if c.get("type") == "excel_smartart"]
    drawing_items = [c for c in original_data if c.get("type") == "excel_drawing"]
    chart_items = [c for c in original_data if c.get("type") == "excel_chart"]
    comment_items = [c for c in original_data if c.get("type") == "excel_comment"]
    alttext_items = [c for c in original_data if c.get("type") == "excel_alttext"]
    threadedcomment_items = [c for c in original_data if c.get("type") == "excel_threadedcomment"]
    headerfooter_items = [c for c in original_data if c.get("type") == "excel_headerfooter"]

    # Second pass: Update cell contents
    for cell_info in original_data:
        # Skip sheet name entries as they are handled separately
        if cell_info.get("is_sheet_name", False):
            continue

        # Skip drawing / SmartArt / chart / comment entries: they have no
        # row/column and are written back at the ZIP/XML level after saving.
        # Data-validation entries are written below via the openpyxl model.
        if cell_info.get("type") in ("excel_smartart", "excel_drawing",
                                     "excel_chart", "excel_comment",
                                     "excel_datavalidation", "excel_alttext",
                                     "excel_threadedcomment", "excel_headerfooter"):
            continue

        count = str(cell_info["count_src"])  # Ensure count is a string
        sheet_name = cell_info["sheet"]
        row = cell_info["row"]
        column = cell_info["column"]
        original_text = cell_info["value"]

        # Get the translated text
        value = translations.get(count, None)
        if value is None:
            # Log missing translation with original text
            app_logger.warning(
                f"Translation missing for count {count}. Original text: '{original_text}'"
            )
            continue

        # Replace line breaks to preserve format
        if bilingual_mode:
            value = _format_bilingual_text(original_text, value, "cell")
        else:
            value = value.replace("␊", "\n").replace("␍", "\r")

        # Write to the Excel cell. Merged ranges from the original file are
        # already preserved by openpyxl; writing the top-left cell is enough.
        sheet = workbook[sheet_name]
        cell = sheet.cell(row=row, column=column)
        new_value = _safe_cell_value(value)
        old_value = cell.value
        if isinstance(old_value, CellRichText) and old_value and all(
                isinstance(b, TextBlock) and b.font == old_value[0].font for b in old_value):
            # One font across all runs (e.g. whole cell bold/red): keep it
            new_value = CellRichText([TextBlock(old_value[0].font, new_value)])
        cell.value = new_value
        if shrink_to_fit and not isinstance(cell, MergedCell):
            _apply_shrink_to_fit(cell, original_text, value)

    # Data-validation popup write-back (openpyxl-native; do this before the
    # sheet-rename pass so item["sheet"] still resolves to the original title).
    for cell_info in original_data:
        if cell_info.get("type") != "excel_datavalidation":
            continue
        value = translations.get(str(cell_info["count_src"]))
        if value is None:
            continue
        try:
            sheet = workbook[cell_info["sheet"]]
            dvs = sheet.data_validations.dataValidation
            if cell_info["dv_index"] < len(dvs):
                setattr(dvs[cell_info["dv_index"]], cell_info["field"],
                        value.replace("␊", "\n").replace("␍", "\r"))
        except Exception as e:
            app_logger.error(f"Error writing data-validation text back: {str(e)}")

    # Excel Tables: tableColumn names must match the (translated) header cells.
    try:
        _sync_table_columns(workbook)
    except Exception as e:  # noqa: BLE001
        app_logger.error(f"Failed to sync Excel table column names: {str(e)}")

    # Final pass: Rename sheets with their translations
    renamed_sheets = {}
    for original_name, translated_name in sheet_name_translations.items():
        if original_name in workbook.sheetnames:
            sheet = workbook[original_name]

            # Sanitize the sheet name to avoid invalid characters
            sanitized_name = sanitize_sheet_name(translated_name)

            # Log if the name needed to be changed
            if sanitized_name != translated_name:
                app_logger.warning(f"Sheet name '{translated_name}' contains invalid characters and was changed to '{sanitized_name}'")

            # Unique (case-insensitive) within Excel's 31-char limit: openpyxl's
            # own de-dup appends a digit past 31 and Excel then refuses the file
            taken = {ws.title.lower() for ws in workbook.worksheets if ws is not sheet}
            base, n = sanitized_name, 1
            while sanitized_name.lower() in taken:
                sanitized_name = base[:31 - len(str(n))] + str(n)
                n += 1

            try:
                sheet.title = sanitized_name
                renamed_sheets[original_name] = sheet.title
                app_logger.info(f"Renamed sheet from '{original_name}' to '{sheet.title}'")
            except Exception as e:
                app_logger.error(f"Failed to rename sheet from '{original_name}' to '{sanitized_name}': {str(e)}")
                # Keep the original name if renaming fails
                app_logger.info(f"Keeping original sheet name '{original_name}'")

    # Save the modified Excel file
    result_folder = os.path.join(result_dir)
    os.makedirs(result_folder, exist_ok=True)

    # Use source_lang2target_lang format if available, otherwise fallback to _translated
    if src_lang and dst_lang:
        lang_suffix = f"{src_lang}2{dst_lang}"
    else:
        lang_suffix = "translated"

    result_path = os.path.join(
        result_folder,
        f"{os.path.splitext(os.path.basename(file_path))[0]}_{lang_suffix}{os.path.splitext(file_path)[1]}"
    )

    try:
        workbook.save(result_path)
        app_logger.info(f"Translated Excel saved to: {result_path}")
    except Exception as e:
        app_logger.error(f"Failed to save translated Excel: {str(e)}")
        # Try saving with a different filename if there was an error
        fallback_path = os.path.join(
            result_folder,
            f"{os.path.splitext(os.path.basename(file_path))[0]}_{lang_suffix}_fallback{os.path.splitext(file_path)[1]}"
        )
        try:
            workbook.save(fallback_path)
            app_logger.info(f"Translated Excel saved to fallback path: {fallback_path}")
            result_path = fallback_path
        except Exception as e2:
            app_logger.error(f"Failed to save translated Excel to fallback path: {str(e2)}")
            raise

    # openpyxl silently DROPS DrawingML parts it cannot model (textboxes,
    # shapes, SmartArt, charts) when it saves. Restore dropped parts (and
    # re-wire the worksheet <drawing> reference) from the original first.
    if smartart_items or drawing_items or chart_items or alttext_items:
        try:
            _restore_drawingml_parts(file_path, result_path)
        except Exception as e:
            app_logger.error(f"Failed to restore DrawingML parts (openpyxl path): {str(e)}")
    # openpyxl also REWRITES drawings/charts LOSSILY even when it keeps them:
    # e.g. a drawing mixing a picture + a textbox is rewritten with the picture
    # but WITHOUT the textbox, and charts lose their caches/styling. Comments
    # are regenerated. Force-restore the original bytes (drawings/media/charts/
    # diagrams/comments) so nothing is lost and the patch edits real structure.
    force_prefixes = ()
    if drawing_items or smartart_items or alttext_items:
        force_prefixes += ("xl/drawings/", "xl/diagrams/", "xl/media/", "xl/embeddings/")
    if chart_items:
        force_prefixes += ("xl/charts/",)
    if force_prefixes:
        try:
            _force_restore_excel_parts(file_path, result_path, force_prefixes)
        except Exception as e:
            app_logger.error(f"Failed to force-restore drawing/chart parts (openpyxl path): {str(e)}")
    if comment_items:
        try:
            _force_restore_excel_parts(file_path, result_path, ("xl/comments",))
        except Exception as e:
            app_logger.error(f"Failed to restore comment parts (openpyxl path): {str(e)}")
    if threadedcomment_items:
        # openpyxl does not model threaded comments and drops the parts on save;
        # restore the original bytes (+ their rels) so the patch has structure.
        try:
            _force_restore_excel_parts(file_path, result_path,
                                       ("xl/threadedComments/", "xl/persons/"))
        except Exception as e:
            app_logger.error(f"Failed to restore threaded-comment parts (openpyxl path): {str(e)}")

    # Write back drawing/textbox and SmartArt text at the ZIP/XML level.
    # openpyxl cannot touch these parts, so they are patched on the saved file.
    if smartart_items:
        app_logger.info(f"Processing {len(smartart_items)} SmartArt translations (openpyxl path)")
        try:
            if bilingual_mode:
                result_path = _apply_excel_smartart_bilingual_translations_to_file(result_path, smartart_items, translations)
            else:
                result_path = _apply_excel_smartart_translations_to_file(result_path, smartart_items, translations)
        except Exception as e:
            app_logger.error(f"Failed to apply SmartArt translations (openpyxl path): {str(e)}")

    if drawing_items:
        app_logger.info(f"Processing {len(drawing_items)} drawing translations (openpyxl path)")
        try:
            if bilingual_mode:
                result_path = _apply_excel_drawing_bilingual_translations_to_file(result_path, drawing_items, translations)
            else:
                result_path = _apply_excel_drawing_translations_to_file(result_path, drawing_items, translations)
        except Exception as e:
            app_logger.error(f"Failed to apply drawing translations (openpyxl path): {str(e)}")

    if chart_items:
        app_logger.info(f"Processing {len(chart_items)} chart translations (openpyxl path)")
        try:
            result_path = _apply_excel_chart_translations_to_file(result_path, chart_items, translations, bilingual_mode)
        except Exception as e:
            app_logger.error(f"Failed to apply chart translations (openpyxl path): {str(e)}")

    if comment_items:
        app_logger.info(f"Processing {len(comment_items)} comment translations (openpyxl path)")
        try:
            result_path = _apply_excel_comment_translations_to_file(result_path, comment_items, translations, bilingual_mode)
        except Exception as e:
            app_logger.error(f"Failed to apply comment translations (openpyxl path): {str(e)}")

    if alttext_items:
        app_logger.info(f"Processing {len(alttext_items)} drawing alt-text translations (openpyxl path)")
        try:
            result_path = _apply_excel_alttext_translations_to_file(result_path, alttext_items, translations, bilingual_mode)
        except Exception as e:
            app_logger.error(f"Failed to apply alt-text translations (openpyxl path): {str(e)}")

    if threadedcomment_items:
        app_logger.info(f"Processing {len(threadedcomment_items)} threaded-comment translations (openpyxl path)")
        try:
            result_path = _apply_excel_threaded_comment_translations_to_file(result_path, threadedcomment_items, translations, bilingual_mode)
        except Exception as e:
            app_logger.error(f"Failed to apply threaded-comment translations (openpyxl path): {str(e)}")

    if headerfooter_items:
        app_logger.info(f"Processing {len(headerfooter_items)} header/footer translations (openpyxl path)")
        try:
            result_path = _apply_excel_header_footer_translations_to_file(result_path, headerfooter_items, translations, bilingual_mode)
        except Exception as e:
            app_logger.error(f"Failed to apply header/footer translations (openpyxl path): {str(e)}")

    # LAST: every part above was restored/patched from the original (old names).
    try:
        _rewrite_sheet_refs(result_path, renamed_sheets)
    except Exception as e:  # noqa: BLE001
        app_logger.error(f"Failed to rewrite cross-sheet references: {str(e)}")

    return result_path


# ============================================================================
# XLWINGS MODE - EXTRACTION
# ============================================================================

def _extract_with_xlwings(file_path, temp_dir):
    """Extract Excel content using xlwings library (requires Excel installed)."""
    import xlwings as xw

    cell_data = []
    count = 0

    app = xw.App(visible=False)
    app.screen_updating = False

    wb = None
    try:
        wb = app.books.open(file_path)

        # First, collect sheet names (Excel itself updates references on rename)
        sheets = list(wb.sheets)
        _translate_sheet_names = _excel_sheet_names_enabled()
        for sheet in sheets:
            sheet_name = sheet.name
            if _translate_sheet_names and should_translate(sheet_name):
                count += 1
                cell_data.append({
                    "count_src": count,
                    "sheet": sheet_name,
                    "value": sheet_name,
                    "type": "sheet_name"
                })

        def get_merged_ranges(sheet):
            """Get all merged cell ranges in the sheet."""
            merged_ranges = []
            try:
                merge_areas = sheet.api.Cells.MergeArea
                if merge_areas:
                    if hasattr(merge_areas, 'Address'):
                        merged_ranges.append(merge_areas.Address)
                    else:
                        for area in merge_areas:
                            if hasattr(area, 'Address'):
                                merged_ranges.append(area.Address)
            except:
                try:
                    used_range = sheet.used_range
                    if used_range:
                        max_row = used_range.last_cell.row
                        max_col = used_range.last_cell.column

                        for row in range(1, min(max_row + 1, 1000)):
                            for col in range(1, min(max_col + 1, 100)):
                                try:
                                    cell = sheet.cells(row, col)
                                    if cell.api.MergeCells:
                                        merge_area = cell.api.MergeArea
                                        if (merge_area.Row == row and merge_area.Column == col):
                                            address = merge_area.Address
                                            if address not in merged_ranges:
                                                merged_ranges.append(address)
                                except:
                                    continue
                except Exception as e:
                    app_logger.warning(f"Failed to get merged ranges for sheet {sheet.name}: {str(e)}")

            app_logger.info(f"Found {len(merged_ranges)} merged ranges in sheet '{sheet.name}'")
            return merged_ranges

        def parse_range_address(address):
            """Parse Excel address range, return (start_row, start_col, end_row, end_col)."""
            try:
                if '!' in address:
                    address = address.split('!')[-1]

                address = address.replace('$', '')

                if ':' in address:
                    start_addr, end_addr = address.split(':')
                else:
                    start_addr = end_addr = address

                def addr_to_row_col(addr):
                    col_str = ''.join([c for c in addr if c.isalpha()])
                    row_str = ''.join([c for c in addr if c.isdigit()])

                    col_num = 0
                    for c in col_str:
                        col_num = col_num * 26 + (ord(c.upper()) - ord('A') + 1)

                    return int(row_str), col_num

                start_row, start_col = addr_to_row_col(start_addr)
                end_row, end_col = addr_to_row_col(end_addr)

                return start_row, start_col, end_row, end_col
            except Exception as e:
                app_logger.warning(f"Failed to parse range address '{address}': {str(e)}")
                return None

        def is_cell_in_merged_ranges(row, col, merged_ranges, parsed_ranges_cache):
            """Check if cell is in a merged range and if it's the top-left cell."""
            for i, range_addr in enumerate(merged_ranges):
                if range_addr not in parsed_ranges_cache:
                    parsed = parse_range_address(range_addr)
                    if parsed:
                        parsed_ranges_cache[range_addr] = parsed
                    else:
                        continue

                start_row, start_col, end_row, end_col = parsed_ranges_cache[range_addr]

                if start_row <= row <= end_row and start_col <= col <= end_col:
                    is_top_left = (row == start_row and col == start_col)
                    return True, is_top_left, (start_row, start_col, end_row, end_col)

            return False, False, None

        def process_sheet(sheet):
            nonlocal count
            sheet_data = []

            merged_ranges = get_merged_ranges(sheet)
            parsed_ranges_cache = {}

            try:
                used_range = sheet.used_range
                if used_range:
                    app_logger.info(f"Processing sheet '{sheet.name}' with range: {used_range.address}")

                    max_row = used_range.last_cell.row
                    max_col = used_range.last_cell.column

                    app_logger.info(f"Sheet '{sheet.name}' dimensions: {max_row} rows x {max_col} columns")

                    batch_size = 5000
                    processed_cells = 0

                    for batch_start in range(1, max_row + 1, batch_size):
                        batch_end = min(batch_start + batch_size - 1, max_row)
                        app_logger.info(f"Processing rows {batch_start} to {batch_end}")

                        for row_idx in range(batch_start, batch_end + 1):
                            for col_idx in range(1, max_col + 1):
                                try:
                                    cell = sheet.cells(row_idx, col_idx)
                                    cell_value = cell.value

                                    if cell_value is None:
                                        continue

                                    if isinstance(cell_value, datetime):
                                        continue

                                    cell_value_str = str(cell_value)

                                    if cell_value_str.strip().startswith('='):
                                        continue

                                    if not should_translate(cell_value_str):
                                        continue

                                    is_merged, is_top_left, merge_info = is_cell_in_merged_ranges(
                                        row_idx, col_idx, merged_ranges, parsed_ranges_cache
                                    )

                                    if is_merged and not is_top_left:
                                        continue

                                    processed_value = cell_value_str.replace("\n", "␊").replace("\r", "␍")

                                    count += 1
                                    cell_info = {
                                        "count_src": count,
                                        "sheet": sheet.name,
                                        "row": row_idx,
                                        "column": col_idx,
                                        "value": processed_value,
                                        "original_value": processed_value,
                                        "is_merged": is_merged,
                                        "type": "cell"
                                    }

                                    if is_merged and merge_info:
                                        cell_info["merge_start_row"] = merge_info[0]
                                        cell_info["merge_start_col"] = merge_info[1]
                                        cell_info["merge_end_row"] = merge_info[2]
                                        cell_info["merge_end_col"] = merge_info[3]

                                    sheet_data.append(cell_info)
                                    processed_cells += 1

                                    if processed_cells % 1000 == 0:
                                        app_logger.info(f"Processed {processed_cells} cells in sheet '{sheet.name}'")

                                except Exception as cell_error:
                                    app_logger.warning(f"Error processing cell ({row_idx}, {col_idx}): {str(cell_error)}")
                                    continue

                    app_logger.info(f"Extracted {len(sheet_data)} cells from sheet '{sheet.name}'")

            except Exception as e:
                app_logger.error(f"Error processing cells in sheet {sheet.name}: {str(e)}")

            # Process shapes
            try:
                shapes = list(sheet.shapes)
                if shapes:
                    app_logger.info(f"Processing {len(shapes)} shapes in sheet '{sheet.name}'")
                    shape_name_count = {}

                    def process_group_items(group, group_index, group_name, path=""):
                        nonlocal count  # shared counter; without this, `count += 1`
                        # below makes it a local and raises UnboundLocalError on
                        # the first grouped-shape text.
                        group_items_data = []

                        try:
                            if hasattr(group.api, 'GroupItems'):
                                group_items = group.api.GroupItems
                                for i in range(1, group_items.Count + 1):
                                    try:
                                        child_item = group_items.Item(i)
                                        item_path = f"{path}/{i}" if path else str(i)

                                        is_child_group = False
                                        try:
                                            if hasattr(child_item, 'Type') and child_item.Type == 6:
                                                is_child_group = True
                                        except:
                                            pass

                                        if is_child_group:
                                            try:
                                                child_name = f"{group_name}_child{i}"
                                                nested_items = process_group_items(child_item, -1, child_name, item_path)
                                                group_items_data.extend(nested_items)
                                            except Exception as nested_error:
                                                app_logger.warning(f"Error processing nested group {item_path}: {str(nested_error)}")
                                        else:
                                            has_text = False
                                            text_value = None

                                            try:
                                                if hasattr(child_item, 'TextFrame') and child_item.TextFrame.HasText:
                                                    text_value = child_item.TextFrame.Characters().Text
                                                    has_text = True
                                            except:
                                                pass

                                            if not has_text:
                                                try:
                                                    if hasattr(child_item, 'TextFrame2') and child_item.TextFrame2.HasText:
                                                        text_value = child_item.TextFrame2.TextRange.Text
                                                        has_text = True
                                                except:
                                                    pass

                                            if has_text and text_value and isinstance(text_value, str) and text_value.strip().startswith('='):
                                                continue

                                            if has_text and text_value and should_translate(text_value):
                                                text_value = str(text_value).replace("\n", "␊").replace("\r", "␍")

                                                try:
                                                    child_name = child_item.Name
                                                except:
                                                    child_name = f"GroupChild_{group_name}_{item_path}"

                                                if child_name in shape_name_count:
                                                    shape_name_count[child_name] += 1
                                                else:
                                                    shape_name_count[child_name] = 1

                                                unique_shape_id = f"{child_name}_{shape_name_count[child_name]}"

                                                count += 1
                                                group_items_data.append({
                                                    "count_src": count,
                                                    "sheet": sheet.name,
                                                    "shape_name": child_name,
                                                    "unique_shape_id": unique_shape_id,
                                                    "shape_index": -1,
                                                    "group_name": group_name,
                                                    "group_index": group_index,
                                                    "child_path": item_path,
                                                    "value": text_value,
                                                    "original_value": text_value,
                                                    "type": "group_textbox"
                                                })
                                    except Exception as child_error:
                                        app_logger.warning(f"Error processing group child {path}/{i}: {str(child_error)}")
                                        continue
                        except Exception as group_error:
                            app_logger.warning(f"Error accessing group items: {str(group_error)}")

                        return group_items_data

                    for shape_idx, shape in enumerate(shapes):
                        try:
                            is_group = False
                            try:
                                if hasattr(shape, 'type') and 'group' in str(shape.type).lower():
                                    is_group = True
                            except:
                                try:
                                    if shape.api.Type == 6:
                                        is_group = True
                                except:
                                    pass

                            if is_group:
                                try:
                                    group_name = shape.name
                                    group_items_data = process_group_items(shape, shape_idx, group_name)
                                    sheet_data.extend(group_items_data)
                                except Exception as group_error:
                                    app_logger.warning(f"Error processing group {shape_idx}: {str(group_error)}")
                            else:
                                try:
                                    if hasattr(shape, 'text') and shape.text:
                                        text_value = shape.text

                                        if isinstance(text_value, str) and text_value.strip().startswith('='):
                                            continue

                                        if not should_translate(text_value):
                                            continue

                                        text_value = str(text_value).replace("\n", "␊").replace("\r", "␍")

                                        original_shape_name = shape.name
                                        if original_shape_name in shape_name_count:
                                            shape_name_count[original_shape_name] += 1
                                        else:
                                            shape_name_count[original_shape_name] = 1
                                        unique_shape_id = f"{original_shape_name}_{shape_name_count[original_shape_name]}"

                                        count += 1
                                        sheet_data.append({
                                            "count_src": count,
                                            "sheet": sheet.name,
                                            "shape_name": original_shape_name,
                                            "unique_shape_id": unique_shape_id,
                                            "shape_index": shape_idx,
                                            "value": text_value,
                                            "original_value": text_value,
                                            "type": "textbox"
                                        })
                                except Exception as shape_error:
                                    app_logger.warning(f"Error processing individual shape {shape_idx}: {str(shape_error)}")
                        except Exception as e:
                            app_logger.warning(f"Error processing shape #{shape_idx}: {str(e)}")
                            continue

                    app_logger.info(f"Extracted {len([item for item in sheet_data if item['type'] in ['textbox', 'group_textbox']])} textboxes from sheet '{sheet.name}'")

            except Exception as e:
                app_logger.error(f"Error processing shapes in sheet {sheet.name}: {str(e)}")

            return sheet_data

        # Process all sheets
        for sheet in sheets:
            try:
                sheet_data = process_sheet(sheet)
                cell_data.extend(sheet_data)
            except Exception as e:
                app_logger.error(f"Error processing sheet {sheet.name}: {str(e)}")

        app_logger.info(f"Extracted {len(cell_data)} items using xlwings")

    finally:
        # Close and quit separately: when books.open raised, wb.close() failed
        # on the unbound name and app.quit() never ran, leaving one hidden
        # EXCEL.EXE behind per failure.
        try:
            if wb is not None:
                wb.close()
        except Exception as e:
            app_logger.error(f"Error closing workbook: {str(e)}")
        try:
            app.quit()
        except Exception as e:
            app_logger.error(f"Error quitting Excel: {str(e)}")

    # Extract SmartArt content using ZIP operations
    try:
        count = _extract_smartart_from_excel(file_path, cell_data, count)
    except Exception as e:
        app_logger.error(f"Error extracting SmartArt from Excel: {str(e)}")

    # Extract drawing content using ZIP operations
    try:
        count = _extract_drawing_content_from_excel(file_path, cell_data, count)
    except Exception as e:
        app_logger.error(f"Error extracting drawing content from Excel: {str(e)}")

    # Save to JSON
    filename = os.path.splitext(os.path.basename(file_path))[0]
    temp_folder = os.path.join(temp_dir, filename)
    os.makedirs(temp_folder, exist_ok=True)
    json_path = os.path.join(temp_folder, "src.json")

    with open(json_path, "w", encoding="utf-8") as json_file:
        json.dump(cell_data, json_file, ensure_ascii=False, indent=4)

    app_logger.info(f"Total extracted items: {len(cell_data)}")
    return json_path


# ============================================================================
# XLWINGS MODE - EXTRACTION HELPERS (SmartArt and Drawing)
# ============================================================================

def _extract_drawing_content_from_excel(file_path: str, content_data: List, count: int) -> int:
    """Extract text from drawing files in Excel."""
    try:
        namespaces = {
            'xdr': 'http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing',
            'a': 'http://schemas.openxmlformats.org/drawingml/2006/main',
            'r': 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'
        }

        with ZipFile(file_path, 'r') as excel_zip:
            drawing_files = [name for name in excel_zip.namelist()
                            if name.startswith('xl/drawings/drawing') and name.endswith('.xml')]
            drawing_files.sort()

            app_logger.info(f"Found {len(drawing_files)} drawing files in Excel")

            sheet_drawing_map = _get_sheet_drawing_map(excel_zip)

            for drawing_path in drawing_files:
                try:
                    drawing_match = re.search(r'drawing(\d+)\.xml', drawing_path)
                    if not drawing_match:
                        continue

                    drawing_index = int(drawing_match.group(1))
                    sheet_name = sheet_drawing_map.get(drawing_index, f"Sheet{drawing_index}")

                    drawing_xml = excel_zip.read(drawing_path)
                    drawing_tree = etree.fromstring(drawing_xml, parser=_SAFE_PARSER)

                    count = _extract_textboxes_from_drawing(
                        drawing_tree, namespaces, content_data, count,
                        drawing_path, sheet_name, drawing_index
                    )

                except Exception as e:
                    app_logger.error(f"Failed to extract drawing content from {drawing_path}: {e}")
                    continue

    except Exception as e:
        app_logger.error(f"Failed to extract drawing content from Excel: {e}")

    drawing_items = sum(1 for item in content_data if item.get('type') == 'excel_drawing')
    app_logger.info(f"Extracted {drawing_items} drawing textbox items from Excel")
    return count


def _get_sheet_drawing_map(excel_zip) -> Dict[int, str]:
    """Get mapping of drawing index to sheet name."""
    sheet_drawing_map = {}

    try:
        if 'xl/workbook.xml' in excel_zip.namelist():
            workbook_xml = excel_zip.read('xl/workbook.xml')
            workbook_tree = etree.fromstring(workbook_xml)

            sheets = workbook_tree.xpath('.//m:sheet', namespaces={'m': 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'})

            for sheet in sheets:
                sheet_name = sheet.get('name')
                sheet_id = sheet.get('sheetId')

                worksheet_path = f'xl/worksheets/sheet{sheet_id}.xml'
                if worksheet_path in excel_zip.namelist():
                    try:
                        worksheet_xml = excel_zip.read(worksheet_path)
                        worksheet_tree = etree.fromstring(worksheet_xml)

                        drawings = worksheet_tree.xpath('.//m:drawing', namespaces={'m': 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'})
                        for drawing in drawings:
                            drawing_r_id = drawing.get('{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id')
                            if drawing_r_id:
                                if sheet_id:
                                    sheet_drawing_map[int(sheet_id)] = sheet_name

                    except Exception as e:
                        app_logger.warning(f"Error processing worksheet {worksheet_path}: {e}")

    except Exception as e:
        app_logger.warning(f"Error getting sheet-drawing mapping: {e}")

    return sheet_drawing_map


def _extract_textboxes_from_drawing(drawing_tree, namespaces: Dict, content_data: List,
                                   count: int, drawing_path: str, sheet_name: str,
                                   drawing_index: int) -> int:
    """Extract text from all textboxes in a drawing."""
    anchors = drawing_tree.xpath('.//xdr:twoCellAnchor', namespaces=namespaces)

    for anchor_idx, anchor in enumerate(anchors):
        count = _process_drawing_anchor(
            anchor, namespaces, content_data, count,
            drawing_path, sheet_name, drawing_index, anchor_idx
        )

    return count


def _process_drawing_anchor(anchor, namespaces: Dict, content_data: List, count: int,
                           drawing_path: str, sheet_name: str, drawing_index: int,
                           anchor_idx: int) -> int:
    """Process a single anchor element and extract all text content."""
    textboxes = anchor.xpath('.//xdr:sp[.//xdr:txBody]', namespaces=namespaces)
    for tb_idx, textbox in enumerate(textboxes):
        count = _process_drawing_textbox(
            textbox, namespaces, content_data, count, drawing_path,
            sheet_name, drawing_index, anchor_idx, tb_idx, "textbox"
        )

    groups = anchor.xpath('.//xdr:grpSp', namespaces=namespaces)
    for group_idx, group in enumerate(groups):
        count = _process_drawing_group(
            group, namespaces, content_data, count, drawing_path,
            sheet_name, drawing_index, anchor_idx, group_idx, ""
        )

    return count


def _process_drawing_group(group, namespaces: Dict, content_data: List, count: int,
                          drawing_path: str, sheet_name: str, drawing_index: int,
                          anchor_idx: int, group_idx: int, group_path: str) -> int:
    """Process a group shape and extract text from all nested elements."""
    current_path = f"{group_path}/G{group_idx}" if group_path else f"G{group_idx}"

    group_name = ""
    try:
        cNvPr = group.xpath('.//xdr:cNvPr', namespaces=namespaces)
        if cNvPr:
            group_name = cNvPr[0].get('name', f"Group_{group_idx}")
    except:
        group_name = f"Group_{group_idx}"

    textboxes = group.xpath('./xdr:sp[.//xdr:txBody]', namespaces=namespaces)
    for tb_idx, textbox in enumerate(textboxes):
        count = _process_drawing_textbox(
            textbox, namespaces, content_data, count, drawing_path,
            sheet_name, drawing_index, anchor_idx, tb_idx, "group_textbox",
            group_name, current_path
        )

    nested_groups = group.xpath('./xdr:grpSp', namespaces=namespaces)
    for nested_idx, nested_group in enumerate(nested_groups):
        count = _process_drawing_group(
            nested_group, namespaces, content_data, count, drawing_path,
            sheet_name, drawing_index, anchor_idx, nested_idx, current_path
        )

    return count


def _process_drawing_textbox(textbox, namespaces: Dict, content_data: List, count: int,
                            drawing_path: str, sheet_name: str, drawing_index: int,
                            anchor_idx: int, tb_idx: int, textbox_type: str,
                            group_name: str = "", group_path: str = "") -> int:
    """Process a single textbox and extract its text content."""
    try:
        textbox_name = ""
        textbox_id = ""
        try:
            cNvPr = textbox.xpath('.//xdr:cNvPr', namespaces=namespaces)
            if cNvPr:
                textbox_name = cNvPr[0].get('name', f"TextBox_{tb_idx}")
                textbox_id = cNvPr[0].get('id', str(tb_idx))
        except:
            textbox_name = f"TextBox_{tb_idx}"
            textbox_id = str(tb_idx)

        tx_bodies = textbox.xpath('.//xdr:txBody', namespaces=namespaces)

        for tx_body_idx, tx_body in enumerate(tx_bodies):
            paragraphs = tx_body.xpath('.//a:p', namespaces=namespaces)

            for p_idx, paragraph in enumerate(paragraphs):
                text_runs = paragraph.xpath('.//a:r', namespaces=namespaces)

                if not text_runs:
                    text_nodes = paragraph.xpath('.//a:t', namespaces=namespaces)
                    if text_nodes and text_nodes[0].text:
                        merged_text = text_nodes[0].text.strip()
                        if merged_text and should_translate(merged_text):
                            count += 1
                            content_data.append({
                                "count_src": count,
                                "sheet": sheet_name,
                                "drawing_path": drawing_path,
                                "drawing_index": drawing_index,
                                "anchor_index": anchor_idx,
                                "textbox_index": tb_idx,
                                "tx_body_index": tx_body_idx,
                                "paragraph_index": p_idx,
                                "textbox_name": textbox_name,
                                "textbox_id": textbox_id,
                                "group_name": group_name,
                                "group_path": group_path,
                                "type": "excel_drawing",
                                "textbox_type": textbox_type,
                                "value": merged_text.replace("\n", "␊").replace("\r", "␍"),
                                "original_value": merged_text.replace("\n", "␊").replace("\r", "␍"),
                                "original_text": merged_text,
                                "run_texts": [merged_text],
                                "run_styles": [{}],
                                "run_lengths": [len(merged_text)],
                                "xpath": f".//xdr:twoCellAnchor[{anchor_idx + 1}]//xdr:sp[{tb_idx + 1}]//xdr:txBody[{tx_body_idx + 1}]//a:p[{p_idx + 1}]"
                            })
                    continue

                run_info = _process_drawing_text_runs(text_runs, namespaces)

                if not run_info['merged_text'].strip():
                    continue

                if should_translate(run_info['merged_text']):
                    count += 1
                    content_data.append({
                        "count_src": count,
                        "sheet": sheet_name,
                        "drawing_path": drawing_path,
                        "drawing_index": drawing_index,
                        "anchor_index": anchor_idx,
                        "textbox_index": tb_idx,
                        "tx_body_index": tx_body_idx,
                        "paragraph_index": p_idx,
                        "textbox_name": textbox_name,
                        "textbox_id": textbox_id,
                        "group_name": group_name,
                        "group_path": group_path,
                        "type": "excel_drawing",
                        "textbox_type": textbox_type,
                        "value": run_info['merged_text'].replace("\n", "␊").replace("\r", "␍"),
                        "original_value": run_info['merged_text'].replace("\n", "␊").replace("\r", "␍"),
                        "run_texts": run_info['run_texts'],
                        "run_styles": run_info['run_styles'],
                        "run_lengths": run_info['run_lengths'],
                        "original_text": run_info['merged_text'],
                        "xpath": f".//xdr:twoCellAnchor[{anchor_idx + 1}]//xdr:sp[{tb_idx + 1}]//xdr:txBody[{tx_body_idx + 1}]//a:p[{p_idx + 1}]"
                    })

    except Exception as e:
        app_logger.warning(f"Error processing drawing textbox: {e}")

    return count


def _process_drawing_text_runs(text_runs, namespaces: dict) -> dict:
    """Process text runs for Excel drawing."""
    merged_text = ""
    run_texts = []
    run_styles = []
    run_lengths = []

    for text_run in text_runs:
        text_node = text_run.xpath('./a:t', namespaces=namespaces)
        if text_node and text_node[0].text is not None:
            run_text = text_node[0].text
        else:
            run_text = ""

        merged_text += run_text
        run_texts.append(run_text)
        run_lengths.append(len(run_text))
        run_styles.append(_extract_drawing_run_style(text_run, namespaces))

    return {
        'merged_text': merged_text,
        'run_texts': run_texts,
        'run_styles': run_styles,
        'run_lengths': run_lengths
    }


def _extract_drawing_run_style(text_run, namespaces: dict) -> dict:
    """Extract style information from a text run in Excel drawing."""
    style_info = {}

    try:
        rpr = text_run.xpath('./a:rPr', namespaces=namespaces)
        if rpr:
            rpr_element = rpr[0]

            sz = rpr_element.get('sz')
            if sz:
                style_info['font_size'] = sz

            b = rpr_element.get('b')
            if b:
                style_info['bold'] = b

            i = rpr_element.get('i')
            if i:
                style_info['italic'] = i

            u = rpr_element.get('u')
            if u:
                style_info['underline'] = u

            latin = rpr_element.xpath('./a:latin', namespaces=namespaces)
            if latin:
                style_info['font_family'] = latin[0].get('typeface')

            solid_fill = rpr_element.xpath('./a:solidFill/a:srgbClr', namespaces=namespaces)
            if solid_fill:
                style_info['color'] = solid_fill[0].get('val')

            strike = rpr_element.get('strike')
            if strike:
                style_info['strike'] = strike

    except Exception as e:
        app_logger.warning(f"Failed to extract drawing style information: {e}")

    return style_info


def _extract_smartart_from_excel(file_path: str, content_data: List, count: int) -> int:
    """Extract text from SmartArt diagrams in Excel."""
    try:
        namespaces = {
            'a': 'http://schemas.openxmlformats.org/drawingml/2006/main',
            'dgm': 'http://schemas.openxmlformats.org/drawingml/2006/diagram',
            'dsp': 'http://schemas.microsoft.com/office/drawing/2008/diagram',
            'r': 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'
        }

        with ZipFile(file_path, 'r') as excel_zip:
            diagram_drawings = [name for name in excel_zip.namelist()
                               if name.startswith('xl/diagrams/drawing') and name.endswith('.xml')]
            diagram_drawings.sort()

            app_logger.info(f"Found {len(diagram_drawings)} SmartArt diagram files in Excel")

            for drawing_path in diagram_drawings:
                try:
                    diagram_match = re.search(r'drawing(\d+)\.xml', drawing_path)
                    if not diagram_match:
                        continue

                    diagram_index = int(diagram_match.group(1))

                    drawing_xml = excel_zip.read(drawing_path)
                    drawing_tree = etree.fromstring(drawing_xml, parser=_SAFE_PARSER)

                    shapes = drawing_tree.xpath('.//dsp:sp[.//dsp:txBody]', namespaces=namespaces)

                    for shape_index, shape in enumerate(shapes):
                        model_id = shape.get('modelId', '')

                        tx_bodies = shape.xpath('.//dsp:txBody', namespaces=namespaces)

                        for tx_body_index, tx_body in enumerate(tx_bodies):
                            paragraphs = tx_body.xpath('.//a:p', namespaces=namespaces)

                            for p_index, paragraph in enumerate(paragraphs):
                                text_runs = paragraph.xpath('.//a:r', namespaces=namespaces)

                                if not text_runs:
                                    continue

                                run_info = _process_excel_smartart_text_runs(text_runs, namespaces)

                                if not run_info['merged_text'].strip():
                                    continue

                                if should_translate(run_info['merged_text']):
                                    count += 1
                                    content_data.append({
                                        "count_src": count,
                                        "diagram_index": diagram_index,
                                        "shape_index": shape_index,
                                        "tx_body_index": tx_body_index,
                                        "paragraph_index": p_index,
                                        "model_id": model_id,
                                        "type": "excel_smartart",
                                        "value": run_info['merged_text'].replace("\n", "␊").replace("\r", "␍"),
                                        "original_value": run_info['merged_text'].replace("\n", "␊").replace("\r", "␍"),
                                        "run_texts": run_info['run_texts'],
                                        "run_styles": run_info['run_styles'],
                                        "run_lengths": run_info['run_lengths'],
                                        "drawing_path": drawing_path,
                                        "original_text": run_info['merged_text'],
                                        "xpath": f".//dsp:sp[{shape_index + 1}]//dsp:txBody[{tx_body_index + 1}]//a:p[{p_index + 1}]"
                                    })

                except Exception as e:
                    app_logger.error(f"Failed to extract SmartArt from {drawing_path}: {e}")
                    continue

    except Exception as e:
        app_logger.error(f"Failed to extract SmartArt from Excel: {e}")

    app_logger.info(f"Extracted {sum(1 for item in content_data if item.get('type') == 'excel_smartart')} SmartArt items from Excel")
    return count


def _process_excel_smartart_text_runs(text_runs, namespaces: dict) -> dict:
    """Process text runs for Excel SmartArt."""
    merged_text = ""
    run_texts = []
    run_styles = []
    run_lengths = []

    for text_run in text_runs:
        text_node = text_run.xpath('./a:t', namespaces=namespaces)
        if text_node and text_node[0].text is not None:
            run_text = text_node[0].text
        else:
            run_text = ""

        merged_text += run_text
        run_texts.append(run_text)
        run_lengths.append(len(run_text))
        run_styles.append(_extract_excel_smartart_run_style(text_run, namespaces))

    return {
        'merged_text': merged_text,
        'run_texts': run_texts,
        'run_styles': run_styles,
        'run_lengths': run_lengths
    }


def _extract_excel_smartart_run_style(text_run, namespaces: dict) -> dict:
    """Extract style information from a text run in Excel SmartArt."""
    style_info = {}

    try:
        rpr = text_run.xpath('./a:rPr', namespaces=namespaces)
        if rpr:
            rpr_element = rpr[0]

            sz = rpr_element.get('sz')
            if sz:
                style_info['font_size'] = sz

            b = rpr_element.get('b')
            if b:
                style_info['bold'] = b

            i = rpr_element.get('i')
            if i:
                style_info['italic'] = i

            u = rpr_element.get('u')
            if u:
                style_info['underline'] = u

            latin = rpr_element.xpath('./a:latin', namespaces=namespaces)
            if latin:
                style_info['font_family'] = latin[0].get('typeface')

            solid_fill = rpr_element.xpath('./a:solidFill/a:srgbClr', namespaces=namespaces)
            if solid_fill:
                style_info['color'] = solid_fill[0].get('val')

            strike = rpr_element.get('strike')
            if strike:
                style_info['strike'] = strike

    except Exception as e:
        app_logger.warning(f"Failed to extract Excel SmartArt style information: {e}")

    return style_info


# ============================================================================
# XLWINGS MODE - WRITING
# ============================================================================

def _write_with_xlwings(file_path, original_json_path, translated_json_path, result_dir, bilingual_mode=False, src_lang=None, dst_lang=None):
    """Write translated content using xlwings library."""
    import xlwings as xw

    # Load JSON data
    with open(original_json_path, "r", encoding="utf-8") as original_file:
        original_data = json.load(original_file)

    with open(translated_json_path, "r", encoding="utf-8") as translated_file:
        translated_data = json.load(translated_file)

    app_logger.info(f"Original data count: {len(original_data)}")
    app_logger.info(f"Translation data count: {len(translated_data)}")

    shrink_to_fit = _excel_shrink_enabled()   # opt-in: auto-shrink long translations
    translations = {}
    for item in translated_data:
        count_src = str(item["count_src"])
        translations[count_src] = item["translated"]

    app_logger.info(f"Translation dictionary count: {len(translations)}")

    missing_translations = []
    original_count_srcs = set(str(item["count_src"]) for item in original_data)
    translated_count_srcs = set(translations.keys())

    missing_in_translation = original_count_srcs - translated_count_srcs
    extra_in_translation = translated_count_srcs - original_count_srcs

    if missing_in_translation:
        app_logger.warning(f"Missing translations for count_src: {sorted(missing_in_translation)}")
    if extra_in_translation:
        app_logger.warning(f"Extra translations for count_src: {sorted(extra_in_translation)}")

    # Collect sheet name translations
    sheet_name_translations = {}
    for cell_info in original_data:
        if cell_info.get("type") == "sheet_name":
            count_src = str(cell_info["count_src"])
            original_sheet_name = cell_info["sheet"]
            translated_sheet_name = translations.get(count_src)
            if translated_sheet_name:
                if bilingual_mode:
                    # Format as bilingual sheet name
                    bilingual_name = _format_bilingual_text(
                        cell_info["value"], translated_sheet_name, "sheet_name"
                    )
                    sanitized_name = sanitize_sheet_name(bilingual_name)
                else:
                    sanitized_name = sanitize_sheet_name(
                        translated_sheet_name.replace("␊", "\n").replace("␍", "\r")
                    )
                sheet_name_translations[original_sheet_name] = sanitized_name

                if sanitized_name != translated_sheet_name.replace("␊", "\n").replace("␍", "\r"):
                    app_logger.warning(f"Sheet name '{translated_sheet_name}' was changed to '{sanitized_name}'")

    # Organize data by sheet and type
    sheets_data = {}
    smartart_items = []
    drawing_items = []

    for cell_info in original_data:
        if cell_info.get("type") == "sheet_name":
            continue
        elif cell_info.get("type") == "excel_smartart":
            smartart_items.append(cell_info)
            continue
        elif cell_info.get("type") == "excel_drawing":
            drawing_items.append(cell_info)
            continue

        count_src = str(cell_info["count_src"])
        sheet_name = cell_info["sheet"]

        if sheet_name not in sheets_data:
            sheets_data[sheet_name] = {
                "cells": [],
                "textboxes": []
            }

        translated_value = translations.get(count_src)
        if translated_value is None:
            missing_translations.append(count_src)
            app_logger.warning(
                f"Translation missing for count_src {count_src}. Sheet: {sheet_name}, Original text: '{cell_info['value'][:100]}...'"
            )
            translated_value = cell_info['value']

        # Format value based on mode
        if bilingual_mode:
            final_value = _format_bilingual_text(
                cell_info['value'],
                translated_value,
                "cell" if cell_info.get("type") == "cell" else "textbox"
            )
        else:
            final_value = translated_value.replace("␊", "\n").replace("␍", "\r")

        if cell_info.get("type") == "cell":
            cell_data = {
                "row": cell_info["row"],
                "column": cell_info["column"],
                "value": final_value,
                "is_merged": cell_info.get("is_merged", False),
                "count_src": count_src,
                "original_value": cell_info.get("original_value", cell_info["value"])
            }

            if cell_info.get("is_merged"):
                cell_data["merge_start_row"] = cell_info.get("merge_start_row")
                cell_data["merge_start_col"] = cell_info.get("merge_start_col")
                cell_data["merge_end_row"] = cell_info.get("merge_end_row")
                cell_data["merge_end_col"] = cell_info.get("merge_end_col")

            sheets_data[sheet_name]["cells"].append(cell_data)
        else:
            textbox_data = cell_info.copy()
            textbox_data["value"] = final_value
            textbox_data["original_value"] = cell_info.get("original_value", cell_info["value"])
            sheets_data[sheet_name]["textboxes"].append(textbox_data)

    if missing_translations:
        app_logger.warning(f"Found {len(missing_translations)} missing translations, using original text")

    # Open Excel application
    app = xw.App(visible=False)
    app.screen_updating = False
    app.display_alerts = False

    wb = None
    try:
        wb = app.books.open(file_path)

        # Handle sheet renaming
        original_to_translated_sheet_map = {}
        new_sheet_names = []

        for sheet_name, data in sheets_data.items():
            translated_sheet_name = sheet_name_translations.get(sheet_name)
            if translated_sheet_name:
                original_to_translated_sheet_map[sheet_name] = translated_sheet_name
                new_sheet_names.append((sheet_name, translated_sheet_name))

        existing_names = set(sheet.name for sheet in wb.sheets)
        temp_names = {}

        # First pass: Use temporary names to avoid conflicts
        for original_name, new_name in new_sheet_names:
            if new_name in existing_names and new_name != original_name:
                temp_name = f"temp_{original_name}_{hash(original_name) % 10000}"
                temp_names[original_name] = temp_name

        for original_name, temp_name in temp_names.items():
            try:
                wb.sheets[original_name].name = temp_name
                app_logger.info(f"Temporarily renamed sheet '{original_name}' to '{temp_name}'")
            except Exception as e:
                app_logger.warning(f"Error temporarily renaming sheet '{original_name}' to '{temp_name}': {str(e)}")

        # Second pass: Rename to final translated names
        for original_name, new_name in new_sheet_names:
            actual_original_name = temp_names.get(original_name, original_name)
            try:
                if actual_original_name == new_name:
                    app_logger.info(f"Sheet '{original_name}' translation is identical to original, skipping rename")
                    continue

                wb.sheets[actual_original_name].name = new_name
                app_logger.info(f"Successfully renamed sheet '{original_name}' to '{new_name}'")
            except Exception as e:
                app_logger.warning(f"Error renaming sheet '{original_name}' to '{new_name}': {str(e)}")
                if original_name in temp_names:
                    try:
                        wb.sheets[actual_original_name].name = original_name
                        app_logger.info(f"Restored original sheet name '{original_name}'")
                    except Exception as restore_err:
                        app_logger.error(f"Failed to restore original sheet name '{original_name}': {str(restore_err)}")

        # Update sheet data references to use translated names
        updated_sheets_data = {}
        for sheet_name, data in sheets_data.items():
            actual_sheet_name = sheet_name_translations.get(sheet_name, sheet_name)
            if actual_sheet_name in [sheet.name for sheet in wb.sheets]:
                updated_sheets_data[actual_sheet_name] = data
            else:
                updated_sheets_data[sheet_name] = data

        # Process cell and shape content
        for sheet_name, data in updated_sheets_data.items():
            try:
                sheet = wb.sheets[sheet_name]

                app_logger.info(f"Processing {len(data['cells'])} cells in sheet '{sheet_name}'")

                cells_to_process = sorted(data["cells"], key=lambda x: (x["row"], x["column"]))

                successful_updates = 0
                failed_updates = 0

                batch_size = 1000
                for batch_start in range(0, len(cells_to_process), batch_size):
                    batch_end = min(batch_start + batch_size, len(cells_to_process))
                    app_logger.info(f"Processing cell batch {batch_start//batch_size + 1}/{(len(cells_to_process)-1)//batch_size + 1}")

                    for cell_data in cells_to_process[batch_start:batch_end]:
                        try:
                            row = cell_data["row"]
                            column = cell_data["column"]
                            value = cell_data["value"]
                            is_merged = cell_data.get("is_merged", False)
                            count_src = cell_data.get("count_src", "unknown")

                            if row < 1 or column < 1:
                                app_logger.warning(f"Invalid cell position ({row}, {column}) for count_src {count_src}, skipping")
                                failed_updates += 1
                                continue

                            if is_merged:
                                merge_start_row = cell_data.get("merge_start_row", row)
                                merge_start_col = cell_data.get("merge_start_col", column)

                                if row != merge_start_row or column != merge_start_col:
                                    app_logger.warning(f"Cell ({row}, {column}) count_src {count_src} is merged but not at top-left position. Using ({merge_start_row}, {merge_start_col}) instead")
                                    row = merge_start_row
                                    column = merge_start_col

                            sheet.cells(row, column).value = value
                            # Same rule as the openpyxl path (_apply_shrink_to_fit):
                            # only when the translation is LONGER than the source.
                            if shrink_to_fit and len(str(value or "")) > len(
                                    str(cell_data.get("original_value") or "")):
                                try:
                                    _rng = sheet.cells(row, column).api
                                    if not _rng.WrapText:      # shrink & wrap are exclusive
                                        _rng.ShrinkToFit = True
                                except Exception:  # noqa: BLE001
                                    pass
                            successful_updates += 1

                            if successful_updates % 100 == 0:
                                app_logger.debug(f"Successfully updated {successful_updates} cells in sheet '{sheet_name}'")

                        except Exception as cell_error:
                            failed_updates += 1
                            app_logger.warning(f"Error updating cell ({row}, {column}) count_src {count_src}: {str(cell_error)}")
                            continue

                app_logger.info(f"Cell processing completed for sheet '{sheet_name}': {successful_updates} successful, {failed_updates} failed")

                # Process textboxes
                app_logger.info(f"Processing {len(data['textboxes'])} textboxes in sheet '{sheet_name}'")

                try:
                    all_shapes = list(sheet.shapes)
                except Exception as shapes_error:
                    app_logger.warning(f"Error getting shapes from sheet '{sheet_name}': {str(shapes_error)}")
                    all_shapes = []

                normal_textboxes = [tb for tb in data["textboxes"] if tb.get("type") == "textbox"]
                group_textboxes = [tb for tb in data["textboxes"] if tb.get("type") == "group_textbox"]

                textbox_success = 0
                textbox_failed = 0

                # Process normal textboxes
                for textbox in normal_textboxes:
                    try:
                        matched = False
                        shape_index = textbox.get("shape_index")
                        count_src = textbox.get("count_src", "unknown")

                        if shape_index is not None and 0 <= shape_index < len(all_shapes):
                            try:
                                shape = all_shapes[shape_index]
                                if hasattr(shape, 'text'):
                                    shape.text = textbox["value"]
                                    matched = True
                                    textbox_success += 1
                                    app_logger.debug(f"Updated textbox by index {shape_index}, count_src {count_src}")
                            except Exception as e:
                                app_logger.warning(f"Error updating shape by index {shape_index}, count_src {count_src}: {str(e)}")

                        if not matched and textbox.get("unique_shape_id"):
                            try:
                                original_name = textbox["shape_name"]
                                same_name_shapes = [s for s in all_shapes if s.name == original_name]
                                unique_id_parts = textbox["unique_shape_id"].split("_")
                                if len(unique_id_parts) > 1:
                                    id_number = int(unique_id_parts[-1])
                                    if 1 <= id_number <= len(same_name_shapes):
                                        shape = same_name_shapes[id_number - 1]
                                        if hasattr(shape, 'text'):
                                            shape.text = textbox["value"]
                                            matched = True
                                            textbox_success += 1
                                            app_logger.debug(f"Updated shape by unique ID: {textbox['unique_shape_id']}, count_src {count_src}")
                            except Exception as e:
                                app_logger.warning(f"Error updating shape with unique ID {textbox['unique_shape_id']}, count_src {count_src}: {str(e)}")

                        if not matched:
                            try:
                                for shape in all_shapes:
                                    if shape.name == textbox["shape_name"]:
                                        if hasattr(shape, 'text'):
                                            shape.text = textbox["value"]
                                            matched = True
                                            textbox_success += 1
                                            app_logger.debug(f"Updated shape by name: {textbox['shape_name']}, count_src {count_src}")
                                            break
                            except Exception as e:
                                app_logger.warning(f"Error updating shape by name {textbox['shape_name']}, count_src {count_src}: {str(e)}")

                        if not matched:
                            textbox_failed += 1
                            app_logger.warning(f"Could not find shape to update: {textbox.get('shape_name', 'unknown')}, count_src {count_src}")

                    except Exception as textbox_error:
                        textbox_failed += 1
                        app_logger.warning(f"Error processing textbox count_src {textbox.get('count_src', 'unknown')}: {str(textbox_error)}")
                        continue

                # Process group textboxes
                for textbox in group_textboxes:
                    try:
                        count_src = textbox.get("count_src", "unknown")
                        group_name = textbox.get("group_name")
                        group_index = textbox.get("group_index")
                        child_path = textbox.get("child_path")

                        if not child_path:
                            child_path = str(textbox.get("child_index", ""))

                        group = None

                        if group_index is not None and 0 <= group_index < len(all_shapes):
                            try:
                                group = all_shapes[group_index]
                            except:
                                pass

                        if not group and group_name:
                            for shape in all_shapes:
                                if shape.name == group_name:
                                    group = shape
                                    break

                        if group and child_path and hasattr(group.api, 'GroupItems'):
                            def navigate_to_child(parent_group, path):
                                path_parts = path.split('/')
                                current_item = parent_group

                                for part in path_parts:
                                    try:
                                        idx = int(part)
                                        if hasattr(current_item.api, 'GroupItems'):
                                            items = current_item.api.GroupItems
                                            if 1 <= idx <= items.Count:
                                                current_item = items.Item(idx)
                                            else:
                                                return None
                                        else:
                                            return None
                                    except:
                                        return None

                                return current_item

                            child_item = navigate_to_child(group, child_path)

                            if child_item:
                                updated = False

                                try:
                                    if hasattr(child_item, 'TextFrame') and child_item.TextFrame.HasText:
                                        child_item.TextFrame.Characters().Text = textbox["value"]
                                        updated = True
                                        textbox_success += 1
                                        app_logger.debug(f"Updated group '{group_name}' child with path {child_path} using TextFrame, count_src {count_src}")
                                except:
                                    pass

                                if not updated:
                                    try:
                                        if hasattr(child_item, 'TextFrame2'):
                                            child_item.TextFrame2.TextRange.Text = textbox["value"]
                                            updated = True
                                            textbox_success += 1
                                            app_logger.debug(f"Updated group '{group_name}' child with path {child_path} using TextFrame2, count_src {count_src}")
                                    except:
                                        pass

                                if not updated:
                                    textbox_failed += 1
                                    app_logger.warning(f"Could not update group '{group_name}' child with path {child_path}, count_src {count_src}")
                            else:
                                textbox_failed += 1
                                app_logger.warning(f"Could not navigate to child with path {child_path} in group '{group_name}', count_src {count_src}")
                        else:
                            textbox_failed += 1
                            app_logger.warning(f"Could not find group '{group_name}' or it lacks GroupItems, count_src {count_src}")
                    except Exception as e:
                        textbox_failed += 1
                        count_src = textbox.get("count_src", "unknown")
                        app_logger.warning(f"Error processing group shape, group: {textbox.get('group_name')}, path: {textbox.get('child_path')}, count_src {count_src}: {str(e)}")
                        continue

                app_logger.info(f"Textbox processing completed for sheet '{sheet_name}': {textbox_success} successful, {textbox_failed} failed")

            except Exception as e:
                app_logger.error(f"Error processing sheet {sheet_name}: {str(e)}")
                continue

        # Save the workbook
        result_folder = os.path.join(result_dir)
        os.makedirs(result_folder, exist_ok=True)

        # Use source_lang2target_lang format if available, otherwise fallback to _translated
        if src_lang and dst_lang:
            lang_suffix = f"{src_lang}2{dst_lang}"
        else:
            lang_suffix = "translated"

        result_path = os.path.join(
            result_folder,
            f"{os.path.splitext(os.path.basename(file_path))[0]}_{lang_suffix}{os.path.splitext(file_path)[1]}"
        )

        try:
            wb.save(result_path)
            app_logger.info(f"Translated Excel (without drawing/SmartArt) saved to: {result_path}")
        except Exception as e:
            app_logger.error(f"Failed to save translated Excel: {str(e)}")
            fallback_path = os.path.join(
                result_folder,
                f"{os.path.splitext(os.path.basename(file_path))[0]}_{lang_suffix}_fallback{os.path.splitext(file_path)[1]}"
            )
            try:
                wb.save(fallback_path)
                app_logger.info(f"Translated Excel saved to fallback path: {fallback_path}")
                result_path = fallback_path
            except Exception as e2:
                app_logger.error(f"Failed to save translated Excel to fallback path: {str(e2)}")
                raise

    finally:
        # Close and quit separately (see _extract_with_xlwings): quit must run
        # even when the workbook never opened or fails to close.
        try:
            if wb is not None:
                wb.close()
        except Exception as e:
            app_logger.error(f"Error closing workbook: {str(e)}")
        try:
            app.quit()
        except Exception as e:
            app_logger.error(f"Error quitting Excel: {str(e)}")

    # Process SmartArt
    if smartart_items:
        app_logger.info(f"Processing {len(smartart_items)} SmartArt translations")
        try:
            if bilingual_mode:
                result_path = _apply_excel_smartart_bilingual_translations_to_file(result_path, smartart_items, translations)
            else:
                result_path = _apply_excel_smartart_translations_to_file(result_path, smartart_items, translations)
        except Exception as e:
            app_logger.error(f"Failed to apply SmartArt translations: {str(e)}")

    # Process Drawing
    if drawing_items:
        app_logger.info(f"Processing {len(drawing_items)} drawing translations")
        try:
            if bilingual_mode:
                result_path = _apply_excel_drawing_bilingual_translations_to_file(result_path, drawing_items, translations)
            else:
                result_path = _apply_excel_drawing_translations_to_file(result_path, drawing_items, translations)
        except Exception as e:
            app_logger.error(f"Failed to apply drawing translations: {str(e)}")

    return result_path


# ============================================================================
# XLWINGS MODE - WRITING HELPERS (Drawing)
# ============================================================================

_CHART_NS = {
    "a": "http://schemas.openxmlformats.org/drawingml/2006/main",
    "c": "http://schemas.openxmlformats.org/drawingml/2006/chart",
}
_COMMENT_NS = {"s": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}


def _chart_translatable_nodes(tree):
    """(node, kind) pairs for a chart: rich-text runs and string-cache values.

    Numeric caches (c:numCache) are intentionally left out."""
    nodes = []
    for n in tree.xpath(".//a:t", namespaces=_CHART_NS):
        nodes.append((n, "a_t"))
    for n in tree.xpath(".//c:strCache/c:pt/c:v", namespaces=_CHART_NS):
        nodes.append((n, "str_v"))
    return nodes


def _extract_excel_charts(file_path, content_data, count):
    """Extract translatable text from xl/charts/chartN.xml (titles, axis/labels,
    series & category cache values). openpyxl rewrites charts lossily, so these
    are written back at the ZIP level after the original chart is restored."""
    try:
        with ZipFile(file_path, "r") as zf:
            chart_files = sorted(n for n in zf.namelist()
                                 if re.match(r"xl/charts/chart\d+\.xml$", n))
            for chart_file in chart_files:
                try:
                    tree = etree.fromstring(zf.read(chart_file), parser=_SAFE_PARSER)
                except etree.XMLSyntaxError as e:
                    app_logger.warning(f"Failed to parse {chart_file}: {e}")
                    continue
                for node_index, (node, kind) in enumerate(_chart_translatable_nodes(tree)):
                    text = (node.text or "").strip()
                    if not text or not should_translate(text):
                        continue
                    count += 1
                    content_data.append({
                        "count_src": count, "type": "excel_chart", "value": node.text,
                        "chart_file": chart_file, "node_kind": kind, "node_index": node_index,
                    })
    except Exception as e:
        app_logger.error(f"Failed to extract Excel charts: {e}")
    charts = sum(1 for i in content_data if i.get("type") == "excel_chart")
    app_logger.info(f"Extracted {charts} chart text items from Excel")
    return count


def _comment_files(names):
    return sorted(n for n in names
                  if re.match(r"xl/comments\d+\.xml$", n)
                  or re.match(r"xl/comments/comment\d+\.xml$", n))


def _extract_excel_comments(file_path, content_data, count):
    """Extract cell-comment text (legacy xl/comments*.xml: text/r/t runs)."""
    try:
        with ZipFile(file_path, "r") as zf:
            for comment_file in _comment_files(zf.namelist()):
                try:
                    tree = etree.fromstring(zf.read(comment_file), parser=_SAFE_PARSER)
                except etree.XMLSyntaxError as e:
                    app_logger.warning(f"Failed to parse {comment_file}: {e}")
                    continue
                for node_index, node in enumerate(tree.xpath(".//s:t", namespaces=_COMMENT_NS)):
                    text = (node.text or "").strip()
                    if not text or not should_translate(text):
                        continue
                    count += 1
                    content_data.append({
                        "count_src": count, "type": "excel_comment", "value": node.text,
                        "comment_file": comment_file, "node_index": node_index,
                    })
    except Exception as e:
        app_logger.error(f"Failed to extract Excel comments: {e}")
    comments = sum(1 for i in content_data if i.get("type") == "excel_comment")
    app_logger.info(f"Extracted {comments} comment text items from Excel")
    return count


def _force_restore_excel_parts(original_path, result_path, prefixes):
    """Overwrite result parts under `prefixes` with the original's bytes.

    For charts (openpyxl rewrites them lossily, dropping caches/styling) and
    comments (openpyxl regenerates the XML, which would break index-based
    patching). Restoring the original bytes guarantees the ZIP-level patch edits
    the exact structure extraction saw. Content_Types overrides are re-added."""
    with ZipFile(original_path, "r") as z:
        orig = {n: z.read(n) for n in z.namelist()}
    with ZipFile(result_path, "r") as z:
        res = {n: z.read(n) for n in z.namelist()}

    touched = False
    # Drop openpyxl's OWN versions of these parts first. On save openpyxl renames
    # and duplicates media (one copy per drawing anchor — e.g. 30 images balloon
    # to ~200) and rewrites drawing rels; leaving those alongside the restored
    # originals produces duplicate media and dangling/mismatched relationships
    # that Excel refuses to open (openpyxl itself is lenient and still reads it).
    # Removing them, then restoring the original bytes, yields the original's
    # self-consistent drawing/media/rels subsystem.
    for n in list(res.keys()):
        if n.startswith(prefixes) and n not in orig:
            del res[n]
            touched = True
    for n, b in orig.items():
        if n.startswith(prefixes) and res.get(n) != b:
            res[n] = b
            touched = True
    if not touched:
        return

    ct = "[Content_Types].xml"
    if ct in orig and ct in res:
        ctr = res[ct].decode("utf-8")
        orig_ct = orig[ct].decode("utf-8")
        for ov in re.findall(r'<Override\b[^>]*?/>', orig_ct):
            part = re.search(r'PartName="([^"]+)"', ov)
            if part and part.group(1).lstrip("/").startswith(prefixes) and part.group(1) not in ctr:
                ctr = ctr.replace("</Types>", ov + "</Types>")
        # Re-add <Default Extension> entries for restored parts whose extension the
        # result no longer declares. openpyxl drops the Default when it drops an
        # image it can't model (e.g. emf/wmf); restoring that image without its
        # Default leaves an orphan part with no content type, which Excel refuses
        # to open (openpyxl itself is lenient and still reads it).
        have_defaults = {e.lower() for e in re.findall(r'<Default Extension="([^"]+)"', ctr)}
        restored_exts = {n.rsplit(".", 1)[-1].lower() for n in orig
                         if n.startswith(prefixes) and "." in n}
        for ext in restored_exts - have_defaults:
            m = re.search(r'<Default Extension="' + re.escape(ext) + r'"[^>]*?/>', orig_ct, re.I)
            if m:
                ctr = ctr.replace("</Types>", m.group(0) + "</Types>")
        res[ct] = ctr.encode("utf-8")

    tmp = result_path + ".force.tmp"
    with ZipFile(tmp, "w", ZIP_DEFLATED) as zout:
        for n, b in res.items():
            zout.writestr(n, b)
    shutil.move(tmp, result_path)


def _apply_excel_chart_translations_to_file(file_path, chart_items, translations, bilingual_mode=False):
    """Patch translated text into xl/charts/chartN.xml parts (ZIP level)."""
    if not chart_items:
        return file_path
    by_file = {}
    for item in chart_items:
        by_file.setdefault(item["chart_file"], []).append(item)

    tmp = file_path + ".chart.tmp"
    try:
        with ZipFile(file_path, "r") as zin, ZipFile(tmp, "w", ZIP_DEFLATED) as zout:
            modified = set(by_file)
            for info in zin.infolist():
                if info.filename in modified:
                    continue
                zout.writestr(info, zin.read(info.filename))
            for chart_file, items in by_file.items():
                if chart_file not in zin.namelist():
                    continue
                tree = etree.fromstring(zin.read(chart_file), parser=_SAFE_PARSER)
                nodes = _chart_translatable_nodes(tree)
                for item in items:
                    translated = translations.get(str(item["count_src"]))
                    if not translated:
                        continue
                    idx = item["node_index"]
                    if 0 <= idx < len(nodes):
                        node, _ = nodes[idx]
                        text = translated.replace("␊", "\n").replace("␍", "\r")
                        if bilingual_mode:
                            text = _format_bilingual_text(item["value"], translated, "cell")
                        node.text = text
                zout.writestr(chart_file, etree.tostring(tree, xml_declaration=True,
                                                         encoding="UTF-8", standalone="yes"))
        shutil.move(tmp, file_path)
    except Exception as e:
        app_logger.error(f"Failed to apply Excel chart translations: {e}")
        if os.path.exists(tmp):
            os.remove(tmp)
    return file_path


def _apply_excel_comment_translations_to_file(file_path, comment_items, translations, bilingual_mode=False):
    """Patch translated text into xl/comments*.xml parts (ZIP level)."""
    if not comment_items:
        return file_path
    by_file = {}
    for item in comment_items:
        by_file.setdefault(item["comment_file"], []).append(item)

    tmp = file_path + ".comment.tmp"
    try:
        with ZipFile(file_path, "r") as zin, ZipFile(tmp, "w", ZIP_DEFLATED) as zout:
            modified = set(by_file)
            for info in zin.infolist():
                if info.filename in modified:
                    continue
                zout.writestr(info, zin.read(info.filename))
            for comment_file, items in by_file.items():
                if comment_file not in zin.namelist():
                    continue
                tree = etree.fromstring(zin.read(comment_file), parser=_SAFE_PARSER)
                nodes = tree.xpath(".//s:t", namespaces=_COMMENT_NS)
                for item in items:
                    translated = translations.get(str(item["count_src"]))
                    if not translated:
                        continue
                    idx = item["node_index"]
                    if 0 <= idx < len(nodes):
                        text = translated.replace("␊", "\n").replace("␍", "\r")
                        if bilingual_mode:
                            text = _format_bilingual_text(item["value"], translated, "cell")
                        nodes[idx].text = text
                zout.writestr(comment_file, etree.tostring(tree, xml_declaration=True,
                                                          encoding="UTF-8", standalone="yes"))
        shutil.move(tmp, file_path)
    except Exception as e:
        app_logger.error(f"Failed to apply Excel comment translations: {e}")
        if os.path.exists(tmp):
            os.remove(tmp)
    return file_path


# ============================================================================
# ADDITIVE: DRAWING ALT-TEXT  (xdr:cNvPr @descr / @title attributes)
# ============================================================================

_XDR_NS = {
    "xdr": "http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing",
    "a": "http://schemas.openxmlformats.org/drawingml/2006/main",
}


def _drawing_files(names):
    return sorted(n for n in names
                  if n.startswith("xl/drawings/drawing") and n.endswith(".xml"))


def _extract_excel_drawing_alttext(file_path, content_data, count):
    """Extract translatable alt-text ATTRIBUTES (descr/title) from shape
    cNvPr elements in xl/drawings/*.xml. These are accessibility strings, not
    element text, so they need their own attribute-based write-back. The
    enumeration order of cNvPr nodes is the stable locator."""
    try:
        with ZipFile(file_path, "r") as zf:
            for drawing_file in _drawing_files(zf.namelist()):
                try:
                    tree = etree.fromstring(zf.read(drawing_file), parser=_SAFE_PARSER)
                except etree.XMLSyntaxError as e:
                    app_logger.warning(f"Failed to parse {drawing_file}: {e}")
                    continue
                cnvprs = tree.xpath(".//xdr:cNvPr", namespaces=_XDR_NS)
                for node_index, cnvpr in enumerate(cnvprs):
                    for attr in ("descr", "title"):
                        text = (cnvpr.get(attr) or "").strip()
                        if not text or not should_translate(text):
                            continue
                        count += 1
                        content_data.append({
                            "count_src": count, "type": "excel_alttext",
                            "value": cnvpr.get(attr),
                            "drawing_file": drawing_file,
                            "node_index": node_index, "attr": attr,
                        })
    except Exception as e:
        app_logger.error(f"Failed to extract Excel drawing alt-text: {e}")
    items = sum(1 for i in content_data if i.get("type") == "excel_alttext")
    app_logger.info(f"Extracted {items} drawing alt-text items from Excel")
    return count


def _apply_excel_alttext_translations_to_file(file_path, alttext_items, translations, bilingual_mode=False):
    """Patch translated alt-text into xdr:cNvPr @descr/@title (ZIP level)."""
    if not alttext_items:
        return file_path
    by_file = {}
    for item in alttext_items:
        by_file.setdefault(item["drawing_file"], []).append(item)

    tmp = file_path + ".alttext.tmp"
    try:
        with ZipFile(file_path, "r") as zin, ZipFile(tmp, "w", ZIP_DEFLATED) as zout:
            modified = set(by_file)
            for info in zin.infolist():
                if info.filename in modified:
                    continue
                zout.writestr(info, zin.read(info.filename))
            for drawing_file, items in by_file.items():
                if drawing_file not in zin.namelist():
                    continue
                tree = etree.fromstring(zin.read(drawing_file), parser=_SAFE_PARSER)
                cnvprs = tree.xpath(".//xdr:cNvPr", namespaces=_XDR_NS)
                for item in items:
                    translated = translations.get(str(item["count_src"]))
                    if not translated:
                        continue
                    idx = item["node_index"]
                    if 0 <= idx < len(cnvprs):
                        text = translated.replace("␊", "\n").replace("␍", "\r")
                        if bilingual_mode:
                            text = _format_bilingual_text(item["value"], translated, "sheet_name")
                        cnvprs[idx].set(item["attr"], text)
                zout.writestr(drawing_file, etree.tostring(tree, xml_declaration=True,
                                                           encoding="UTF-8", standalone="yes"))
        shutil.move(tmp, file_path)
    except Exception as e:
        app_logger.error(f"Failed to apply Excel alt-text translations: {e}")
        if os.path.exists(tmp):
            os.remove(tmp)
    return file_path


# ============================================================================
# ADDITIVE: THREADED COMMENTS  (xl/threadedComments/threadedComment*.xml)
# ============================================================================

_THREADEDCOMMENT_NS = {
    "tc": "http://schemas.microsoft.com/office/spreadsheetml/2018/threadedcomments",
}


def _threaded_comment_files(names):
    return sorted(n for n in names
                  if re.match(r"xl/threadedComments/threadedComment\d+\.xml$", n))


def _extract_excel_threaded_comments(file_path, content_data, count):
    """Extract modern threaded-comment text (xl/threadedComments/*.xml:
    <tc:text> elements). Written back at the ZIP level like legacy comments."""
    try:
        with ZipFile(file_path, "r") as zf:
            for tc_file in _threaded_comment_files(zf.namelist()):
                try:
                    tree = etree.fromstring(zf.read(tc_file), parser=_SAFE_PARSER)
                except etree.XMLSyntaxError as e:
                    app_logger.warning(f"Failed to parse {tc_file}: {e}")
                    continue
                for node_index, node in enumerate(tree.xpath(".//tc:text", namespaces=_THREADEDCOMMENT_NS)):
                    text = (node.text or "").strip()
                    if not text or not should_translate(text):
                        continue
                    count += 1
                    content_data.append({
                        "count_src": count, "type": "excel_threadedcomment",
                        "value": node.text, "comment_file": tc_file,
                        "node_index": node_index,
                    })
    except Exception as e:
        app_logger.error(f"Failed to extract Excel threaded comments: {e}")
    items = sum(1 for i in content_data if i.get("type") == "excel_threadedcomment")
    app_logger.info(f"Extracted {items} threaded-comment text items from Excel")
    return count


def _apply_excel_threaded_comment_translations_to_file(file_path, tc_items, translations, bilingual_mode=False):
    """Patch translated text into xl/threadedComments/*.xml (ZIP level)."""
    if not tc_items:
        return file_path
    by_file = {}
    for item in tc_items:
        by_file.setdefault(item["comment_file"], []).append(item)

    tmp = file_path + ".tcomment.tmp"
    try:
        with ZipFile(file_path, "r") as zin, ZipFile(tmp, "w", ZIP_DEFLATED) as zout:
            modified = set(by_file)
            for info in zin.infolist():
                if info.filename in modified:
                    continue
                zout.writestr(info, zin.read(info.filename))
            for tc_file, items in by_file.items():
                if tc_file not in zin.namelist():
                    continue
                tree = etree.fromstring(zin.read(tc_file), parser=_SAFE_PARSER)
                nodes = tree.xpath(".//tc:text", namespaces=_THREADEDCOMMENT_NS)
                for item in items:
                    translated = translations.get(str(item["count_src"]))
                    if not translated:
                        continue
                    idx = item["node_index"]
                    if 0 <= idx < len(nodes):
                        text = translated.replace("␊", "\n").replace("␍", "\r")
                        if bilingual_mode:
                            text = _format_bilingual_text(item["value"], translated, "cell")
                        nodes[idx].text = text
                zout.writestr(tc_file, etree.tostring(tree, xml_declaration=True,
                                                      encoding="UTF-8", standalone="yes"))
        shutil.move(tmp, file_path)
    except Exception as e:
        app_logger.error(f"Failed to apply Excel threaded-comment translations: {e}")
        if os.path.exists(tmp):
            os.remove(tmp)
    return file_path


# ============================================================================
# ADDITIVE: SHEET HEADER / FOOTER  (xl/worksheets/sheetN.xml <headerFooter>)
# ============================================================================

_SSML_NS = {"s": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
_HF_FIELDS = ("oddHeader", "oddFooter", "evenHeader", "evenFooter",
              "firstHeader", "firstFooter")

# Header/footer strings interleave format codes with literal text. Codes:
#   &&                     -> a literal ampersand
#   &"Font,Style"          -> font selection (may contain spaces/commas)
#   &NN                    -> font size (one or more digits)
#   &<single letter/sym>   -> position/field codes (&L &C &R &P &N &D &T &Z
#                             &F &A &G &B &I &U &E &S &X &Y &K... )
# Anything else is literal text. We translate ONLY literal runs.
_HF_CODE_RE = re.compile(r'&&|&"[^"]*"|&\d+|&.')


def _split_header_footer(text):
    """Split a header/footer string into ('code'|'text', value) segments,
    preserving every &-code verbatim and in order."""
    segments = []
    pos = 0
    for m in _HF_CODE_RE.finditer(text):
        if m.start() > pos:
            segments.append(("text", text[pos:m.start()]))
        segments.append(("code", m.group(0)))
        pos = m.end()
    if pos < len(text):
        segments.append(("text", text[pos:]))
    return segments


def _join_header_footer(segments):
    return "".join(value for _, value in segments)


def _sheet_path_map(zf):
    """Map worksheet sheet name -> 'xl/worksheets/sheetN.xml' part path for the
    given open ZipFile, resolved via workbook.xml + workbook rels."""
    mapping = {}
    try:
        if "xl/workbook.xml" not in zf.namelist():
            return mapping
        wb_tree = etree.fromstring(zf.read("xl/workbook.xml"), parser=_SAFE_PARSER)
        rels = {}
        rels_path = "xl/_rels/workbook.xml.rels"
        if rels_path in zf.namelist():
            rel_tree = etree.fromstring(zf.read(rels_path), parser=_SAFE_PARSER)
            for rel in rel_tree.xpath(
                    ".//r:Relationship",
                    namespaces={"r": "http://schemas.openxmlformats.org/package/2006/relationships"}):
                rels[rel.get("Id")] = rel.get("Target")
        r_ns = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
        for sheet in wb_tree.xpath(".//s:sheets/s:sheet", namespaces=_SSML_NS):
            name = sheet.get("name")
            rid = sheet.get(f"{{{r_ns}}}id")
            target = rels.get(rid)
            if not name or not target:
                continue
            target = target.lstrip("/")
            if not target.startswith("xl/"):
                target = "xl/" + target
            mapping[name] = target
    except Exception as e:
        app_logger.warning(f"Failed to build sheet path map: {e}")
    return mapping


def _extract_excel_header_footer(file_path, content_data, count):
    """Extract translatable literal text from each sheet's <headerFooter>
    children. Format codes (&L/&C/&R/&P/&N/&D/&"font,style"/&12 ...) are split
    out and preserved; only literal runs become translatable items, located by
    (sheet name, field, segment index)."""
    try:
        with ZipFile(file_path, "r") as zf:
            sheet_paths = _sheet_path_map(zf)
            for sheet_name, sheet_path in sheet_paths.items():
                if sheet_path not in zf.namelist():
                    continue
                try:
                    tree = etree.fromstring(zf.read(sheet_path), parser=_SAFE_PARSER)
                except etree.XMLSyntaxError as e:
                    app_logger.warning(f"Failed to parse {sheet_path}: {e}")
                    continue
                hf = tree.xpath(".//s:headerFooter", namespaces=_SSML_NS)
                if not hf:
                    continue
                for field in _HF_FIELDS:
                    nodes = hf[0].xpath(f"./s:{field}", namespaces=_SSML_NS)
                    if not nodes or not nodes[0].text:
                        continue
                    segments = _split_header_footer(nodes[0].text)
                    for seg_index, (kind, value) in enumerate(segments):
                        if kind != "text" or not value.strip() or not should_translate(value):
                            continue
                        count += 1
                        content_data.append({
                            "count_src": count, "type": "excel_headerfooter",
                            "value": value, "sheet": sheet_name,
                            "sheet_path": sheet_path, "field": field,
                            "segment_index": seg_index,
                        })
    except Exception as e:
        app_logger.error(f"Failed to extract Excel header/footer: {e}")
    items = sum(1 for i in content_data if i.get("type") == "excel_headerfooter")
    app_logger.info(f"Extracted {items} header/footer text items from Excel")
    return count


def _apply_excel_header_footer_translations_to_file(file_path, hf_items, translations, bilingual_mode=False):
    """Patch translated literal segments back into each sheet's <headerFooter>,
    re-splitting the (openpyxl-preserved) string and replacing only the located
    literal segments while keeping every &-code intact and in order."""
    if not hf_items:
        return file_path

    tmp = file_path + ".headerfooter.tmp"
    try:
        with ZipFile(file_path, "r") as zin:
            names = set(zin.namelist())
            sheet_paths = _sheet_path_map(zin)
            # Group items by worksheet part path -> field -> {seg_index: item}.
            # Prefer the stored part path (stable across sheet renames); fall
            # back to resolving the current sheet name.
            by_part = {}
            for item in hf_items:
                part = item.get("sheet_path")
                if not part or part not in names:
                    part = sheet_paths.get(item["sheet"])
                if not part:
                    continue
                by_part.setdefault(part, {}).setdefault(item["field"], {})[item["segment_index"]] = item

            with ZipFile(tmp, "w", ZIP_DEFLATED) as zout:
                modified = set(by_part)
                for info in zin.infolist():
                    if info.filename in modified:
                        continue
                    zout.writestr(info, zin.read(info.filename))
                for part, fields in by_part.items():
                    if part not in zin.namelist():
                        continue
                    tree = etree.fromstring(zin.read(part), parser=_SAFE_PARSER)
                    hf = tree.xpath(".//s:headerFooter", namespaces=_SSML_NS)
                    if hf:
                        for field, seg_map in fields.items():
                            nodes = hf[0].xpath(f"./s:{field}", namespaces=_SSML_NS)
                            if not nodes or not nodes[0].text:
                                continue
                            segments = _split_header_footer(nodes[0].text)
                            for seg_index, item in seg_map.items():
                                if not (0 <= seg_index < len(segments)):
                                    continue
                                kind, _value = segments[seg_index]
                                if kind != "text":
                                    continue
                                translated = translations.get(str(item["count_src"]))
                                if not translated:
                                    continue
                                text = translated.replace("␊", "\n").replace("␍", "\r")
                                if bilingual_mode:
                                    text = _format_bilingual_text(item["value"], translated, "sheet_name")
                                segments[seg_index] = ("text", text)
                            nodes[0].text = _join_header_footer(segments)
                    zout.writestr(part, etree.tostring(tree, xml_declaration=True,
                                                       encoding="UTF-8", standalone="yes"))
        shutil.move(tmp, file_path)
    except Exception as e:
        app_logger.error(f"Failed to apply Excel header/footer translations: {e}")
        if os.path.exists(tmp):
            os.remove(tmp)
    return file_path


def _restore_drawingml_parts(original_path: str, result_path: str) -> None:
    """Restore DrawingML parts that openpyxl dropped when re-saving.

    openpyxl's object model does not understand textboxes/shapes/SmartArt, so
    ``Workbook.save`` strips ``xl/drawings``/``xl/diagrams``/``xl/charts``, the
    worksheet ``<drawing>`` references, the worksheet rels and the matching
    Content_Types overrides. This grafts those parts back from the original file
    (verbatim) so the later ZIP-level translation patch has something to edit.
    The result stays a valid workbook that openpyxl can reopen.
    """
    draw_prefixes = ("xl/drawings/", "xl/diagrams/", "xl/charts/")

    def is_drawingish(name):
        return name.startswith(draw_prefixes)

    with ZipFile(original_path, "r") as z:
        orig_names = z.namelist()
        orig_blobs = {n: z.read(n) for n in orig_names}
    with ZipFile(result_path, "r") as z:
        res_blobs = {n: z.read(n) for n in z.namelist()}

    dropped = [n for n in orig_names if is_drawingish(n) and n not in res_blobs]
    if not dropped:
        return  # openpyxl kept everything (e.g. only charts it can model)

    # 1) restore the dropped drawing/diagram/chart parts (and their rels) verbatim
    for n in dropped:
        res_blobs[n] = orig_blobs[n]

    # 2) restore drawing relationships into each worksheet's .rels
    for n in orig_names:
        if not re.match(r"xl/worksheets/_rels/sheet\d+\.xml\.rels$", n):
            continue
        draw_rels = re.findall(r'<Relationship\b[^>]*?/drawing"[^>]*?/>',
                               orig_blobs[n].decode("utf-8"))
        if not draw_rels:
            continue
        if n in res_blobs:
            cur = res_blobs[n].decode("utf-8")
            if "/drawing" not in cur:  # don't double-add
                cur = cur.replace("</Relationships>", "".join(draw_rels) + "</Relationships>")
                res_blobs[n] = cur.encode("utf-8")
        else:
            res_blobs[n] = orig_blobs[n]

    # 3) restore the <drawing r:id> element inside each worksheet xml
    for sheet_xml in [x for x in orig_names if re.match(r"xl/worksheets/sheet\d+\.xml$", x)]:
        match = re.search(r"<drawing\b[^>]*/>", orig_blobs[sheet_xml].decode("utf-8"))
        if not match or sheet_xml not in res_blobs:
            continue
        cur = res_blobs[sheet_xml].decode("utf-8")
        if "<drawing" in cur:
            continue
        if "xmlns:r=" not in cur.split(">", 1)[0]:
            cur = cur.replace(
                "<worksheet ",
                '<worksheet xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" ',
                1)
        cur = cur.replace("</worksheet>", match.group(0) + "</worksheet>")
        res_blobs[sheet_xml] = cur.encode("utf-8")

    # 4) restore Content_Types overrides for the restored parts
    ct = "[Content_Types].xml"
    if ct in orig_blobs and ct in res_blobs:
        ctr = res_blobs[ct].decode("utf-8")
        for ov in re.findall(r'<Override\b[^>]*?/>', orig_blobs[ct].decode("utf-8")):
            part = re.search(r'PartName="([^"]+)"', ov)
            if part and is_drawingish(part.group(1).lstrip("/")) and part.group(1) not in ctr:
                ctr = ctr.replace("</Types>", ov + "</Types>")
        res_blobs[ct] = ctr.encode("utf-8")

    tmp = result_path + ".restore.tmp"
    with ZipFile(tmp, "w", ZIP_DEFLATED) as zout:
        for n, b in res_blobs.items():
            zout.writestr(n, b)
    shutil.move(tmp, result_path)
    app_logger.info(f"Restored {len(dropped)} DrawingML part(s) openpyxl had dropped")


def _apply_excel_drawing_translations_to_file(file_path: str, drawing_items: List[Dict], translations: Dict) -> str:
    """Apply translations to Excel drawing textboxes."""
    if not drawing_items:
        return file_path

    app_logger.info(f"Processing {len(drawing_items)} Excel drawing translations")

    namespaces = {
        'xdr': 'http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing',
        'a': 'http://schemas.openxmlformats.org/drawingml/2006/main',
        'r': 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'
    }

    items_by_drawing = {}
    for item in drawing_items:
        drawing_index = item['drawing_index']
        if drawing_index not in items_by_drawing:
            items_by_drawing[drawing_index] = []
        items_by_drawing[drawing_index].append(item)

    temp_excel_path = file_path + ".tmp"

    try:
        with ZipFile(file_path, 'r') as original_zip:
            with ZipFile(temp_excel_path, 'w') as new_zip:
                modified_files = set()

                for drawing_index, items in items_by_drawing.items():
                    drawing_path = f"xl/drawings/drawing{drawing_index}.xml"
                    modified_files.add(drawing_path)

                for item in original_zip.infolist():
                    if item.filename not in modified_files:
                        try:
                            new_zip.writestr(item, original_zip.read(item.filename))
                        except Exception as e:
                            app_logger.warning(f"Failed to copy file {item.filename}: {e}")

                for drawing_index, items in items_by_drawing.items():
                    drawing_path = f"xl/drawings/drawing{drawing_index}.xml"

                    if drawing_path in original_zip.namelist():
                        try:
                            drawing_xml = original_zip.read(drawing_path)
                            drawing_tree = etree.fromstring(drawing_xml, parser=_SAFE_PARSER)

                            for item in items:
                                count = str(item['count_src'])
                                translated_text = translations.get(count)

                                if not translated_text:
                                    app_logger.warning(f"Missing translation for Excel drawing count {count}")
                                    continue

                                translated_text = translated_text.replace("␊", "\n").replace("␍", "\r")

                                try:
                                    xpath = item.get('xpath')
                                    if not xpath:
                                        anchor_idx = item['anchor_index']
                                        tb_idx = item['textbox_index']
                                        tx_body_idx = item['tx_body_index']
                                        p_idx = item['paragraph_index']
                                        xpath = f".//xdr:twoCellAnchor[{anchor_idx + 1}]//xdr:sp[{tb_idx + 1}]//xdr:txBody[{tx_body_idx + 1}]//a:p[{p_idx + 1}]"

                                    paragraphs = drawing_tree.xpath(xpath, namespaces=namespaces)

                                    if paragraphs:
                                        paragraph = paragraphs[0]
                                        _distribute_drawing_text_to_runs(paragraph, translated_text, item, namespaces)
                                        app_logger.debug(f"Updated Excel drawing text for drawing {drawing_index}, count_src {count}")
                                    else:
                                        success = _fallback_drawing_text_update(drawing_tree, item, translated_text, namespaces)
                                        if success:
                                            app_logger.debug(f"Updated Excel drawing text (fallback) for drawing {drawing_index}, count_src {count}")
                                        else:
                                            app_logger.warning(f"Could not find element to update for drawing {drawing_index}, count_src {count}")

                                except Exception as e:
                                    app_logger.error(f"Failed to update drawing text for count_src {count}: {e}")

                            modified_drawing_xml = etree.tostring(drawing_tree, xml_declaration=True,
                                                                 encoding="UTF-8", standalone="yes")
                            new_zip.writestr(drawing_path, modified_drawing_xml)
                            app_logger.info(f"Saved modified Excel drawing file: {drawing_path}")

                        except Exception as e:
                            app_logger.error(f"Failed to apply Excel drawing translation to {drawing_path}: {e}")
                            try:
                                new_zip.writestr(drawing_path, original_zip.read(drawing_path))
                            except Exception as fallback_e:
                                app_logger.error(f"Failed to copy original drawing file as fallback: {fallback_e}")

        shutil.move(temp_excel_path, file_path)
        app_logger.info("Excel drawing translations applied successfully")
        return file_path

    except Exception as e:
        app_logger.error(f"Failed to apply Excel drawing translations: {e}")
        if os.path.exists(temp_excel_path):
            try:
                os.remove(temp_excel_path)
            except:
                pass
        return file_path


def _fallback_drawing_text_update(drawing_tree, item: Dict, translated_text: str, namespaces: Dict) -> bool:
    """Fallback method to find and update drawing text by matching content."""
    try:
        original_text = item.get('original_text', '').strip()
        if not original_text:
            return False

        all_text_nodes = drawing_tree.xpath('.//a:t', namespaces=namespaces)

        for text_node in all_text_nodes:
            if text_node.text and text_node.text.strip() == original_text:
                text_node.text = translated_text
                app_logger.debug(f"Updated text via fallback method: '{original_text}' -> '{translated_text[:50]}...'")
                return True

        for text_node in all_text_nodes:
            if text_node.text and original_text in text_node.text:
                text_node.text = text_node.text.replace(original_text, translated_text)
                app_logger.debug(f"Updated text via partial matching: '{original_text}' -> '{translated_text[:50]}...'")
                return True

        return False

    except Exception as e:
        app_logger.warning(f"Error in fallback text update: {e}")
        return False


def _distribute_drawing_text_to_runs(parent_element, translated_text: str, item: Dict, namespaces: Dict):
    """Distribute translated text across multiple runs in Excel drawing."""
    text_runs = parent_element.xpath('.//a:r', namespaces=namespaces)

    if not text_runs:
        text_nodes = parent_element.xpath('.//a:t', namespaces=namespaces)
        if text_nodes:
            text_nodes[0].text = translated_text
        return

    original_run_texts = item.get('run_texts', [])
    original_run_lengths = item.get('run_lengths', [])

    if not original_run_texts or len(original_run_texts) != len(text_runs):
        app_logger.warning("Mismatch in Excel drawing run structure, using simple distribution")
        _simple_drawing_text_distribution(text_runs, translated_text, namespaces)
        return

    _intelligent_drawing_text_distribution(text_runs, translated_text, original_run_texts, original_run_lengths, namespaces)


def _simple_drawing_text_distribution(text_runs, translated_text: str, namespaces: Dict):
    """Simple fallback distribution method for Excel drawing."""
    if not text_runs:
        return

    for i, text_run in enumerate(text_runs):
        text_node = text_run.xpath('./a:t', namespaces=namespaces)
        if text_node:
            if i == 0:
                text_node[0].text = translated_text
            else:
                text_node[0].text = ""


def _intelligent_drawing_text_distribution(text_runs, translated_text: str, original_run_texts: List[str],
                                         original_run_lengths: List[int], namespaces: Dict):
    """Intelligent text distribution for Excel drawing."""
    meaningful_runs = [(i, length) for i, length in enumerate(original_run_lengths) if length > 0]
    total_meaningful_length = sum(length for _, length in meaningful_runs)

    if total_meaningful_length == 0:
        _simple_drawing_text_distribution(text_runs, translated_text, namespaces)
        return
    # Remaining text -> last MEANINGFUL run (trailing empty run else drops the end).
    last_meaningful_idx = meaningful_runs[-1][0]

    translated_chars = list(translated_text)
    char_index = 0

    for run_index, text_run in enumerate(text_runs):
        text_node = text_run.xpath('./a:t', namespaces=namespaces)
        if not text_node:
            continue

        original_text = original_run_texts[run_index] if run_index < len(original_run_texts) else ""
        original_length = original_run_lengths[run_index] if run_index < len(original_run_lengths) else 0

        if original_length == 0 or not original_text.strip():
            if original_text and not original_text.strip():
                if char_index < len(translated_chars) and translated_chars[char_index] == ' ':
                    text_node[0].text = ' '
                    char_index += 1
                else:
                    text_node[0].text = ""
            else:
                text_node[0].text = ""
            continue

        if run_index >= last_meaningful_idx:
            remaining_text = ''.join(translated_chars[char_index:])
            text_node[0].text = remaining_text
            char_index = len(translated_chars)
        else:
            proportion = original_length / total_meaningful_length
            target_length = max(1, int(len(translated_text) * proportion))

            run_text = ""
            chars_taken = 0

            while chars_taken < target_length and char_index < len(translated_chars):
                char = translated_chars[char_index]
                run_text += char
                chars_taken += 1
                char_index += 1

                if chars_taken >= target_length and char_index < len(translated_chars):
                    if char != ' ' and translated_chars[char_index] != ' ':
                        while (char_index < len(translated_chars) and
                               translated_chars[char_index] != ' ' and
                               chars_taken < target_length * 1.5):
                            char = translated_chars[char_index]
                            run_text += char
                            chars_taken += 1
                            char_index += 1
                    break

            text_node[0].text = run_text


# ============================================================================
# XLWINGS MODE - WRITING HELPERS (SmartArt)
# ============================================================================

def _apply_excel_smartart_translations_to_file(file_path: str, smartart_items: List[Dict], translations: Dict) -> str:
    """Apply translations to Excel SmartArt diagrams."""
    if not smartart_items:
        return file_path

    app_logger.info(f"Processing {len(smartart_items)} Excel SmartArt translations")

    namespaces = {
        'a': 'http://schemas.openxmlformats.org/drawingml/2006/main',
        'dgm': 'http://schemas.openxmlformats.org/drawingml/2006/diagram',
        'dsp': 'http://schemas.microsoft.com/office/drawing/2008/diagram',
        'r': 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'
    }

    items_by_diagram = {}
    for item in smartart_items:
        diagram_index = item['diagram_index']
        if diagram_index not in items_by_diagram:
            items_by_diagram[diagram_index] = []
        items_by_diagram[diagram_index].append(item)

    temp_excel_path = file_path + ".tmp"

    try:
        with ZipFile(file_path, 'r') as original_zip:
            with ZipFile(temp_excel_path, 'w') as new_zip:
                modified_files = set()

                for diagram_index, items in items_by_diagram.items():
                    drawing_path = f"xl/diagrams/drawing{diagram_index}.xml"
                    data_path = f"xl/diagrams/data{diagram_index}.xml"
                    modified_files.add(drawing_path)
                    modified_files.add(data_path)

                for item in original_zip.infolist():
                    if item.filename not in modified_files:
                        try:
                            new_zip.writestr(item, original_zip.read(item.filename))
                        except Exception as e:
                            app_logger.warning(f"Failed to copy file {item.filename}: {e}")

                for diagram_index, items in items_by_diagram.items():
                    drawing_path = f"xl/diagrams/drawing{diagram_index}.xml"
                    data_path = f"xl/diagrams/data{diagram_index}.xml"

                    if drawing_path in original_zip.namelist():
                        try:
                            drawing_xml = original_zip.read(drawing_path)
                            drawing_tree = etree.fromstring(drawing_xml, parser=_SAFE_PARSER)

                            for item in items:
                                count = str(item['count_src'])
                                translated_text = translations.get(count)

                                if not translated_text:
                                    app_logger.warning(f"Missing translation for Excel SmartArt count {count}")
                                    continue

                                translated_text = translated_text.replace("␊", "\n").replace("␍", "\r")

                                shapes_with_txbody = drawing_tree.xpath('.//dsp:sp[.//dsp:txBody]', namespaces=namespaces)

                                if item['shape_index'] < len(shapes_with_txbody):
                                    shape = shapes_with_txbody[item['shape_index']]

                                    tx_bodies = shape.xpath('.//dsp:txBody', namespaces=namespaces)
                                    if item['tx_body_index'] < len(tx_bodies):
                                        tx_body = tx_bodies[item['tx_body_index']]

                                        paragraphs = tx_body.xpath('.//a:p', namespaces=namespaces)
                                        if item['paragraph_index'] < len(paragraphs):
                                            paragraph = paragraphs[item['paragraph_index']]
                                            _distribute_excel_smartart_text_to_runs(paragraph, translated_text, item, namespaces)
                                            app_logger.debug(f"Updated Excel SmartArt drawing text for diagram {diagram_index}, shape {item['shape_index']}, count_src {count}")

                            modified_drawing_xml = etree.tostring(drawing_tree, xml_declaration=True,
                                                                 encoding="UTF-8", standalone="yes")
                            new_zip.writestr(drawing_path, modified_drawing_xml)
                            app_logger.info(f"Saved modified Excel SmartArt drawing file: {drawing_path}")

                        except Exception as e:
                            app_logger.error(f"Failed to apply Excel SmartArt translation to {drawing_path}: {e}")
                            try:
                                new_zip.writestr(drawing_path, original_zip.read(drawing_path))
                            except Exception as fallback_e:
                                app_logger.error(f"Failed to copy original drawing file as fallback: {fallback_e}")

                    if data_path in original_zip.namelist():
                        try:
                            data_xml = original_zip.read(data_path)
                            data_tree = etree.fromstring(data_xml)

                            for item in items:
                                count = str(item['count_src'])
                                translated_text = translations.get(count)

                                if not translated_text:
                                    continue

                                translated_text = translated_text.replace("␊", "\n").replace("␍", "\r")
                                original_text = item.get('original_text', '')

                                points = data_tree.xpath('.//dgm:pt[.//a:t]', namespaces=namespaces)

                                for point in points:
                                    point_paragraphs = point.xpath('.//a:p', namespaces=namespaces)
                                    for p_idx, point_paragraph in enumerate(point_paragraphs):
                                        point_text_runs = point_paragraph.xpath('.//a:r', namespaces=namespaces)
                                        if point_text_runs:
                                            point_run_info = _process_excel_smartart_text_runs(point_text_runs, namespaces)
                                            if point_run_info['merged_text'].strip() == original_text.strip():
                                                _distribute_excel_smartart_text_to_runs(point_paragraph, translated_text, item, namespaces)
                                                app_logger.debug(f"Updated Excel SmartArt data text for diagram {diagram_index}, count_src {count}: '{original_text}' -> '{translated_text[:50]}...'")
                                                break

                            modified_data_xml = etree.tostring(data_tree, xml_declaration=True,
                                                              encoding="UTF-8", standalone="yes")
                            new_zip.writestr(data_path, modified_data_xml)
                            app_logger.info(f"Saved modified Excel SmartArt data file: {data_path}")

                        except Exception as e:
                            app_logger.error(f"Failed to apply Excel SmartArt translation to {data_path}: {e}")
                            try:
                                new_zip.writestr(data_path, original_zip.read(data_path))
                            except Exception as fallback_e:
                                app_logger.error(f"Failed to copy original data file as fallback: {fallback_e}")

        shutil.move(temp_excel_path, file_path)
        app_logger.info("Excel SmartArt translations applied successfully")
        return file_path

    except Exception as e:
        app_logger.error(f"Failed to apply Excel SmartArt translations: {e}")
        if os.path.exists(temp_excel_path):
            try:
                os.remove(temp_excel_path)
            except:
                pass
        return file_path


def _distribute_excel_smartart_text_to_runs(parent_element, translated_text: str, item: Dict, namespaces: Dict):
    """Distribute translated text across multiple runs in Excel SmartArt."""
    text_runs = parent_element.xpath('.//a:r', namespaces=namespaces)

    if not text_runs:
        return

    original_run_texts = item.get('run_texts', [])
    original_run_lengths = item.get('run_lengths', [])

    if not original_run_texts or len(original_run_texts) != len(text_runs):
        app_logger.warning("Mismatch in Excel SmartArt run structure, using simple distribution")
        _simple_excel_smartart_text_distribution(text_runs, translated_text, namespaces)
        return

    _intelligent_excel_smartart_text_distribution(text_runs, translated_text, original_run_texts, original_run_lengths, namespaces)


def _simple_excel_smartart_text_distribution(text_runs, translated_text: str, namespaces: Dict):
    """Simple fallback distribution method for Excel SmartArt."""
    if not text_runs:
        return

    for i, text_run in enumerate(text_runs):
        text_node = text_run.xpath('./a:t', namespaces=namespaces)
        if text_node:
            if i == 0:
                text_node[0].text = translated_text
            else:
                text_node[0].text = ""


def _intelligent_excel_smartart_text_distribution(text_runs, translated_text: str, original_run_texts: List[str],
                                                 original_run_lengths: List[int], namespaces: Dict):
    """Intelligent text distribution for Excel SmartArt."""
    meaningful_runs = [(i, length) for i, length in enumerate(original_run_lengths) if length > 0]
    total_meaningful_length = sum(length for _, length in meaningful_runs)

    if total_meaningful_length == 0:
        _simple_excel_smartart_text_distribution(text_runs, translated_text, namespaces)
        return
    # Remaining text -> last MEANINGFUL run (trailing empty run else drops the end).
    last_meaningful_idx = meaningful_runs[-1][0]

    translated_chars = list(translated_text)
    char_index = 0

    for run_index, text_run in enumerate(text_runs):
        text_node = text_run.xpath('./a:t', namespaces=namespaces)
        if not text_node:
            continue

        original_text = original_run_texts[run_index] if run_index < len(original_run_texts) else ""
        original_length = original_run_lengths[run_index] if run_index < len(original_run_lengths) else 0

        if original_length == 0 or not original_text.strip():
            if original_text and not original_text.strip():
                if char_index < len(translated_chars) and translated_chars[char_index] == ' ':
                    text_node[0].text = ' '
                    char_index += 1
                else:
                    text_node[0].text = ""
            else:
                text_node[0].text = ""
            continue

        if run_index >= last_meaningful_idx:
            remaining_text = ''.join(translated_chars[char_index:])
            text_node[0].text = remaining_text
            char_index = len(translated_chars)
        else:
            proportion = original_length / total_meaningful_length
            target_length = max(1, int(len(translated_text) * proportion))

            run_text = ""
            chars_taken = 0

            while chars_taken < target_length and char_index < len(translated_chars):
                char = translated_chars[char_index]
                run_text += char
                chars_taken += 1
                char_index += 1

                if chars_taken >= target_length and char_index < len(translated_chars):
                    if char != ' ' and translated_chars[char_index] != ' ':
                        while (char_index < len(translated_chars) and
                               translated_chars[char_index] != ' ' and
                               chars_taken < target_length * 1.5):
                            char = translated_chars[char_index]
                            run_text += char
                            chars_taken += 1
                            char_index += 1
                    break

            text_node[0].text = run_text


# ============================================================================
# BILINGUAL MODE - WRITING HELPERS (Drawing)
# ============================================================================

def _apply_excel_drawing_bilingual_translations_to_file(file_path: str, drawing_items: List[Dict], translations: Dict) -> str:
    """Apply bilingual translations to Excel drawing textboxes."""
    if not drawing_items:
        return file_path

    app_logger.info(f"Processing {len(drawing_items)} Excel drawing translations with bilingual format")

    namespaces = {
        'xdr': 'http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing',
        'a': 'http://schemas.openxmlformats.org/drawingml/2006/main',
        'r': 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'
    }

    items_by_drawing = {}
    for item in drawing_items:
        drawing_index = item['drawing_index']
        if drawing_index not in items_by_drawing:
            items_by_drawing[drawing_index] = []
        items_by_drawing[drawing_index].append(item)

    temp_excel_path = file_path + ".tmp"

    try:
        with ZipFile(file_path, 'r') as original_zip:
            with ZipFile(temp_excel_path, 'w') as new_zip:
                modified_files = set()

                for drawing_index, items in items_by_drawing.items():
                    drawing_path = f"xl/drawings/drawing{drawing_index}.xml"
                    modified_files.add(drawing_path)

                for item in original_zip.infolist():
                    if item.filename not in modified_files:
                        try:
                            new_zip.writestr(item, original_zip.read(item.filename))
                        except Exception as e:
                            app_logger.warning(f"Failed to copy file {item.filename}: {e}")

                for drawing_index, items in items_by_drawing.items():
                    drawing_path = f"xl/drawings/drawing{drawing_index}.xml"

                    if drawing_path in original_zip.namelist():
                        try:
                            drawing_xml = original_zip.read(drawing_path)
                            drawing_tree = etree.fromstring(drawing_xml, parser=_SAFE_PARSER)

                            for item in items:
                                count = str(item['count_src'])
                                translated_text = translations.get(count)

                                if not translated_text:
                                    app_logger.warning(f"Missing translation for Excel drawing count {count}")
                                    continue

                                # Format as bilingual text
                                bilingual_text = _format_bilingual_text(
                                    item['value'], translated_text, "drawing"
                                )

                                try:
                                    xpath = item.get('xpath')
                                    if not xpath:
                                        anchor_idx = item['anchor_index']
                                        tb_idx = item['textbox_index']
                                        tx_body_idx = item['tx_body_index']
                                        p_idx = item['paragraph_index']
                                        xpath = f".//xdr:twoCellAnchor[{anchor_idx + 1}]//xdr:sp[{tb_idx + 1}]//xdr:txBody[{tx_body_idx + 1}]//a:p[{p_idx + 1}]"

                                    paragraphs = drawing_tree.xpath(xpath, namespaces=namespaces)

                                    if paragraphs:
                                        paragraph = paragraphs[0]
                                        _simple_drawing_text_distribution(paragraph.xpath('.//a:r', namespaces=namespaces), bilingual_text, namespaces)
                                        app_logger.debug(f"Updated bilingual Excel drawing text for drawing {drawing_index}, count_src {count}")
                                    else:
                                        success = _fallback_drawing_text_update(drawing_tree, item, bilingual_text, namespaces)
                                        if success:
                                            app_logger.debug(f"Updated bilingual Excel drawing text (fallback) for drawing {drawing_index}, count_src {count}")
                                        else:
                                            app_logger.warning(f"Could not find element to update for bilingual drawing {drawing_index}, count_src {count}")

                                except Exception as e:
                                    app_logger.error(f"Failed to update bilingual drawing text for count_src {count}: {e}")

                            modified_drawing_xml = etree.tostring(drawing_tree, xml_declaration=True,
                                                                 encoding="UTF-8", standalone="yes")
                            new_zip.writestr(drawing_path, modified_drawing_xml)
                            app_logger.info(f"Saved modified bilingual Excel drawing file: {drawing_path}")

                        except Exception as e:
                            app_logger.error(f"Failed to apply bilingual Excel drawing translation to {drawing_path}: {e}")
                            try:
                                new_zip.writestr(drawing_path, original_zip.read(drawing_path))
                            except Exception as fallback_e:
                                app_logger.error(f"Failed to copy original drawing file as fallback: {fallback_e}")

        shutil.move(temp_excel_path, file_path)
        app_logger.info("Excel bilingual drawing translations applied successfully")
        return file_path

    except Exception as e:
        app_logger.error(f"Failed to apply bilingual Excel drawing translations: {e}")
        if os.path.exists(temp_excel_path):
            try:
                os.remove(temp_excel_path)
            except:
                pass
        return file_path


# ============================================================================
# BILINGUAL MODE - WRITING HELPERS (SmartArt)
# ============================================================================

def _apply_excel_smartart_bilingual_translations_to_file(file_path: str, smartart_items: List[Dict], translations: Dict) -> str:
    """Apply bilingual translations to Excel SmartArt diagrams."""
    if not smartart_items:
        return file_path

    app_logger.info(f"Processing {len(smartart_items)} Excel SmartArt translations with bilingual format")

    namespaces = {
        'a': 'http://schemas.openxmlformats.org/drawingml/2006/main',
        'dgm': 'http://schemas.openxmlformats.org/drawingml/2006/diagram',
        'dsp': 'http://schemas.microsoft.com/office/drawing/2008/diagram',
        'r': 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'
    }

    items_by_diagram = {}
    for item in smartart_items:
        diagram_index = item['diagram_index']
        if diagram_index not in items_by_diagram:
            items_by_diagram[diagram_index] = []
        items_by_diagram[diagram_index].append(item)

    temp_excel_path = file_path + ".tmp"

    try:
        with ZipFile(file_path, 'r') as original_zip:
            with ZipFile(temp_excel_path, 'w') as new_zip:
                modified_files = set()

                for diagram_index, items in items_by_diagram.items():
                    drawing_path = f"xl/diagrams/drawing{diagram_index}.xml"
                    data_path = f"xl/diagrams/data{diagram_index}.xml"
                    modified_files.add(drawing_path)
                    modified_files.add(data_path)

                for item in original_zip.infolist():
                    if item.filename not in modified_files:
                        try:
                            new_zip.writestr(item, original_zip.read(item.filename))
                        except Exception as e:
                            app_logger.warning(f"Failed to copy file {item.filename}: {e}")

                for diagram_index, items in items_by_diagram.items():
                    drawing_path = f"xl/diagrams/drawing{diagram_index}.xml"
                    data_path = f"xl/diagrams/data{diagram_index}.xml"

                    if drawing_path in original_zip.namelist():
                        try:
                            drawing_xml = original_zip.read(drawing_path)
                            drawing_tree = etree.fromstring(drawing_xml, parser=_SAFE_PARSER)

                            for item in items:
                                count = str(item['count_src'])
                                translated_text = translations.get(count)

                                if not translated_text:
                                    app_logger.warning(f"Missing translation for Excel SmartArt count {count}")
                                    continue

                                # Format as bilingual text
                                bilingual_text = _format_bilingual_text(
                                    item['value'], translated_text, "smartart"
                                )

                                shapes_with_txbody = drawing_tree.xpath('.//dsp:sp[.//dsp:txBody]', namespaces=namespaces)

                                if item['shape_index'] < len(shapes_with_txbody):
                                    shape = shapes_with_txbody[item['shape_index']]

                                    tx_bodies = shape.xpath('.//dsp:txBody', namespaces=namespaces)
                                    if item['tx_body_index'] < len(tx_bodies):
                                        tx_body = tx_bodies[item['tx_body_index']]

                                        paragraphs = tx_body.xpath('.//a:p', namespaces=namespaces)
                                        if item['paragraph_index'] < len(paragraphs):
                                            paragraph = paragraphs[item['paragraph_index']]
                                            _simple_excel_smartart_text_distribution(paragraph.xpath('.//a:r', namespaces=namespaces), bilingual_text, namespaces)
                                            app_logger.debug(f"Updated bilingual Excel SmartArt drawing text for diagram {diagram_index}, shape {item['shape_index']}, count_src {count}")

                            modified_drawing_xml = etree.tostring(drawing_tree, xml_declaration=True,
                                                                 encoding="UTF-8", standalone="yes")
                            new_zip.writestr(drawing_path, modified_drawing_xml)
                            app_logger.info(f"Saved modified bilingual Excel SmartArt drawing file: {drawing_path}")

                        except Exception as e:
                            app_logger.error(f"Failed to apply bilingual Excel SmartArt translation to {drawing_path}: {e}")
                            try:
                                new_zip.writestr(drawing_path, original_zip.read(drawing_path))
                            except Exception as fallback_e:
                                app_logger.error(f"Failed to copy original drawing file as fallback: {fallback_e}")

                    if data_path in original_zip.namelist():
                        try:
                            data_xml = original_zip.read(data_path)
                            data_tree = etree.fromstring(data_xml)

                            for item in items:
                                count = str(item['count_src'])
                                translated_text = translations.get(count)

                                if not translated_text:
                                    continue

                                # Format as bilingual text
                                bilingual_text = _format_bilingual_text(
                                    item['value'], translated_text, "smartart"
                                )
                                original_text = item.get('original_text', '')

                                points = data_tree.xpath('.//dgm:pt[.//a:t]', namespaces=namespaces)

                                for point in points:
                                    point_paragraphs = point.xpath('.//a:p', namespaces=namespaces)
                                    for p_idx, point_paragraph in enumerate(point_paragraphs):
                                        point_text_runs = point_paragraph.xpath('.//a:r', namespaces=namespaces)
                                        if point_text_runs:
                                            point_run_info = _process_excel_smartart_text_runs(point_text_runs, namespaces)
                                            if point_run_info['merged_text'].strip() == original_text.strip():
                                                _simple_excel_smartart_text_distribution(point_text_runs, bilingual_text, namespaces)
                                                app_logger.debug(f"Updated bilingual Excel SmartArt data text for diagram {diagram_index}, count_src {count}: '{original_text}' -> bilingual format")
                                                break

                            modified_data_xml = etree.tostring(data_tree, xml_declaration=True,
                                                              encoding="UTF-8", standalone="yes")
                            new_zip.writestr(data_path, modified_data_xml)
                            app_logger.info(f"Saved modified bilingual Excel SmartArt data file: {data_path}")

                        except Exception as e:
                            app_logger.error(f"Failed to apply bilingual Excel SmartArt translation to {data_path}: {e}")
                            try:
                                new_zip.writestr(data_path, original_zip.read(data_path))
                            except Exception as fallback_e:
                                app_logger.error(f"Failed to copy original data file as fallback: {fallback_e}")

        shutil.move(temp_excel_path, file_path)
        app_logger.info("Excel bilingual SmartArt translations applied successfully")
        return file_path

    except Exception as e:
        app_logger.error(f"Failed to apply bilingual Excel SmartArt translations: {e}")
        if os.path.exists(temp_excel_path):
            try:
                os.remove(temp_excel_path)
            except:
                pass
        return file_path
