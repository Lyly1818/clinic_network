"""A minimal text PDF (A4, Helvetica) for the patient export's summary (decision D7).

Frappe's get_pdf needs wkhtmltopdf or a browser, which not every bench has; a summary of lines
needs neither. Text outside Latin-1 shows as "?" (the JSON beside it is exact).
"""

import textwrap

PAGE_WIDTH, PAGE_HEIGHT, MARGIN = 595, 842, 50
FONT_SIZE, LEADING, WRAP = 10, 14, 95
LINES_PER_PAGE = (PAGE_HEIGHT - 2 * MARGIN) // LEADING - 2  # minus the title


def _escape(text: str) -> bytes:
	raw = text.encode("latin-1", errors="replace")
	return raw.replace(b"\\", b"\\\\").replace(b"(", b"\\(").replace(b")", b"\\)")


def _page_stream(title: str, lines: list[str]) -> bytes:
	top = PAGE_HEIGHT - MARGIN
	parts = [b"BT", f"/F1 {FONT_SIZE + 4} Tf {MARGIN} {top} Td".encode(), b"(" + _escape(title) + b") Tj"]
	parts += [f"/F1 {FONT_SIZE} Tf 0 -{2 * LEADING} Td".encode()]
	for i, line in enumerate(lines):
		if i:
			parts.append(f"0 -{LEADING} Td".encode())
		parts.append(b"(" + _escape(line) + b") Tj")
	parts.append(b"ET")
	return b"\n".join(parts)


def text_pdf(title: str, lines: list[str]) -> bytes:
	wrapped = [w for line in lines for w in (textwrap.wrap(line, WRAP, subsequent_indent="    ") or [""])]
	pages = [wrapped[i : i + LINES_PER_PAGE] for i in range(0, len(wrapped), LINES_PER_PAGE)] or [[]]

	objects: list[bytes] = []  # object n is objects[n - 1]
	objects.append(b"<< /Type /Catalog /Pages 2 0 R >>")
	objects.append(b"")  # pages, filled in below
	objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>")
	kids = []
	for page_lines in pages:
		stream = _page_stream(title, page_lines)
		objects.append(b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream")
		content = len(objects)
		objects.append(
			(
				f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {PAGE_WIDTH} {PAGE_HEIGHT}] "
				f"/Resources << /Font << /F1 3 0 R >> >> /Contents {content} 0 R >>"
			).encode()
		)
		kids.append(f"{len(objects)} 0 R")
	objects[1] = f"<< /Type /Pages /Kids [{' '.join(kids)}] /Count {len(kids)} >>".encode()

	out = bytearray(b"%PDF-1.4\n")
	offsets = []
	for number, body in enumerate(objects, start=1):
		offsets.append(len(out))
		out += b"%d 0 obj\n" % number + body + b"\nendobj\n"
	xref = len(out)
	out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
	out += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
	out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, xref)
	return bytes(out)
