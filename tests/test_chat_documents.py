import io
import shutil
import zipfile

import pytest

from app import app
from core.chat_documents import extract, DocumentError


def archive(parts):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as z:
        for name, content in parts.items():
            z.writestr(name, content)
    return buf.getvalue()


def docx(text='Word marker'):
    return archive({'word/document.xml': '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>' + text + '</w:t></w:r></w:p></w:body></w:document>'})


def xlsx():
    rel = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'
    return archive({
        'xl/workbook.xml': f'<workbook xmlns:r="{rel}"><sheets><sheet name="Budget" r:id="r1"/></sheets></workbook>',
        'xl/_rels/workbook.xml.rels': f'<Relationships><Relationship Id="r1" Type="{rel}/worksheet" Target="worksheets/sheet1.xml"/></Relationships>',
        'xl/sharedStrings.xml': '<sst><si><t>Excel marker</t></si></sst>',
        'xl/worksheets/sheet1.xml': '<worksheet><sheetData><row><c r="C2" t="s"><v>0</v></c><c r="D2"><v>19</v></c></row></sheetData></worksheet>'})


def pdf(pages=1, protected=False):
    ids = ' '.join(f'{6+i if i else 3} 0 R' for i in range(pages))
    stream = 'BT /F1 12 Tf 10 70 Td (PDF marker) Tj ET'
    objects = ['<< /Type /Catalog /Pages 2 0 R >>', f'<< /Type /Pages /Kids [{ids}] /Count {pages} >>',
               '<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>',
               '<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>', f'<< /Length {len(stream)} >>\nstream\n{stream}\nendstream']
    if pages > 1:
        objects.extend(['null'] + [objects[2]] * (pages - 1))
    if protected:
        objects.append('<< /Filter /Standard /V 1 /R 2 /O <' + '00'*32 + '> /U <' + '00'*32 + '> /P -4 >>')
    data = '%PDF-1.4\n'; offsets = []
    for i, obj in enumerate(objects, 1):
        offsets.append(len(data)); data += f'{i} 0 obj\n{obj}\nendobj\n'
    start = len(data); data += f'xref\n0 {len(objects)+1}\n0000000000 65535 f \n'
    data += ''.join(f'{n:010} 00000 n \n' for n in offsets)
    enc = ' /Encrypt 6 0 R /ID [<0123><0123>]' if protected else ''
    return (data + f'trailer\n<< /Root 1 0 R /Size {len(objects)+1}{enc} >>\nstartxref\n{start}\n%%EOF').encode()


@pytest.mark.parametrize('kind,raw,expected', [('docx',docx(),'Word marker'), ('xlsx',xlsx(),'Budget!C2=Excel marker\tBudget!D2=19'), ('pdf',pdf(),'PDF marker')])
def test_extract_upload(kind, raw, expected):
    if kind == 'pdf' and not shutil.which('pdfinfo'):
        pytest.skip('Poppler not installed')
    r = app.test_client().post('/api/chat/documents/'+kind, data=raw, content_type='application/octet-stream')
    assert r.status_code == 200 and r.cache_control.no_store and r.json['text'] == expected


@pytest.mark.parametrize('kind,raw,code', [('pdf',b'wrong','docInvalid'),('docx',archive({'word/document.xml': b'<x>\xff</x>'}),'docInvalid'),
    ('docx',docx('x'*100001),'docLimit'),('xlsx',bytes.fromhex('d0cf11e0a1b11ae1'),'docProtectedOffice'),('docx',docx(''),'docEmpty'),('xlsx',b'broken','docInvalid')])
def test_extraction_errors(kind,raw,code):
    with pytest.raises(DocumentError, match=code):
        extract(kind,raw)


@pytest.mark.skipif(not shutil.which('pdfinfo'), reason='Poppler not installed')
def test_pdf_page_limit_and_password():
    for data, expected in [(pdf(pages=101), 'docLimit'), (pdf(protected=True), 'docEncrypted')]:
        with pytest.raises(DocumentError, match=expected):
            extract('pdf',data)
