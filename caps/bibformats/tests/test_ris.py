"""caps/bibformats RIS 解析/序列化单测。"""

import pytest

from caps.bibformats.parsers.ris import parse_ris, serialize_ris
from caps.bibformats.record import ParseError, Person

SAMPLE_JOUR = """TY  - JOUR
AU  - Smith, John
AU  - Doe, Jane
TI  - A Great Paper
T2  - Nature
PY  - 2019/05/12/
VL  - 567
IS  - 7748
SP  - 100
EP  - 110
PB  - Nature Publishing Group
DO  - 10.1038/s41586-019-1234-5
SN  - 1476-4687
UR  - https://example.com/paper
AB  - This is the abstract.
LA  - en
N1  - A note.
ER  -
"""


class TestParseRisBasic:

    def test_authors(self):
        records = parse_ris(SAMPLE_JOUR)
        assert records[0].authors == (
            Person(family="Smith", given="John"),
            Person(family="Doe", given="Jane"),
        )

    def test_pages_combined_from_sp_ep(self):
        assert parse_ris(SAMPLE_JOUR)[0].pages == "100-110"


class TestParseRisEdgeCases:

    def test_book_type_maps_sn_to_isbn(self):
        text = "TY  - BOOK\nTI  - A Book\nSN  - 978-0-123456-78-9\nER  - \n"
        record = parse_ris(text)[0]
        assert record.isbn == "978-0-123456-78-9"
        assert record.issn is None

    def test_second_ur_preserved_in_extra(self):
        text = "TY  - JOUR\nUR  - https://a.example\nUR  - https://b.example\nER  - \n"
        record = parse_ris(text)[0]
        assert record.url == "https://a.example"
        assert record.extra["extra_urls"] == ["https://b.example"]

    def test_wrapped_continuation_line_appended_to_previous_tag(self):
        text = "TY  - JOUR\nAB  - First part\nof the abstract.\nER  - \n"
        record = parse_ris(text)[0]
        assert record.abstract == "First part of the abstract."


class TestParseRisErrors:

    def test_missing_er_raises(self):
        with pytest.raises(ParseError):
            parse_ris("TY  - JOUR\nTI  - X\n")


class TestSerializeRis:
    def test_round_trip_basic_fields(self):
        records = parse_ris(SAMPLE_JOUR)
        reparsed = parse_ris(serialize_ris(records))
        assert reparsed == records

    def test_round_trip_with_unknown_extra_tag(self):
        text = "TY  - JOUR\nTI  - X\nKW  - kw1\nKW  - kw2\nER  - \n"
        records = parse_ris(text)
        reparsed = parse_ris(serialize_ris(records))
        assert reparsed == records
