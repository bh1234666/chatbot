"""Public web text parsing; transport and tool authority stay in execution."""
from __future__ import annotations

import base64
import html
import ipaddress
import re
import urllib.parse
import xml.etree.ElementTree as ET
from html.parser import HTMLParser


class DocumentTitleParser(HTMLParser):
    """Read the document title without treating embedded markup as metadata."""

    # HTML title text is RCDATA: markup-looking strings are literal and entity
    # references decode once. HTMLParser's raw-text mode supplies that boundary;
    # decode the collected title ourselves after parsing.
    CDATA_CONTENT_ELEMENTS = ("script", "style", "title")
    hidden_tags = {"script", "style", "noscript", "template", "svg", "math"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.hidden = []
        self.parts = []
        self.in_title = False
        self.complete = False

    def handle_starttag(self, tag, attrs):
        if tag in self.hidden_tags:
            self.hidden.append(tag)
        if not self.hidden and tag == "title" and not self.complete:
            self.in_title = True

    def handle_endtag(self, tag):
        if self.hidden:
            if tag in self.hidden:
                del self.hidden[len(self.hidden) - 1 - self.hidden[::-1].index(tag):]
            return
        if tag == "title" and self.in_title:
            self.in_title = False
            self.complete = True

    def handle_data(self, data):
        if self.in_title:
            self.parts.append(data)


def document_title(markup):
    parser = DocumentTitleParser()
    parser.feed(markup)
    parser.close()
    if not parser.complete:
        return None
    return re.sub(r"\s+", " ", html.unescape("".join(parser.parts))).strip()[:300]


class ReadableHTMLParser(HTMLParser):
    """Keep preformatted code and inline text intact while dropping hidden markup."""

    hidden_tags = {"script", "style", "noscript", "svg", "template"}
    block_tags = {"p", "div", "li", "tr", "section", "article", "blockquote",
                  "h1", "h2", "h3", "h4", "h5", "h6", "table", "ul", "ol"}

    def __init__(self, collect_links=False):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.normal = []
        self.hidden = []
        self.pre_depth = 0
        self.collect_links = collect_links
        self.link = None
        self.raw_links = []
        self.base_href = None

    def flush_normal(self):
        text = re.sub(r"[ \t\r\f\v]+", " ", "".join(self.normal))
        self.parts.append(re.sub(r"\n\s*\n+", "\n\n", text))
        self.normal.clear()

    def append(self, text):
        (self.parts if self.pre_depth else self.normal).append(text)

    def handle_starttag(self, tag, attrs):
        if tag in self.hidden_tags:
            self.hidden.append(tag)
        if self.hidden:
            return
        attrs = dict(attrs)
        if self.collect_links and tag == "base" and self.base_href is None:
            self.base_href = attrs.get("href")
        if self.collect_links and tag == "a":
            self.finish_link()
            self.link = {"href": attrs.get("href") or "", "text": []}
        if self.link is not None and tag == "img":
            self.link["text"].append(attrs.get("alt") or "")
        if tag == "pre":
            if not self.pre_depth:
                self.normal.append("\n")
                self.flush_normal()
            self.pre_depth += 1
        elif tag == "br" or tag in self.block_tags:
            self.append("\n")
        elif tag in {"td", "th"}:
            self.append("\t" if self.pre_depth else " ")

    def handle_endtag(self, tag):
        if self.hidden:
            if tag in self.hidden:
                del self.hidden[len(self.hidden) - 1 - self.hidden[::-1].index(tag):]
            return
        if tag == "a":
            self.finish_link()
        if tag == "pre" and self.pre_depth:
            self.pre_depth -= 1
            if not self.pre_depth:
                self.normal.append("\n")
        elif tag in self.block_tags:
            self.append("\n")

    def handle_data(self, data):
        if not self.hidden:
            if self.link is not None:
                self.link["text"].append(data)
            self.append(data)

    def finish_link(self):
        if self.link is not None:
            self.raw_links.append(self.link)
            self.link = None

    def links(self, page_url):
        self.finish_link()
        base = page_url
        if self.base_href:
            try:
                base = direct_url(urllib.parse.urljoin(page_url, self.base_href)) or page_url
            except ValueError:
                pass
        results, seen = [], set()
        for link in self.raw_links:
            if not link["href"].strip():
                continue
            try:
                url = direct_url(urllib.parse.urljoin(base, link["href"]))
            except ValueError:
                continue
            if url and url not in seen:
                seen.add(url)
                results.append({"url": url, "text": re.sub(r"\s+", " ", "".join(link["text"])).strip()[:200]})
        return results

    def text(self):
        self.flush_normal()
        return "".join(self.parts).strip("\r\n")


def direct_url(value: str) -> str | None:
    # Callers supply HTMLParser attributes or XML text, already decoded by the
    # source parser. A second HTML decode changes literal URL query parameters.
    value = value.strip()
    try:
        parsed = urllib.parse.urlsplit(value)
        if parsed.hostname in {"www.bing.com", "cn.bing.com", "bing.com"} and parsed.path == "/ck/a":
            target = urllib.parse.parse_qs(parsed.query).get("u", [""])[0]
            if target.startswith("a1"):
                token = target[2:]
                value = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4)).decode("utf-8")
            elif target.startswith(("http://", "https://")):
                value = target
            else:
                return None
            parsed = urllib.parse.urlsplit(value)
        elif parsed.hostname in {"duckduckgo.com", "www.duckduckgo.com", "lite.duckduckgo.com"} and parsed.path in {"/l", "/l/"}:
            value = urllib.parse.parse_qs(parsed.query).get("uddg", [""])[0]
            parsed = urllib.parse.urlsplit(value)
        host = (parsed.hostname or "").lower().rstrip(".")
        if (parsed.scheme not in {"https", "http"} or not host or len(value) > 2048
                or parsed.username is not None or parsed.password is not None
                or host == "localhost" or host.endswith((".local", ".internal", ".lan"))):
            return None
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            pass
        else:
            if not address.is_global or address.is_multicast:
                return None
        return value
    except (ValueError, UnicodeError):
        return None


def plain(value: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", value))).strip()


class BingHTMLParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.results = []
        self.item = None
        self.heading = False
        self.paragraph = False
        self.link = False
        self.li_depth = 0

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "li":
            if self.item is not None:
                self.li_depth += 1
            elif "b_algo" in attrs.get("class", "").split():
                self.item = {"title": "", "url": "", "snippet": ""}
                self.li_depth = 1
        if self.item is None:
            return
        if tag == "h2":
            self.heading = True
        if tag == "a" and self.heading:
            self.item["url"] = attrs.get("href", "")
            self.link = True
        if tag == "p":
            self.paragraph = True

    def handle_data(self, data):
        if self.item is not None:
            if self.heading and self.link:
                self.item["title"] += data
            elif self.paragraph:
                self.item["snippet"] += data

    def handle_endtag(self, tag):
        if tag == "a":
            self.link = False
        elif tag == "h2":
            self.heading = False
        elif tag == "p":
            self.paragraph = False
        elif tag == "li" and self.item is not None:
            self.li_depth -= 1
            if not self.li_depth:
                self.results.append(self.item)
                self.item = None
                self.heading = self.paragraph = self.link = False


class DuckDuckGoLiteParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.results = []
        self.field = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        classes = attrs.get("class", "").split()
        if tag == "a" and "result-link" in classes:
            self.results.append({"title": "", "snippet": "", "url": urllib.parse.urljoin(
                "https://lite.duckduckgo.com/lite/", attrs.get("href") or "")})
            self.field = "title"
        elif tag == "td" and "result-snippet" in classes and self.results:
            self.field = "snippet"

    def handle_data(self, data):
        if self.field and self.results:
            self.results[-1][self.field] += data

    def handle_endtag(self, tag):
        if (tag == "a" and self.field == "title") or (tag == "td" and self.field == "snippet"):
            self.field = None


class SoHTMLParser(BingHTMLParser):
    """Read organic result headings and their published destination URLs."""

    def __init__(self):
        super().__init__()
        self.summary_tags = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        classes = attrs.get("class", "").split()
        if self.item is not None:
            if self.summary_tags:
                if tag not in {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}:
                    self.summary_tags.append(tag)
            elif ((tag == "p" and "res-desc" in classes)
                  or (tag == "span" and "res-list-summary" in classes)):
                self.summary_tags.append(tag)
                if self.item["snippet"]:
                    self.item["snippet"] += " "
        if tag == "li" and "res-list" in attrs.get("class", "").split():
            attrs["class"] = "b_algo"
        if tag == "h3" and "res-title" in attrs.get("class", "").split():
            tag = "h2"
        if tag == "a" and self.heading:
            attrs["href"] = attrs.get("data-mdurl") or ""
        super().handle_starttag(tag, list(attrs.items()))
        self.paragraph = bool(self.summary_tags)

    def handle_endtag(self, tag):
        if tag in self.summary_tags:
            del self.summary_tags[len(self.summary_tags) - 1 - self.summary_tags[::-1].index(tag):]
        super().handle_endtag("h2" if tag == "h3" else tag)
        if self.item is None:
            self.summary_tags.clear()
        self.paragraph = bool(self.summary_tags)


def parse_search(markup: str, limit: int, domains: list[str] | None = None) -> tuple[list[dict], str]:
    """A valid empty RSS feed differs from an unrecognized/challenge HTML page."""
    try:
        root = ET.fromstring(markup)
    except ET.ParseError:
        root = None
    if root is not None and root.tag == "rss" and root.find("channel") is not None:
        engine = "bing-rss"
        candidates = [{"title": item.findtext("title") or "", "url": item.findtext("link") or "",
                       "snippet": item.findtext("description") or ""}
                      for item in root.findall("./channel/item")]
    else:
        parser = BingHTMLParser()
        parser.feed(markup)
        candidates = parser.results
        engine = "bing-html" if candidates else "unrecognized"
        if not candidates:
            duck = DuckDuckGoLiteParser()
            duck.feed(markup)
            candidates = duck.results
            engine = "duckduckgo-lite" if candidates else "unrecognized"
        if not candidates:
            so = SoHTMLParser()
            so.feed(markup)
            candidates = [item for item in so.results if item["title"] and item["url"]]
            engine = "so-html" if candidates else "unrecognized"
    results, seen = [], set()
    for item in candidates:
        url = direct_url(item["url"])
        if not url or url in seen:
            continue
        host = urllib.parse.urlsplit(url).hostname.lower().rstrip(".")
        if domains and not any(host == d or host.endswith("." + d) for d in domains):
            continue
        seen.add(url)
        # HTML parsers have already separated tags from visible data and decoded
        # entities once. Re-parsing that text would erase literal generic types
        # and comparisons. RSS titles are XML text too; RSS descriptions alone
        # retain their existing embedded-markup path.
        title = re.sub(r"\s+", " ", item["title"]).strip()
        snippet = plain(item["snippet"]) if engine == "bing-rss" else re.sub(r"\s+", " ", item["snippet"]).strip()
        results.append({"title": title[:200], "url": url, "snippet": snippet[:500]})
        if len(results) >= limit:
            break
    return results, engine
