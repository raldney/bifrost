from bifrost import log


def test_register_writes_to_stderr_and_file(monkeypatch, capsys, tmp_path):
    file_path = tmp_path / "x" / "servidor.log"
    monkeypatch.delenv("BIFROST_QUIET")
    monkeypatch.setenv("BIFROST_LOG_FILE", str(file_path))
    log.log("olá", who="mcp[g1]")
    assert "mcp[g1]: olá" in capsys.readouterr().err
    assert "mcp[g1]: olá" in file_path.read_text()


def test_silence_disables(monkeypatch, capsys):
    log.log("não aparece")
    assert capsys.readouterr().err == ""
