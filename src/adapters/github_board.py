"""GitHub Board Adapter - implementa BoardPort para GitHub Projects V2."""

import json
import os
import subprocess
import time
import re
import urllib.request
from datetime import datetime, timedelta
from urllib.parse import urlparse

from src.core import telemetry
from src.core.board import BoardPort, Issue, PenaltyException
from src.core.log import log


# Sentinela para diferenciar "não informado" (buscar do board) de None
# (valor conhecido = sem parent). Usado nos setters que aceitam estado conhecido.
_UNSET = object()

_ATTACHMENT_URL = re.compile(
    r"^https://(?:github\.com/user-attachments/(?:assets|files)/"
    r"|(?:private-)?user-images\.githubusercontent\.com/"
    r"|github\.com/[^/\s]+/[^/\s]+/(?:files|assets)/)",
    re.IGNORECASE,
)
_ATTACHMENT_AUTH_HOSTS = {"github.com"}
_ATTACHMENT_TIMEOUT = 60


class _StripAuthOnRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None and urlparse(newurl).hostname not in _ATTACHMENT_AUTH_HOSTS:
            new.remove_header("Authorization")
        return new


class GitHubBoardAdapter(BoardPort):
    """Adapter para GitHub Projects V2."""

    # Penalty
    _in_penalty: bool = False
    _penalty_ttl: datetime = None
    _penalty_value: int = 1
    _penalty_cooldown: datetime = None

    # Throttle
    _throttle_value: int = 1
    _throttle_cooldown: datetime = None
    _throttle_file: str = ".pipe/throttle"

    # Último rate limit visto nos headers, por recurso (core, graphql...)
    _rate_limit: dict = None

    # Offline (sem conexão) - backoff de reconexão
    _offline_value: int = 1
    _offline_max: int = 300

    # Config
    _repo: str = None

    # Cache de metadados por board_id (preenchido em sync_boards):
    # {board_id: {project_id, status_field_id, options: {col: option_id}}}
    _projects: dict = None

    def _board_meta(self, board_id: str) -> dict:
        """Retorna metadados cacheados do board ou levanta erro se ausente."""
        meta = (self._projects or {}).get(board_id)
        if not meta:
            raise Exception(
                f"Board '{board_id}' não resolvido - execute sync_boards antes"
            )
        return meta

    def _penalty_check(self):
        if self._in_penalty:
            if self._penalty_ttl and self._penalty_ttl > datetime.now():
                remaining = max(1, int((self._penalty_ttl - datetime.now()).total_seconds()))
                raise PenaltyException(remaining)
            else:
                self._in_penalty = False
                log.info("GitHub", "Penalty desativado")
                self._emit_penalty("inativo")
                self._penalty_cooldown = datetime.now() + timedelta(hours=1)

        if self._penalty_cooldown is None:
            self._penalty_cooldown = datetime.now() + timedelta(hours=1)

        if self._penalty_cooldown < datetime.now():
            if self._penalty_value > 1:
                self._penalty_value //= 2
            self._penalty_cooldown = datetime.now() + timedelta(hours=1)

    def _penalty_hit(self) -> PenaltyException:
        self._penalty_ttl = datetime.now() + timedelta(hours=self._penalty_value)
        self._penalty_value *= 2
        self._in_penalty = True
        back_at = self._penalty_ttl.strftime('%H:%M:%S')
        log.warning("GitHub", f"Penalty ativado por {self._penalty_value // 2}h - retorna às {back_at}")
        self._emit_penalty("ativo", horas=self._penalty_value // 2,
                           retorno_em=self._penalty_ttl.astimezone().isoformat())
        remaining = int((self._penalty_ttl - datetime.now()).total_seconds())
        return PenaltyException(remaining)

    def _throttle(self):
        if self._throttle_cooldown is None:
            self._throttle_cooldown = datetime.now() + timedelta(hours=1)

        if self._throttle_cooldown < datetime.now():
            previous = self._throttle_value
            if self._throttle_value > 1:
                self._throttle_value //= 2
                self._save_throttle()
                log.info("GitHub", f"Throttle reduzido para {self._throttle_value}s (cooldown)")
            elif self._throttle_value == 1:
                self._throttle_value = 0
                self._save_throttle()
                log.info("GitHub", f"Throttle reduzido para {self._throttle_value}s (cooldown)")
            if previous != self._throttle_value:
                self._emit_throttle(previous, "cooldown")
            self._throttle_cooldown = datetime.now() + timedelta(hours=1)

        time.sleep(self._throttle_value)

    def _throttle_hit(self):
        if self._throttle_value >= 64:
            raise self._penalty_hit()

        previous = self._throttle_value
        if self._throttle_value == 0:
            self._throttle_value = 1
        else:
            self._throttle_value = min(self._throttle_value * 2, 64)
        self._throttle_cooldown = datetime.now() + timedelta(hours=1)
        self._save_throttle()
        log.info("GitHub", f"Throttle aumentado para {self._throttle_value}s")
        if previous != self._throttle_value:
            self._emit_throttle(previous, "aumento")

    def _emit_throttle(self, previous: int, motivo: str) -> None:
        telemetry.emit(telemetry.EV_BOARD_THROTTLE, {
            "esteira.board.plataforma": "github",
            "esteira.board.throttle.valor_anterior_s": previous,
            "esteira.board.throttle.valor_novo_s": self._throttle_value,
            "esteira.board.throttle.motivo": motivo,
        })

    def _emit_penalty(self, estado: str, horas: int | None = None,
                      retorno_em: str | None = None) -> None:
        telemetry.emit(telemetry.EV_BOARD_PENALTY, {
            "esteira.board.plataforma": "github",
            "esteira.board.penalty.estado": estado,
            "esteira.board.penalty.horas": horas,
            "esteira.board.penalty.retorno_em": retorno_em,
        })

    def rate_state(self) -> dict:
        active = bool(self._in_penalty and self._penalty_ttl
                      and self._penalty_ttl > datetime.now())
        return {
            "throttle_s": self._throttle_value,
            "penalty_h": (self._penalty_value // 2) if active else 0,
            "rate_limit": {k: dict(v) for k, v in (self._rate_limit or {}).items()},
        }

    def _save_throttle(self):
        """Persiste throttle_value em arquivo para sobreviver a reinícios."""
        from pathlib import Path
        f = Path(self._throttle_file)
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(str(self._throttle_value), encoding="utf-8")

    def _load_throttle(self):
        """Carrega throttle_value persistido (se existir)."""
        from pathlib import Path
        f = Path(self._throttle_file)
        if f.exists():
            try:
                val = int(f.read_text(encoding="utf-8").strip())
                if val > self._throttle_value:
                    self._throttle_value = val
                    log.info("GitHub", f"Throttle restaurado: {val}s")
            except (ValueError, OSError):
                pass

    @property
    def _tp(self) -> str:
        """Prefixo de throttle para logs: '[Xs] ' se > 0, '' se zero."""
        return f"[{self._throttle_value}s] " if self._throttle_value > 0 else ""

    def _extract_retry_after(self, text: str) -> int | None:
        """Extrai retry-after de headers ou mensagem de erro."""
        m = re.search(r'retry.?after[:\s]+(\d+)', text, re.IGNORECASE)
        if m:
            return int(m.group(1))
        return None

    def _graphql_rate_limited(self, output: str) -> bool:
        """Detecta rate limit REAL numa resposta GraphQL (HTTP 200 + errors).

        O GitHub sinaliza rate limit no GraphQL com HTTP 200 e um array
        ``errors`` contendo ``type == "RATE_LIMITED"``. Inspecionamos APENAS
        essa seção estruturada — nunca o conteúdo de issues (title/body), que
        pode conter a expressão "rate limit" e causar falso-positivo.
        """
        if not output:
            return False
        try:
            data = json.loads(output)
        except (ValueError, TypeError):
            return False
        if not isinstance(data, dict):
            return False
        errors = data.get("errors")
        if not isinstance(errors, list):
            return False
        for err in errors:
            if not isinstance(err, dict):
                continue
            etype = str(err.get("type", "")).upper()
            if etype in ("RATE_LIMITED", "FORBIDDEN"):
                return True
            # Mensagem do próprio erro da API (não do conteúdo da issue).
            msg = str(err.get("message", "")).lower()
            if "rate limit" in msg or "was submitted too quickly" in msg:
                return True
        return False

    def _get_rate_limit_info(self) -> dict:
        """Consulta status do rate limit via GET /rate_limit.

        Retorna dict com limit, remaining, reset (epoch), used, resource.
        Prioriza o recurso que está esgotado (remaining == 0).
        Não conta contra o primary rate limit.

        NOTA: chamada de dentro de _handle_rate_limit (que roda dentro de
        _gh/_gql). NÃO pode ser roteada por _gh (recursão infinita). Respeita
        o throttle chamando self._throttle() diretamente.
        """
        try:
            self._throttle()
            result = subprocess.run(
                ["gh", "api", "rate_limit"],
                capture_output=True, text=True
            )
            if result.returncode != 0:
                return {}
            body = json.loads(result.stdout)
            resources = body.get("resources", {})

            # Encontrar o recurso esgotado (remaining == 0)
            exhausted = None
            for key in ("core", "graphql", "search", "code_search"):
                r = resources.get(key, {})
                if r.get("remaining", 1) == 0:
                    exhausted = dict(r)
                    exhausted["resource"] = key
                    break

            if exhausted:
                return {
                    "limit": exhausted.get("limit", 0),
                    "remaining": 0,
                    "used": exhausted.get("used", 0),
                    "reset": exhausted.get("reset", 0),
                    "resource": exhausted["resource"],
                }
            return {}
        except Exception:
            return {}

    def _handle_rate_limit(self, output: str, error: str, headers: dict = None) -> bool:
        """Detecta e trata rate limit a partir da saída do gh.

        IMPORTANTE: a detecção usa SOMENTE sinais de transporte — status HTTP
        (403/429), stderr do gh e a seção estruturada ``errors`` de uma resposta
        GraphQL. O corpo da resposta (``output``) NUNCA é escaneado em busca da
        expressão "rate limit", pois o título/body de uma issue pode conter esse
        texto e provocar falso-positivo em toda listagem (o que dispararia
        throttle/penalty indevidos).

        Retorna True se era rate limit (já aguardou; caller deve repetir a
        chamada), False caso contrário.
        """
        headers = headers or {}
        status = headers.get("__status__")
        err_lc = (error or "").lower()

        # Sinais de rate limit (apenas transporte / erro estruturado):
        #  - HTTP 403 ou 429 na linha de status da resposta
        #  - stderr do gh menciona rate limit (mensagem da própria CLI/API)
        #  - resposta GraphQL com errors[].type == RATE_LIMITED/FORBIDDEN
        status_signal = status in (403, 429)
        stderr_signal = "rate limit" in err_lc
        graphql_signal = self._graphql_rate_limited(output)

        if not (status_signal or stderr_signal or graphql_signal):
            return False

        # retry-after: só de stderr e headers (nunca do corpo da resposta).
        retry_after = self._extract_retry_after(error or "")
        if not retry_after and headers.get("retry-after"):
            try:
                retry_after = int(headers["retry-after"])
            except ValueError:
                pass

        # Classificação secondary vs primary — só depois de confirmado o limite:
        #  - remaining > 0 (ainda há cota) => secondary/abuse
        #  - retry-after presente => secondary
        #  - menção explícita a "secondary rate limit" no stderr => secondary
        h_remaining = headers.get("x-ratelimit-remaining")
        remaining_int = None
        if h_remaining is not None:
            try:
                remaining_int = int(h_remaining)
            except ValueError:
                remaining_int = None

        is_secondary = (
            "secondary rate limit" in err_lc
            or retry_after is not None
            or (remaining_int is not None and remaining_int > 0)
        )

        if is_secondary:
            # Usar o maior entre retry-after e throttle*4 (backoff exponencial)
            min_wait = self._throttle_value * 4
            wait = max(retry_after or 0, min_wait, 60)
            back_at = (datetime.now() + timedelta(seconds=wait)).strftime("%H:%M:%S")
            log.warning("GitHub",
                        f"Secondary rate limit (pontos restantes: {h_remaining or '?'}, "
                        f"throttle: {self._throttle_value}s) "
                        f"- aguardando {wait}s (retorna às {back_at})",
                        wait_seconds=wait, retry_after=retry_after,
                        remaining=h_remaining, throttle=self._throttle_value,
                        status=status)
            self._throttle_hit()
            time.sleep(wait)
            return True

        # Primary rate limit - usar headers da resposta (remaining == 0)
        h_reset = headers.get("x-ratelimit-reset")
        h_limit = headers.get("x-ratelimit-limit")
        h_used = headers.get("x-ratelimit-used")
        h_resource = headers.get("x-ratelimit-resource", "core")

        if h_reset:
            reset_epoch = int(h_reset)
            wait = max(1, reset_epoch - int(time.time()) + 5)
            back_at = datetime.fromtimestamp(reset_epoch).strftime("%H:%M:%S")
            log.warning("GitHub",
                        f"Primary rate limit ({h_resource}) - "
                        f"{h_used or '?'}/{h_limit or '?'} usado, "
                        f"0 restante, "
                        f"reset às {back_at} (aguardando {wait}s)",
                        resource=h_resource, limit=h_limit,
                        remaining=0, used=h_used,
                        reset=reset_epoch, wait_seconds=wait)
            time.sleep(wait)
            return True

        # Fallback: consultar /rate_limit endpoint
        info = self._get_rate_limit_info()
        if info:
            reset_epoch = info.get("reset", 0)
            wait = max(1, reset_epoch - int(time.time()) + 5)
            back_at = datetime.fromtimestamp(reset_epoch).strftime("%H:%M:%S")
            log.warning("GitHub",
                        f"Primary rate limit ({info['resource']}) - "
                        f"{info['used']}/{info['limit']} usado, "
                        f"0 restante, "
                        f"reset às {back_at} (aguardando {wait}s)",
                        resource=info["resource"], limit=info["limit"],
                        remaining=0, used=info["used"],
                        reset=reset_epoch, wait_seconds=wait)
            time.sleep(wait)
            return True

        # Fallback final
        wait = 60
        back_at = (datetime.now() + timedelta(seconds=wait)).strftime("%H:%M:%S")
        log.warning("GitHub",
                    f"Rate limit (sem detalhes) - aguardando {wait}s "
                    f"(retorna às {back_at})",
                    wait_seconds=wait, stdout=output[:300], stderr=error[:300])
        time.sleep(60)
        return True

    def _handle_offline(self, output: str, error: str) -> bool:
        """Detecta falta de conexão a partir da saída do gh.

        Erro transitório: aguarda um backoff crescente (até _offline_max) e
        sinaliza retry. Não derruba a esteira. Retorna True se era offline.
        """
        combined = f"{output} {error}".lower()
        offline_signs = (
            "error connecting to",
            "could not resolve host",
            "no such host",
            "network is unreachable",
            "connection refused",
            "connection reset",
            "timeout",
            "timed out",
            "temporary failure in name resolution",
            "dial tcp",
        )
        if not any(sign in combined for sign in offline_signs):
            return False

        wait = self._offline_value
        back_at = (datetime.now() + timedelta(seconds=wait)).strftime("%H:%M:%S")
        log.warning("GitHub", f"Sem conexão - nova tentativa às {back_at}",
                    wait_seconds=wait, attempt=self._offline_value, error=error[:200])
        time.sleep(wait)
        self._offline_value = min(self._offline_value * 2, self._offline_max)
        return True

    def _gh(self, *args, stdin: str = None) -> str:
        """Executa comando gh com tratamento de rate limit e falta de conexão.

        Se stdin for fornecido, envia os dados via stdin do processo (útil para --input -).
        Para chamadas 'gh api', injeta -i para capturar headers de rate limit.
        """
        # Detectar se é uma chamada gh api (para injetar -i e parsear headers)
        is_api = len(args) > 0 and args[0] == "api"
        # Não injetar -i se já tem -i ou --include
        has_include = "-i" in args or "--include" in args
        if is_api and not has_include:
            # Inserir -i após 'api'
            args = (args[0], "-i", *args[1:])

        attempt = 0
        while True:
            attempt += 1
            if attempt > 1:
                log.info("GitHub", f"{self._tp}Tentando novamente (tentativa {attempt})",
                         attempt=attempt, command=args[0] if args else "")
            self._throttle()
            result = subprocess.run(["gh", *args], capture_output=True, text=True,
                                    input=stdin)
            raw_output = result.stdout.strip()
            error = result.stderr.strip()

            # Separar headers do body quando -i foi injetado
            output = raw_output
            if is_api and not has_include:
                output, headers = self._split_response(raw_output)
                self._log_rate_limit_headers(headers)
            else:
                headers = {}

            if self._handle_rate_limit(output, error, headers):
                continue

            if result.returncode != 0 and self._handle_offline(output, error):
                continue

            if result.returncode != 0:
                raise Exception(error or output or f"gh retornou código {result.returncode}")

            self._offline_value = 1
            return output

    def _split_response(self, raw: str) -> tuple[str, dict]:
        """Separa headers HTTP do body na resposta com -i.

        Retorna (body, headers_dict).
        """
        # gh api -i retorna: HTTP/1.1 200 OK\r\n<headers>\r\n\r\n<body>
        # ou com \n\n como separador
        separators = ["\r\n\r\n", "\n\n"]
        for sep in separators:
            if sep in raw:
                header_block, body = raw.split(sep, 1)
                headers = self._parse_headers(header_block)
                return body.strip(), headers
        return raw, {}

    def _parse_headers(self, header_block: str) -> dict:
        """Parse dos headers HTTP em um dict (chaves lowercase).

        A linha de status ("HTTP/2 403 Forbidden") é guardada sob a chave
        sintética "__status__" (int) para permitir detecção de rate limit sem
        inspecionar o corpo da resposta.
        """
        headers = {}
        for line in header_block.splitlines():
            stripped = line.strip()
            # Linha de status HTTP: "HTTP/1.1 403 Forbidden" / "HTTP/2 200"
            if stripped.upper().startswith("HTTP/"):
                parts = stripped.split()
                if len(parts) >= 2 and parts[1].isdigit():
                    headers["__status__"] = int(parts[1])
                continue
            if ":" in line:
                key, value = line.split(":", 1)
                headers[key.strip().lower()] = value.strip()
        return headers

    def _log_rate_limit_headers(self, headers: dict) -> None:
        """Loga informações de rate limit extraídas dos headers da resposta."""
        remaining = headers.get("x-ratelimit-remaining")
        limit = headers.get("x-ratelimit-limit")
        reset = headers.get("x-ratelimit-reset")
        used = headers.get("x-ratelimit-used")
        resource = headers.get("x-ratelimit-resource", "core")

        if remaining is None:
            return

        remaining_int = int(remaining)
        limit_int = int(limit) if limit else 0
        rate = dict(self._rate_limit or {})
        rate[resource] = {
            "remaining": remaining_int, "limit": limit_int,
            "reset": int(reset) if reset and str(reset).isdigit() else None,
        }
        self._rate_limit = rate
        reset_str = ""
        if reset:
            try:
                reset_str = datetime.fromtimestamp(int(reset)).strftime("%H:%M:%S")
            except (ValueError, OSError):
                reset_str = reset

        # Logar sempre como debug (nível INFO só quando está baixo)
        if remaining_int <= 100:
            log.warning("GitHub",
                        f"Rate limit baixo: {remaining}/{limit} restante "
                        f"({resource}), reset às {reset_str}",
                        remaining=remaining_int, limit=limit_int,
                        used=used, resource=resource, reset=reset_str)
        elif remaining_int <= 500:
            log.info("GitHub",
                     f"Rate limit: {remaining}/{limit} restante "
                     f"({resource}), reset às {reset_str}",
                     remaining=remaining_int, limit=limit_int,
                     used=used, resource=resource, reset=reset_str)

    def _gql(self, query: str, **variables) -> dict:
        """Executa query GraphQL com tratamento de rate limit e falta de conexão."""
        attempt = 0
        while True:
            attempt += 1
            if attempt > 1:
                log.info("GitHub", f"{self._tp}Tentando novamente (tentativa {attempt})",
                         attempt=attempt, query=query[:80])
            self._throttle()
            args = ["gh", "api", "-i", "graphql", "-f", f"query={query}"]
            for k, v in variables.items():
                args += self._field_arg(k, v)

            result = subprocess.run(args, capture_output=True, text=True)
            raw_output = result.stdout.strip()
            error = result.stderr.strip()

            # Separar headers do body
            output, headers = self._split_response(raw_output)
            self._log_rate_limit_headers(headers)

            if self._handle_rate_limit(output, error, headers):
                continue

            if result.returncode != 0 and self._handle_offline(output, error):
                continue

            if not output:
                raise Exception(error or "Resposta vazia do GraphQL")

            data = json.loads(output)
            if "errors" in data and "data" not in data:
                raise Exception(str(data["errors"]))

            self._offline_value = 1
            return data.get("data", {})

    def _resolve_owner(self, owner: str) -> tuple[str, str]:
        log.info("GitHub", f"{self._tp}{owner} - Resolvendo owner",
                 operation="resolve_owner", owner=owner)
        data = self._gql(
            "query($login:String!){organization(login:$login){id} user(login:$login){id}}",
            login=owner,
        )
        if data.get("organization") and data["organization"].get("id"):
            return data["organization"]["id"], "organization"
        return data["user"]["id"], "user"

    def _list_projects(self, owner: str, owner_type: str) -> list[dict]:
        log.info("GitHub", f"{self._tp}{owner} - Listando projects",
                 operation="list_projects", owner=owner, owner_type=owner_type)
        entity = "organization" if owner_type == "organization" else "user"
        query = f"query($login:String!){{{entity}(login:$login){{projectsV2(first:50){{nodes{{id number title}}}}}}}}"
        data = self._gql(query, login=owner)
        return data[entity]["projectsV2"]["nodes"]

    def _create_project(self, owner_id: str, title: str) -> dict:
        log.info("GitHub", f"{self._tp}{title} - Criando project",
                 operation="create_project", owner_id=owner_id, title=title)
        data = self._gql(
            "mutation($ownerId:ID!,$title:String!){createProjectV2(input:{ownerId:$ownerId,title:$title}){projectV2{id number title}}}",
            ownerId=owner_id,
            title=title,
        )
        return data["createProjectV2"]["projectV2"]

    def _get_status_field(self, project_id: str, board_name: str = "") -> dict | None:
        log.trace("GitHub", f"{self._tp}'{board_name}' - Buscando campo Status",
                 operation="get_status_field", project_id=project_id)
        data = self._gql(
            "query($id:ID!){node(id:$id){...on ProjectV2{fields(first:20){nodes{...on ProjectV2SingleSelectField{id name options{id name}}}}}}}",
            id=project_id,
        )
        for field in data["node"]["fields"]["nodes"]:
            if field.get("name") == "Status":
                return field
        return None

    def _create_status_field(self, project_id: str, columns: list[str], board_name: str = "") -> None:
        log.info("GitHub", f"{self._tp}'{board_name}' - Criando campo Status: {columns}",
                 operation="create_status_field", project_id=project_id, columns=columns)
        opts = "[" + ",".join(f'{{name:"{col}",color:GRAY,description:""}}' for col in columns) + "]"
        self._gql(
            f'mutation($pid:ID!){{createProjectV2Field(input:{{projectId:$pid,dataType:SINGLE_SELECT,name:"Status",singleSelectOptions:{opts}}}){{projectV2Field{{...on ProjectV2SingleSelectField{{id}}}}}}}}',
            pid=project_id,
        )

    def _update_status_options(self, field_id: str, columns: list[str], existing: dict[str, str], board_name: str = "") -> None:
        created = [c for c in columns if c not in existing]
        updated = [c for c in columns if c in existing]
        log.info("GitHub", f"{self._tp}'{board_name}' - Atualizando opções do Status"
                 + (f" | criadas: {created}" if created else "")
                 + (f" | atualizadas: {updated}" if updated else ""),
                 operation="update_status_options", field_id=field_id, columns=columns)
        parts = []
        for col in columns:
            if col in existing:
                parts.append(f'{{id:"{existing[col]}",name:"{col}",color:GRAY,description:""}}')
            else:
                parts.append(f'{{name:"{col}",color:GRAY,description:""}}')
        opts = "[" + ",".join(parts) + "]"
        self._gql(
            f'mutation($fid:ID!){{updateProjectV2Field(input:{{fieldId:$fid,singleSelectOptions:{opts}}}){{projectV2Field{{...on ProjectV2SingleSelectField{{id}}}}}}}}',
            fid=field_id,
        )

    def connect(self, config: dict) -> None:
        repos = config.get("git", {}).get("repo", {})
        self._repo = list(repos.values())[0] if repos else None
        if self._repo and self._repo.startswith("git@github.com:"):
            self._repo = self._repo.replace("git@github.com:", "").replace(".git", "")
        self._load_throttle()
        log.info("GitHub", f"Repositório: {self._repo} (throttle: {self._throttle_value}s)")

    def check_access(self, config: dict) -> None:
        """Valida acesso e permissão de escrita no repositório ANTES de rodar.

        Usa chamadas diretas ao ``gh`` (sem passar por ``_gh``) para não acionar
        o tratamento de rate limit/penalty durante a verificação de startup —
        um 403 aqui significa "sem permissão", não "rate limit".

        Levanta ``BoardAccessError`` quando:
          - não há repositório configurado;
          - o token não está autenticado;
          - o repositório não existe ou é inacessível pelo token;
          - o token não tem permissão de escrita (push/maintain/admin).
        """
        from src.core.board import BoardAccessError

        if not self._repo:
            raise BoardAccessError("Repositório não configurado em git.repo")

        # 1. Usuário autenticado
        who = subprocess.run(
            ["gh", "api", "user", "--jq", ".login"],
            capture_output=True, text=True,
        )
        if who.returncode != 0:
            raise BoardAccessError(
                "Token do gh não autenticado ou inválido: "
                + (who.stderr.strip() or "falha ao consultar /user")
            )
        login = who.stdout.strip()

        # 2. Acesso e permissões no repositório
        result = subprocess.run(
            ["gh", "api", f"repos/{self._repo}"],
            capture_output=True, text=True,
        )
        if result.returncode != 0:
            err = result.stderr.strip() or result.stdout.strip()
            raise BoardAccessError(
                f"Sem acesso ao repositório '{self._repo}' como '{login}': {err}"
            )

        try:
            data = json.loads(result.stdout)
        except (ValueError, TypeError):
            raise BoardAccessError(
                f"Resposta inválida ao consultar repositório '{self._repo}'"
            )

        perms = data.get("permissions") or {}
        can_write = bool(
            perms.get("admin") or perms.get("maintain") or perms.get("push")
        )
        if not can_write:
            level = next(
                (name for name, key in (
                    ("admin", "admin"), ("maintain", "maintain"),
                    ("push", "push"), ("triage", "triage"), ("pull", "pull"),
                ) if perms.get(key)),
                "nenhuma",
            )
            raise BoardAccessError(
                f"Token '{login}' não tem permissão de escrita em "
                f"'{self._repo}' (nível atual: {level}). "
                f"É necessário push, maintain ou admin."
            )

        log.info("GitHub", f"Permissões OK: '{login}' com escrita em '{self._repo}'")

    def sync_boards(self, boards: list[dict]) -> None:
        self._penalty_check()

        if not self._repo:
            log.warning("GitHub", "Repositório não configurado")
            return

        if self._projects is None:
            self._projects = {}

        owner = self._repo.split("/")[0]
        owner_id, owner_type = self._resolve_owner(owner)
        projects = self._list_projects(owner, owner_type)
        projects_by_title = {p["title"]: p for p in projects}

        for board in boards:
            board_id = board["id"]
            board_name = board["name"]
            columns = board["columns"]

            project = projects_by_title.get(board_name)
            if not project:
                log.info("GitHub", f"Criando board '{board_name}'")
                project = self._create_project(owner_id, board_name)
                projects_by_title[board_name] = project

            status_field = self._get_status_field(project["id"], board_name)
            if not status_field:
                log.info("GitHub", f"Criando campo Status para '{board_name}': {columns}")
                self._create_status_field(project["id"], columns, board_name)
                status_field = self._get_status_field(project["id"], board_name)
            else:
                existing = {o["name"]: o["id"] for o in status_field.get("options", [])}
                current_order = [o["name"] for o in status_field.get("options", [])]
                if current_order != columns:
                    log.info("GitHub", f"Atualizando colunas de '{board_name}': {columns}")
                    self._update_status_options(status_field["id"], columns, existing, board_name)
                    status_field = self._get_status_field(project["id"], board_name)

            # Cacheia metadados para list_issues/move_issue
            self._projects[board_id] = {
                "project_id": project["id"],
                "status_field_id": status_field["id"] if status_field else None,
                "options": {
                    o["name"]: o["id"]
                    for o in (status_field.get("options", []) if status_field else [])
                },
            }

        log.info("GitHub", "Boards sincronizados")

    # ── Operações estruturais de retirada segura de coluna (#305) ─────────────

    def prepare_structure(self, boards: list[dict]) -> None:
        """Preparação NÃO destrutiva da estrutura remota.

        Cria boards/campo Status/colunas ausentes preservando TODAS as opções
        remotas existentes (inclusive opções em vias de retirada que não estão
        na config desejada). NUNCA remove uma opção — essa é a diferença para
        `sync_boards`: a contração (remoção de opção) é responsabilidade
        exclusiva do núcleo de decisão via `contract_column`, após drenar e
        confirmar a origem vazia.

        A lista efetiva publicada passa a ser: colunas desejadas na ordem da
        config (ids preservados, ausentes criadas) seguida das opções remotas
        retiradas ainda retidas. A ordem remota é sempre realinhada à config.
        """
        self._penalty_check()

        if not self._repo:
            log.warning("GitHub", "Repositório não configurado")
            return

        if self._projects is None:
            self._projects = {}

        owner = self._repo.split("/")[0]
        owner_id, owner_type = self._resolve_owner(owner)
        projects = self._list_projects(owner, owner_type)
        projects_by_title = {p["title"]: p for p in projects}

        for board in boards:
            board_id = board["id"]
            board_name = board["name"]
            columns = board["columns"]

            project = projects_by_title.get(board_name)
            if not project:
                log.info("GitHub", f"Criando board '{board_name}'")
                project = self._create_project(owner_id, board_name)
                projects_by_title[board_name] = project

            status_field = self._get_status_field(project["id"], board_name)
            if not status_field:
                log.info("GitHub", f"Criando campo Status para '{board_name}': {columns}")
                self._create_status_field(project["id"], columns, board_name)
                status_field = self._get_status_field(project["id"], board_name)
            else:
                existing = {o["name"]: o["id"] for o in status_field.get("options", [])}
                current_order = [o["name"] for o in status_field.get("options", [])]
                missing = [c for c in columns if c not in existing]
                retained = [c for c in current_order if c not in columns]
                effective = list(columns) + retained
                if effective != current_order:
                    log.info("GitHub",
                             f"Preparando colunas de '{board_name}' | criadas: {missing} "
                             f"| retidas: {retained} | ordem: {effective}")
                    self._update_status_options(
                        status_field["id"], effective, existing, board_name)
                    status_field = self._get_status_field(project["id"], board_name)

            self._projects[board_id] = {
                "project_id": project["id"],
                "status_field_id": status_field["id"] if status_field else None,
                "options": {
                    o["name"]: o["id"]
                    for o in (status_field.get("options", []) if status_field else [])
                },
            }

        log.info("GitHub", "Estrutura de boards preparada (não destrutiva)")

    def contract_column(self, board_id: str, final_columns: list[str]) -> None:
        """Contrai o Status do board para `final_columns`, removendo as demais.

        Substitui exatamente a lista de opções do Status pela lista informada,
        preservando os identificadores das opções que permanecem. É a ÚNICA
        operação que remove opção; o núcleo de decisão só a aciona após confirmar
        a origem vazia por leitura imediatamente anterior.

        Verificação remota logo após contrair (RNF-11): relê o campo Status e
        atualiza o cache de opções; registra um aviso se a estrutura publicada
        divergir do esperado (janela residual contra escritor externo).
        """
        self._penalty_check()
        meta = self._board_meta(board_id)
        project_id = meta["project_id"]
        status_field = self._get_status_field(project_id)
        if not status_field:
            log.warning("GitHub", f"[{board_id}] campo Status ausente — contração ignorada")
            return
        existing = {o["name"]: o["id"] for o in status_field.get("options", [])}
        log.info("GitHub", f"[{board_id}] Contraindo Status para {final_columns}",
                 operation="contract_column", board_id=board_id, columns=final_columns)
        self._update_status_options(status_field["id"], final_columns, existing, board_id)

        # Verificação remota pós-contração.
        status_field = self._get_status_field(project_id)
        published = [o["name"] for o in (status_field.get("options", []) if status_field else [])]
        if published != final_columns:
            log.warning("GitHub",
                        f"[{board_id}] pós-contração: estrutura publicada {published} "
                        f"difere do esperado {final_columns}",
                        operation="contract_column", board_id=board_id)
        self._projects[board_id] = {
            "project_id": project_id,
            "status_field_id": status_field["id"] if status_field else None,
            "options": {
                o["name"]: o["id"]
                for o in (status_field.get("options", []) if status_field else [])
            },
        }

    def remote_columns(self, board_id: str) -> list[str]:
        """Nomes das opções de Status publicadas no board remoto (ordenadas)."""
        self._penalty_check()
        meta = self._board_meta(board_id)
        status_field = self._get_status_field(meta["project_id"])
        if not status_field:
            return []
        return [o["name"] for o in status_field.get("options", [])]

    def is_attachment(self, url: str) -> bool:
        return bool(_ATTACHMENT_URL.match(url or ""))

    def _attachment_token(self) -> str | None:
        token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
        if token:
            return token
        result = subprocess.run(["gh", "auth", "token"], capture_output=True, text=True)
        if result.returncode != 0:
            return None
        return result.stdout.strip() or None

    def _open_attachment(self, url: str, method: str):
        headers = {"User-Agent": "esteira-agentica"}
        if urlparse(url).hostname in _ATTACHMENT_AUTH_HOSTS:
            token = self._attachment_token()
            if token:
                headers["Authorization"] = f"token {token}"
        request = urllib.request.Request(url, method=method, headers=headers)
        opener = urllib.request.build_opener(_StripAuthOnRedirect)
        return opener.open(request, timeout=_ATTACHMENT_TIMEOUT)

    def attachment_metadata(self, url: str) -> dict:
        try:
            with self._open_attachment(url, "HEAD") as response:
                length = response.headers.get("Content-Length")
                return {
                    "size": int(length) if length and length.isdigit() else None,
                    "content_type": response.headers.get("Content-Type"),
                }
        except Exception as exc:
            log.trace("GitHub", f"{self._tp}HEAD de anexo falhou: {exc}", url=url)
            return {}

    def download_attachment(self, url: str) -> bytes:
        with self._open_attachment(url, "GET") as response:
            return response.read()

    def list_issues(self, board_id: str) -> list[Issue]:
        self._penalty_check()
        meta = self._board_meta(board_id)
        project_id = meta["project_id"]

        log.trace("GitHub", f"{self._tp}{board_id} - Listando issues",
                 operation="list_issues", board_id=board_id, project_id=project_id)

        query = """query($pid:ID!,$cursor:String){
          node(id:$pid){...on ProjectV2{
            items(first:5,after:$cursor){
              pageInfo{hasNextPage endCursor}
              nodes{
                id
                isArchived
                fieldValues(first:10){nodes{...on ProjectV2ItemFieldSingleSelectValue{field{...on ProjectV2SingleSelectField{name}} name}}}
                content{...on Issue{number title body updatedAt state labels(first:20){nodes{name}} parent{number} subIssues(first:50){totalCount nodes{number}} blockedBy(first:50){totalCount nodes{number}} blocking(first:50){totalCount nodes{number}}}}
              }
            }
          }}
        }"""

        issues: list[Issue] = []
        cursor = ""
        page_num = 0
        while True:
            page_num += 1
            if page_num > 1:
                log.trace("GitHub", f"{self._tp}{board_id} - Página {page_num}",
                         operation="list_issues_page", board_id=board_id, page=page_num)
            data = self._gql(query, pid=project_id, cursor=cursor) if cursor \
                else self._gql(query, pid=project_id)

            node = data.get("node") or {}
            page = node.get("items", {})
            for item in page.get("nodes", []):
                if item.get("isArchived"):
                    continue
                content = item.get("content")
                if not content or not content.get("number"):
                    continue

                column = ""
                for fv in item.get("fieldValues", {}).get("nodes", []):
                    if (fv.get("field") or {}).get("name") == "Status":
                        column = fv.get("name", "")
                        break

                labels = [
                    l["name"]
                    for l in (content.get("labels", {}) or {}).get("nodes", [])
                ]

                parent_node = content.get("parent") or {}
                parent = str(parent_node["number"]) if parent_node.get("number") else None

                def _rel_numbers(field: str) -> list[str]:
                    conn = content.get(field) or {}
                    nums = [str(n["number"]) for n in (conn.get("nodes") or [])
                            if n.get("number")]
                    total = conn.get("totalCount")
                    if total is not None and total > len(nums):
                        log.warning("GitHub",
                                    f"{self._tp}#{content['number']} - {field} truncado "
                                    f"({len(nums)}/{total}); mudança além da página pode "
                                    f"não ser detectada",
                                    operation="list_issues", board_id=board_id,
                                    issue_id=str(content["number"]), field=field)
                    return nums

                issues.append(Issue(
                    id=str(content["number"]),
                    title=content.get("title", ""),
                    body=content.get("body", ""),
                    column=column,
                    labels=labels,
                    updated_at=content.get("updatedAt", ""),
                    state=(content.get("state") or "").lower(),
                    parent=parent,
                    children=_rel_numbers("subIssues"),
                    blocked_by=_rel_numbers("blockedBy"),
                    blocks=_rel_numbers("blocking"),
                ))

            page_info = page.get("pageInfo", {})
            if not page_info.get("hasNextPage"):
                break
            cursor = page_info["endCursor"]

        return issues

    def get_issue(self, board_id: str, issue_id: str) -> Issue:
        self._penalty_check()
        log.info("GitHub", f"{self._tp}#{issue_id} - Buscando issue",
                 operation="get_issue", board_id=board_id, issue_id=issue_id)
        data = self._gql(
            "query($owner:String!,$repo:String!,$number:Int!){repository(owner:$owner,name:$repo){issue(number:$number){"
            "number title body state updatedAt "
            "labels(first:50){nodes{name}} "
            "parent{number} "
            "subIssues(first:50){nodes{number}} "
            "projectItems(first:10){nodes{isArchived project{id} "
            "fieldValues(first:10){nodes{...on ProjectV2ItemFieldSingleSelectValue{field{...on ProjectV2SingleSelectField{name}} name}}}}}"
            "}}}",
            owner=self._repo.split("/")[0],
            repo=self._repo.split("/")[1],
            number=int(issue_id),
        )
        issue = data["repository"]["issue"]
        if issue is None:
            # Node nulo => issue inexistente no repositório (deletada de fato).
            # Sinaliza ausência REAL ao chamador (confirmação de delete-down),
            # distinguindo-a de um fetch de board incompleto.
            log.info("GitHub", f"{self._tp}#{issue_id} - inexistente no repo (deletada)",
                     operation="get_issue", board_id=board_id, issue_id=issue_id)
            return None
        labels = [l["name"] for l in (issue.get("labels", {}) or {}).get("nodes", [])]
        parent_node = issue.get("parent") or {}
        parent = str(parent_node["number"]) if parent_node.get("number") else None
        children = [
            str(n["number"])
            for n in (issue.get("subIssues", {}) or {}).get("nodes", [])
            if n.get("number")
        ]

        # Coluna (Status) e arquivamento a partir do item do project deste board.
        column = ""
        archived = False
        target_pid = (self._projects or {}).get(board_id, {}).get("project_id")
        for pi in (issue.get("projectItems", {}) or {}).get("nodes", []):
            pid = (pi.get("project") or {}).get("id")
            if target_pid and pid != target_pid:
                continue
            archived = bool(pi.get("isArchived"))
            for fv in (pi.get("fieldValues", {}) or {}).get("nodes", []):
                if (fv.get("field") or {}).get("name") == "Status":
                    column = fv.get("name", "")
                    break
            break

        blocked_by, blocks = self._get_dependencies(issue_id)

        return Issue(
            id=str(issue["number"]),
            title=issue.get("title", ""),
            body=issue.get("body", ""),
            column=column,
            labels=labels,
            updated_at=issue.get("updatedAt", ""),
            parent=parent,
            children=children,
            blocked_by=blocked_by,
            blocks=blocks,
            state=(issue.get("state") or "").lower(),
            archived=archived,
        )

    def create_issue(self, board_id: str, title: str, body: str, column: str) -> Issue:
        self._penalty_check()
        log.info("GitHub", f"{self._tp}{board_id} - Criando issue '{title}'",
                 operation="create_issue", board_id=board_id, title=title)
        # 'gh issue create' NÃO suporta --json; ele imprime a URL da issue
        # criada no stdout (ex.: https://github.com/owner/repo/issues/42).
        result = self._gh("issue", "create", "--repo", self._repo,
                          "--title", title, "--body", body)
        issue_url = result.strip().splitlines()[-1].strip() if result.strip() else ""
        issue_id = issue_url.rstrip("/").split("/")[-1]
        if not issue_id.isdigit():
            raise Exception(
                f"Não foi possível extrair o número da issue da saída de 'gh issue create': {result!r}"
            )
        # Buscar node_id e updatedAt em uma única query GraphQL.
        info = self._gql(
            "query($owner:String!,$repo:String!,$number:Int!){repository(owner:$owner,name:$repo){issue(number:$number){id updatedAt}}}",
            owner=self._repo.split("/")[0],
            repo=self._repo.split("/")[1],
            number=int(issue_id),
        )
        issue_node = (info.get("repository") or {}).get("issue") or {}
        node_id = issue_node.get("id")
        updated_at = issue_node.get("updatedAt", "")
        # Adicionar ao project e mover para coluna
        meta = self._board_meta(board_id)
        # Adicionar issue ao project
        add_data = self._gql(
            "mutation($pid:ID!,$contentId:ID!){addProjectV2ItemById(input:{projectId:$pid,contentId:$contentId}){item{id}}}",
            pid=meta["project_id"],
            contentId=node_id,
        )
        item_id = add_data["addProjectV2ItemById"]["item"]["id"]
        # Mover para coluna correta
        option_id = meta["options"].get(column)
        if not option_id:
            # Fallback: coluna inexistente nas opções do project. Sem isso a issue
            # nasceria sem `Status` e viraria candidata ao guard do create-down.
            all_options = list(meta["options"].keys())
            fallback_col = all_options[0] if all_options else None
            if fallback_col:
                log.warning("GitHub", f"Coluna '{column}' não encontrada no board "
                            f"'{board_id}' — usando '{fallback_col}' como fallback",
                            operation="create_issue", board_id=board_id,
                            column=column, fallback=fallback_col)
                option_id = meta["options"].get(fallback_col)
                column = fallback_col
            else:
                log.warning("GitHub", f"Coluna '{column}' não encontrada e sem fallback "
                            f"disponível no board '{board_id}'",
                            operation="create_issue", board_id=board_id, column=column)
        if option_id:
            self._gql(
                "mutation($pid:ID!,$itemId:ID!,$fieldId:ID!,$optionId:String!){updateProjectV2ItemFieldValue(input:{projectId:$pid,itemId:$itemId,fieldId:$fieldId,value:{singleSelectOptionId:$optionId}}){projectV2Item{id}}}",
                pid=meta["project_id"], itemId=item_id,
                fieldId=meta["status_field_id"], optionId=option_id,
            )
        return Issue(
            id=issue_id, title=title, body=body, column=column,
            updated_at=updated_at,
        )

    def _get_issue_node_id(self, issue_id: str) -> str:
        data = self._gql(
            "query($owner:String!,$repo:String!,$number:Int!){repository(owner:$owner,name:$repo){issue(number:$number){id}}}",
            owner=self._repo.split("/")[0],
            repo=self._repo.split("/")[1],
            number=int(issue_id),
        )
        return data["repository"]["issue"]["id"]

    def move_issue(self, board_id: str, issue_id: str, column: str, from_column: str = None) -> None:
        self._penalty_check()
        meta = self._board_meta(board_id)
        option_id = meta["options"].get(column)
        if not option_id:
            log.warning("GitHub", f"Coluna '{column}' não encontrada no board '{board_id}'")
            return
        move_label = f"{from_column} -> {column}" if from_column else f"-> {column}"
        log.info("GitHub", f"{self._tp}#{issue_id} {move_label}",
                 operation="move_issue", board_id=board_id, issue_id=issue_id, column=column)
        item_id = self._find_item_id(board_id, issue_id)
        if not item_id:
            log.warning("GitHub", f"Issue #{issue_id} não encontrada no project")
            return
        self._gql(
            "mutation($pid:ID!,$itemId:ID!,$fieldId:ID!,$optionId:String!){updateProjectV2ItemFieldValue(input:{projectId:$pid,itemId:$itemId,fieldId:$fieldId,value:{singleSelectOptionId:$optionId}}){projectV2Item{id}}}",
            pid=meta["project_id"], itemId=item_id,
            fieldId=meta["status_field_id"], optionId=option_id,
        )

    def _find_item_id(self, board_id: str, issue_id: str) -> str | None:
        """Busca o item_id do project para uma issue pelo number."""
        meta = self._board_meta(board_id)
        data = self._gql(
            "query($pid:ID!){node(id:$pid){...on ProjectV2{items(first:100){nodes{id content{...on Issue{number}}}}}}}",
            pid=meta["project_id"],
        )
        for item in data.get("node", {}).get("items", {}).get("nodes", []):
            content = item.get("content") or {}
            if str(content.get("number")) == str(issue_id):
                return item["id"]
        return None

    # ── Validação de pertinência (isolamento de IDs entre boards) ────────────
    #
    # Correção 5 — Incidente Issue Fantasma:
    #   O espaço de números de issues no GitHub é compartilhado entre todos os
    #   boards do repositório. Uma operação destrutiva num board "story" poderia
    #   fechar/alterar issues do board "epic" que coincidissem numericamente.
    #
    #   Antes de qualquer operação destrutiva (close_issue, update_issue) esta
    #   validação é executada: consulta-se via GraphQL os projectItems da issue
    #   e verifica-se se o project_id do board alvo está entre eles.
    #
    #   Impacto em rate limit: +1 chamada GraphQL por operação destrutiva.
    #   Em cenários de board ativo com 10 closes/minuto, isso representa ~10
    #   chamadas GraphQL adicionais por minuto — dentro da quota padrão de
    #   5000 pontos/hora do GitHub GraphQL.

    _BELONGS_QUERY = """
query($owner:String!,$repo:String!,$number:Int!){
  repository(owner:$owner,name:$repo){
    issue(number:$number){
      projectItems(first:10){
        nodes{
          project{ id }
        }
      }
    }
  }
}"""

    def _belongs_to_board(self, board_id: str, issue_id: str) -> bool:
        """Verifica se a issue de number `issue_id` pertence ao projeto associado a `board_id`.

        Consulta os projectItems da issue via GraphQL e compara o project.id
        retornado com o project_id do board alvo (meta["project_id"]).

        Retorna True se o board alvo está entre os projetos da issue.
        Retorna False se a issue não pertence a nenhum projeto ou não pertence
        ao board alvo.
        """
        meta = self._board_meta(board_id)
        project_id = meta["project_id"]
        owner, repo = self._repo.split("/")

        data = self._gql(
            self._BELONGS_QUERY,
            owner=owner,
            repo=repo,
            number=int(issue_id),
        )

        nodes = (
            (data.get("repository") or {})
            .get("issue", {})
            .get("projectItems", {})
            .get("nodes", [])
        )

        return any(
            (node.get("project") or {}).get("id") == project_id
            for node in nodes
        )

    def _assert_belongs_to_board(self, board_id: str, issue_id: str) -> bool:
        """Valida pertinência e loga warning se não pertencer.

        Retorna True se a operação deve prosseguir, False se deve ser abortada.
        """
        if not self._belongs_to_board(board_id, issue_id):
            log.warning(
                "GitHub",
                f"[{board_id}] #{issue_id} não pertence a este board — operação abortada",
                operation="pertinencia_check",
                board_id=board_id,
                issue_id=issue_id,
            )
            return False
        return True

    def update_issue(self, board_id: str, issue_id: str, title: str = None, body: str = None) -> None:
        self._penalty_check()
        # Valida pertinência antes de qualquer escrita — impede atualização
        # de issues de outro board que coincidam numericamente (Correção 5).
        if not self._assert_belongs_to_board(board_id, issue_id):
            return
        log.trace("GitHub", f"{self._tp}#{issue_id} - Atualizando issue",
                 operation="update_issue", board_id=board_id, issue_id=issue_id)
        args = ["issue", "edit", issue_id, "--repo", self._repo]
        if title:
            args += ["--title", title]
        if body:
            args += ["--body", body]
        self._gh(*args)

    def add_comment(self, board_id: str, issue_id: str, comment: str) -> None:
        self._penalty_check()
        log.trace("GitHub", f"{self._tp}#{issue_id} - Adicionando comentário",
                 operation="add_comment", board_id=board_id, issue_id=issue_id)
        self._gh("issue", "comment", issue_id, "--repo", self._repo, "--body", comment)

    def list_comments(self, board_id: str, issue_id: str) -> list[dict]:
        self._penalty_check()
        log.trace("GitHub", f"{self._tp}#{issue_id} - Listando comentários",
                 operation="list_comments", board_id=board_id, issue_id=issue_id)
        result = self._gh("issue", "view", issue_id, "--repo", self._repo,
                          "--json", "comments")
        data = json.loads(result)
        return [
            {"author": c.get("author", {}).get("login", ""), "date": c.get("createdAt", ""), "body": c.get("body", "")}
            for c in data.get("comments", [])
        ]

    def close_issue(self, board_id: str, issue_id: str, reason: str | None = None) -> None:
        self._penalty_check()
        # Valida pertinência antes de fechar — impede fechamento de issues de
        # outro board que coincidam numericamente (Correção 5 — Incidente Issue Fantasma).
        if not self._assert_belongs_to_board(board_id, issue_id):
            return
        log.trace("GitHub", f"{self._tp}#{issue_id} - Fechando issue"
                  + (f" ({reason})" if reason else ""),
                 operation="close_issue", board_id=board_id, issue_id=issue_id)
        args = ["issue", "close", issue_id, "--repo", self._repo]
        # E9: motivo do fechamento (completed | not_planned) quando informado.
        # O token interno usa underscore (é também o nome da label), mas o
        # `gh issue close --reason` só aceita {completed | not planned | duplicate}
        # — com ESPAÇO. Traduz o token para o valor que o CLI espera.
        cli_reason = self._CLOSE_REASON_CLI.get(reason)
        if cli_reason:
            args += ["--reason", cli_reason]
        self._gh(*args)

    # ── Resolução de databaseId ───────────────────────────────────────────────

    def _get_issue_db_id(self, issue_number: str) -> int | None:
        """Resolve o databaseId (inteiro REST) a partir do number da issue."""
        data = self._gql(
            "query($owner:String!,$repo:String!,$number:Int!){repository(owner:$owner,name:$repo){issue(number:$number){fullDatabaseId}}}",
            owner=self._repo.split("/")[0],
            repo=self._repo.split("/")[1],
            number=int(issue_number),
        )
        issue = (data.get("repository") or {}).get("issue") or {}
        db_id = issue.get("fullDatabaseId")
        return int(db_id) if db_id else None

    @staticmethod
    def _field_arg(key, value) -> list[str]:
        """Serializa um campo para o ``gh api``.

        Usa ``-F`` (typed) para bool/int/float e ``-f`` (string) para o resto.
        Booleanos são emitidos como os literais JSON ``true``/``false``: o gh só
        reconhece a conversão mágica com literais minúsculos, então ``str(True)``
        == ``"True"`` seria enviado como string e rejeitado pela API
        (ex.: ``Invalid property /replace_parent: "True" is not of type boolean``).
        """
        if isinstance(value, bool):
            return ["-F", f"{key}={'true' if value else 'false'}"]
        if isinstance(value, (int, float)):
            return ["-F", f"{key}={value}"]
        return ["-f", f"{key}={value}"]

    def _api(self, method: str, path: str, **fields) -> str:
        """Chama a REST API via gh api (método + path + campos -f/-F)."""
        args = ["api", "-X", method,
                "-H", "Accept: application/vnd.github+json", path]
        for k, v in fields.items():
            args += self._field_arg(k, v)
        return self._gh(*args)

    # ── Sub-issues (parent / children) ────────────────────────────────────────

    def _list_sub_issue_numbers(self, parent_number: str) -> list[str]:
        """Lista os numbers das sub-issues de uma issue."""
        owner, repo = self._repo.split("/")
        try:
            result = self._gh(
                "api", f"/repos/{owner}/{repo}/issues/{parent_number}/sub_issues",
                "-H", "Accept: application/vnd.github+json",
            )
        except Exception as e:
            log.warning("GitHub", f"#{parent_number} - falha ao listar sub-issues: {e}")
            return []
        data = json.loads(result) if result else []
        return [str(i.get("number")) for i in data if i.get("number")]

    def _add_sub_issue(self, parent_number: str, child_number: str, current_board_id: str = None) -> None:
        owner, repo = self._repo.split("/")
        child_db = self._get_issue_db_id(child_number)
        if not child_db:
            log.warning("GitHub", f"#{child_number} - databaseId não resolvido")
            return
        self._api("POST", f"/repos/{owner}/{repo}/issues/{parent_number}/sub_issues",
                  sub_issue_id=child_db, replace_parent=True)

        # Pós-hook: remover itens duplicados propagados sem coluna (Status vazio)
        # para boards distintos do board atual (current_board_id).
        #
        # ATENÇÃO (assimetria deliberada entre os call sites):
        #   - set_parent  informa o board do FILHO  -> o item propagado (que
        #     aparece no project do PAI) é candidato válido à remoção aqui.
        #   - set_children informa o board do PAI   -> o item propagado aparece
        #     justamente nesse project, que é excluído por segurança (controle 2:
        #     o project informado nunca é removido). Nesse caminho a limpeza fica
        #     por conta da camada 2 (guard do create-down em sync.py), que possui
        #     a prova de presença da issue em outro board configurado.
        if current_board_id:
            self._remove_propagated_items_without_status(child_number, current_board_id)

    _PROPAGATED_ITEMS_QUERY = """
query($owner:String!,$repo:String!,$number:Int!){
  repository(owner:$owner,name:$repo){
    issue(number:$number){
      projectItems(first:10){
        nodes{
          id
          project{ id }
          fieldValues(first:10){
            nodes{
              ...on ProjectV2ItemFieldSingleSelectValue{
                field{...on ProjectV2SingleSelectField{name}}
                name
              }
            }
          }
        }
      }
    }
  }
}"""

    def _remove_propagated_items_without_status(self, issue_number: str, exclude_board_id: str) -> None:
        """Remove items propagados automaticamente sem Status de outros projects.

        Quando uma sub-issue é vinculada a um parent em outro board, o GitHub
        propaga a sub-issue para todos os projects onde o parent está, mas SEM
        definir coluna (Status vazio). Esses itens órfãos devem ser removidos.

        Dados de Projects V2 (incluindo `Status`) só existem no GraphQL — não há
        endpoint REST equivalente. A consulta segue o mesmo padrão já usado em
        `_belongs_to_board`/`get_issue` (`projectItems`/`fieldValues`) e a remoção
        usa a mutation `deleteProjectV2Item` com o `project_id`/`item_id` que a
        própria query retorna (dispensa `_find_item_id`; o project alheio pode não
        ser um board configurado, então `remove_from_board` não serve aqui).

        Discriminadores de segurança:
          - o project de `exclude_board_id` NUNCA é removido, mesmo sem Status;
          - só remove quando Status estiver vazio (item com coluna própria é
            sempre preservado, inclusive em uso multi-board intencional);
          - se `exclude_board_id` foi informado mas seu project_id não resolve,
            nada é removido (sem a exclusão garantida, o item de origem entraria
            na lista de candidatos).
        """
        owner, repo = self._repo.split("/")

        exclude_project_id = (
            (self._projects or {}).get(exclude_board_id, {}).get("project_id")
            if exclude_board_id else None
        )
        if exclude_board_id and not exclude_project_id:
            log.warning("GitHub", f"#{issue_number} - project do board '{exclude_board_id}' "
                        f"não resolvido; nenhuma remoção de item propagado",
                        operation="remove_propagated_items_without_status",
                        issue_number=issue_number, board_id=exclude_board_id)
            return

        try:
            data = self._gql(
                self._PROPAGATED_ITEMS_QUERY,
                owner=owner,
                repo=repo,
                number=int(issue_number),
            )
        except Exception as e:
            log.warning("GitHub", f"#{issue_number} - falha ao buscar projectItems: {e}",
                        operation="remove_propagated_items_without_status",
                        issue_number=issue_number)
            return

        nodes = (
            (data.get("repository") or {})
            .get("issue", {})
            .get("projectItems", {})
            .get("nodes", [])
        )

        for item in nodes:
            project_id = (item.get("project") or {}).get("id")
            item_id = item.get("id")
            if not project_id or not item_id:
                continue

            # Project de origem: preservado sempre (controle 2).
            if project_id == exclude_project_id:
                continue

            status_name = ""
            for fv in (item.get("fieldValues", {}) or {}).get("nodes", []):
                if (fv.get("field") or {}).get("name") == "Status":
                    status_name = fv.get("name") or ""
                    break

            # Status definido = item legítimo (multi-board consciente): preservar.
            if status_name.strip():
                continue

            log.info("GitHub", f"#{issue_number} - removendo item de project sem Status "
                     f"(project_id: {project_id[:8]}...)",
                     operation="remove_propagated_items_without_status",
                     issue_number=issue_number)
            try:
                self._gql(
                    "mutation($pid:ID!,$itemId:ID!){deleteProjectV2Item(input:{projectId:$pid,itemId:$itemId}){deletedItemId}}",
                    pid=project_id, itemId=item_id,
                )
            except Exception as e:
                log.warning("GitHub", f"#{issue_number} - falha ao remover item de project "
                            f"{project_id[:8]}...: {e}",
                            operation="remove_propagated_items_without_status",
                            issue_number=issue_number)

    def _remove_sub_issue(self, parent_number: str, child_number: str) -> None:
        owner, repo = self._repo.split("/")
        child_db = self._get_issue_db_id(child_number)
        if not child_db:
            return
        self._api("DELETE", f"/repos/{owner}/{repo}/issues/{parent_number}/sub_issue",
                  sub_issue_id=child_db)

    def set_children(self, board_id: str, issue_id: str, children_ids: list[str],
                     known_current: list[str] | None = None) -> None:
        """SET das sub-issues: adiciona faltantes e remove as não declaradas.

        known_current (se fornecido) evita o GET de listagem das sub-issues.
        """
        self._penalty_check()
        desired = {str(c) for c in (children_ids or [])}
        if known_current is not None:
            current = {str(c) for c in known_current}
        else:
            current = set(self._list_sub_issue_numbers(issue_id))
        log.info("GitHub", f"{self._tp}#{issue_id} - children {sorted(desired)}",
                 operation="set_children", board_id=board_id, issue_id=issue_id)
        for child in desired - current:
            self._add_sub_issue(issue_id, child, current_board_id=board_id)
        for child in current - desired:
            self._remove_sub_issue(issue_id, child)

    def set_parent(self, board_id: str, issue_id: str, parent_id: str | None,
                   known_current=_UNSET) -> None:
        """Define o parent desta issue (sub-issue de parent_id). None remove.

        known_current (se != _UNSET) evita o GET do parent atual; passe o
        number do parent conhecido ou None se sabidamente sem parent.
        """
        self._penalty_check()
        owner, repo = self._repo.split("/")
        # Parent atual
        if known_current is not _UNSET:
            current_parent = str(known_current) if known_current else None
        else:
            current_parent = None
            try:
                result = self._gh(
                    "api", f"/repos/{owner}/{repo}/issues/{issue_id}/parent",
                    "-H", "Accept: application/vnd.github+json",
                )
                if result:
                    current_parent = str(json.loads(result).get("number"))
            except Exception:
                current_parent = None

        log.info("GitHub", f"{self._tp}#{issue_id} - parent {parent_id}",
                 operation="set_parent", board_id=board_id, issue_id=issue_id)

        if parent_id:
            if str(parent_id) != current_parent:
                self._add_sub_issue(str(parent_id), issue_id, current_board_id=board_id)
        elif current_parent:
            self._remove_sub_issue(current_parent, issue_id)

    # ── Dependências (blocked_by / blocks) ────────────────────────────────────

    def _get_dependencies(self, issue_number: str) -> tuple[list[str], list[str]]:
        """Retorna (blocked_by, blocks) como listas de numbers via REST."""
        owner, repo = self._repo.split("/")
        blocked_by, blocks = [], []
        try:
            r = self._gh("api", f"/repos/{owner}/{repo}/issues/{issue_number}/dependencies/blocked_by",
                         "-H", "Accept: application/vnd.github+json")
            blocked_by = [str(i.get("number")) for i in (json.loads(r) if r else []) if i.get("number")]
        except Exception as e:
            log.warning("GitHub", f"#{issue_number} - falha ao listar blocked_by: {e}")
        try:
            r = self._gh("api", f"/repos/{owner}/{repo}/issues/{issue_number}/dependencies/blocking",
                         "-H", "Accept: application/vnd.github+json")
            blocks = [str(i.get("number")) for i in (json.loads(r) if r else []) if i.get("number")]
        except Exception as e:
            log.warning("GitHub", f"#{issue_number} - falha ao listar blocking: {e}")
        return blocked_by, blocks

    @staticmethod
    def _is_existing_dependency_error(exc: Exception) -> bool:
        low = str(exc).lower()
        if "already been taken" in low:
            return True
        return "already" in low and ("depend" in low or "block" in low)

    def _add_dependency(self, path: str, blocker_db_id: int, blocked_id: str,
                        blocker_id: str) -> None:
        try:
            self._api("POST", path, issue_id=blocker_db_id)
        except PenaltyException:
            raise
        except Exception as exc:
            if not self._is_existing_dependency_error(exc):
                raise
            log.info("GitHub",
                     f"{self._tp}#{blocked_id} - relação de bloqueio com "
                     f"#{blocker_id} já existe - tratada como sucesso",
                     operation="add_dependency", issue_id=blocked_id,
                     blocker_id=blocker_id, idempotent=True)

    def set_blocked_by(self, board_id: str, issue_id: str, blocker_ids: list[str],
                       known_current: list[str] | None = None) -> None:
        """SET das issues que bloqueiam esta (blocked_by).

        known_current (se fornecido) evita as 2 chamadas REST de _get_dependencies.
        """
        self._penalty_check()
        owner, repo = self._repo.split("/")
        desired = {str(b) for b in (blocker_ids or [])}
        if known_current is not None:
            current = {str(b) for b in known_current}
        else:
            current_by, _ = self._get_dependencies(issue_id)
            current = set(current_by)
        log.info("GitHub", f"{self._tp}#{issue_id} - blocked_by {sorted(desired)}",
                 operation="set_blocked_by", board_id=board_id, issue_id=issue_id)
        for b in desired - current:
            db = self._get_issue_db_id(b)
            if db:
                self._add_dependency(
                    f"/repos/{owner}/{repo}/issues/{issue_id}/dependencies/blocked_by",
                    db, issue_id, b)
        for b in current - desired:
            db = self._get_issue_db_id(b)
            if db:
                self._gh("api", "-X", "DELETE",
                         "-H", "Accept: application/vnd.github+json",
                         f"/repos/{owner}/{repo}/issues/{issue_id}/dependencies/blocked_by/{db}")

    def set_blocks(self, board_id: str, issue_id: str, blocked_ids: list[str],
                   known_current: list[str] | None = None) -> None:
        """SET das issues que esta bloqueia.

        A API só escreve no lado blocked_by; 'blocks' em N equivale a
        blocked_by desta em N. Implementado adicionando/removendo esta issue
        como blocker em cada N declarado.

        known_current (se fornecido) evita as 2 chamadas REST de _get_dependencies.
        """
        self._penalty_check()
        owner, repo = self._repo.split("/")
        desired = {str(b) for b in (blocked_ids or [])}
        if known_current is not None:
            current = {str(b) for b in known_current}
        else:
            _, current_blocks = self._get_dependencies(issue_id)
            current = set(current_blocks)
        if desired == current:
            return
        this_db = self._get_issue_db_id(issue_id)
        if not this_db:
            log.warning("GitHub", f"#{issue_id} - databaseId não resolvido para set_blocks")
            return
        log.info("GitHub", f"{self._tp}#{issue_id} - blocks {sorted(desired)}",
                 operation="set_blocks", board_id=board_id, issue_id=issue_id)
        for n in desired - current:
            self._add_dependency(
                f"/repos/{owner}/{repo}/issues/{n}/dependencies/blocked_by",
                this_db, n, issue_id)
        for n in current - desired:
            self._gh("api", "-X", "DELETE",
                     "-H", "Accept: application/vnd.github+json",
                     f"/repos/{owner}/{repo}/issues/{n}/dependencies/blocked_by/{this_db}")

    # ── Labels ────────────────────────────────────────────────────────────────

    def set_labels(self, board_id: str, issue_id: str, labels: list[str]) -> None:
        """SET das labels da issue (substitui todas via PUT REST)."""
        self._penalty_check()
        owner, repo = self._repo.split("/")
        log.info("GitHub", f"{self._tp}#{issue_id} - labels {labels}",
                 operation="set_labels", board_id=board_id, issue_id=issue_id)
        # PUT substitui todas as labels; usa --input - com JSON para garantir
        # que a API receba um array válido (inclusive array vazio).
        payload = json.dumps({"labels": labels or []})
        args = ["api", "-X", "PUT",
                "-H", "Accept: application/vnd.github+json",
                "--input", "-",
                f"/repos/{owner}/{repo}/issues/{issue_id}/labels"]
        self._gh(*args, stdin=payload)
        # E9: o adapter interpreta a label de fechamento e fecha com o motivo.
        self._interpret_closing_labels(board_id, issue_id, labels or [])

    # Labels que, quando presentes, disparam o fechamento da issue (E9).
    # O core é agnóstico: só adiciona a label; o efeito de fechar vive aqui.
    _CLOSING_LABELS = ("completed", "not_planned")

    # Tradução do token interno de motivo para o valor aceito pelo
    # `gh issue close --reason` {completed | not planned | duplicate}. O token
    # `not_planned` (label, underscore) vira `not planned` (com espaço) no CLI.
    _CLOSE_REASON_CLI = {"completed": "completed", "not_planned": "not planned"}

    def _interpret_closing_labels(self, board_id: str, issue_id: str,
                                  labels: list[str]) -> None:
        """Fecha a issue se uma label de fechamento (completed/not_planned) está
        presente. `not_planned` tem precedência sobre `completed` se ambas
        aparecerem (cancelamento é mais específico)."""
        present = [l for l in self._CLOSING_LABELS if l in (labels or [])]
        if not present:
            return
        reason = "not_planned" if "not_planned" in present else "completed"
        self.close_issue(board_id, issue_id, reason=reason)

    def add_label(self, board_id: str, issue_id: str, label: str) -> None:
        """Adiciona uma única label (mantém as demais) via POST REST."""
        self._penalty_check()
        owner, repo = self._repo.split("/")
        log.info("GitHub", f"{self._tp}#{issue_id} - +label '{label}'",
                 operation="add_label", board_id=board_id, issue_id=issue_id)
        self._api("POST", f"/repos/{owner}/{repo}/issues/{issue_id}/labels",
                  **{"labels[]": label})
        # E9: fechar quando a label adicionada é de fechamento.
        self._interpret_closing_labels(board_id, issue_id, [label])

    def remove_label(self, board_id: str, issue_id: str, label: str) -> None:
        """Remove uma única label (mantém as demais) via DELETE REST."""
        self._penalty_check()
        owner, repo = self._repo.split("/")
        log.info("GitHub", f"{self._tp}#{issue_id} - -label '{label}'",
                 operation="remove_label", board_id=board_id, issue_id=issue_id)
        try:
            self._gh("api", "-X", "DELETE",
                     "-H", "Accept: application/vnd.github+json",
                     f"/repos/{owner}/{repo}/issues/{issue_id}/labels/{label}")
        except Exception as e:
            # 404 se a label não está na issue - ignora
            log.info("GitHub", f"#{issue_id} - label '{label}' não removida: {e}")

    # ── Arquivamento (ProjectV2 item) ─────────────────────────────────────────

    def archive_issue(self, board_id: str, issue_id: str) -> None:
        self._penalty_check()
        meta = self._board_meta(board_id)
        item_id = self._find_item_id(board_id, issue_id)
        if not item_id:
            log.warning("GitHub", f"#{issue_id} não encontrada no project para arquivar")
            return
        log.info("GitHub", f"{self._tp}#{issue_id} - Arquivando item",
                 operation="archive_issue", board_id=board_id, issue_id=issue_id)
        self._gql(
            "mutation($pid:ID!,$itemId:ID!){archiveProjectV2Item(input:{projectId:$pid,itemId:$itemId}){item{id}}}",
            pid=meta["project_id"], itemId=item_id,
        )

    def unarchive_issue(self, board_id: str, issue_id: str) -> None:
        self._penalty_check()
        meta = self._board_meta(board_id)
        item_id = self._find_item_id(board_id, issue_id)
        if not item_id:
            # Item arquivado pode não aparecer em _find_item_id (que filtra). Ignora silenciosamente.
            return
        log.info("GitHub", f"{self._tp}#{issue_id} - Desarquivando item",
                 operation="unarchive_issue", board_id=board_id, issue_id=issue_id)
        self._gql(
            "mutation($pid:ID!,$itemId:ID!){unarchiveProjectV2Item(input:{projectId:$pid,itemId:$itemId}){item{id}}}",
            pid=meta["project_id"], itemId=item_id,
        )

    def remove_from_board(self, board_id: str, issue_id: str) -> None:
        """Remove um item de um project usando deleteProjectV2Item.

        Deve ser chamado APENAS para itens com Status vazio (propagação
        automática sem coluna definida). Item legítimo com coluna própria
        NÃO deve ser removido.
        """
        self._penalty_check()
        meta = self._board_meta(board_id)
        item_id = self._find_item_id(board_id, issue_id)
        if not item_id:
            log.warning("GitHub", f"#{issue_id} não encontrada no project para remoção")
            return
        log.info("GitHub", f"[{self._throttle_value}s] #{issue_id} - Removendo item do project",
                 operation="remove_from_board", board_id=board_id, issue_id=issue_id)
        self._gql(
            "mutation($pid:ID!,$itemId:ID!){deleteProjectV2Item(input:{projectId:$pid,itemId:$itemId}){deletedItemId}}",
            pid=meta["project_id"], itemId=item_id,
        )

    _PARTICIPATIONS_QUERY = """
query($owner:String!,$repo:String!,$number:Int!){
  repository(owner:$owner,name:$repo){
    issue(number:$number){
      projectItems(first:20){
        nodes{
          id
          isArchived
          project{ id }
          fieldValues(first:10){
            nodes{
              ...on ProjectV2ItemFieldSingleSelectValue{
                field{...on ProjectV2SingleSelectField{name}}
                name
              }
            }
          }
        }
      }
    }
  }
}"""

    def list_participations(self, issue_id: str) -> list:
        """Lista as participações (presenças em projects) de uma issue (#310).

        Consulta exclusivamente a API de projetos (GraphQL), seguindo o mesmo
        padrão de `get_issue`/`_remove_propagated_items_without_status`
        (`projectItems`/`fieldValues`). Resolve o quadro configurado por
        `project_id` (mapa reverso de `self._projects`); projects fora da config
        resolvem `board_id=""`.

        Falha na consulta propaga como `ParticipationQueryError` (erro tipado,
        RN-09) — nunca retorna lista vazia silenciosa.
        """
        from src.core.participation import Participation, ParticipationQueryError

        self._penalty_check()
        owner, repo = self._repo.split("/")
        try:
            data = self._gql(
                self._PARTICIPATIONS_QUERY,
                owner=owner, repo=repo, number=int(issue_id),
            )
        except PenaltyException:
            raise
        except Exception as exc:
            raise ParticipationQueryError(
                f"#{issue_id} - falha ao consultar participações: {exc}"
            ) from exc

        issue_node = (data.get("repository") or {}).get("issue")
        if issue_node is None:
            # Issue inexistente no repositório: sem participações a reconciliar.
            # Distinto de falha de consulta — a query concluiu com sucesso.
            return []

        # Mapa reverso project_id -> board_id configurado.
        pid_to_board = {
            meta.get("project_id"): bid
            for bid, meta in (self._projects or {}).items()
            if meta.get("project_id")
        }

        result = []
        for item in (issue_node.get("projectItems", {}) or {}).get("nodes", []):
            project_id = (item.get("project") or {}).get("id") or ""
            item_id = item.get("id") or ""
            if not item_id or not project_id:
                continue
            column = ""
            for fv in (item.get("fieldValues", {}) or {}).get("nodes", []):
                if (fv.get("field") or {}).get("name") == "Status":
                    column = fv.get("name") or ""
                    break
            result.append(Participation(
                item_id=item_id,
                board_id=pid_to_board.get(project_id, ""),
                project_id=project_id,
                column=column,
                archived=bool(item.get("isArchived")),
            ))
        return result
