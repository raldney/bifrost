from bifrost import log


def test_registrar_escreve_no_stderr_e_no_arquivo(monkeypatch, capsys, tmp_path):
    arq = tmp_path / "x" / "servidor.log"
    monkeypatch.delenv("BIFROST_SILENCIO")
    monkeypatch.setenv("BIFROST_LOG_ARQUIVO", str(arq))
    log.registrar("olá", quem="mcp[g1]")
    assert "mcp[g1]: olá" in capsys.readouterr().err
    assert "mcp[g1]: olá" in arq.read_text()


def test_silencio_desliga(monkeypatch, capsys):
    log.registrar("não aparece")
    assert capsys.readouterr().err == ""
