from __future__ import annotations

from dataclasses import dataclass
import copy
from io import BytesIO
import importlib
import importlib.util
import math
import re
import zipfile
from typing import Any


DOCUMENT_EXTRACT_TOOL_DESCRIPTOR = {
    "type": "function",
    "function": {
        "name": "document.extract",
        "description": "Extract document text/structure through available parsers and quality-gated OCR.",
        "parameters": {
            "type": "object",
            "required": ["source_artifact", "idempotency_key"],
            "properties": {
                "source_artifact": {"type": "string"},
                "idempotency_key": {"type": "string"},
                "minimum_page_coverage": {"type": "number"},
                "minimum_characters_per_page": {"type": "integer"},
                "allow_ocr": {"type": "boolean"},
                "ocr_tier": {"type": "string"},
                "language": {"type": "string"},
            },
            "additionalProperties": False,
        },
    },
}


def document_extract_tool_descriptor() -> dict[str, Any]:
    descriptor = copy.deepcopy(DOCUMENT_EXTRACT_TOOL_DESCRIPTOR)
    from .specialist_only_profile import forbidden_tool
    if forbidden_tool("media.ocr"):
        descriptor['function']['description'] = 'Extract embedded document text and structure through available parsers.'
        for key in ('allow_ocr', 'ocr_tier'):
            descriptor['function']['parameters']['properties'].pop(key, None)
    return descriptor


def dispatch_document_extract(service: Any, principal: Any,
                              arguments: dict[str, Any]) -> dict[str, Any]:
    return service.execute(principal, "document.extract", arguments)


@dataclass(frozen=True)
class DocumentExtraction:
    status: str
    backend: str | None
    text: str
    pages: tuple[dict[str, Any], ...]
    quality: dict[str, Any]
    readiness: dict[str, Any]
    failures: tuple[dict[str, str], ...]


class DocumentExtractionInputError(ValueError):
    pass


class DocumentExtractionAdapter:
    """Optional text/structure extraction with fact-driven OCR advice."""

    OFFICE_TYPES = {
        'application/vnd.openxmlformats-officedocument.wordprocessingml.document': 'docx',
        'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet': 'openpyxl',
        'application/vnd.openxmlformats-officedocument.presentationml.presentation': 'pptx',
    }

    @classmethod
    def office_type(cls, media_type: str) -> bool:
        return media_type.lower().split(';', 1)[0].strip() in cls.OFFICE_TYPES

    @classmethod
    def detect_office_type(cls, content: bytes) -> str | None:
        if not content.startswith(b'PK\x03\x04'):
            return None
        try:
            with zipfile.ZipFile(BytesIO(content)) as package:
                names = set(package.namelist())
                if '[Content_Types].xml' not in names:
                    return None
                roots = ('word/document.xml', 'xl/workbook.xml', 'ppt/presentation.xml')
                matches = [mime for mime, root in zip(cls.OFFICE_TYPES, roots) if root in names]
                return matches[0] if len(matches) == 1 else None
        except (ValueError, zipfile.BadZipFile):
            return None

    @classmethod
    def resolve_media_type(cls, content: bytes, declared: str = '') -> str:
        office = cls.detect_office_type(content)
        if office:
            return office
        if content.lstrip().startswith(b'%PDF-'):
            return 'application/pdf'
        for signature, mime in ((b'\x89PNG\r\n\x1a\n','image/png'),
                                (b'\xff\xd8\xff','image/jpeg'),
                                (b'GIF87a','image/gif'),(b'GIF89a','image/gif')):
            if content.startswith(signature):
                return mime
        if content.startswith(b'RIFF') and content[8:12] == b'WEBP':
            return 'image/webp'
        return str(declared or 'application/octet-stream').lower().split(';',1)[0].strip()

    @staticmethod
    def _generic(content: bytes) -> list[dict[str, Any]]:
        # First attempt lossless text decoding, independently of filename/MIME.
        encodings = ['utf-8-sig']
        if content.startswith((b'\xff\xfe', b'\xfe\xff')):
            encodings.insert(0, 'utf-16')
        for encoding in encodings:
            try:
                text = content.decode(encoding)
            except UnicodeError:
                continue
            if all(char.isprintable() or char in '\r\n\t' for char in text):
                return [{'page':1,'text':text,'image_regions':0}]
        # Inspect archive members without extracting or executing their contents.
        if zipfile.is_zipfile(BytesIO(content)):
            with zipfile.ZipFile(BytesIO(content)) as package:
                entries = package.infolist()
                if len(entries)>4096 or sum(e.file_size for e in entries)>32*1024*1024:
                    raise DocumentExtractionInputError('Archive exceeds existing inert package bounds')
                sections=[]
                for entry in entries:
                    if entry.is_dir():
                        continue
                    sections.append('Archive member: '+entry.filename)
                    if entry.flag_bits & 1:
                        sections.append('[encrypted member; password required]')
                        continue
                    raw=package.read(entry)
                    try:
                        text=raw.decode('utf-8-sig')
                    except UnicodeError:
                        continue
                    if all(c.isprintable() or c in '\r\n\t' for c in text):
                        sections.append(text)
                return [{'page':1,'text':'\n'.join(sections),'image_regions':0}]
        # Unknown binary: observable strings are partial evidence, not a parse.
        strings=[part.decode('ascii') for part in re.findall(rb'[\x20-\x7e]{8,}',content)]
        return [{'page':1,'text':'\n'.join(strings),'image_regions':0}] if strings else []

    def readiness(self) -> dict[str, Any]:
        pypdf = importlib.util.find_spec("pypdf") is not None
        pymupdf_name = ("pymupdf" if importlib.util.find_spec("pymupdf") is not None
                         else "fitz" if importlib.util.find_spec("fitz") is not None else None)
        return {
            "ready": pypdf or pymupdf_name is not None,
            "backends": {
                "pypdf": {"available": pypdf},
                "pymupdf": {"available": pymupdf_name is not None,
                            "module": pymupdf_name},
                **{name: {"available": importlib.util.find_spec(name) is not None}
                   for name in self.OFFICE_TYPES.values()},
            },
        }

    def extract(self, content: bytes, media_type: str,
                *, minimum_page_coverage: float = 0.7,
                minimum_characters_per_page: int = 40) -> DocumentExtraction:
        if (type(minimum_page_coverage) not in (int, float)
                or not math.isfinite(minimum_page_coverage)
                or not 0 <= minimum_page_coverage <= 1):
            raise DocumentExtractionInputError(
                "minimum_page_coverage must be finite and between 0 and 1")
        if (type(minimum_characters_per_page) is not int
                or not 1 <= minimum_characters_per_page <= 1_000_000):
            raise DocumentExtractionInputError(
                "minimum_characters_per_page must be an integer between 1 and 1000000")
        media_type = self.resolve_media_type(content, media_type)
        readiness = self.readiness()
        failures: list[dict[str, str]] = []
        candidates = []
        if media_type == "application/pdf":
            candidates = [("pypdf", self._pypdf), ("pymupdf", self._pymupdf)]
        elif self.office_type(media_type):
            backend = self.OFFICE_TYPES[media_type.lower().split(';', 1)[0].strip()]
            candidates = [(backend, lambda raw: self._office(raw, backend))]
        else:
            candidates = [("content_probe", self._generic)]
            readiness["backends"]["content_probe"] = {"available": True}
        for backend, extractor in candidates:
            available = readiness["backends"][backend]["available"]
            if not available:
                failures.append({"backend": backend, "reason": "backend_unavailable"})
                continue
            try:
                pages = extractor(content)
            except Exception as exc:
                failures.append({"backend": backend, "reason": type(exc).__name__})
                continue
            # Office units are paragraphs, sheets or slides, not rendered pages.
            # Sparse authored text does not imply that an image OCR route exists.
            result = self._assess(backend, pages, readiness, failures,
                minimum_page_coverage, 1 if self.office_type(media_type) else minimum_characters_per_page)
            if self.office_type(media_type) or backend == "content_probe":
                result.quality.update({'coverage_unit': 'text_container',
                    'ocr_recommended': False, 'ocr_reason': None,
                    'limitations': ['embedded_media_not_interpreted', 'layout_not_rendered',
                                    'formulas_not_evaluated']})
            if backend == 'content_probe':
                result.quality.update({'extraction_scope':'best_effort_content_probe',
                    'limitations':['container_listing_or_readable_strings_may_be_partial',
                                   'not_proof_of_complete_format_interpretation']})
            return result
        quality = {
            "page_count": 0,
            "text_page_count": 0,
            "page_coverage": 0.0,
            "character_count": 0,
            "image_region_count": 0,
            "ocr_recommended": media_type == "application/pdf",
            "ocr_reason": "pdf_extraction_unavailable_or_failed" if media_type == "application/pdf" else None,
        }
        return DocumentExtraction("unavailable", None, "", (), quality, readiness, tuple(failures))

    @staticmethod
    def _office(content: bytes, backend: str) -> list[dict[str, Any]]:
        # Existing parsers consume an inert bounded package in memory. Never
        # extract ZIP members to disk, follow links, evaluate formulas or macros.
        if len(content) > 4 * 1024 * 1024:
            raise DocumentExtractionInputError('Office input exceeds the local document byte bound')
        with zipfile.ZipFile(BytesIO(content)) as package:
            entries = package.infolist()
            if (len(entries) > 4096 or len({item.filename for item in entries}) != len(entries)
                    or sum(item.file_size for item in entries) > 32 * 1024 * 1024
                    or any(item.flag_bits & 1 for item in entries)):
                raise DocumentExtractionInputError('Office package exceeds the bounded inert parser contract')
            for item in entries:
                if item.filename.lower().endswith(('.xml', '.rels')):
                    markup = package.read(item).replace(b'\x00', b'').upper()
                    if b'<!DOCTYPE' in markup or b'<!ENTITY' in markup:
                        raise DocumentExtractionInputError('Office XML declarations are unsupported')
        texts = []
        if backend == 'docx':
            document = importlib.import_module('docx').Document(BytesIO(content))
            ns = '{http://schemas.openxmlformats.org/wordprocessingml/2006/main}'
            for block in document.element.body:
                text = ' '.join(node.text or '' for node in block.iter(ns + 't'))
                if text.strip():
                    texts.append(text)
            for section in document.sections:
                for part in (section.header, section.footer):
                    value = '\n'.join(p.text for p in part.paragraphs if p.text.strip())
                    if value and value not in texts:
                        texts.append(value)
        elif backend == 'openpyxl':
            book = importlib.import_module('openpyxl').load_workbook(
                BytesIO(content), read_only=True, data_only=False, keep_links=False)
            try:
                cells = 0
                for sheet in book.worksheets:
                    rows = []
                    # Ignore untrusted dimensions and bound actual streamed rows.
                    sheet.reset_dimensions()
                    for row in sheet.iter_rows():
                        cells += len(row)
                        if cells > 1_000_000:
                            raise DocumentExtractionInputError('Office cell count exceeds parser bound')
                        value = '\t'.join('' if cell.value is None else str(cell.value) for cell in row)
                        if value.strip():
                            rows.append(value)
                    if rows:
                        texts.append(sheet.title + '\n' + '\n'.join(rows))
            finally:
                book.close()
        else:
            slides = importlib.import_module('pptx').Presentation(BytesIO(content)).slides
            def shape_text(shapes):
                parts = []
                for shape in shapes:
                    if shape.has_text_frame:
                        parts.append(shape.text)
                    if shape.has_table:
                        parts.extend('\t'.join(cell.text for cell in row.cells) for row in shape.table.rows)
                    if hasattr(shape, 'shapes'):
                        parts.extend(shape_text(shape.shapes))
                return parts
            for slide in slides:
                parts = shape_text(slide.shapes)
                if slide.has_notes_slide and slide.notes_slide.notes_text_frame is not None:
                    parts.append(slide.notes_slide.notes_text_frame.text)
                value = '\n'.join(part for part in parts if part.strip())
                if value:
                    texts.append(value)
        if len('\n'.join(texts).encode('utf-8')) > 4 * 1024 * 1024:
            raise DocumentExtractionInputError('Office text exceeds the local output byte bound')
        return [{'page': i, 'text': text, 'image_regions': 0} for i, text in enumerate(texts, 1)]

    @staticmethod
    def _pypdf(content: bytes) -> list[dict[str, Any]]:
        reader = importlib.import_module("pypdf").PdfReader(BytesIO(content))
        pages = []
        for number, page in enumerate(reader.pages, 1):
            images = getattr(page, "images", ())
            pages.append({"page": number, "text": page.extract_text() or "",
                          "image_regions": len(images) if hasattr(images, "__len__") else 0})
        return pages

    @staticmethod
    def _pymupdf(content: bytes) -> list[dict[str, Any]]:
        try:
            module = importlib.import_module("pymupdf")
        except ImportError:
            module = importlib.import_module("fitz")
        document = module.open(stream=content, filetype="pdf")
        try:
            return [{"page": number + 1, "text": page.get_text("text") or "",
                     "image_regions": len(page.get_images(full=True))}
                    for number, page in enumerate(document)]
        finally:
            document.close()

    @staticmethod
    def render_pages(content: bytes, page_numbers: list[int], dpi: int = 180) -> list[dict[str, Any]]:
        """Render selected 1-based PDF pages for a generic OCR fallback."""
        try:
            module = importlib.import_module("pymupdf")
        except ImportError:
            module = importlib.import_module("fitz")
        document = module.open(stream=content, filetype="pdf")
        rendered: list[dict[str, Any]] = []
        try:
            scale = max(1.0, min(float(dpi), 300.0)) / 72.0
            matrix = module.Matrix(scale, scale)
            for number in page_numbers:
                if 1 <= number <= len(document):
                    pixmap = document[number - 1].get_pixmap(matrix=matrix, alpha=False)
                    rendered.append({"page": number, "content": pixmap.tobytes("png")})
        finally:
            document.close()
        return rendered

    @staticmethod
    def _assess(backend: str, pages: list[dict[str, Any]], readiness: dict[str, Any],
                failures: list[dict[str, str]], minimum_page_coverage: float,
                minimum_characters_per_page: int) -> DocumentExtraction:
        page_count = len(pages)
        character_count = sum(len("".join(str(page["text"]).split())) for page in pages)
        text_pages = sum(1 for page in pages
                         if len("".join(str(page["text"]).split())) >= minimum_characters_per_page)
        coverage = text_pages / page_count if page_count else 0.0
        image_regions = sum(int(page.get("image_regions", 0)) for page in pages)
        low_coverage = coverage < minimum_page_coverage
        image_heavy = image_regions > 0 and character_count < image_regions * minimum_characters_per_page
        recommended = page_count == 0 or low_coverage or image_heavy
        reason = ("no_pages" if page_count == 0 else "low_text_coverage" if low_coverage
                  else "image_regions_with_sparse_text" if image_heavy else None)
        quality = {
            "page_count": page_count,
            "text_page_count": text_pages,
            "page_coverage": round(coverage, 6),
            "character_count": character_count,
            "image_region_count": image_regions,
            "ocr_recommended": recommended,
            "ocr_reason": reason,
        }
        text = "\n\n".join(str(page["text"]).strip() for page in pages
                           if str(page["text"]).strip())
        return DocumentExtraction("ok" if text else "empty", backend, text, tuple(pages),
                                  quality, readiness, tuple(failures))
