"""给 pdftext 单测造 PDF 字节。全部在内存里拼，不下载、不依赖外部样本文件。

`make_pdf` 手拼结构完整的多页 PDF（xref 偏移真算）：每页要么画一段文字（有文本层），
要么留空（模拟扫描件那样"没有文本层"的页）。文字只用 ASCII、不含括号，避免 PDF 串转义问题。
"""

import io


def make_pdf(pages: list[str | None], *, version: str = "1.4") -> bytes:
    """按 `pages` 造多页 PDF。元素为 None 的页是空白页（无文本层）。

    对象编号：1=Catalog，2=Pages，3=Font，之后每页两个对象（Page / Contents）。
    """
    n = len(pages)
    page_refs = [4 + 2 * i for i in range(n)]
    content_refs = [5 + 2 * i for i in range(n)]
    kids = " ".join(f"{ref} 0 R" for ref in page_refs)

    objects: list[bytes] = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        f"<< /Type /Pages /Kids [{kids}] /Count {n} >>".encode(),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    for index, text in enumerate(pages):
        content = f"BT /F1 24 Tf 72 720 Td ({text}) Tj ET\n" if text else ""
        body = content.encode("ascii")
        objects.append(
            (
                "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
                f"/Resources << /Font << /F1 3 0 R >> >> /Contents {content_refs[index]} 0 R >>"
            ).encode("ascii")
        )
        objects.append(
            b"<< /Length " + str(len(body)).encode() + b" >>\nstream\n" + body + b"endstream"
        )

    out = bytearray(f"%PDF-{version}\n".encode("ascii"))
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


def encrypted_pdf(pages: list[str | None], *, owner_pw: str, user_pw: str = "") -> bytes:
    """用 pypdf 给一篇 PDF 加密。user_pw 空串 = 空口令加密（只限制权限，内容照样能读）。"""
    from pypdf import PdfReader, PdfWriter

    reader = PdfReader(io.BytesIO(make_pdf(pages)))
    writer = PdfWriter()
    for page in reader.pages:
        writer.add_page(page)
    writer.encrypt(user_password=user_pw, owner_password=owner_pw)
    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()
