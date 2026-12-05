"""Decode fetched text from transport and document declarations, not host locale."""
import codecs
from html.parser import HTMLParser
import re


_WEB_CODECS = {codecs.lookup(label).name for label in (
    "utf-8", "utf-8-sig", "utf-16", "utf-16-le", "utf-16-be", "utf-32", "utf-32-le", "utf-32-be",
    "ascii", "latin-1", "shift_jis", "cp932", "euc_jp", "iso2022_jp", "euc_kr", "cp949",
    "gb2312", "gbk", "gb18030", "big5", "big5hkscs", "koi8_r", "koi8_u", "cp866", "mac_roman",
    *(f"cp{number}" for number in range(1250, 1259)),
    *(f"iso8859-{number}" for number in range(2, 17) if number != 12),
)}


class _HTMLCharset(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.labels = []
        self.in_body = False
        self.hidden = []

    def handle_starttag(self, tag, attrs):
        if tag in {"template", "noscript", "svg"}:
            self.hidden.append(tag)
        if self.hidden:
            return
        if tag == "body":
            self.in_body = True
        if self.in_body or tag != "meta":
            return
        attrs = dict(attrs)
        if attrs.get("charset"):
            self.labels.append(attrs["charset"])
        elif str(attrs.get("http-equiv") or "").lower() == "content-type":
            match = re.search(r"(?i)\bcharset\s*=\s*[\"']?\s*([^\s;\"'>]+)",
                              attrs.get("content") or "")
            if match:
                self.labels.append(match.group(1))

    def handle_endtag(self, tag):
        if tag in self.hidden:
            del self.hidden[len(self.hidden) - 1 - self.hidden[::-1].index(tag):]


def _codec(label):
    if not isinstance(label, str):
        return None
    label = label.strip().lower()
    if not re.fullmatch(r"[a-z0-9][a-z0-9._:-]{0,63}", label):
        return None
    # Chinese web pages often declare GB2312 while using its GBK extensions.
    # GB18030 preserves those bytes as well as the later four-byte extension.
    label = {"gb2312": "gb18030", "gb_2312-80": "gb18030", "gbk": "gb18030",
             "x-gbk": "gb18030"}.get(label, label)
    try:
        codec = codecs.lookup(label).name
        # A remote charset label must name a text charset, not Python's
        # transforms or protocol codecs (base64, punycode, idna, etc.).
        return codec if codec in _WEB_CODECS else None
    except (LookupError, TypeError, ValueError):
        return None


def decode_web_document(raw, media_type, http_charset=None):
    candidates = []
    for signature, codec in ((codecs.BOM_UTF32_LE, "utf-32"), (codecs.BOM_UTF32_BE, "utf-32"),
                             (codecs.BOM_UTF8, "utf-8-sig"),
                             (codecs.BOM_UTF16_LE, "utf-16"), (codecs.BOM_UTF16_BE, "utf-16")):
        if raw.startswith(signature):
            candidates.append((codec, "bom"))
            break
    if http_charset:
        candidates.append((http_charset, "http_header"))
    media_type = str(media_type or "").lower()
    if "html" in media_type:
        parser = _HTMLCharset()
        # Only inspect an early bounded header; HTMLParser ignores comments
        # and script data, preventing quoted pseudo-tags from becoming labels.
        parser.feed(raw[:8192].decode("latin-1"))
        candidates.extend((label, "html_meta") for label in parser.labels)
    elif "xml" in media_type:
        declaration = re.match(br"\s*<\?xml\s[^>]*?\bencoding\s*=\s*(['\"])([^'\"]+)\1",
                               raw[:1024], re.I)
        if declaration:
            candidates.append((declaration.group(2).decode("ascii", errors="replace"), "xml_declaration"))
    candidates.append(("utf-8", "default_utf8"))
    rejected = []
    for label, source in candidates:
        codec = _codec(label)
        if codec is None:
            rejected.append(str(label)[:64])
            continue
        had_errors = False
        try:
            text = raw.decode(codec)
        except UnicodeError:
            text = raw.decode(codec, errors="replace")
            had_errors = True
        metadata = {"encoding": codec, "source": source, "had_errors": had_errors}
        if rejected:
            metadata["ignored_invalid_labels"] = rejected
        return text, metadata
    raise AssertionError("UTF-8 default must be available")
