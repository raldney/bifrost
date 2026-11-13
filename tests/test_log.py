from bifrost import log


def test_registrar_escreve_no_stderr_e_no_arquivo(monkeypatch, capsys, tmp_path):
    file_path = tmp_path / "x" / "servidor.log"
    monkeypatch.delenv("BIFROST_SILENCIO")
    monkeypatch.setenv("BIFROST_LOG_ARQUIVO", str(file_path))
    log.log("olá", who="mcp[g1]")
    assert "mcp[g1]: olá" in capsys.readouterr().err
    assert "mcp[g1]: olá" in file_path.read_text()


def test_silencio_desliga(monkeypatch, capsys):
    log.log("não aparece")
    assert capsys.readouterr().err == ""
