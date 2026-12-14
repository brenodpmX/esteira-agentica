"""Session index - mapeia (plataforma, issue, coluna) -> session_id.

Persiste em .pipe/sessions.json um índice de ponteiros para as sessões do
kiro-cli. A esteira NÃO gerencia o ciclo de vida das sessões (não apaga, não
limpa): apenas guarda o id para retomar a conversa com `--resume-id` quando a
sessão ainda existir. Se o kiro-cli tiver descartado a sessão, a execução
seguinte cria uma nova e o índice é atualizado com o novo id.

Chave por (plataforma, issue, coluna) (E10 — Opção X, ampliada no #358): NÃO
depende do agente, então um override ou um reserva da MESMA plataforma retoma o
fio da etapa; um reserva de OUTRA plataforma começa sessão nova (a sessão de uma
plataforma não vale na outra). Não há memória cross-coluna (cada coluna é seu
próprio fio de raciocínio).

Chaves gravadas antes do #358 (`<issue>/<coluna>`, sem plataforma) eram todas do
kiro-cli, a única plataforma suportada até então: continuam valendo para ela e
são substituídas pela chave nova na primeira gravação.

Estrutura do arquivo:
{
  "<plataforma>/<issue>/<coluna>": {
    "session_id": "<uuid>",
    "updated_at": "<ISO 8601 UTC>"
  }
}
"""

import json
from datetime import datetime, timezone
from pathlib import Path

PIPE_DIR = Path(".pipe")
SESSIONS_FILE = PIPE_DIR / "sessions.json"

# Plataforma dona das chaves antigas, sem plataforma (anteriores ao #358).
LEGACY_PLATFORM = "kiro-cli"


class SessionIndex:
    """Índice persistente de sessões do kiro-cli (ponteiros por issue+coluna)."""

    def _read(self) -> dict:
        if not SESSIONS_FILE.exists():
            return {}
        try:
            return json.loads(SESSIONS_FILE.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return {}

    def _write(self, data: dict) -> None:
        PIPE_DIR.mkdir(parents=True, exist_ok=True)
        SESSIONS_FILE.write_text(
            json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8"
        )

    @staticmethod
    def _legacy_key(issue_id: str, col_id: str) -> str:
        return f"{issue_id}/{col_id}"

    @classmethod
    def _key(cls, issue_id: str, col_id: str, platform: str | None = None) -> str:
        legacy = cls._legacy_key(issue_id, col_id)
        return f"{platform}/{legacy}" if platform else legacy

    def get(self, issue_id: str, col_id: str, platform: str | None = None) -> str | None:
        """Retorna o session_id conhecido para (plataforma, issue, coluna) ou None."""
        data = self._read()
        entry = data.get(self._key(issue_id, col_id, platform))
        if entry is None and platform == LEGACY_PLATFORM:
            entry = data.get(self._legacy_key(issue_id, col_id))
        return entry.get("session_id") if entry else None

    def set(self, issue_id: str, col_id: str, session_id: str,
            platform: str | None = None) -> None:
        """Grava/atualiza o session_id para (plataforma, issue, coluna)."""
        if not session_id:
            return
        data = self._read()
        if platform == LEGACY_PLATFORM:
            data.pop(self._legacy_key(issue_id, col_id), None)
        data[self._key(issue_id, col_id, platform)] = {
            "session_id": session_id,
            "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        self._write(data)
