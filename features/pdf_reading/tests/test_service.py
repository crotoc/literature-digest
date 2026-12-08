import pytest

from domain.attachments import create_attachment
from features.pdf_reading import NotViewable, open_for_view


def test_open_for_view_returns_metadata_and_stream(db, library_id, work_id, blob_store):
    digest = blob_store.put(b"%PDF-1.4 fake pdf bytes").digest
    attachment = create_attachment(
        db, library_id=library_id, work_id=work_id, filename="main.pdf",
        digest=digest, size=23, role="main", content_type="application/pdf",
    )

    found, stream = open_for_view(db, attachment.id, blob_store=blob_store)

    assert found.id == attachment.id
    assert stream.read() == b"%PDF-1.4 fake pdf bytes"


def test_open_for_view_rejects_non_viewable_content_type(db, library_id, work_id, blob_store):
    digest = blob_store.put(b"PK\x03\x04 fake docx bytes").digest
    attachment = create_attachment(
        db, library_id=library_id, work_id=work_id, filename="notes.docx",
        digest=digest, size=20, role="main",
        content_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    )

    with pytest.raises(NotViewable) as excinfo:
        open_for_view(db, attachment.id, blob_store=blob_store)

    assert excinfo.value.attachment_id == attachment.id
