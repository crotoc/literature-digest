"""caps/bibformats CSL-JSON 解析/序列化单测。"""

import json

import pytest

from caps.bibformats.parsers.csljson import parse_csljson, serialize_csljson
from caps.bibformats.record import ParseError, Person

SAMPLE_ITEM = {
    "id": "smith2019great",
    "type": "article-journal",
    "title": "A Great Paper",
    "author": [{"family": "Smith", "given": "John"}, {"family": "Doe", "given": "Jane"}],
    "issued": {"date-parts": [[2019, 5, 12]]},
    "container-title": "Nature",
    "volume": "567",
    "issue": "7748",
    "page": "100-110",
    "publisher": "Nature Publishing Group",
    "DOI": "10.1038/s41586-019-1234-5",
    "ISSN": "1476-4687",
    "URL": "https://example.com/paper",
    "abstract": "This is the abstract.",
    "language": "en",
    "note": "A note.",
}


class TestParseCsljsonBasic:

    def test_authors(self):
        record = parse_csljson(json.dumps([SAMPLE_ITEM]))[0]
        assert record.authors == (
            Person(family="Smith", given="John"),
            Person(family="Doe", given="Jane"),
        )

    def test_date_parts(self):
        record = parse_csljson(json.dumps([SAMPLE_ITEM]))[0]
        assert (record.year, record.month, record.day) == (2019, 5, 12)


class TestParseCsljsonWrapping:

    def test_items_wrapper_key(self):
        text = json.dumps({"items": [SAMPLE_ITEM]})
        records = parse_csljson(text)
        assert len(records) == 1


class TestParseCsljsonEdgeCases:

    def test_invalid_json_raises_parse_error(self):
        with pytest.raises(ParseError):
            parse_csljson("{not valid json")


class TestSerializeCsljson:
    def test_round_trip_basic_fields(self):
        records = parse_csljson(json.dumps([SAMPLE_ITEM]))
        reparsed = parse_csljson(serialize_csljson(records))
        assert reparsed == records

    def test_preserves_original_csl_type_over_canonical_mapping(self):
        record = parse_csljson(json.dumps([{"id": "x", "type": "legal_case"}]))[0]
        out = json.loads(serialize_csljson([record]))[0]
        assert out["type"] == "legal_case"

    def test_round_trip_with_extra_field(self):
        item = {"id": "x", "event": "Some Conference 2019", "title": "T"}
        records = parse_csljson(json.dumps([item]))
        reparsed = parse_csljson(serialize_csljson(records))
        assert reparsed == records
