"""How a run compares proposed figures with stored ones, and how the WHO sitrep importer treats bad downloads and
reads issue 30 from its pinned archived copy."""
import hashlib
from pathlib import Path

import ingest.__main__ as cli
from ingest import store
from ingest.archive import Document
from ingest.numbers import quote_supports
from ingest.verify import quote_in_document
from ingest.sources import who_health
from ingest.sources.base import Proposal

# A stored press figure of 256 that a later correction, already merged, replaced with 257 (PR #31).
OLD_ID = "gaza-moh-gaza-killed-press-2025-12-02"
CORRECTION_ID = "gaza-moh-gaza-killed-press-2025-12-02-revision-2026-11-26"


def _obs(id, value, metric="m", **kw):
    return {"id": id, "metric": metric, "value": value, "document": {"url": "https://example.org/doc"}, **kw}


def test_stored_correction_is_the_one_in_the_data():
    by_id = {o["id"]: o for o in store.load_observations()}
    assert by_id[OLD_ID]["value"] == 256
    assert by_id[CORRECTION_ID]["value"] == 257
    assert by_id[CORRECTION_ID]["supersedes"] == OLD_ID


def test_figure_matching_the_correction_is_not_a_conflict():
    existing = store.load_observations()
    candidates, conflicts = cli._sort_proposed([_obs(OLD_ID, 257, "gaza.killed.press")], existing)
    assert candidates == [] and conflicts == []


def test_figure_differing_from_the_correction_is_a_conflict():
    existing = store.load_observations()
    for value in (256, 258):  # the superseded figure, and one that matches neither
        candidates, conflicts = cli._sort_proposed([_obs(OLD_ID, value, "gaza.killed.press")], existing)
        assert candidates == []
        [(stored, new, note)] = conflicts
        assert (stored["id"], stored["value"], new["value"]) == (CORRECTION_ID, 257, value)
        assert CORRECTION_ID in note


def _run(monkeypatch, tmp_path, value):
    proposed = _obs(OLD_ID, value, "gaza.killed.press")
    monkeypatch.setitem(cli.IMPORTERS, "fake", lambda entry, metrics, state: Proposal(observations=[proposed]))
    monkeypatch.setattr(cli, "REPORT", tmp_path / "report.md")
    monkeypatch.setattr(cli, "WATCH_STATE", tmp_path / "watch-state.json")
    assert cli._run_entries([{"id": "fake", "importer": "fake"}], dry_run=True) == 0
    return (tmp_path / "report.md").read_text()


def test_run_reports_only_real_conflicts(monkeypatch, tmp_path):
    report = _run(monkeypatch, tmp_path, 257)
    assert "Conflicts" not in report and "**0** new observation(s)" in report
    report = _run(monkeypatch, tmp_path, 256)
    assert "## Conflicts (not added)" in report
    assert f"- `{OLD_ID}`: stored 257 (corrected by `{CORRECTION_ID}`), new document says 256" in report
    assert not (tmp_path / "watch-state.json").exists()  # a dry run leaves the watch state alone


def test_chain_of_corrections_resolves_to_the_last():
    existing = [_obs("a", 1), _obs("b", 2, supersedes="a"), _obs("c", 3, supersedes="b")]
    assert cli._sort_proposed([_obs("a", 3)], existing) == ([], [])
    [(stored, _, note)] = cli._sort_proposed([_obs("a", 2)], existing)[1]
    assert stored["id"] == "c" and "`c`" in note
    # Unchanged behaviour without corrections: same value is nothing, a different one a conflict.
    assert cli._sort_proposed([_obs("c", 3)], existing) == ([], [])
    assert len(cli._sort_proposed([_obs("c", 4)], existing)[1]) == 1


def test_ambiguous_or_broken_corrections_are_always_conflicts():
    two = [_obs("a", 1), _obs("b", 2, supersedes="a"), _obs("c", 2, supersedes="a")]
    loop = [_obs("a", 1, supersedes="b"), _obs("b", 2, supersedes="a")]
    other_metric = [_obs("a", 1), _obs("b", 2, metric="other", supersedes="a")]
    for existing, value, why in ((two, 2, "more than one correction"), (loop, 2, "loop"), (other_metric, 2, "different metric")):
        candidates, conflicts = cli._sort_proposed([_obs("a", value)], existing)
        assert candidates == []
        [(stored, _, note)] = conflicts
        assert stored["id"] == "a" and why in note


def test_new_ids_and_repeats_within_one_run():
    first, again, differs = _obs("new", 5), _obs("new", 5), _obs("new", 6)
    candidates, conflicts = cli._sort_proposed([first, again, differs], [_obs("a", 1)])
    assert candidates == [first]
    assert [(s["value"], n["value"]) for s, n, _ in conflicts] == [(5, 6)]


# --- WHO situation reports ------------------------------------------------------------------------------------

SITREP_URL = "https://example.org/who-sitrep-66.pdf"
# The same wording as test_who_sitrep_layouts, laid out as lines of a PDF page.
SITREP_LINES = [
    "oPt Emergency Situation Update Issue 66 7 Oct 2023 - 31 Oct 2025",
    "Health Facility Functionality and Access 18/ 36 (50%) 10 Field hospitals partially functional (FHPF )",
    "Hospitals partially functional (HPF) 840 Health Attacks As of 31 Oct 2025 Source: SSA.",
    "169 Health facilities affected 991 People killed in attacks Including 34 Hospitals damaged",
]


def _pdf(lines: list[str]) -> bytes:
    """A minimal one-page PDF with the given lines of text, so the test needs no binary file or network."""
    esc = [l.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)") for l in lines]
    # Word spacing (Tw) keeps the gaps wide enough for pdfplumber to read them as spaces.
    stream = "BT /F1 8 Tf 3 Tw 12 TL 20 800 Td " + " ".join(f"({l}) Tj T*" for l in esc) + " ET"
    objects = [
        "<< /Type /Catalog /Pages 2 0 R >>",
        "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
        f"<< /Length {len(stream)} >>\nstream\n{stream}\nendstream",
        "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out, offsets = b"%PDF-1.4\n", []
    for i, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n{body}\nendobj\n".encode("latin-1")
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    out += "".join(f"{o:010d} 00000 n \n" for o in offsets).encode()
    out += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return out


def _serve(monkeypatch, content: bytes, content_type: str) -> Document:
    doc = Document(SITREP_URL, content, content_type, hashlib.sha256(content).hexdigest(), "2026-11-30T00:00:00+00:00")
    monkeypatch.setattr(who_health, "discover", lambda entry: [SITREP_URL])
    monkeypatch.setattr(who_health, "fetch", lambda url: doc)
    monkeypatch.setattr(who_health, "keep", lambda doc, text=None: doc)
    return doc


def test_who_sitrep_error_page_is_rejected_even_with_its_hash_stored(monkeypatch):
    doc = _serve(monkeypatch, b"<!doctype html><title>Page moved</title>", "text/html")
    monkeypatch.setattr(who_health, "pdf_text", lambda content: (_ for _ in ()).throw(AssertionError("HTML reached the PDF reader")))
    for state in ({}, {SITREP_URL: doc.sha256}, {SITREP_URL: "b" * 64}):
        before = dict(state)
        prop = who_health.run_sitreps({"id": "who-sitreps"}, [], state)
        assert prop.observations == []
        assert [r.reason for r in prop.rejected] == ["not a PDF"]
        assert prop.seen == {}  # never recorded, so the stored hash of the last real report is kept
        assert state == before


def test_who_sitrep_damaged_pdf_is_rejected_and_not_recorded(monkeypatch):
    _serve(monkeypatch, b"%PDF-1.4\nthis is not really a PDF", "application/pdf")
    prop = who_health.run_sitreps({"id": "who-sitreps"}, [], {})
    assert prop.observations == [] and prop.seen == {}
    assert [r.reason for r in prop.rejected] == ["could not read PDF"]


def test_who_sitrep_unparseable_document_is_not_recorded(monkeypatch):
    _serve(monkeypatch, _pdf(["oPt Emergency Situation Update Issue 66 7 Oct 2023 - 31 Oct 2025"]), "application/pdf")
    prop = who_health.run_sitreps({"id": "who-sitreps"}, [], {})
    assert prop.observations == [] and prop.seen == {}
    assert [r.reason for r in prop.rejected] == ["no figures found"]


def test_who_sitrep_pdf_is_read_once(monkeypatch):
    doc = _serve(monkeypatch, _pdf(SITREP_LINES), "application/pdf")
    prop = who_health.run_sitreps({"id": "who-sitreps"}, [], {})
    assert prop.rejected == []
    by = {o["metric"]: o for o in prop.observations}
    assert by["health.hospitals.partially_functional"]["value"] == 18
    assert by["health.hospitals.partially_functional"]["as_of"] == "2025-10-31"
    assert (by["health.attacks.total"]["value"], by["health.attacks.killed"]["value"], by["health.hospitals.damaged"]["value"]) == (840, 991, 34)
    assert all(o["document"]["sha256"] == doc.sha256 for o in prop.observations)
    assert prop.seen == {SITREP_URL: doc.sha256}
    # The next run finds the same file and skips it quietly.
    again = who_health.run_sitreps({"id": "who-sitreps"}, [], dict(prop.seen))
    assert again.observations == [] and again.rejected == []


# --- WHO situation report issue 30: pinned archived copy and its dashboard -------------------------------------

ISSUE_30_HEADER = "oPt Emergency Situation Update Issue 30 7 Oct 2023 - 8 May 2024"
# The page 1 dashboard as pdfplumber extracts it from the archived file: its columns interleaved line by line.
ISSUE_30_DASHBOARD = [
    "Hospitals PHCCs",
    "33% 0% 100% 0% 30%",
    "12 Hospitals 0 Hospitals 9 Field 0 Field Hospitals 27 Primary",
    "36partially 36 minimally 9 Hospitals 9 minimally 89*health care",
    "functioning functional fully functional facilities are",
    "functional functional",
]
ISSUE_30_TEXT = "\n".join([ISSUE_30_HEADER, *ISSUE_30_DASHBOARD])
ISSUE_30_QUOTE = "\n".join(ISSUE_30_DASHBOARD[2:5])
ISSUE_30_META = {"url": who_health.ISSUE_30_MIRROR, "publisher": who_health.PUBLISHER_ISSUE_30_COPY,
                 "retrieved_at": "2026-11-30T00:00:00+00:00", "sha256": who_health.ISSUE_30_SHA256}
OTHER_URL = "https://www.emro.who.int/images/stories/palestine/Sitrep_-_issue_33.pdf"


def test_issue_30_dashboard_reads_12_with_a_literal_quote():
    [o] = who_health.parse_sitrep(ISSUE_30_TEXT, ISSUE_30_META)
    assert (o["metric"], o["value"], o["as_of"], o["kind"], o["bound"], o["source"]) == (
        "health.hospitals.partially_functional", 12, "2024-05-08", "count", "exact", "who")
    assert o["id"] == "who-health-hospitals-partially-functional-2024-05-08"
    # The quote is a contiguous piece of the extracted text, line breaks included, not a sentence put together.
    assert o["quote"] == ISSUE_30_QUOTE and o["quote"] in ISSUE_30_TEXT
    assert quote_in_document(o["quote"], ISSUE_30_TEXT) and quote_supports(12, o["quote"])


def test_issue_30_dashboard_tolerates_trailing_spaces_only():
    text = "\n".join([ISSUE_30_HEADER, *(l + "  " for l in ISSUE_30_DASHBOARD)])
    [o] = who_health.parse_sitrep(text, ISSUE_30_META)
    assert o["value"] == 12 and o["quote"] in text


def _variant(i: int, line: str) -> str:
    lines = [ISSUE_30_HEADER, *ISSUE_30_DASHBOARD]
    lines[i] = line
    return "\n".join(lines)


SHIFTED = "0 Hospitals 12 Hospitals 9 Field 0 Field Hospitals 27 Primary"


def test_issue_30_dashboard_refuses_anything_but_the_known_report_and_layout():
    other_file = {**ISSUE_30_META, "sha256": "0" * 64}
    cases = {
        "another file": (ISSUE_30_TEXT, other_file),
        "another issue": (_variant(0, "oPt Emergency Situation Update Issue 31 7 Oct 2023 - 8 May 2024"), ISSUE_30_META),
        "another date": (_variant(0, "oPt Emergency Situation Update Issue 30 7 Oct 2023 - 9 May 2024"), ISSUE_30_META),
        "no header": ("\n".join(ISSUE_30_DASHBOARD), ISSUE_30_META),
        "percentage disagrees": (_variant(2, "30% 0% 100% 0% 30%"), ISSUE_30_META),
        "columns shifted": (_variant(3, SHIFTED), ISSUE_30_META),
        "not 'partially'": (_variant(4, "36minimally 36 partially 9 Hospitals 9 minimally 89*health care"), ISSUE_30_META),
        "out of another total": (_variant(4, "35partially 36 minimally 9 Hospitals 9 minimally 89*health care"), ISSUE_30_META),
        "lines joined": (ISSUE_30_TEXT.replace("Primary\n36partially", "Primary 36partially"), ISSUE_30_META),
        "dashboard twice": (ISSUE_30_TEXT + "\n" + "\n".join(ISSUE_30_DASHBOARD), ISSUE_30_META),
    }
    for why, (text, meta) in cases.items():
        assert who_health.parse_sitrep(text, meta) == [], why
    # Other issues keep their own patterns and never reach the issue 30 reader.
    by = {o["metric"]: o["value"] for o in who_health.parse_sitrep("\n".join(SITREP_LINES), ISSUE_30_META)}
    assert by["health.hospitals.partially_functional"] == 18


def _serve_issue_30(monkeypatch, served: dict, found: list[str]):
    """Discovery finds `found`; fetching a URL returns its bytes, raises its exception, or fails the test if unexpected."""
    fetched: list[str] = []
    kept: list[str] = []

    def fetch(url):
        fetched.append(url)
        if url not in served:
            raise AssertionError(f"fetched {url}")
        body = served[url]
        if isinstance(body, Exception):
            raise body
        return Document(url, body, "application/pdf", hashlib.sha256(body).hexdigest(), "2026-11-30T00:00:00+00:00")

    def keep(doc, text=None):
        kept.append(doc.url)
        return doc

    monkeypatch.setattr(who_health, "discover", lambda entry: list(found))
    monkeypatch.setattr(who_health, "fetch", fetch)
    monkeypatch.setattr(who_health, "keep", keep)
    return fetched, kept


def _refuse(what: str):
    def fail(*args, **kwargs):
        raise AssertionError(what)
    return fail


def test_issue_30_dead_addresses_are_read_from_the_pinned_archived_copy(monkeypatch):
    pdf = _pdf([ISSUE_30_HEADER, *ISSUE_30_DASHBOARD])
    monkeypatch.setattr(who_health, "ISSUE_30_SHA256", hashlib.sha256(pdf).hexdigest())  # the fixture stands in for the file
    fetched, kept = _serve_issue_30(
        monkeypatch,
        {who_health.ISSUE_30_MIRROR: pdf, OTHER_URL: b"<!doctype html><title>Page moved</title>"},
        [*who_health.ISSUE_30_ORIGINALS, OTHER_URL],
    )
    prop = who_health.run_sitreps({"id": "who-sitreps"}, [], {})
    # Both dead addresses become one fetch of the copy; neither is requested. Other addresses are untouched.
    assert fetched == [who_health.ISSUE_30_MIRROR, OTHER_URL]
    [o] = prop.observations
    assert (o["metric"], o["value"], o["as_of"], o["source"]) == ("health.hospitals.partially_functional", 12, "2024-05-08", "who")
    assert o["quote"] == ISSUE_30_QUOTE
    doc = o["document"]
    assert doc["url"] == who_health.ISSUE_30_MIRROR and "/96dc3e991ffb69c0d152c11fdc043881bf81ddb9/" in doc["url"]
    assert doc["publisher"] == who_health.PUBLISHER_ISSUE_30_COPY and "archived copy" in doc["publisher"]
    assert doc["archive"] == "archive/2026/10/a856d13dfea5c2d5.pdf" and doc["sha256"] == who_health.ISSUE_30_SHA256
    assert all(u in doc["note"] for u in who_health.ISSUE_30_ORIGINALS)
    assert kept == []  # already archived: no second copy
    # The bad source elsewhere is still reported, not hidden.
    assert [(r.url, r.reason) for r in prop.rejected] == [(OTHER_URL, "not a PDF")]
    assert prop.seen == {who_health.ISSUE_30_MIRROR: who_health.ISSUE_30_SHA256}
    again = who_health.run_sitreps({"id": "who-sitreps"}, [], dict(prop.seen))
    assert again.observations == [] and [r.url for r in again.rejected] == [OTHER_URL]


def test_the_real_pinned_checksum_is_the_archived_file():
    assert who_health.ISSUE_30_SHA256 == "a856d13dfea5c2d53d4b2cd49710d32a3776328edec06b27e5ceffa5738c48ca"
    assert who_health.ISSUE_30_ARCHIVE == f"archive/2026/10/{who_health.ISSUE_30_SHA256[:16]}.pdf"
    assert who_health.ISSUE_30_MIRROR.endswith("/" + who_health.ISSUE_30_ARCHIVE)
    stored = (Path(__file__).resolve().parents[2] / who_health.ISSUE_30_ARCHIVE).read_bytes()
    if stored.startswith(b"%PDF"):  # a checkout with Git LFS objects pulled
        assert hashlib.sha256(stored).hexdigest() == who_health.ISSUE_30_SHA256
    else:  # only the Git LFS pointer
        assert f"oid sha256:{who_health.ISSUE_30_SHA256}".encode() in stored


def test_issue_30_copy_with_another_checksum_is_refused(monkeypatch):
    pdf = _pdf([ISSUE_30_HEADER, *ISSUE_30_DASHBOARD])  # a readable issue 30, but not the pinned file
    _serve_issue_30(monkeypatch, {who_health.ISSUE_30_MIRROR: pdf}, [who_health.ISSUE_30_ORIGINALS[0]])
    monkeypatch.setattr(who_health, "pdf_text", _refuse("unverified copy was read"))
    for state in ({}, {who_health.ISSUE_30_MIRROR: hashlib.sha256(pdf).hexdigest()}):
        prop = who_health.run_sitreps({"id": "who-sitreps"}, [], state)
        assert prop.observations == [] and prop.seen == {}
        [r] = prop.rejected
        assert (r.url, r.reason) == (who_health.ISSUE_30_MIRROR, "archived copy does not match its checksum")
        assert who_health.ISSUE_30_SHA256 in r.detail


def test_issue_30_copy_unavailable_fails_closed(monkeypatch):
    fetched, _ = _serve_issue_30(monkeypatch, {who_health.ISSUE_30_MIRROR: RuntimeError("404 Not Found")},
                                 [who_health.ISSUE_30_ORIGINALS[1]])
    prop = who_health.run_sitreps({"id": "who-sitreps"}, [], {})
    assert fetched == [who_health.ISSUE_30_MIRROR]  # no quiet retry of the dead originals
    assert prop.observations == [] and prop.seen == {}
    assert [(r.reason, r.detail) for r in prop.rejected] == [("could not download", "404 Not Found")]
    # An HTML page in place of the copy is refused before the checksum or the PDF reader.
    _serve_issue_30(monkeypatch, {who_health.ISSUE_30_MIRROR: b"<html>rate limited</html>"}, [who_health.ISSUE_30_MIRROR])
    assert [r.reason for r in who_health.run_sitreps({"id": "who-sitreps"}, [], {}).rejected] == ["not a PDF"]


def test_issue_30_unexpected_failures_stay_visible(monkeypatch):
    pdf = _pdf([ISSUE_30_HEADER, *ISSUE_30_DASHBOARD])
    monkeypatch.setattr(who_health, "ISSUE_30_SHA256", hashlib.sha256(pdf).hexdigest())
    _serve_issue_30(monkeypatch, {who_health.ISSUE_30_MIRROR: pdf}, [who_health.ISSUE_30_ORIGINALS[0]])
    # The reader breaks: reported, and not recorded as seen so the next run tries again.
    monkeypatch.setattr(who_health, "pdf_text", _refuse("bad xref"))
    prop = who_health.run_sitreps({"id": "who-sitreps"}, [], {})
    assert [(r.reason, r.detail) for r in prop.rejected] == [("could not read PDF", "bad xref")] and prop.seen == {}
    # The layout no longer matches: reported as "no figures found", never guessed.
    monkeypatch.setattr(who_health, "pdf_text", lambda content: _variant(3, SHIFTED))
    prop = who_health.run_sitreps({"id": "who-sitreps"}, [], {})
    assert prop.observations == [] and [r.reason for r in prop.rejected] == ["no figures found"]
