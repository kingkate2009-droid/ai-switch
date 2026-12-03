"""Bounded, local text previews for chat. No macros, external relationships or OCR."""
import io
import os
import posixpath
import re
import subprocess
import tempfile
import threading
import zipfile
import zlib
from pathlib import Path

from lxml import etree

MAX_BYTES = 4 * 1024 * 1024
MAX_CHARS = 100_000
_slots = threading.BoundedSemaphore(2)


class DocumentError(ValueError):
    pass


def _poppler(args, limit):
    try:
        proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                stdin=subprocess.DEVNULL, env={**os.environ, 'LC_ALL': 'C'})
    except OSError:
        raise DocumentError('docParser') from None
    timer = threading.Timer(8, proc.kill)
    # Drain stderr without retaining the document's metadata or unbounded diagnostics.
    password_error = threading.Event()
    def drain():
        tail = b''
        while chunk := proc.stderr.read(4096):
            data = tail + chunk.lower()
            if b'incorrect password' in data:
                password_error.set()
            tail = data[-32:]
    reader = threading.Thread(target=drain, daemon=True)
    reader.start()
    timer.start()
    try:
        out = proc.stdout.read(limit + 1)
        if len(out) > limit:
            raise DocumentError('docLimit')
        rc = proc.wait()
        reader.join()
        if rc == 3 or password_error.is_set():
            raise DocumentError('docEncrypted')
        if rc:
            raise DocumentError('docLimit' if rc < 0 else 'docInvalid')
        return out
    finally:
        timer.cancel()
        proc.kill()
        proc.stdout.close()
        proc.wait()
        reader.join()
        proc.stderr.close()


def _pdf(data):
    if not data.startswith(b'%PDF-'):
        raise DocumentError('docInvalid')
    with tempfile.TemporaryDirectory() as tmp:
        path = str(Path(tmp) / 'attachment.pdf')
        Path(path).write_bytes(data)
        info = _poppler(['pdfinfo', path], 65536)
        if re.search(rb'^Encrypted:\s+yes', info, re.M):
            raise DocumentError('docEncrypted')
        pages = re.search(rb'^Pages:\s+(\d+)$', info, re.M)
        if not pages:
            raise DocumentError('docInvalid')
        if int(pages[1]) > 100:
            raise DocumentError('docLimit')
        return _poppler(['pdftotext', '-enc', 'UTF-8', '-nopgbrk', path, '-'], 4 * MAX_CHARS).decode('utf-8')


def _office(kind, data):
    if data.startswith(bytes.fromhex('d0cf11e0a1b11ae1')):
        raise DocumentError('docProtectedOffice')
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        files = z.infolist()
        if len(files) > 1024 or sum(f.file_size for f in files) > 16 * 1024 * 1024:
            raise DocumentError('docLimit')
        if any(f.flag_bits & 1 for f in files):
            raise DocumentError('docEncrypted')

        def xml(path):
            parser = etree.XMLParser(resolve_entities=False, load_dtd=False, no_network=True)
            root = etree.fromstring(z.read(path), parser)
            if root.getroottree().docinfo.doctype:
                raise DocumentError('docInvalid')
            return root

        if kind == 'docx':
            doc = xml('word/document.xml')
            parts = []
            for elem in doc.iter():
                if not isinstance(elem.tag, str):
                    continue
                tag = etree.QName(elem).localname
                if tag == 't':
                    parts.append(elem.text or '')
                elif tag in ('p', 'br', 'tab'):
                    parts.append('\t' if tag == 'tab' else '\n')
            return ''.join(parts)

        wb = xml('xl/workbook.xml')
        sheets = wb.findall('./{*}sheets/{*}sheet')
        if len(sheets) > 32:
            raise DocumentError('docLimit')
        rels = {r.get('Id'): r.get('Target', '') for r in xml('xl/_rels/workbook.xml.rels')
                if r.get('TargetMode') != 'External' and r.get('Type', '').endswith('/worksheet')}
        strings = []
        if 'xl/sharedStrings.xml' in z.namelist():
            strings = [''.join(t.text or '' for t in si.iterfind('.//{*}t')) for si in xml('xl/sharedStrings.xml')]
        output, count, chars = [], 0, 0
        for sheet in sheets:
            target = rels[sheet.attrib['{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id']]
            path = posixpath.normpath(posixpath.join('xl', target)).lstrip('/')
            if not path.startswith('xl/worksheets/'):
                raise DocumentError('docInvalid')
            title = sheet.get('name', '')
            for row in xml(path).iterfind('./{*}sheetData/{*}row'):
                cells = []
                for cell in row.iterfind('{*}c'):
                    count += 1
                    if count > 20_000:
                        raise DocumentError('docLimit')
                    val = cell.findtext('{*}v') or ''
                    if cell.get('t') == 's':
                        if not re.fullmatch(r'[0-9]{1,7}', val):
                            raise DocumentError('docInvalid')
                        val = strings[int(val)]
                    elif cell.get('t') == 'inlineStr':
                        val = ''.join(t.text or '' for t in cell.iterfind('.//{*}t'))
                    if val:
                        entry = f'{title}!{cell.get("r", "")}={val}'
                        chars += len(entry) + 1
                        if chars > MAX_CHARS:
                            raise DocumentError('docLimit')
                        cells.append(entry)
                if cells:
                    output.append('\t'.join(cells))
        return '\n'.join(output)


def extract(kind, data):
    if kind not in ('pdf', 'docx', 'xlsx'):
        raise DocumentError('docInvalid')
    if len(data) > MAX_BYTES:
        raise DocumentError('docLimit')
    if not _slots.acquire(blocking=False):
        raise DocumentError('docBusy')
    try:
        text = (_pdf(data) if kind == 'pdf' else _office(kind, data)).strip()
        if not text:
            raise DocumentError('docEmpty')
        if len(text) > MAX_CHARS:
            raise DocumentError('docLimit')
        if '\x00' in text:
            raise DocumentError('docInvalid')
        return text
    except DocumentError:
        raise
    except (ValueError, KeyError, IndexError, EOFError, zlib.error, zipfile.BadZipFile, etree.XMLSyntaxError, RuntimeError, OSError):
        raise DocumentError('docInvalid') from None
    finally:
        _slots.release()
