"""`make_pdf` 手拼一份结构完整的单页 PDF（xref 偏移真算），只给本模块的
端到端测试用——真要测 `caps/pdftext` 自己的切块细节（多页/扫描件/加密）
那边已经有一份更完整的，这里不重复，只需要"一篇能被 `extract_chunks`
读出正文"的真 PDF。
"""

import pytest

from caps.blobstore import BlobStore
from caps.blobstore.testing import MemoryBackend
from domain.attachments import create_attachment
from domain.attachments import models as _attachments_models  # noqa: F401
from domain.jobs import models as _jobs_models  # noqa: F401
from domain.libraries import create_library
from domain.libraries import models as _libraries_models  # noqa: F401
from domain.pdf_chunks import models as _pdf_chunks_models  # noqa: F401
from domain.works import create_work
from domain.works import models as _works_models  # noqa: F401
from infra.db import new_memory_session

ACCOUNT = 1


def attach_pdf(db, *, library_id, work_id, digest, role="main", content_type="application/pdf"):
    return create_attachment(
        db,
        library_id=library_id,
        work_id=work_id,
        filename="paper.pdf",
        digest=digest,
        size=10,
        role=role,
        content_type=content_type,
    )


def make_pdf(text: str) -> bytes:
    objects: list[bytes] = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [4 0 R] /Count 1 >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        (
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 3 0 R >> >> /Contents 5 0 R >>"
        ),
    ]
    content = f"BT /F1 24 Tf 72 720 Td ({text}) Tj ET\n".encode("ascii")
    objects.append(b"<< /Length " + str(len(content)).encode() + b" >>\nstream\n" + content + b"endstream")

    out = bytearray(b"%PDF-1.4\n")
    offsets: list[int] = []
    for number, payload in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n".encode("ascii") + payload + b"\nendobj\n"

    xref_at = len(out)
    out += f"xref\n0 {len(objects) + 1}\n".encode("ascii")
    out += b"0000000000 65535 f \n"
    for offset in offsets:
        out += f"{offset:010d} 00000 n \n".encode("ascii")
    out += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n".encode("ascii")
    out += f"startxref\n{xref_at}\n%%EOF\n".encode("ascii")
    return bytes(out)


@pytest.fixture()
def db():
    session = new_memory_session()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture()
def library_id(db):
    return create_library(db, owner_account_id=ACCOUNT, name="测试库").id


@pytest.fixture()
def work_id(db, library_id):
    return create_work(db, library_id=library_id, title="一篇测试文献").id


@pytest.fixture()
def blob_store():
    return BlobStore(MemoryBackend())
