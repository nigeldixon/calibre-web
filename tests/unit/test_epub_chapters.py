"""Tests for TOC-only EPUB/KEPUB chapter insertion."""
import zipfile

import pytest
from lxml import etree

from cps import epub_chapters


CONTAINER = """<?xml version="1.0"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
  <rootfiles>
    <rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>
  </rootfiles>
</container>
"""

OPF = """<?xml version="1.0" encoding="UTF-8"?>
<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="uid">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
    <dc:identifier id="uid">test-book</dc:identifier>
    <dc:title>Test Book</dc:title>
  </metadata>
  <manifest>
    <item id="chap1" href="chapter1.xhtml" media-type="application/xhtml+xml"/>
    <item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>
    <item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>
  </manifest>
  <spine toc="ncx">
    <itemref idref="chap1"/>
  </spine>
</package>
"""

NAV = """<?xml version="1.0" encoding="UTF-8"?>
<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">
  <head><title>Contents</title></head>
  <body>
    <nav epub:type="toc">
      <ol><li><a href="chapter1.xhtml">Chapter 1</a></li></ol>
    </nav>
  </body>
</html>
"""

NCX = """<?xml version="1.0" encoding="UTF-8"?>
<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">
  <head><meta name="dtb:uid" content="test-book"/></head>
  <docTitle><text>Test Book</text></docTitle>
  <navMap>
    <navPoint id="nav1" playOrder="1">
      <navLabel><text>Chapter 1</text></navLabel>
      <content src="chapter1.xhtml"/>
    </navPoint>
  </navMap>
</ncx>
"""

CHAPTER = """<?xml version="1.0" encoding="UTF-8"?>
<html xmlns="http://www.w3.org/1999/xhtml">
  <head><title>Opening Page</title></head>
  <body><h1>Opening Page</h1><p>Comic page.</p></body>
</html>
"""

NO_TOC_OPF = """<?xml version="1.0" encoding="UTF-8"?>
<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="uid">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
    <dc:identifier id="uid">test-book</dc:identifier>
  </metadata>
  <manifest>
    <item id="chap1" href="chapter1.xhtml" media-type="application/xhtml+xml"/>
  </manifest>
  <spine><itemref idref="chap1"/></spine>
</package>
"""

BAD_MANIFEST_OPF = """<?xml version="1.0" encoding="UTF-8"?>
<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="uid">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
    <dc:identifier id="uid">test-book</dc:identifier>
  </metadata>
  <manifest>
    <item id="chap1" href="chapter1.xhtml" media-type="application/xhtml+xml"/>
    <item id="no_href" media-type="application/xhtml+xml"/>
    <item id="outside" href="../secret.xhtml" media-type="application/xhtml+xml"/>
    <item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>
    <item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>
  </manifest>
  <spine>
    <itemref idref="missing"/>
    <itemref idref="chap1"/>
  </spine>
</package>
"""


class _DictZip:
    """Minimal ZipFile stand-in for helpers that only need read/namelist."""

    def __init__(self, members):
        self.members = members

    def read(self, name):
        return self.members[name]

    def namelist(self):
        return sorted(self.members)


def _write_epub(path, *, opf=OPF, nav=NAV, ncx=NCX):
    with zipfile.ZipFile(path, "w") as epub:
        info = zipfile.ZipInfo("mimetype")
        info.compress_type = zipfile.ZIP_STORED
        epub.writestr(info, b"application/epub+zip")
        members = [
            ("META-INF/container.xml", CONTAINER),
            ("OEBPS/content.opf", opf),
        ]
        if nav is not None:
            members.append(("OEBPS/nav.xhtml", nav))
        if ncx is not None:
            members.append(("OEBPS/toc.ncx", ncx))
        members.append(("OEBPS/chapter1.xhtml", CHAPTER))
        for name, data in members:
            info = zipfile.ZipInfo(name)
            info.compress_type = zipfile.ZIP_DEFLATED
            epub.writestr(info, data.encode("utf-8"))


def _read(path, member):
    with zipfile.ZipFile(path) as epub:
        return epub.read(member).decode("utf-8")


def test_normalize_location_strips_opf_prefix_and_kobo_fragments():
    target = epub_chapters.normalize_location(
        "OEBPS/chapter1.xhtml#kobo.1.1", "OEBPS")
    assert target.href == "chapter1.xhtml"
    assert target.fragment == ""
    assert epub_chapters.target_to_string(target) == "chapter1.xhtml"


def test_normalize_location_keeps_real_fragments():
    target = epub_chapters.normalize_location(
        "chapter1.xhtml#page12", "OEBPS")
    assert target.href == "chapter1.xhtml"
    assert target.fragment == "page12"
    assert epub_chapters.target_to_string(target) == "chapter1.xhtml#page12"


@pytest.mark.parametrize("location", [
    "../secret.xhtml",
    "/OEBPS/chapter1.xhtml",
    "http://example.test/chapter1.xhtml",
    "#only-a-fragment",
])
def test_normalize_location_rejects_unsafe_paths(location):
    with pytest.raises(epub_chapters.ChapterLocationError):
        epub_chapters.normalize_location(location, "OEBPS")


def test_read_epub_structure_lists_spine_candidates(tmp_path):
    epub_path = tmp_path / "book.epub"
    _write_epub(epub_path)

    structure = epub_chapters.read_epub_structure(str(epub_path))

    assert structure.opf_path == "OEBPS/content.opf"
    assert structure.nav_path == "OEBPS/nav.xhtml"
    assert structure.ncx_path == "OEBPS/toc.ncx"
    assert [item["href"] for item in structure.candidates] == ["chapter1.xhtml"]
    assert structure.candidates[0]["path"] == "OEBPS/chapter1.xhtml"
    assert structure.candidates[0]["label"] == "Opening Page"


def test_rewrite_updates_both_tocs_and_preserves_zip_layout(tmp_path):
    epub_path = tmp_path / "book.epub"
    _write_epub(epub_path)
    target = epub_chapters.normalize_location("chapter1.xhtml#page3", "OEBPS")
    structure = epub_chapters.read_epub_structure(str(epub_path))

    rewritten = epub_chapters.rewrite_epub_toc(
        str(epub_path), "Comic page 3", target, structure=structure)

    assert rewritten == ["OEBPS/nav.xhtml", "OEBPS/toc.ncx"]

    with zipfile.ZipFile(epub_path) as epub:
        infos = epub.infolist()
        assert [info.filename for info in infos] == [
            "mimetype",
            "META-INF/container.xml",
            "OEBPS/content.opf",
            "OEBPS/nav.xhtml",
            "OEBPS/toc.ncx",
            "OEBPS/chapter1.xhtml",
        ]
        assert infos[0].compress_type == zipfile.ZIP_STORED
        assert all(info.compress_type == zipfile.ZIP_DEFLATED
                   for info in infos[1:])
        assert epub.read("mimetype") == b"application/epub+zip"

    nav = etree.fromstring(
        _read(epub_path, "OEBPS/nav.xhtml").encode("utf-8"),
        parser=epub_chapters._safe_parser)
    links = nav.xpath(
        '//x:nav[@epub:type="toc"]//x:a', namespaces=epub_chapters.XHTML_NSMAP)
    assert [link.get("href") for link in links] == [
        "chapter1.xhtml", "chapter1.xhtml#page3"]
    assert [link.text for link in links] == ["Chapter 1", "Comic page 3"]

    ncx = etree.fromstring(
        _read(epub_path, "OEBPS/toc.ncx").encode("utf-8"),
        parser=epub_chapters._safe_parser)
    points = ncx.xpath(
        '//ncx:navPoint', namespaces=epub_chapters.NCX_NSMAP)
    assert len(points) == 2
    assert points[1].get("playOrder") == "2"
    assert points[1].xpath(
        'ncx:navLabel/ncx:text/text()', namespaces=epub_chapters.NCX_NSMAP) == ["Comic page 3"]
    assert points[1].xpath(
        'ncx:content/@src', namespaces=epub_chapters.NCX_NSMAP) == ["chapter1.xhtml#page3"]


def test_rewrite_appends_duplicate_entries(tmp_path):
    epub_path = tmp_path / "book.epub"
    _write_epub(epub_path)
    target = epub_chapters.normalize_location("chapter1.xhtml", "OEBPS")

    epub_chapters.rewrite_epub_toc(str(epub_path), "Same mark", target)
    epub_chapters.rewrite_epub_toc(str(epub_path), "Same mark", target)

    ncx = etree.fromstring(
        _read(epub_path, "OEBPS/toc.ncx").encode("utf-8"),
        parser=epub_chapters._safe_parser)
    labels = ncx.xpath(
        '//ncx:navPoint/ncx:navLabel/ncx:text/text()',
        namespaces=epub_chapters.NCX_NSMAP)
    assert labels == ["Chapter 1", "Same mark", "Same mark"]


def test_rewrite_skips_malformed_nav_and_updates_valid_ncx(tmp_path):
    epub_path = tmp_path / "book.epub"
    _write_epub(epub_path, nav="<html><body><nav>")
    target = epub_chapters.normalize_location("chapter1.xhtml", "OEBPS")

    rewritten = epub_chapters.rewrite_epub_toc(
        str(epub_path), "After malformed nav", target)

    assert rewritten == ["OEBPS/toc.ncx"]
    assert _read(epub_path, "OEBPS/nav.xhtml") == "<html><body><nav>"
    ncx = etree.fromstring(
        _read(epub_path, "OEBPS/toc.ncx").encode("utf-8"),
        parser=epub_chapters._safe_parser)
    labels = ncx.xpath(
        '//ncx:navPoint/ncx:navLabel/ncx:text/text()',
        namespaces=epub_chapters.NCX_NSMAP)
    assert labels == ["Chapter 1", "After malformed nav"]


def test_rewrite_skips_malformed_ncx_and_updates_valid_nav(tmp_path):
    epub_path = tmp_path / "book.epub"
    _write_epub(epub_path, ncx="<ncx><navMap>")
    target = epub_chapters.normalize_location("chapter1.xhtml", "OEBPS")

    rewritten = epub_chapters.rewrite_epub_toc(
        str(epub_path), "After malformed NCX", target)

    assert rewritten == ["OEBPS/nav.xhtml"]
    assert _read(epub_path, "OEBPS/toc.ncx") == "<ncx><navMap>"
    nav = etree.fromstring(
        _read(epub_path, "OEBPS/nav.xhtml").encode("utf-8"),
        parser=epub_chapters._safe_parser)
    links = nav.xpath(
        '//x:nav[@epub:type="toc"]//x:a', namespaces=epub_chapters.XHTML_NSMAP)
    assert [link.text for link in links] == ["Chapter 1", "After malformed NCX"]


def test_rewrite_resolves_percent_encoded_reserved_characters(tmp_path):
    epub_path = tmp_path / "book.epub"
    encoded = "chapter%20%231%20%26%20%25.xhtml"
    decoded = "chapter #1 & %.xhtml"
    opf = OPF.replace('href="chapter1.xhtml"', f'href="{encoded}"')
    with zipfile.ZipFile(epub_path, "w") as epub:
        info = zipfile.ZipInfo("mimetype")
        info.compress_type = zipfile.ZIP_STORED
        epub.writestr(info, b"application/epub+zip")
        epub.writestr("META-INF/container.xml", CONTAINER)
        epub.writestr("OEBPS/content.opf", opf)
        epub.writestr("OEBPS/nav.xhtml", NAV)
        epub.writestr("OEBPS/toc.ncx", NCX)
        epub.writestr(f"OEBPS/{decoded}", CHAPTER)

    target = epub_chapters.normalize_location(f"OEBPS/{encoded}", "OEBPS")
    assert target.href == decoded

    rewritten = epub_chapters.rewrite_epub_toc(str(epub_path), "Reserved", target)

    assert rewritten == ["OEBPS/nav.xhtml", "OEBPS/toc.ncx"]
    nav = etree.fromstring(
        _read(epub_path, "OEBPS/nav.xhtml").encode("utf-8"),
        parser=epub_chapters._safe_parser)
    links = nav.xpath(
        '//x:nav[@epub:type="toc"]//x:a', namespaces=epub_chapters.XHTML_NSMAP)
    assert links[1].get("href") == encoded


def test_normalize_location_rejects_dot_only_path():
    with pytest.raises(epub_chapters.ChapterLocationError,
                       match="does not name a chapter"):
        epub_chapters.normalize_location(".", "OEBPS")


def test_normalize_location_sanitizes_fragment_quotes():
    target = epub_chapters.normalize_location(
        'chapter1.xhtml#page"12', "OEBPS")

    assert target.fragment == "page12"
    assert epub_chapters.target_to_string(target) == "chapter1.xhtml#page12"


@pytest.mark.parametrize("href", [
    "",
    "/outside.xhtml",
    "http://example.test/outside.xhtml",
])
def test_clean_relative_member_rejects_invalid_paths(href):
    with pytest.raises(epub_chapters.ChapterLocationError):
        epub_chapters._clean_relative_member(href, "OEBPS")


def test_clean_relative_member_normalizes_dot_segments():
    assert epub_chapters._clean_relative_member(".", "OEBPS") == "OEBPS"
    assert epub_chapters._clean_relative_member(
        "./chapter.xhtml", "OEBPS") == "OEBPS/chapter.xhtml"
    with pytest.raises(epub_chapters.ChapterLocationError,
                       match="leaves the book root"):
        epub_chapters._clean_relative_member("../secret.xhtml", "OEBPS")


def test_toc_target_resolves_parent_relative_href():
    target = epub_chapters._toc_target(
        "../chapter1.xhtml#page2", "OEBPS/Text/nav.xhtml", "OEBPS")

    assert target.href == "chapter1.xhtml"
    assert target.fragment == "page2"
    # Going above the OPF directory is fine as long as the archive root is
    # not left.
    above_opf = epub_chapters._toc_target(
        "../../cover.xhtml", "OEBPS/Text/nav.xhtml", "OEBPS")
    assert above_opf.href == "../cover.xhtml"


def test_toc_target_rejects_href_outside_archive_root():
    with pytest.raises(epub_chapters.ChapterLocationError,
                       match="leaves the book root"):
        epub_chapters._toc_target(
            "../../../outside.xhtml", "OEBPS/Text/nav.xhtml", "OEBPS")


def test_read_toc_entries_includes_parent_relative_nav_links(tmp_path):
    epub_path = tmp_path / "nested-nav.epub"
    opf = OPF.replace('href="nav.xhtml"', 'href="Text/nav.xhtml"')
    nav = NAV.replace('href="chapter1.xhtml"', 'href="../chapter1.xhtml"')
    with zipfile.ZipFile(epub_path, "w") as epub:
        info = zipfile.ZipInfo("mimetype")
        info.compress_type = zipfile.ZIP_STORED
        epub.writestr(info, b"application/epub+zip")
        epub.writestr("META-INF/container.xml", CONTAINER)
        epub.writestr("OEBPS/content.opf", opf)
        epub.writestr("OEBPS/Text/nav.xhtml", nav)
        epub.writestr("OEBPS/chapter1.xhtml", CHAPTER)

    structure = epub_chapters.read_epub_structure(epub_path)

    assert structure.nav_path == "OEBPS/Text/nav.xhtml"
    entries = epub_chapters.read_toc_entries(epub_path, structure=structure)
    assert [entry["path"] for entry in entries] == ["chapter1.xhtml"]
    assert entries[0]["label"] == "Chapter 1"


def test_text_content_handles_missing_element():
    assert epub_chapters._text_content(None) == ""


def test_chapter_label_uses_available_text_fallbacks():
    members = {
        "invalid.xhtml": b"<html><head><title>",
        "local-title.xhtml": (
            b"<html><head><title>Local Title</title></head>"
            b"<body><p>Body</p></body></html>"),
        "named-heading.xhtml": (
            '<html xmlns="http://www.w3.org/1999/xhtml">'
            "<body><h1>Named Heading</h1></body></html>").encode("utf-8"),
        "local-heading.xhtml": (
            b"<html><body><h2>Local Heading</h2></body></html>"),
        "plain.xhtml": b"<html><body><p>No heading</p></body></html>",
    }
    archive = _DictZip(members)

    assert epub_chapters._chapter_label(archive, "invalid.xhtml") == "invalid.xhtml"
    assert epub_chapters._chapter_label(archive, "local-title.xhtml") == "Local Title"
    assert epub_chapters._chapter_label(archive, "named-heading.xhtml") == "Named Heading"
    assert epub_chapters._chapter_label(archive, "local-heading.xhtml") == "Local Heading"
    assert epub_chapters._chapter_label(archive, "plain.xhtml") == "plain.xhtml"


def test_find_opf_path_rejects_bad_containers():
    empty_container = (
        '<?xml version="1.0"?>'
        '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
        "<rootfiles/></container>"
    )
    with pytest.raises(epub_chapters.ChapterTocError, match="no rootfile"):
        epub_chapters._find_opf_path(_DictZip({
            "META-INF/container.xml": empty_container.encode("utf-8")}))

    missing_root = CONTAINER.replace("OEBPS/content.opf", "OEBPS/missing.opf")
    with pytest.raises(epub_chapters.ChapterTocError,
                       match="rootfile is missing"):
        epub_chapters._find_opf_path(_DictZip({
            "META-INF/container.xml": missing_root.encode("utf-8")}))


def test_read_epub_structure_skips_bad_manifest_items(tmp_path):
    epub_path = tmp_path / "book.epub"
    _write_epub(epub_path, opf=BAD_MANIFEST_OPF)

    structure = epub_chapters.read_epub_structure(str(epub_path))

    assert structure.nav_path == "OEBPS/nav.xhtml"
    assert structure.ncx_path == "OEBPS/toc.ncx"
    assert [item["id"] for item in structure.candidates] == ["chap1"]


def test_rewrite_without_a_toc_raises(tmp_path):
    epub_path = tmp_path / "book.epub"
    _write_epub(epub_path, opf=NO_TOC_OPF, nav=None, ncx=None)
    target = epub_chapters.normalize_location("chapter1.xhtml", "OEBPS")

    with pytest.raises(epub_chapters.ChapterTocError,
                       match="No EPUB2 or EPUB3 table of contents found"):
        epub_chapters.rewrite_epub_toc(str(epub_path), "Page 1", target)


def test_archive_target_path_without_opf_dir():
    target = epub_chapters.normalize_location("chapter1.xhtml")

    assert epub_chapters.archive_target_path("", target) == "chapter1.xhtml"


def test_add_nav_entry_accepts_unprefixed_nav_and_creates_list():
    data = (
        '<?xml version="1.0"?>'
        '<html xmlns="http://www.w3.org/1999/xhtml"><head/><body>'
        '<nav type="toc"></nav></body></html>'
    ).encode("utf-8")

    result = epub_chapters.add_nav_entry(data, "chapter1.xhtml#page1", "Page 1")

    assert result is not None
    tree = etree.fromstring(result, parser=epub_chapters._safe_parser)
    links = tree.xpath(
        "//x:nav//x:a", namespaces=epub_chapters.XHTML_NSMAP)
    assert [link.get("href") for link in links] == ["chapter1.xhtml#page1"]
    assert [link.text for link in links] == ["Page 1"]


def test_multi_token_epub_type_nav_is_rewritten_and_listed(tmp_path):
    nav = NAV.replace('epub:type="toc"', 'epub:type="toc landmarks"')
    epub_path = tmp_path / "multi-token.epub"
    _write_epub(epub_path, nav=nav, ncx=None)
    structure = epub_chapters.read_epub_structure(epub_path)
    target = epub_chapters.normalize_location("chapter2.xhtml", "OEBPS")

    rewritten = epub_chapters.rewrite_epub_toc(
        epub_path, "Mark", target, structure=structure)

    assert rewritten == ["OEBPS/nav.xhtml"]
    tree = etree.fromstring(
        _read(epub_path, "OEBPS/nav.xhtml").encode("utf-8"),
        parser=epub_chapters._safe_parser)
    links = tree.xpath("//x:nav//x:a", namespaces=epub_chapters.XHTML_NSMAP)
    assert [link.get("href") for link in links] == ["chapter1.xhtml", "chapter2.xhtml"]
    assert [link.text for link in links] == ["Chapter 1", "Mark"]
    entries = epub_chapters.read_toc_entries(epub_path, structure=structure)
    assert [entry["path"] for entry in entries] == ["chapter1.xhtml", "chapter2.xhtml"]


def test_xml_comments_in_tocs_are_ignored(tmp_path):
    nav = NAV.replace("  <body>", "  <body>\n    <!-- generated by tool -->")
    ncx = NCX.replace("  <navMap>", "  <!-- generated by tool -->\n  <navMap>")
    epub_path = tmp_path / "comment-nodes.epub"
    _write_epub(epub_path, nav=nav, ncx=ncx)
    structure = epub_chapters.read_epub_structure(epub_path)
    target = epub_chapters.normalize_location("chapter2.xhtml", "OEBPS")

    rewritten = epub_chapters.rewrite_epub_toc(
        epub_path, "Mark", target, structure=structure)

    assert rewritten == ["OEBPS/nav.xhtml", "OEBPS/toc.ncx"]
    nav_tree = etree.fromstring(
        _read(epub_path, "OEBPS/nav.xhtml").encode("utf-8"),
        parser=epub_chapters._safe_parser)
    links = nav_tree.xpath("//x:nav//x:a", namespaces=epub_chapters.XHTML_NSMAP)
    assert [link.text for link in links] == ["Chapter 1", "Mark"]
    ncx_tree = etree.fromstring(
        _read(epub_path, "OEBPS/toc.ncx").encode("utf-8"),
        parser=epub_chapters._safe_parser)
    labels = ncx_tree.xpath(
        "//ncx:navPoint/ncx:navLabel/ncx:text/text()",
        namespaces=epub_chapters.NCX_NSMAP)
    assert labels == ["Chapter 1", "Mark"]

    entries = epub_chapters.read_toc_entries(epub_path, structure=structure)
    assert [entry["path"] for entry in entries] == ["chapter1.xhtml", "chapter2.xhtml"]


def test_read_toc_entries_ignores_ncx_comments(tmp_path):
    ncx = NCX.replace("  <navMap>", "  <!-- generated by tool -->\n  <navMap>")
    epub_path = tmp_path / "comment-ncx.epub"
    _write_epub(epub_path, nav=None, ncx=ncx)
    structure = epub_chapters.read_epub_structure(epub_path)

    entries = epub_chapters.read_toc_entries(epub_path, structure=structure)

    assert [entry["path"] for entry in entries] == ["chapter1.xhtml"]
    assert entries[0]["label"] == "Chapter 1"


@pytest.mark.parametrize("href", [
    "",
    "   ",
    "/chapter1.xhtml",
    "http://example.test/chapter1.xhtml",
])
def test_resolve_toc_member_rejects_invalid_hrefs(href):
    with pytest.raises(epub_chapters.ChapterLocationError):
        epub_chapters._resolve_toc_member(href, "OEBPS/nav.xhtml")


def test_resolve_toc_member_requires_a_chapter_name():
    with pytest.raises(epub_chapters.ChapterLocationError):
        epub_chapters._resolve_toc_member(".", "nav.xhtml")


def test_has_type_token_returns_false_without_a_match():
    element = etree.fromstring(b"<nav><ol/></nav>")

    assert epub_chapters._has_type_token(element, "toc") is False


def test_read_toc_entries_returns_empty_for_malformed_toc_members(tmp_path):
    epub_path = tmp_path / "malformed-tocs.epub"
    _write_epub(epub_path, nav="not xml", ncx="not xml")
    structure = epub_chapters.read_epub_structure(epub_path)

    assert structure.nav_path == "OEBPS/nav.xhtml"
    assert structure.ncx_path == "OEBPS/toc.ncx"
    assert epub_chapters.read_toc_entries(epub_path, structure=structure) == []


def test_read_toc_entries_accepts_unprefixed_nav_and_skips_bad_hrefs(tmp_path):
    nav = """<?xml version="1.0" encoding="UTF-8"?>
<html>
  <body>
    <nav type="toc">
      <ol>
        <li><a href="../../../outside.xhtml">Outside</a></li>
        <li><a href="chapter1.xhtml">Chapter 1</a></li>
      </ol>
    </nav>
  </body>
</html>
"""
    epub_path = tmp_path / "unprefixed-nav.epub"
    _write_epub(epub_path, nav=nav)
    structure = epub_chapters.read_epub_structure(epub_path)

    entries = epub_chapters.read_toc_entries(epub_path, structure=structure)

    assert [entry["path"] for entry in entries] == ["chapter1.xhtml"]
    assert entries[0]["label"] == "Chapter 1"


def test_read_toc_entries_supports_unprefixed_ncx_fallbacks(tmp_path):
    ncx = """<?xml version="1.0" encoding="UTF-8"?>
<ncx version="2005-1">
  <navMap>
    <navPoint id="nav1">
      <navLabel><text>Chapter 1</text></navLabel>
      <content src="chapter1.xhtml"/>
    </navPoint>
    <navPoint id="nav2">
      <navLabel><text>No content</text></navLabel>
    </navPoint>
    <navPoint id="nav3">
      <navLabel><text>Outside</text></navLabel>
      <content src="../../../outside.xhtml"/>
    </navPoint>
  </navMap>
</ncx>
"""
    epub_path = tmp_path / "unprefixed-ncx.epub"
    _write_epub(epub_path, nav=None, ncx=ncx)
    structure = epub_chapters.read_epub_structure(epub_path)

    entries = epub_chapters.read_toc_entries(epub_path, structure=structure)

    assert [entry["path"] for entry in entries] == ["chapter1.xhtml"]
    assert entries[0]["label"] == "Chapter 1"


def test_add_nav_entry_returns_none_without_nav():
    data = b'<html xmlns="http://www.w3.org/1999/xhtml"><body></body></html>'

    assert epub_chapters.add_nav_entry(data, "chapter1.xhtml", "Page 1") is None


def test_add_ncx_entry_returns_none_without_nav_map():
    data = (
        '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">'
        "<head/></ncx>"
    ).encode("utf-8")

    assert epub_chapters.add_ncx_entry(data, "chapter1.xhtml", "Page 1") is None


def test_add_ncx_entry_avoids_existing_ids():
    data = (
        '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">'
        '<navMap><navPoint id="kobo-chapter" playOrder="3"/></navMap></ncx>'
    ).encode("utf-8")

    result = epub_chapters.add_ncx_entry(data, "chapter1.xhtml", "Page 1")

    assert result is not None
    tree = etree.fromstring(result, parser=epub_chapters._safe_parser)
    point = tree.xpath(
        "//ncx:navPoint[last()]", namespaces=epub_chapters.NCX_NSMAP)[0]
    assert point.get("id") == "kobo-chapter-1"
    assert point.get("playOrder") == "4"


def test_rewrite_zip_removes_temp_file_on_failure(tmp_path):
    bad_epub = tmp_path / "bad.epub"
    bad_epub.write_bytes(b"not a zip file")

    with pytest.raises(zipfile.BadZipFile):
        epub_chapters._rewrite_zip(str(bad_epub), {})

    assert list(tmp_path.glob(".kobo-chapter-*")) == []


def test_rewrite_zip_ignores_cleanup_unlink_failure(tmp_path, monkeypatch):
    bad_epub = tmp_path / "bad.epub"
    bad_epub.write_bytes(b"not a zip file")

    def fail_unlink(path):
        raise OSError("cannot unlink")

    monkeypatch.setattr(epub_chapters.os, "unlink", fail_unlink)
    with pytest.raises(zipfile.BadZipFile):
        epub_chapters._rewrite_zip(str(bad_epub), {})
