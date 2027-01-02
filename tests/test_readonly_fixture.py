"""Synthetic health profile. No connection string is accepted from a caller."""

import asyncio
import hashlib
import json
import os
import shutil
import socket
import subprocess
import tempfile
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from unittest.mock import AsyncMock
from urllib.parse import quote

import asyncpg
import pytest
import uvicorn

from mcp_postgre_server.config import Settings
from mcp_postgre_server.security.policies import ServerPolicy
from mcp_postgre_server.server import build_app
from mcp_postgre_server.tools.query import safe_select_impl

READ = "SELECT label FROM fixture.items WHERE id = $1"
WRITE = "DELETE FROM fixture.items WHERE id = 7"
TOOL = "postgres_safe_select"
SEED = """
CREATE ROLE fixture_reader LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE;
ALTER ROLE fixture_reader SET default_transaction_read_only = on;
CREATE SCHEMA fixture;
CREATE TABLE fixture.items(id integer PRIMARY KEY, label text);
INSERT INTO fixture.items VALUES (7,'green'),(8,'blue');
GRANT USAGE ON SCHEMA fixture TO fixture_reader;
GRANT SELECT ON fixture.items TO fixture_reader;
"""
DIGEST = "sha256:" + hashlib.sha256((SEED + READ + TOOL + "[7],1").encode()).hexdigest()


def settings(path):
    return Settings(
        _env_file=None, POSTGRES_DSN="postgresql://fixture_reader@/postgres?host=" + quote(str(path), safe=""),
        POSTGRES_ALLOWED_SCHEMAS=["fixture"], POSTGRES_READ_ONLY=True, POSTGRES_MAX_ROWS=1,
        POSTGRES_BLOCK_DDL=True, POSTGRES_BLOCK_DML=True, POSTGRES_QUERY_TIMEOUT_SECONDS=2,
        POSTGRES_POOL_MAX_SIZE=1, POSTGRES_POOL_MIN_SIZE=1, MCP_MOUNT_PATH="/mcp",
    )


def evidence(result, count):
    if (result.get("isError") or result.get("row_count") != 1 or type(result.get("row_count")) is not int
            or result.get("rows") != [{"label": "green"}] or count != 2):
        raise ValueError("fixture mismatch")
    return {"pass": True, "fixture_digest": DIGEST}


async def test_bound_read_and_denial_before_fetch(tmp_path):
    db = AsyncMock()
    db.settings = settings(tmp_path)
    policy = ServerPolicy(db.settings)
    db.fetch.return_value = [{"label": "green"}]
    result = await safe_select_impl(db, policy, READ, [7], 90)
    sql, value = db.fetch.await_args.args
    assert "$1" in sql and sql.endswith("LIMIT 1") and value == 7
    assert result["sql"] and result["referenced_schemas"] == ["fixture"]
    assert evidence(result, 2) == {"pass": True, "fixture_digest": DIGEST}
    with pytest.raises(ValueError):
        await safe_select_impl(db, policy, WRITE)
    db.fetch.assert_awaited_once()


@pytest.mark.parametrize("change", [{"rows": []}, {"row_count": True}, {"rows": [{"label": "blue"}]}])
def test_bad_proof(change):
    original = {"row_count": 1, "rows": [{"label": "green"}]}
    with pytest.raises(ValueError):
        evidence({**original, **change}, 2)
    with pytest.raises(ValueError):
        evidence(original, 1)


@contextmanager
def cluster():
    binaries = Path(os.environ["FIXTURE_PG_BIN"]).resolve(strict=True)
    with tempfile.TemporaryDirectory(prefix="lm48-") as tmp:
        data = Path(tmp) / "data"

        def run(binary, *args):
            subprocess.run(  # noqa: S603 - fixed binaries in the test runner's PostgreSQL distribution
                [binaries / binary, "-D", data, *args], env={"LC_ALL": "C", "HOME": tmp},
                check=True, timeout=30, stdout=subprocess.DEVNULL,
            )

        run("initdb", "--no-locale", "-E", "UTF8", "-U", "fixture_admin", "--auth-local=trust", "--auth-host=reject")
        (data / "postgresql.auto.conf").write_text(
            "listen_addresses = ''\nunix_socket_directories = '.'\nstatement_timeout = '2s'\n"
        )
        try:
            run("pg_ctl", "-l", data / "fixture.log", "-t", "15", "-w", "start")
            yield data
        finally:
            if (data / "postmaster.pid").exists():
                run("pg_ctl", "-t", "15", "-m", "immediate", "-w", "stop")


# MatrixLab owns the stdio session. Inspector connects only to our local MCP app.
STDIO = """
import { createMcpServer } from './dist/server.js'
import { StdioServerTransport } from '@modelcontextprotocol/sdk/server/stdio.js'
await createMcpServer().connect(new StdioServerTransport())
"""


@asynccontextmanager
async def inspect_locally(app, path, temp):
    from app.mcp_sandbox import Session, _initialize_and_list_tools, _rpc

    inspector = Path(os.environ["MATRIX_INSPECTOR_ROOT"]).resolve(strict=True)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{sock.getsockname()[1]}{path}"
        server = uvicorn.Server(uvicorn.Config(app, access_log=False, log_level="error", ws="none"))
        worker = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(10):
                while not server.started:
                    if worker.done():
                        await worker
                        raise RuntimeError("fixture failed to start")
                    await asyncio.sleep(0.01)
            node = shutil.which("node")
            if not node:
                raise RuntimeError("node required")
            env = dict(NODE_ENV="test", LOG_LEVEL="silent", INSPECTOR_ALLOWED_TARGETS=url,
                       INSPECTOR_TIMEOUT_MS="3000", HOME=str(temp))
            proc = await asyncio.create_subprocess_exec(
                node, "--input-type=module", "-e", STDIO, cwd=inspector, env=env,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            )
            try:
                session = Session("one", "fixture", temp, "local", None, process=proc)
                await _initialize_and_list_tools(session)
                names = {t["name"] for t in session.tools}
                assert {"inspector.list_capabilities", "inspector.invoke_tool_test"} <= names

                async def ask(method, **params):
                    response = await _rpc(session, "tools/call", {
                        "name": "inspector." + method, "arguments": {"targetUrl": url, **params},
                    })
                    result = response["result"]
                    if result.get("isError") or len(result["content"]) != 1:
                        raise ValueError("Inspector rejected fixture")
                    return json.loads(result["content"][0]["text"])

                yield ask
            finally:
                if proc.returncode is None:
                    proc.kill()
                await proc.wait()
        finally:
            server.should_exit = True
            await asyncio.wait_for(worker, 8)

def admin(data):
    return asyncpg.connect(host=str(data), port=5432, database="postgres", user="fixture_admin", timeout=5)


@pytest.mark.skipif(not os.getenv("FIXTURE_PG_BIN"), reason="requires disposable PostgreSQL and paired test tools")
async def test_paired_read_and_drop_on_exception(tmp_path, monkeypatch):
    for key in list(os.environ):
        if key.startswith(("PG", "POSTGRES_", "MCP_")):
            monkeypatch.delenv(key)
    monkeypatch.syspath_prepend(os.environ["MATRIXLAB_ROOT"])
    with pytest.raises(RuntimeError, match="deliberate interruption"):
        with cluster() as data:
            setup = await admin(data)
            try:
                await setup.execute(SEED)
            finally:
                await setup.close()
            app = build_app(settings(data))
            async with inspect_locally(app, "/mcp/", tmp_path) as ask:
                capabilities = await ask("list_capabilities")
                assert TOOL in {t["name"] for t in capabilities["tools"]}
                allowed = await ask("invoke_tool_test", toolName=TOOL,
                                    arguments={"sql": READ, "parameters": [7], "limit": 1})
                assert not allowed.get("isError")
                denied = await ask("invoke_tool_test", toolName=TOOL, arguments={"sql": WRITE})
                assert denied.get("isError") is True
                assert any(word in denied["content"][0]["text"] for word in ("DML", "Read-only"))
            observer = await admin(data)
            try:
                count = await observer.fetchval("SELECT COUNT(*) FROM fixture.items")
            finally:
                await observer.close()
            result = evidence(allowed["structuredContent"], count)
            assert result == {"pass": True, "fixture_digest": DIGEST}
            raise RuntimeError("deliberate interruption")
    assert not data.parent.exists()
