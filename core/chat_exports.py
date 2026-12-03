"""Export bounded reply text; never load resources referenced in a reply."""
from io import BytesIO
import re
from xml.sax.saxutils import escape


def export(kind, text):
    if kind not in ('docx','pdf') or not isinstance(text,str) or not text.strip() or len(text)>100000:
        raise ValueError('Expected a reply of 1–100000 characters and a supported format')
    text = re.sub(r'[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]', '', text)
    out = BytesIO()
    if kind == 'docx':
        from docx import Document
        doc = Document()
        doc.add_paragraph(text)
        doc.save(out)
        mime = 'application/vnd.openxmlformats-officedocument.wordprocessingml.document'
    else:
        from reportlab.pdfbase import pdfmetrics
        from reportlab.pdfbase.cidfonts import UnicodeCIDFont
        from reportlab.lib.styles import ParagraphStyle
        from reportlab.platypus import Paragraph, SimpleDocTemplate
        pdfmetrics.registerFont(UnicodeCIDFont('STSong-Light'))
        style = ParagraphStyle('Reply',fontName='STSong-Light',fontSize=11,leading=16,wordWrap='CJK')
        SimpleDocTemplate(out).build([Paragraph(escape(line) or '&#160;',style) for line in text.splitlines()])
        mime = 'application/pdf'
    return out.getvalue(), mime
