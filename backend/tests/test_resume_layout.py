"""Reading order of scanned resumes (Marker blocks -> text)."""

from types import SimpleNamespace as NS

from app.services.document_parser import clean_markdown
from app.services.resume_layout import (
    fix_resume_reading_order,
    layout_table_lines,
    place_dates,
    plain_text,
    split_entries,
)


def _block(bid, kind, box, html, hidden=False):
    return NS(id=bid, block_type=kind, polygon=NS(bbox=box), html=html, ignore_for_output=hidden)


def _text(block):
    return plain_text(block.html)


def _order(order, blocks):
    return [plain_text(blocks[i].html) for i in order]


def test_empty_cells_are_squeezed_without_joining_two_table_rows():
    md = "| Pennine University, Manchester |             |\n| Foundation Degree in Databases | 2015 - 2019 |"
    assert clean_markdown(md).splitlines() == ["| Pennine University, Manchester |", "| Foundation Degree in Databases | 2015 - 2019 |"]


def test_layout_table_becomes_lines_and_a_wrapped_degree_is_joined():
    html = (
        "<table><tr><th>Master of Science in Cyber Security and Digital</th><th>2005 -</th></tr>"
        "<tr><td>Forensics</td><td>2009</td></tr>"
        "<tr><td>Pennine Institute of Technology, Manchester, UK</td><td></td></tr>"
        "<tr><td>Advanced Diploma in IT</td><td>1998 - 2002</td></tr></table>"
    )
    assert layout_table_lines(html) == [
        "Master of Science in Cyber Security and Digital Forensics | 2005 - 2009",
        "Pennine Institute of Technology, Manchester, UK",
        "Advanced Diploma in IT | 1998 - 2002",
    ]
    real = "<table><tr><th>Qualification</th><th>Board</th><th>Year</th></tr><tr><td>B.Tech</td><td>AKTU</td><td>2019</td></tr></table>"
    assert layout_table_lines(real) is None  # a real table with headings stays a table


def test_dates_follow_the_line_they_sit_beside():
    blocks = {
        1: _block(1, "SectionHeader", (52, 802, 125, 810), "<h2>EDUCATION</h2>"),
        2: _block(2, "Text", (492, 826, 547, 833), "<p>2013 - 2016</p>"),  # read before its degree
        3: _block(3, "PageFooter", (51, 826, 272, 836), "<p>Bachelor of Science in Information Systems</p>"),
        4: _block(4, "Text", (51, 840, 272, 848), "<p>Daugavmala University, Riga, Latvia</p>"),
    }
    assert _order(place_dates([1, 2, 3, 4], blocks, _text), blocks) == [
        "EDUCATION", "Bachelor of Science in Information Systems", "2013 - 2016", "Daugavmala University, Riga, Latvia",
    ]


def test_one_date_block_for_two_entries_is_split_and_a_sidebar_is_ignored():
    blocks = {
        1: _block(1, "Text", (33, 759, 273, 783), "<p>Professional Diploma in Operations Zemgale Academy, Jelgava, Latvia</p>"),
        2: _block(2, "Text", (35, 795, 311, 805), "<p>Associate Diploma in Computer Support</p>"),
        3: _block(3, "Text", (508, 760, 563, 803), "<p>2012 - 2015 2008 - 2012</p>"),
        4: _block(4, "Text", (33, 809, 287, 818), "<p>Jurmala Institute, Jurmala, Latvia</p>"),
    }
    order = place_dates([1, 2, 3, 4], blocks, _text)
    assert [blocks[i].html for i in order] == [
        "<p>Professional Diploma in Operations Zemgale Academy, Jelgava, Latvia</p>",
        "<p>2012 - 2015</p>",
        "<p>Associate Diploma in Computer Support</p><p>2008 - 2012</p>",
        "<p>Jurmala Institute, Jurmala, Latvia</p>",
    ]
    sidebar = {
        1: _block(1, "Text", (51, 404, 196, 414), "<p>English (Native)</p>"),
        2: _block(2, "Text", (492, 404, 545, 412), "<p>2019 - 2022</p>"),
        3: _block(3, "Text", (215, 404, 461, 414), "<p>BSc in Computer Science</p>"),
    }
    assert _order(place_dates([1, 2, 3], sidebar, _text), sidebar) == ["English (Native)", "BSc in Computer Science", "2019 - 2022"]


def test_dates_go_after_a_degree_wrapped_beside_them():
    blocks = {
        1: _block(1, "PageHeader", (208, 3, 481, 10), "<p>Bachelor of Arts in Business Administration and Process</p>"),
        2: _block(2, "PageHeader", (208, 17, 242, 26), "<p>Design</p>"),
        3: _block(3, "PageHeader", (510, 3, 539, 24), "<p>2005 - 2009</p>"),
        4: _block(4, "SectionHeader", (208, 30, 442, 39), "<h2>Westhafen Polytechnic Institute, Hamburg, Germany</h2>"),
    }
    assert _order(place_dates([1, 2, 3, 4], blocks, _text), blocks) == [
        "Bachelor of Arts in Business Administration and Process", "Design", "2005 - 2009",
        "Westhafen Polytechnic Institute, Hamburg, Germany",
    ]


def test_entries_read_as_one_paragraph_are_split():
    text = ("BSc in Software Engineering Riga College, Riga, Latvia Professional Diploma in Software Testing "
            "Kurzeme Institute, Liepaja, Latvia Certificate of Higher Education in IT Vidusupe Academy, Riga, Latvia")
    assert split_entries(text) == [
        "BSc in Software Engineering Riga College, Riga, Latvia",
        "Professional Diploma in Software Testing Kurzeme Institute, Liepaja, Latvia",
        "Certificate of Higher Education in IT Vidusupe Academy, Riga, Latvia",
    ]
    assert split_entries("Certificate of Higher Education in Customer Service Smilskalns Academy, Liepaja, Latvia") is None


def test_page_edges_kept_hidden_year_column_shown_and_running_headers_dropped():
    pages = [
        [_block(1, "Text", (51, 100, 400, 110), "<p>Experience</p>"),
         _block(2, "PageFooter", (51, 826, 272, 836), "<p>Bachelor of Science in Computer Science</p>", hidden=True),
         _block(3, "PageFooter", (280, 826, 300, 836), "<p>Page 1</p>", hidden=True),
         _block(4, "PageHeader", (51, 3, 200, 10), "<p>Jane Doe - Resume</p>", hidden=True)],
        [_block(5, "PageHeader", (51, 3, 200, 10), "<p>Jane Doe - Resume</p>", hidden=True),
         _block(6, "Text", (215, 404, 461, 500), "<p>BSc in Testing Riga College, Riga, Latvia</p>"),
         _block(7, "Text", (492, 404, 545, 484), "<p>2009 - 2013</p>", hidden=True),  # looked like line numbers
         _block(8, "PageFooter", (280, 826, 300, 836), "<p>Page 2</p>", hidden=True)],
    ]
    doc = NS(pages=[NS(structure=[b.id for b in blocks], structure_blocks=lambda _p, bl=blocks: bl) for blocks in pages])
    fix_resume_reading_order(doc)
    shown = [b.id for blocks in pages for b in blocks if not b.ignore_for_output]
    assert shown == [1, 2, 6, 7]


def test_page_wide_layout_table_joins_wrapped_job_lines_and_moves_the_sidebar():
    html = (
        "<table><tr><td>EXPERIENCE</td><td></td><td>SKILLS</td></tr>"
        "<tr><td>Senior Integration Specialist - Brightford</td><td>Sep 2023 -</td><td>• Postgresql</td></tr>"
        "<tr><td>Conduit Systems</td><td>Present</td><td>• C</td></tr>"
        "<tr><td>Austin, United States</td><td></td><td>•</td><td>Linux</td></tr>"
        "<tr><td>Lead QA Engineer - Hollerbach &amp;</td><td>Jan 2022 - Jan</td><td>• Jira</td></tr>"
        "<tr><td>Strane Systems</td><td>2026</td></tr></table>"
    )
    assert layout_table_lines(html) == [
        "EXPERIENCE",
        "Senior Integration Specialist - Brightford Conduit Systems | Sep 2023 - Present",
        "Austin, United States",
        "Lead QA Engineer - Hollerbach & Strane Systems | Jan 2022 - Jan 2026",
        "SKILLS", "• Postgresql", "• C", "• Linux", "• Jira",
    ]


def test_date_cut_inside_a_cell_or_finished_in_the_first_cell_is_joined():
    html = (
        "<table><tr><td>Lead Frontend Developer - Nordlicht Interface Apr 2023 -</td><td>• Gitlab</td></tr>"
        "<tr><td>Present Studio</td><td>• React</td></tr>"
        "<tr><td>Senior Frontend Developer - Silberhof Web</td><td>Jun 2020 - Apr</td></tr>"
        "<tr><td>2023 Collective</td><td></td></tr></table>"
    )
    assert layout_table_lines(html) == [
        "Lead Frontend Developer - Nordlicht Interface Studio | Apr 2023 - Present",
        "Senior Frontend Developer - Silberhof Web Collective | Jun 2020 - Apr 2023",
        "• Gitlab", "• React",
    ]
