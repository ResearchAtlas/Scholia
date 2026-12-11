import hashlib
import json
import math
import queue
import sys
from http.server import BaseHTTPRequestHandler

import pytest

from backend import self_test as st
from network_guard import mock_http_server


def test_sqlite_and_index_checks_pass_from_source():
    assert st.check_sqlite()["sqlite"]
    assert st.check_index()["sqlite_vec"] == st.SQLITE_VEC_VERSION


def test_the_identity_check_reads_a_version_only_in_the_log_in_place_from_source(tmp_path, monkeypatch):
    import tempfile
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))  # not the system's own temporary folder
    assert st.check_identity_in_place() == {"answer": "newer"}
    assert list(tmp_path.iterdir()) == []


def test_the_identity_check_fails_when_the_check_s_own_files_cannot_read_the_log(tmp_path, monkeypatch):
    import tempfile

    import apsw

    from backend.db import database
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    opening = database._ReadOnlyFile.__init__

    def without_the_log(self, name, flags):
        if flags[0] & apsw.SQLITE_OPEN_WAL:
            raise apsw.CantOpenError("as a build whose file objects fail would")
        opening(self, name, flags)

    monkeypatch.setattr(database._ReadOnlyFile, "__init__", without_the_log)
    with pytest.raises(RuntimeError, match=r"answered \('unchecked'.*not newer"):
        st.check_identity_in_place()


def test_the_identity_check_fails_when_the_check_reads_a_copy_and_not_through_its_own_files(tmp_path, monkeypatch):
    import shutil
    import tempfile
    from pathlib import Path

    from backend import data_folder
    from backend.db import database
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))

    def copying(path, latest=len(database.MIGRATIONS)):  # the check as it was: a copy of the database and its log
        with tempfile.TemporaryDirectory() as folder:
            for name in (path.name, f"{path.name}-wal"):
                shutil.copyfile(path.with_name(name), Path(folder) / name)
            database._check_identity((Path(folder) / path.name).as_uri() + "?mode=ro", latest)

    monkeypatch.setattr(data_folder, "check_identity", copying)
    with pytest.raises(RuntimeError, match="did not read the database and its log through its own read-only files"):
        st.check_identity_in_place()


def test_the_identity_check_fails_when_the_check_changes_only_a_modification_time(tmp_path, monkeypatch):
    import os
    import tempfile

    from backend import data_folder
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    real = data_folder.check_identity

    def touching(path, *args):
        try:
            return real(path, *args)
        finally:
            os.utime(path, ns=(0, 0))  # no byte, name or mode changed

    monkeypatch.setattr(data_folder, "check_identity", touching)
    with pytest.raises(RuntimeError, match="changed the folder it read"):
        st.check_identity_in_place()


def test_the_identity_check_leaves_no_descriptor_when_a_file_cannot_be_measured_after_it_is_opened(tmp_path,
                                                                                                   monkeypatch):
    import errno
    import fcntl
    import os
    import tempfile
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    real, real_close, measured = os.fstat, os.close, set()

    def measuring(fd):  # a database's or a log's descriptor the check opened (non-blocking) fails its second measure
        named = fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(1024)).split(b"\0")[0]
        if fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_NONBLOCK and named.endswith((b".sqlite3", b"-wal")):
            if fd in measured:
                raise OSError(errno.ENOMEM, "Cannot allocate memory")
            measured.add(fd)
        return real(fd)

    def closing(fd):  # a number closed and opened again is another descriptor
        measured.discard(fd)
        return real_close(fd)

    descriptors = sorted(os.listdir("/dev/fd"))
    monkeypatch.setattr(os, "fstat", measuring)
    monkeypatch.setattr(os, "close", closing)
    with pytest.raises(RuntimeError):
        st.check_identity_in_place()
    monkeypatch.undo()
    assert sorted(os.listdir("/dev/fd")) == descriptors


def test_the_backend_check_runs_a_turn_from_source():
    assert st.check_backend() == {"turn": "succeeded"}


def test_the_interface_check_serves_the_page_and_what_it_names(tmp_path):
    (tmp_path / "assets").mkdir()
    (tmp_path / "assets/app.js").write_text("console.log(1)")
    (tmp_path / "assets/app.css").write_text("body{}")
    page = '<script src="/assets/app.js"></script><link href="/assets/app.css"><div id="root"></div>'
    (tmp_path / "index.html").write_text(page)
    assert st.check_interface(tmp_path) == {"assets": 2}
    (tmp_path / "assets/app.css").unlink()
    with pytest.raises(RuntimeError, match="app.css is not served"):
        st.check_interface(tmp_path)
    with pytest.raises(RuntimeError, match="page is not served"):
        st.check_interface(tmp_path / "missing")


def test_the_interface_check_serves_every_script_the_page_s_scripts_import(tmp_path):
    (tmp_path / "assets").mkdir()
    (tmp_path / "assets/app.js").write_text('import{a}from"./shared.js";const p=()=>import("./Settings-x1.js");')
    (tmp_path / "assets/shared.js").write_text("export const a=1;")
    (tmp_path / "assets/Settings-x1.js").write_text('import{a}from"./app.js";import"./textarea-x2.js";')
    (tmp_path / "assets/textarea-x2.js").write_text("export const t=1;")
    (tmp_path / "assets/app.css").write_text("body{}")
    page = '<script type="module" src="/assets/app.js"></script><link href="/assets/app.css"><div id="root"></div>'
    (tmp_path / "index.html").write_text(page)
    assert st.check_interface(tmp_path) == {"assets": 5}
    (tmp_path / "assets/textarea-x2.js").unlink()  # a part's chunk left out of the bundle
    with pytest.raises(RuntimeError, match="textarea-x2.js is not served"):
        st.check_interface(tmp_path)


def test_the_materials_check_reads_a_pdf_and_latex_and_renders_a_page_each_in_its_child():
    from backend import extraction, reading
    found = st.check_materials()
    assert (found["pdf"], found["latex"]) == (extraction.extractor_of(extraction.PDF)[1], "latex-3+pylatexenc-2.11")
    assert extraction.extractor_of(extraction.PDF)[1].startswith("pdf-4+pypdfium2-5.14.0")
    assert 0 < found["child_ready_seconds"] < 10 and 0 < found["child_peak_mib"] < reading.READING_CEILING >> 20
    assert not reading.LIVE


def test_the_reading_ceiling_check_stops_a_child_past_its_ceiling():
    from backend import reading
    assert st.check_reading_ceiling() == {"reason": "memory_limit"}
    assert not reading.LIVE


def test_the_references_check_reads_ris_and_bibtex_in_the_child():
    from backend import reading
    assert st.check_references() == {"formats": ["ris", "bibtex"]}  # S1-14
    assert not reading.LIVE


def test_the_encrypted_zip_check_writes_and_reads_back_an_aes_zip():
    assert st.check_encrypted_zip() == {"aes": True}


def test_the_encrypted_zip_check_fails_on_a_zip_that_is_not_encrypted(monkeypatch):
    from backend import backups
    real = backups._write_zip
    monkeypatch.setattr(backups, "_write_zip", lambda *args, **options: real(*args[:3], None, **options))
    with pytest.raises(RuntimeError, match="not AES-encrypted"):
        st.check_encrypted_zip()


def test_sqlite_checks_refuse_a_version_before_secure_delete(monkeypatch):
    monkeypatch.setattr(st, "MIN_SQLITE", (99, 0, 0))
    with pytest.raises(RuntimeError, match="older than 3.42"):
        st.check_sqlite()
    with pytest.raises(RuntimeError, match="older than 3.42"):
        st.check_index()


@pytest.mark.skipif(sys.platform != "darwin", reason="Vision is macOS only")
def test_ocr_reads_the_english_and_chinese_lines_of_a_scanned_page_through_the_apps_reading():
    found = st.check_ocr()
    assert found["lines"] == st.OCR_LINES and found["engine"] == "vision-3"
    assert found["child_peak_mib"] > 0  # read in its child, Vision there


def test_helper_flags():
    assert st.helper_command("/app/llama-server", "/models/m.gguf") == [
        "/app/llama-server", "-m", "/models/m.gguf", "--offline", "--host", "127.0.0.1",
        "--port", "0", "--no-webui", "--embedding", "--pooling", "last",
        "-c", "4096", "-ub", "2048", "-np", "2", "--cache-ram", "0",
    ]


def _lines(*items):
    q = queue.Queue()
    for item in items:
        q.put(item)
    return q


def test_port_comes_from_the_listening_line():
    log = []
    lines = _lines("load_model: loading\n", "srv  main: listening on http://127.0.0.1:50123\n")
    assert st.wait_for_port(lines, log, st.time.monotonic() + 1) == 50123
    assert len(log) == 2


def test_helper_that_exits_or_stays_silent_is_not_ready():
    with pytest.raises(RuntimeError, match="exited before it was ready"):
        st.wait_for_port(_lines("error: bad model\n", None), [], st.time.monotonic() + 1)
    with pytest.raises(RuntimeError, match="not ready within"):
        st.wait_for_port(_lines("loading\n"), [], st.time.monotonic() + 0.1)


def _helper_stub(key, vector=(0.5,) * 4):
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if key and self.headers.get("Authorization") != f"Bearer {key}":
                self.send_response(401)
                self.end_headers()
                return
            data = json.dumps({"data": [{"embedding": list(vector), "input": body["input"]}]}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    return Handler


def test_embedding_request_sends_the_key_and_requests_without_it_are_refused():
    with mock_http_server(_helper_stub("k1")) as url:
        port = int(url.rsplit(":", 1)[1])
        assert st.embed(port, "k1", "text") == [0.5] * 4
        assert st.refused_without_key(port)
    with mock_http_server(_helper_stub(None)) as url:  # a helper that ignores the key
        assert not st.refused_without_key(int(url.rsplit(":", 1)[1]))


def test_model_must_match_its_pin(tmp_path, monkeypatch):
    model = tmp_path / "m.gguf"
    model.write_bytes(b"weights")
    pin = {"size": 7, "sha256": hashlib.sha256(b"weights").hexdigest()}
    monkeypatch.setattr(st, "EMBEDDING_MODEL", pin)
    st.verify_model(model)
    model.write_bytes(b"Weights")
    with pytest.raises(RuntimeError, match="SHA-256"):
        st.verify_model(model)
    model.write_bytes(b"weights!")
    with pytest.raises(RuntimeError, match="8 bytes, expected 7"):
        st.verify_model(model)


def test_every_check_runs_and_any_failure_fails_the_self_test(monkeypatch, tmp_path, capsys):
    calls = []

    def passing(name):
        return lambda *args: calls.append(name) or {}

    def failing(*args):
        calls.append("embedding")
        raise RuntimeError("no helper")

    for name in ("check_sqlite", "check_index", "check_backend", "check_interface", "check_encrypted_zip",
                 "check_materials", "check_reading_ceiling", "check_ocr", "check_references", "check_skills",
                 "check_identity_in_place"):
        monkeypatch.setattr(st, name, passing(name))
    monkeypatch.setattr(st, "check_embedding", failing)
    argv = ["--self-test", "--model", str(tmp_path / "m.gguf")]
    assert st.main(argv) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["ok"] is False
    assert result["checks"]["embedding"] == {"ok": False, "error": "RuntimeError: no helper"}
    assert result["checks"]["ocr"] == {"ok": True}
    assert result["checks"]["identity_in_place"] == {"ok": True}
    assert len(calls) == 12
    monkeypatch.setattr(st, "check_embedding", passing("embedding"))
    assert st.main(argv) == 0


def test_self_test_mode_is_required():
    with pytest.raises(SystemExit):
        st.main(["--model", "m.gguf"])


UNIT = [1 / math.sqrt(st.DIMENSIONS)] * st.DIMENSIONS


@pytest.mark.parametrize(
    "vector, error",
    [
        ([0.0] * st.DIMENSIONS, "norm is 0.0000"),  # a model that did not run
        ([0.5] * st.DIMENSIONS, "norm is 16.0000"),  # not normalized
        (UNIT[:-1], "1023 values"),
        ([float("nan")] + UNIT[1:], "finite"),
    ],
)
def test_helper_embeddings_must_be_unit_vectors(vector, error):
    with mock_http_server(_helper_stub("k1", vector)) as url:
        returned = st.embed(int(url.rsplit(":", 1)[1]), "k1", "text")
    with pytest.raises(RuntimeError, match=error):
        st.verify_embedding(returned)


def test_a_unit_embedding_passes():
    with mock_http_server(_helper_stub("k1", UNIT)) as url:
        returned = st.embed(int(url.rsplit(":", 1)[1]), "k1", "text")
    assert st.verify_embedding(returned) == pytest.approx(1.0)


def test_the_skills_check_finds_the_bundled_skills_whole(monkeypatch, tmp_path):
    from backend import skills
    assert st.check_skills() == {"skills": ["help", "literature-review"]}
    monkeypatch.setattr(skills, "ROOT", tmp_path)  # a build without them
    with pytest.raises(RuntimeError, match="did not load"):
        st.check_skills()
