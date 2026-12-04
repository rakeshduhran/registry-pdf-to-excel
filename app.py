import os, io, json, sqlite3, hashlib, tempfile, gc
import streamlit as st
import fitz
from openpyxl import Workbook
from parser_core import MangalDecoder, parse_page, structural_issues, uniq

st.set_page_config(page_title="Registry PDF → Excel", layout="wide")
st.title("Registry PDF → Excel — V7 Memory Safe")
st.caption("SQLite checkpoints + page-wise extraction + streaming Excel export")

CHUNK_PAGES = 50

def write_upload(uploaded):
    h = hashlib.sha256()
    fd, path = tempfile.mkstemp(prefix="registry_", suffix=".pdf")
    with os.fdopen(fd, "wb") as f:
        uploaded.seek(0)
        while True:
            chunk = uploaded.read(4 * 1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
            f.write(chunk)
    return path, h.hexdigest()

def db_connect(db_path):
    con = sqlite3.connect(db_path, timeout=60)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=NORMAL")
    con.execute("PRAGMA temp_store=FILE")
    con.execute("""
        CREATE TABLE IF NOT EXISTS records (
            registry TEXT NOT NULL,
            year TEXT NOT NULL,
            book TEXT NOT NULL,
            payload TEXT NOT NULL,
            PRIMARY KEY(registry, year, book)
        )
    """)
    con.execute("""
        CREATE TABLE IF NOT EXISTS meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
    """)
    return con

def get_meta(con, key, default="0"):
    row = con.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row[0] if row else default

def set_meta(con, key, value):
    con.execute(
        "INSERT INTO meta(key,value) VALUES(?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, str(value))
    )

def person_sig(p):
    return (
        (p.get("name") or "").strip(),
        (p.get("father") or "").strip(),
        (p.get("address") or "").strip()
    )

def merge_record(old, new):
    if old is None:
        return new

    old["parts"] = int(old.get("parts", 1)) + int(new.get("parts", 1))
    old["pages"] = sorted(set(old.get("pages", []) + new.get("pages", [])))

    for field in ("areas", "txns", "markets", "deeds"):
        old[field] = uniq(old.get(field, []) + new.get(field, []))

    if not old.get("village"):
        old["village"] = new.get("village", "")

    for role in ("first", "second", "witness"):
        seen = {person_sig(p) for p in old.get(role, [])}
        for p in new.get(role, []):
            sig = person_sig(p)
            if sig not in seen:
                old.setdefault(role, []).append(p)
                seen.add(sig)

    if any("WILL" in d.upper() for d in old.get("deeds", [])):
        old["second"] = []
    return old

def save_record(con, record):
    key = (str(record["registry"]), str(record["year"]), str(record["book"]))
    row = con.execute(
        "SELECT payload FROM records WHERE registry=? AND year=? AND book=?", key
    ).fetchone()
    old = json.loads(row[0]) if row else None
    merged = merge_record(old, record)
    con.execute(
        "INSERT INTO records(registry,year,book,payload) VALUES(?,?,?,?) "
        "ON CONFLICT(registry,year,book) DO UPDATE SET payload=excluded.payload",
        (*key, json.dumps(merged, ensure_ascii=False, separators=(",", ":")))
    )

def all_records(con):
    cur = con.execute(
        "SELECT payload FROM records ORDER BY CAST(registry AS INTEGER), year, book"
    )
    for (payload,) in cur:
        yield json.loads(payload)

def record_row(r, max_first, max_second, max_witness):
    row = [
        r.get("registry", ""), r.get("year", ""), r.get("book", ""),
        r.get("village", ""),
        " | ".join(uniq(r.get("areas", []))),
        " | ".join(uniq(r.get("txns", []))),
        " | ".join(uniq(r.get("markets", []))),
        " | ".join(uniq(r.get("deeds", []))),
    ]
    for i in range(max_first):
        p = r.get("first", [])[i] if i < len(r.get("first", [])) else {}
        row.extend([p.get("name", ""), p.get("father", ""), p.get("address", "")])
    for i in range(max_second):
        p = r.get("second", [])[i] if i < len(r.get("second", [])) else {}
        row.extend([p.get("name", ""), p.get("father", ""), p.get("address", "")])
    for i in range(max_witness):
        p = r.get("witness", [])[i] if i < len(r.get("witness", [])) else {}
        row.extend([p.get("name", ""), p.get("address", "")])
    issues = structural_issues(r)
    row.extend([
        r.get("parts", 1),
        ", ".join(map(str, r.get("pages", []))),
        " ; ".join(issues)
    ])
    return row, issues

def make_headers(max_first, max_second, max_witness):
    headers = [
        "Registry No", "Registry Year", "Book No", "Village", "Area",
        "Transaction Value", "Market Value", "Deed Name"
    ]
    for i in range(max_first):
        headers += [
            f"First Party {i+1}",
            f"First Party {i+1} Father's Name",
            f"First Party {i+1} Address",
        ]
    for i in range(max_second):
        headers += [
            f"Second Party {i+1}",
            f"Second Party {i+1} Father's Name",
            f"Second Party {i+1} Address",
        ]
    for i in range(max_witness):
        headers += [f"Witness {i+1}", f"Witness {i+1} Address"]
    headers += ["Area Parts", "Source Pages", "Review"]
    return headers

def export_xlsx(con, out_path, pdf_pages, raw_blocks, parsed_blocks):
    max_first = max_second = max_witness = 0
    total = 0
    for r in all_records(con):
        total += 1
        max_first = max(max_first, len(r.get("first", [])))
        max_second = max(max_second, len(r.get("second", [])))
        max_witness = max(max_witness, len(r.get("witness", [])))

    headers = make_headers(max_first, max_second, max_witness)
    wb = Workbook(write_only=True)

    ws = wb.create_sheet("Registry Data")
    ws.append(headers)

    review = wb.create_sheet("Needs Review")
    review.append(headers)
    review_count = 0

    for r in all_records(con):
        row, issues = record_row(r, max_first, max_second, max_witness)
        ws.append(row)
        if issues:
            review.append(row)
            review_count += 1

    if review_count == 0:
        review.append(["No structural extraction issues detected"])

    verify = wb.create_sheet("Verification")
    for pair in [
        ("PDF Pages", pdf_pages),
        ("Registry/Area Blocks Found", raw_blocks),
        ("Registry/Area Blocks Parsed", parsed_blocks),
        ("Unique Registry-Year-Book Records", total),
        ("Block Loss", raw_blocks - parsed_blocks),
        ("Needs Review Records", review_count),
        ("Export Mode", "openpyxl write-only; SQLite-backed"),
    ]:
        verify.append(list(pair))

    wb.save(out_path)
    return total, review_count

st.info(
    "बड़ी PDF के लिए processing और Excel export अलग-अलग हैं। "
    "हर 50 pages पर SQLite checkpoint save होता है।"
)

uploaded = st.file_uploader("PDF चुनें", type=["pdf"])

if uploaded:
    pdf_path, digest = write_upload(uploaded)
    doc = None
    db_path = os.path.join(tempfile.gettempdir(), f"registry_{digest}.sqlite3")
    con = db_connect(db_path)

    st.write(f"PDF size: {uploaded.size / (1024*1024):.1f} MB")
    st.write(f"Checkpoint ID: `{digest[:12]}`")

    try:
        doc = fitz.open(pdf_path)
        total_pages = len(doc)
        set_meta(con, "total_pages", total_pages)
        last_page = int(get_meta(con, "last_page", "0"))
        raw_blocks = int(get_meta(con, "raw_blocks", "0"))
        parsed_blocks = int(get_meta(con, "parsed_blocks", "0"))

        st.write(f"Pages: **{total_pages:,}**")
        st.write(f"Saved progress: **{last_page:,}/{total_pages:,} pages**")

        c1, c2 = st.columns(2)
        with c1:
            run = st.button(
                "▶️ Processing शुरू / Resume करें",
                type="primary",
                disabled=(last_page >= total_pages)
            )
        with c2:
            reset = st.button("पुराना checkpoint हटाएँ और फिर से शुरू करें")

        if reset:
            con.close()
            for suffix in ("", "-wal", "-shm"):
                try:
                    os.remove(db_path + suffix)
                except OSError:
                    pass
            st.success("Checkpoint हट गया। अब page 1 से शुरू करें।")
            st.stop()

        if run:
            decoder = MangalDecoder(doc)
            try:
                if last_page == 0:
                    test = __import__("parser_core").self_test(doc, decoder, pages=20)
                    st.write(
                        f"Self-test: {test['parsed_blocks']}/{test['expected_blocks']} blocks"
                    )
                    if not test["ok"]:
                        st.error("Self-test fail. पूरी PDF process नहीं की गई।")
                        st.stop()

                progress = st.progress(last_page / max(total_pages, 1))
                status = st.empty()

                for page_index in range(last_page, total_pages):
                    page = doc.load_page(page_index)
                    recs, raw_n = parse_page(page, page_index + 1, decoder)

                    raw_blocks += raw_n
                    parsed_blocks += len(recs)

                    for r in recs:
                        save_record(con, r)

                    del recs, page

                    completed = page_index + 1
                    if completed % CHUNK_PAGES == 0 or completed == total_pages:
                        set_meta(con, "last_page", completed)
                        set_meta(con, "raw_blocks", raw_blocks)
                        set_meta(con, "parsed_blocks", parsed_blocks)
                        con.commit()
                        gc.collect()

                    progress.progress(completed / max(total_pages, 1))
                    status.write(
                        f"Page {completed:,}/{total_pages:,} | "
                        f"Blocks {parsed_blocks:,}/{raw_blocks:,} | "
                        f"Unique records {con.execute('SELECT COUNT(*) FROM records').fetchone()[0]:,}"
                    )

                st.success("PDF extraction पूरा हो गया। अब Excel बनाएँ।")
            finally:
                decoder.close()
                doc.close()

        last_page = int(get_meta(con, "last_page", "0"))
        raw_blocks = int(get_meta(con, "raw_blocks", "0"))
        parsed_blocks = int(get_meta(con, "parsed_blocks", "0"))
        unique_count = con.execute("SELECT COUNT(*) FROM records").fetchone()[0]

        st.metric("Unique Registries", f"{unique_count:,}")
        st.metric("Parsed / Found Blocks", f"{parsed_blocks:,} / {raw_blocks:,}")

        if last_page == total_pages and total_pages > 0:
            if parsed_blocks != raw_blocks:
                st.warning(
                    f"Block mismatch: {parsed_blocks:,} parsed vs {raw_blocks:,} found. "
                    "Excel बनेगी, लेकिन इसे पूरी तरह verified नहीं माना जाएगा।"
                )

            if st.button("📊 Excel बनाएँ", type="primary"):
                out_path = os.path.join(
                    tempfile.gettempdir(), f"registry_{digest}_output.xlsx"
                )
                con2 = db_connect(db_path)
                try:
                    with st.spinner("Excel disk पर तैयार हो रही है; preview memory में load नहीं होगा..."):
                        count, review_count = export_xlsx(
                            con2, out_path, total_pages, raw_blocks, parsed_blocks
                        )
                    st.success(
                        f"Excel तैयार: {count:,} unique records; "
                        f"{review_count:,} Needs Review records"
                    )
                    with open(out_path, "rb") as fh:
                        st.download_button(
                            "⬇️ Full Excel Download करें",
                            data=fh,
                            file_name=uploaded.name.rsplit(".", 1)[0] + "_registry.xlsx",
                            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                            use_container_width=True,
                        )
                finally:
                    con2.close()
    except Exception as exc:
        st.error(f"Processing error: {exc}")
        st.exception(exc)
    finally:
        try:
            if doc is not None:
                doc.close()
        except Exception:
            pass
        try:
            if os.path.exists(pdf_path):
                os.remove(pdf_path)
        except Exception:
            pass
        try:
            con.close()
        except Exception:
            pass
