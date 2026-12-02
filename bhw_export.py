"""BHW > Reports > Download as PDF, Excel or Word.

One small table per report: a title, the barangay and period, a few summary
lines, then the rows. (The admin's bigger multi-section report lives in
report_export.py; this is the BHW-sized version of the same idea.)

Needs: pip install reportlab openpyxl python-docx
"""
import io
from datetime import datetime

from flask import Response

import alerts_common as ac

FORMATS = {
    'pdf': ('application/pdf', 'pdf'),
    'excel': ('application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', 'xlsx'),
    'word': ('application/vnd.openxmlformats-officedocument.wordprocessingml.document', 'docx'),
}


def _pdf(title, meta, summary, header, rows):
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.units import cm
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle

    blue = colors.HexColor('#4a86f7')
    buf = io.BytesIO()
    page = landscape(A4) if len(header) > 6 else A4
    doc = SimpleDocTemplate(buf, pagesize=page, leftMargin=1.6 * cm, rightMargin=1.6 * cm,
                            topMargin=1.5 * cm, bottomMargin=1.5 * cm, title=title)
    ss = getSampleStyleSheet()
    h1 = ParagraphStyle('h1', parent=ss['Title'], textColor=colors.HexColor('#0f1b3d'))
    h2 = ParagraphStyle('h2', parent=ss['Heading2'], textColor=blue, spaceBefore=10)
    small = ParagraphStyle('small', parent=ss['Normal'], fontSize=8, leading=10)

    def table(head, data):
        cells = [[Paragraph(f'<b>{h}</b>', small) for h in head]]
        cells += [[Paragraph(_esc(c), small) for c in row] for row in data] or \
                 [[Paragraph('No data in this period', small)] + [''] * (len(head) - 1)]
        t = Table(cells, repeatRows=1)
        t.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#eaf1ff')),
            ('GRID', (0, 0), (-1, -1), 0.4, colors.HexColor('#d5dbe8')),
            ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, colors.HexColor('#f7f9fc')]),
            ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ]))
        return t

    story = [Paragraph(_esc(title), h1),
             Paragraph(_esc(meta), ss['Normal']), Spacer(1, 6)]
    if summary:
        story += [Paragraph('Summary', h2), table(['Metric', 'Value'], summary)]
    story += [Paragraph('Details', h2), table(header, rows)]

    def footer(canvas, d):
        canvas.setFont('Helvetica', 8)
        canvas.setFillColor(colors.grey)
        canvas.drawString(1.6 * cm, 0.9 * cm, 'ALISTO')
        canvas.drawRightString(page[0] - 1.6 * cm, 0.9 * cm, f'Page {d.page}')

    doc.build(story, onFirstPage=footer, onLaterPages=footer)
    return buf.getvalue()


def _esc(value):
    """reportlab Paragraphs read <, > and & as markup; plain text must be escaped."""
    return str(value).replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')


def _word(title, meta, summary, header, rows):
    from docx import Document
    from docx.enum.section import WD_ORIENT
    from docx.shared import Pt

    doc = Document()
    doc.styles['Normal'].font.name = 'Calibri'
    doc.styles['Normal'].font.size = Pt(10)
    if len(header) > 6:  # wide tables need the room
        section = doc.sections[0]
        section.orientation = WD_ORIENT.LANDSCAPE
        section.page_width, section.page_height = section.page_height, section.page_width

    doc.add_heading(title, 0)
    doc.add_paragraph(meta)

    def table(head, data):
        data = data or [['No data in this period'] + [''] * (len(head) - 1)]
        t = doc.add_table(rows=1, cols=len(head))
        t.style = 'Light Grid Accent 1'
        for cell, h in zip(t.rows[0].cells, head):
            cell.text = h
            for run in cell.paragraphs[0].runs:
                run.bold = True
        for row in data:
            for cell, value in zip(t.add_row().cells, row):
                cell.text = str(value)
        for row in t.rows:
            for cell in row.cells:
                for para in cell.paragraphs:
                    for run in para.runs:
                        run.font.size = Pt(9)

    if summary:
        doc.add_heading('Summary', 2)
        table(['Metric', 'Value'], summary)
    doc.add_heading('Details', 2)
    table(header, rows)

    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def _excel(title, meta, summary, header, rows):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill

    bold = Font(bold=True)
    fill = PatternFill('solid', fgColor='EAF1FF')

    wb = Workbook()
    ws = wb.active
    ws.title = 'Report'
    ws['A1'] = title
    ws['A1'].font = Font(bold=True, size=14, color='0F1B3D')
    ws['A2'] = meta

    r = 4
    for label, value in summary:
        ws.cell(row=r, column=1, value=label).font = bold
        ws.cell(row=r, column=2, value=value)
        r += 1
    r += 1

    top = r
    for col, h in enumerate(header, 1):
        c = ws.cell(row=top, column=col, value=h)
        c.font, c.fill = bold, fill
    for i, row in enumerate(rows, top + 1):
        for col, value in enumerate(row, 1):
            ws.cell(row=i, column=col, value=value)
    if rows:
        ws.auto_filter.ref = f'A{top}:{ws.cell(row=top + len(rows), column=len(header)).coordinate}'
    ws.freeze_panes = ws.cell(row=top + 1, column=1)

    for col in ws.columns:
        # Skip the title in A1/A2 so a long sentence doesn't stretch column A.
        width = max((len(str(c.value)) for c in col
                     if c.value is not None and c.row >= 4), default=8)
        ws.column_dimensions[col[0].column_letter].width = min(max(width + 2, 12), 50)

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def build(fmt, slug, title, barangay, range_label, summary, header, rows,
          scope=None):
    """Flask Response with the report file, or None for an unknown format.
    scope: replaces the "Barangay X" text (e.g. "All Cebu City")."""
    if fmt not in FORMATS:
        return None
    now = datetime.now(ac.PH_TIME)
    meta = (f"{scope or 'Barangay ' + (barangay or '-')}   |   Period: {range_label}   |   "
            f"Generated: {now.strftime('%b %d, %Y %I:%M %p')}")
    maker = {'pdf': _pdf, 'excel': _excel, 'word': _word}[fmt]
    data = maker(title, meta, summary, header, rows)

    mimetype, ext = FORMATS[fmt]
    filename = f"alisto-{slug}-{now.strftime('%Y-%m-%d')}.{ext}"
    return Response(data, mimetype=mimetype,
                    headers={'Content-Disposition': f'attachment; filename={filename}'})
