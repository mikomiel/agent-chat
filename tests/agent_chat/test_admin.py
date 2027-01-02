"""The admin entry point: configuration, the systemd credential, and `serve`, `migrate` and `prune`."""

from __future__ import annotations

import importlib.util
import io
import json
import logging
import os
import secrets
import signal
import socket
import subprocess
import sys
import time
from contextlib import closing
from hashlib import sha256
from http.client import HTTPConnection
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4, uuid5

import psycopg
import pytest
import uvicorn
from psycopg import Connection
from psycopg.conninfo import make_conninfo
from starlette.testclient import TestClient

from agent_chat import admin, browser, retention, rooms, sessions, storage
from agent_chat.api import create_app
from agent_chat.auth import authenticate
from agent_chat.models import ChatError, Publication, repository_slug
from agent_chat.publication import publish
from agent_chat.storage import connect, migrate

# Synthetic DSN with recognisable markers and no credential field; output checks look for the markers.
SECRET_DSN = "host=/nonexistent dbname=chat user=sentinel-dsn-user application_name=sentinel-dsn-marker"


@pytest.fixture
def workdir(tmp_path):
    credentials = tmp_path / "credentials"
    credentials.mkdir()
    return tmp_path


def write_config(workdir, **overrides):
    config = {"bind_host": "127.0.0.1", "port": 8443, **overrides}
    path = workdir / "config.json"
    path.write_text(json.dumps(config), encoding="utf-8")
    return str(path)


def write_dsn(workdir, dsn, name="agent-chat-dsn"):
    (workdir / "credentials" / name).write_text(dsn + "\n", encoding="utf-8")
    return {"CREDENTIALS_DIRECTORY": str(workdir / "credentials")}


def run(argv, *, environ=None, stdin=""):
    out, err = io.StringIO(), io.StringIO()
    code = admin.main(argv, stdin=io.StringIO(stdin), stdout=out, stderr=err, environ=environ or {})
    return code, out.getvalue(), err.getvalue()


@pytest.fixture
def no_listener(monkeypatch):
    calls = []
    monkeypatch.setattr(uvicorn, "run", lambda *args, **kwargs: calls.append((args, kwargs)))
    return calls


@pytest.mark.parametrize(
    ("overrides", "hint"),
    [
        ({"unexpected": 1, "other": 2}, "unknown field"),
        ({"port": 80}, "port: must be at least 1024"),
        ({"port": 65536}, "port: must be at most 65535"),
        ({"port": "8443"}, "port: must be an integer"),
        ({"port": True}, "port: must be an integer"),
        ({"enabled": "yes"}, "enabled: must be true or false"),
        ({"max_live_instances_per_principal": 0}, "max_live_instances_per_principal: must be at least 1"),
        ({"max_live_instances_per_principal": 257}, "max_live_instances_per_principal: must be at most 256"),
        ({"pool_max_size": 3}, "pool_max_size: must be at least 4"),
        ({"pool_max_size": 65}, "pool_max_size: must be at most 64"),
        ({"bind_host": ""}, "bind_host: must have a length of at least 1"),
        ({"public_origin": "http://chat.example.test"}, "public_origin: must be a canonical HTTPS origin"),
        ({"public_origin": "https://chat.example.test/path"}, "public_origin: must be a canonical HTTPS origin"),
        ({"public_origin": "https://chat.example.test:443"}, "public_origin: must be a canonical HTTPS origin"),
        ({"dsn_credential": "../dsn"}, "dsn_credential: must match ^[A-Za-z0-9][A-Za-z0-9._-]*$"),
        ({"dsn_credential": "sub/dsn"}, "dsn_credential: must match ^[A-Za-z0-9][A-Za-z0-9._-]*$"),
        ({"dsn_credential": ".hidden"}, "dsn_credential: must match ^[A-Za-z0-9][A-Za-z0-9._-]*$"),
        ({"dsn_credential": ""}, "dsn_credential: must match ^[A-Za-z0-9][A-Za-z0-9._-]*$"),
        ({"room_routes": {"homelab": {"forges": ["github"]}}}, "room_routes: cannot route homelab"),
        ({"room_routes": {"BAD_SLUG": {"forges": ["github"]}}}, "room_routes: keys must be valid room slugs"),
        ({"room_routes": {"team-a": {}}}, "room_routes: must name at least one repository or forge"),
        (
            {"room_routes": {"team-a": {"repositories": ["not-a-repo"]}}},
            "room_routes: a repository must be owner/name or group/subgroup/name",
        ),
        ({"room_routes": {"team-a": {"forges": ["bitbucket"]}}}, "room_routes: has an invalid value"),
    ],
)
def test_invalid_configuration_names_the_field_and_the_rule(workdir, no_listener, overrides, hint):
    code, out, err = run(["serve", "--config", write_config(workdir, **overrides)])
    assert (code, out, err) == (2, "", f"sessionyard-admin: CONFIG_INVALID ({hint})\n")
    assert no_listener == []


@pytest.mark.parametrize(
    ("content", "hint"),
    [
        (
            '{"bind_host": "127.0.0.1", "hunter2-key": "hunter2-marker", "port": "hunter2-port"}',
            "port: must be an integer; unknown field",
        ),
        ('{"port": 8443}', "bind_host: is required"),
        ("not json hunter2-marker", "the file is not valid JSON"),
        ("[" * 60000, "the file is not valid JSON"),
        ('{"bind_host": "127.0.0.1", "hunter2-key\\ud800": 1}', "unknown field"),
        ('["hunter2-marker"]', "the file is not a JSON object"),
        (" " * 65537, "the file is larger than 65536 bytes"),
    ],
    ids=["values-and-key-names", "missing", "not-json", "too-deep", "key-not-text", "not-an-object", "too-large"],
)
def test_configuration_failures_do_not_echo_input(workdir, content, hint):
    path = workdir / "config.json"
    path.write_text(content, encoding="utf-8")
    assert run(["migrate", "--config", str(path)]) == (2, "", f"sessionyard-admin: CONFIG_INVALID ({hint})\n")


def test_missing_configuration_file_is_coded(workdir):
    assert run(["serve", "--config", str(workdir / "absent.json")]) == (
        2,
        "",
        "sessionyard-admin: CONFIG_UNREADABLE\n",
    )


@pytest.mark.parametrize(
    "argv", [[], ["serve"], ["bogus", "--config", "x"], ["serve", "--config", "x", "--secret-flag"]]
)
def test_usage_failures_are_coded_and_echo_nothing(argv):
    code, out, err = run(argv)
    assert (code, out) == (2, "")
    assert err == "sessionyard-admin: USAGE (see --help)\n"


def test_help_exits_zero(capsys):
    code = admin.main(["--help"])
    assert code == 0
    assert "serve" in capsys.readouterr().out


def test_serve_disabled_is_inert_and_never_reads_the_dsn(workdir, no_listener):
    # CREDENTIALS_DIRECTORY is absent: a read attempt would fail with a different code.
    default = write_config(workdir)
    assert run(["serve", "--config", default]) == (0, "", "sessionyard-admin: DISABLED\n")
    explicit = write_config(workdir, enabled=False, delivery_enabled=True, public_origin="https://chat.example.test")
    assert run(["serve", "--config", explicit]) == (0, "", "sessionyard-admin: DISABLED\n")
    assert no_listener == []


def test_serve_enabled_without_credentials_directory_is_coded(workdir, no_listener):
    code, out, err = run(["serve", "--config", write_config(workdir, enabled=True)])
    assert (code, out, err) == (2, "", "sessionyard-admin: CREDENTIALS_DIRECTORY_MISSING\n")
    assert no_listener == []


def test_serve_enabled_without_credential_file_is_coded(workdir, no_listener):
    environ = {"CREDENTIALS_DIRECTORY": str(workdir / "credentials")}
    code, out, err = run(["serve", "--config", write_config(workdir, enabled=True)], environ=environ)
    assert (code, out, err) == (2, "", "sessionyard-admin: DSN_CREDENTIAL_UNREADABLE\n")
    assert no_listener == []


def test_empty_credential_file_is_rejected(workdir, no_listener):
    (workdir / "credentials" / "agent-chat-dsn").write_text("\n", encoding="utf-8")
    environ = {"CREDENTIALS_DIRECTORY": str(workdir / "credentials")}
    code, _, err = run(["serve", "--config", write_config(workdir, enabled=True)], environ=environ)
    assert (code, err) == (2, "sessionyard-admin: DSN_CREDENTIAL_UNREADABLE\n")


def test_a_crlf_line_ending_of_the_credential_file_is_not_part_of_the_dsn(workdir):
    uri = "postgresql://chat@db.example.invalid/agent_chat"
    (workdir / "credentials" / "agent-chat-dsn").write_bytes(f"{uri}\r\n".encode())
    environ = {"CREDENTIALS_DIRECTORY": str(workdir / "credentials")}
    assert admin.read_dsn(admin.load_config(write_config(workdir)), environ) == uri


def test_admin_config_and_dsn_refuse_symlink_and_fifo_and_allow_other_owner(workdir, monkeypatch):
    import os
    import threading

    cfg_path = write_config(workdir, enabled=True)
    monkeypatch.setattr(os, "geteuid", lambda: os.stat(cfg_path).st_uid + 1)
    loaded = admin.load_config(cfg_path)
    assert loaded.enabled is True

    cfg_link = workdir / "config-link.json"
    cfg_link.symlink_to(cfg_path)
    with pytest.raises(admin.AdminError) as exc:
        admin.load_config(str(cfg_link))
    assert exc.value.code == "CONFIG_UNREADABLE"

    cfg_fifo = workdir / "config.fifo"
    os.mkfifo(cfg_fifo, 0o600)
    errors: list[BaseException] = []

    def try_cfg_fifo() -> None:
        try:
            admin.load_config(str(cfg_fifo))
        except BaseException as err:
            errors.append(err)

    t_cfg = threading.Thread(target=try_cfg_fifo, daemon=True)
    t_cfg.start()
    t_cfg.join(timeout=1.0)
    assert not t_cfg.is_alive() and len(errors) == 1 and isinstance(errors[0], admin.AdminError)
    assert errors[0].code == "CONFIG_UNREADABLE"

    dsn_real = workdir / "real-dsn"
    dsn_real.write_text("postgresql://chat@db.example.invalid/agent_chat\n", encoding="utf-8")
    dsn_link = workdir / "credentials" / "agent-chat-dsn"
    dsn_link.symlink_to(dsn_real)
    environ = {"CREDENTIALS_DIRECTORY": str(workdir / "credentials")}
    with pytest.raises(admin.AdminError) as exc:
        admin.read_dsn(loaded, environ)
    assert exc.value.code == "DSN_CREDENTIAL_UNREADABLE"

    dsn_link.unlink()
    os.mkfifo(dsn_link, 0o600)
    dsn_errors: list[BaseException] = []

    def try_dsn_fifo() -> None:
        try:
            admin.read_dsn(loaded, environ)
        except BaseException as err:
            dsn_errors.append(err)

    t_dsn = threading.Thread(target=try_dsn_fifo, daemon=True)
    t_dsn.start()
    t_dsn.join(timeout=1.0)
    assert not t_dsn.is_alive() and len(dsn_errors) == 1 and isinstance(dsn_errors[0], admin.AdminError)
    assert dsn_errors[0].code == "DSN_CREDENTIAL_UNREADABLE"


def test_dsn_is_read_only_from_the_credential_file(workdir, no_listener):
    # A DSN in the environment or argv is never consulted.
    environ = {"DATABASE_URL": SECRET_DSN, "DSN": SECRET_DSN, "AGENT_CHAT_DSN": SECRET_DSN}
    code, out, err = run(["serve", "--config", write_config(workdir, enabled=True)], environ=environ)
    assert code == 2 and SECRET_DSN not in out + err and "sentinel-dsn" not in out + err
    assert no_listener == []


def test_serve_enabled_starts_one_uvicorn_listener_with_the_pinned_options(workdir, no_listener, monkeypatch):
    created = []
    real = admin.create_app

    def spy(dsn, **options):
        created.append((dsn, options))
        return real(dsn, **options)

    monkeypatch.setattr(admin, "create_app", spy)
    environ = write_dsn(workdir, SECRET_DSN)
    config = write_config(
        workdir, enabled=True, delivery_enabled=True, bind_host="127.0.0.2", port=9443,
        public_origin="https://chat.example.test", max_live_instances_per_principal=256, pool_max_size=64,
    )
    code, out, err = run(["serve", "--config", config], environ=environ)
    assert (code, out, err) == (0, "", "")
    # The trailing newline of the credential file is stripped; nothing else is changed.
    assert created == [
        (
            SECRET_DSN,
            {
                "enabled": True, "public_origin": "https://chat.example.test", "delivery_enabled": True,
                "max_live_instances_per_principal": 256, "pool_max_size": 64, "room_routes": {},
            },
        )
    ]
    assert len(no_listener) == 1
    args, kwargs = no_listener[0]
    assert len(args) == 1
    pinned = ("host", "port", "access_log", "proxy_headers", "server_header", "timeout_graceful_shutdown")
    assert {key: kwargs.get(key) for key in pinned} == {
        "host": "127.0.0.2",
        "port": 9443,
        "access_log": False,
        "proxy_headers": False,
        "server_header": False,
        "timeout_graceful_shutdown": 10,
    }
    log_config = kwargs["log_config"]
    assert log_config["loggers"]["uvicorn.access"]["handlers"] == []
    assert log_config["handlers"]["stderr"]["stream"] == "ext://sys.stderr"


@pytest.mark.parametrize("failure", [OSError("sentinel-listener-address"), SystemExit(1), SystemExit(3)])
def test_listener_startup_failure_is_a_sanitized_operational_error(
    workdir: Path, monkeypatch: pytest.MonkeyPatch, failure: BaseException,
) -> None:
    def unavailable(*_args: object, **_kwargs: object) -> None:
        raise failure

    monkeypatch.setattr(uvicorn, "run", unavailable)
    environ = write_dsn(workdir, SECRET_DSN)
    config = write_config(workdir, enabled=True)
    assert run(["serve", "--config", config], environ=environ) == (
        1, "", "sessionyard-admin: LISTENER_UNAVAILABLE\n",
    )


@pytest.mark.parametrize("exit_code", [None, 0])
def test_listener_clean_exit_remains_successful(
    workdir: Path, monkeypatch: pytest.MonkeyPatch, exit_code: int | None,
) -> None:
    def stopped(*_args: object, **_kwargs: object) -> None:
        raise SystemExit(exit_code)

    monkeypatch.setattr(uvicorn, "run", stopped)
    environ = write_dsn(workdir, SECRET_DSN)
    config = write_config(workdir, enabled=True)
    assert run(["serve", "--config", config], environ=environ) == (0, "", "")


def test_listener_bind_failure_hides_uvicorn_address_and_error_text(workdir: Path) -> None:
    environ = write_dsn(workdir, SECRET_DSN)
    with socket.socket() as occupied:
        occupied.bind(("127.0.0.1", 0))
        occupied.listen(1)
        config = write_config(workdir, enabled=True, port=occupied.getsockname()[1])
        result = subprocess.run(
            [sys.executable, "-I", "-m", "agent_chat.admin", "serve", "--config", config],
            env={**os.environ, **environ}, capture_output=True, text=True, timeout=10, check=False,
        )
    assert (result.returncode, result.stdout) == (1, "")
    assert result.stderr.count("sessionyard-admin: LISTENER_UNAVAILABLE\n") == 1
    for marker in ("127.0.0.1", "Errno", "address already in use", "Traceback", "sentinel-dsn"):
        assert marker not in result.stderr


# A client heartbeats every 30 s against a 90 s lease and lapses only when two consecutive beats fail, so a restart
# must keep the listener closed for well under 30 s. This is that period less the restart, with margin. It comes
# from the lease, not from the code under test.
LISTENER_CLOSED_LIMIT = 20


def _wait_until_healthy(child: subprocess.Popen[str], port: int) -> None:
    # Start-up is not what the caller measures: the bound only stops a hung child.
    deadline = time.monotonic() + 60
    while child.poll() is None and time.monotonic() < deadline:
        try:
            with closing(HTTPConnection("127.0.0.1", port, timeout=5)) as probe:
                probe.request("GET", "/healthz")
                if probe.getresponse().status == 200:
                    return
        except OSError:
            pass
        time.sleep(0.05)
    if child.poll() is None:
        child.kill()
    pytest.fail(f"serve did not become healthy:\n{child.communicate()[1]}")


def test_sigterm_with_an_open_event_stream_does_not_hold_the_listener_closed(workdir, database, credentials):
    """uvicorn closes its listener on SIGTERM, then waits for open connections.

    `/v1/events` ignores shutdown for the rest of its 60 s lifetime, so without a grace limit one open stream kept
    the listener closed for up to a minute on every restart. The disposable HTTP child of the other process tests
    sets its own 3 s limit (`http_server_fixture.py`); only the real `serve` path shows the value production runs.
    """
    environ = write_dsn(workdir, database)
    with socket.socket() as reserved:
        reserved.bind(("127.0.0.1", 0))
        port = reserved.getsockname()[1]
    config = write_config(workdir, enabled=True, port=port)
    with subprocess.Popen(
        [sys.executable, "-I", "-m", "agent_chat.admin", "serve", "--config", config],
        env={**os.environ, **environ}, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
    ) as child:
        try:
            _wait_until_healthy(child, port)
            with closing(HTTPConnection("127.0.0.1", port, timeout=5)) as client:
                client.request("GET", "/v1/events", headers={"Authorization": "Bearer " + credentials.operator})
                response = client.getresponse()
                assert response.status == 200
                # The stream is open and past its authority check, so the drain has a connection to wait for.
                assert (response.readline(), response.readline()) == (b": connected\n", b"\n")
                child.send_signal(signal.SIGTERM)
                try:
                    child.communicate(timeout=LISTENER_CLOSED_LIMIT)
                except subprocess.TimeoutExpired:
                    child.kill()
                    _, stderr = child.communicate()
                    pytest.fail(f"serve still held its listener {LISTENER_CLOSED_LIMIT} s after SIGTERM:\n{stderr}")
        finally:
            if child.poll() is None:
                child.kill()


def test_serve_honours_a_custom_credential_name(workdir, no_listener):
    environ = write_dsn(workdir, SECRET_DSN, name="custom-dsn")
    config = write_config(workdir, enabled=True, dsn_credential="custom-dsn")
    assert run(["serve", "--config", config], environ=environ)[0] == 0
    assert len(no_listener) == 1


def test_serve_does_not_connect_to_the_database_at_startup(workdir, no_listener, monkeypatch):
    def refuse(*_args, **_kwargs):
        raise AssertionError("serve connected to the database")

    monkeypatch.setattr("agent_chat.api.connect", refuse)
    monkeypatch.setattr(admin, "connect", refuse)
    environ = write_dsn(workdir, SECRET_DSN)
    assert run(["serve", "--config", write_config(workdir, enabled=True)], environ=environ)[0] == 0


def test_database_failure_is_coded_and_hides_connection_details(workdir, monkeypatch):
    # A zero budget is the single attempt without a waiting line, as before the wait existed.
    monkeypatch.setattr(admin, "MIGRATE_WAIT_SECONDS", 0)
    environ = write_dsn(workdir, SECRET_DSN)
    code, out, err = run(["migrate", "--config", write_config(workdir)], environ=environ)
    assert (code, out, err) == (1, "", "sessionyard-admin: DATABASE_UNAVAILABLE\n")
    assert "secret" not in err and "nonexistent" not in err


def test_migrate_is_idempotent_on_a_fresh_database(workdir, database):
    environ = write_dsn(workdir, database)
    config = write_config(workdir)
    assert run(["migrate", "--config", config], environ=environ) == (
        0, "applied=1,2,3,4,5,6,7,8,9,10,11,12,13,14,15,16,17,18,19,20,21 current=21\n", ""
    )
    assert run(["migrate", "--config", config], environ=environ) == (0, "applied=none current=21\n", "")
    with connect(database) as db:
        assert [row["version"] for row in db.execute(
            "SELECT version FROM agent_chat.schema_migrations ORDER BY version"
        )] == [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21]


def test_migrate_reports_a_schema_mismatch_by_code(workdir, database):
    environ = write_dsn(workdir, database)
    config = write_config(workdir)
    assert run(["migrate", "--config", config], environ=environ)[0] == 0
    with connect(database) as db:
        db.execute("UPDATE agent_chat.schema_migrations SET digest = repeat('0', 64) WHERE version = 1")
    assert run(["migrate", "--config", config], environ=environ) == (1, "", "sessionyard-admin: SCHEMA_MISMATCH\n")


def test_a_database_that_is_not_utf8_is_refused_by_migrate_and_readiness(workdir, postgres_cluster):
    name = "chat_test_ascii_" + uuid4().hex
    dsn = make_conninfo(postgres_cluster, dbname=name)
    environ = write_dsn(workdir, dsn)
    config = write_config(workdir)
    refusal = "sessionyard-admin: DATABASE_ENCODING (server_encoding is SQL_ASCII; create the database with UTF8)\n"
    with connect(postgres_cluster) as admin:
        admin.execute(f"CREATE DATABASE {name} ENCODING 'SQL_ASCII' LOCALE 'C' TEMPLATE template0")
        try:
            for command in (["migrate"], ["migrate", "--check"]):
                assert run([*command, "--config", config], environ=environ) == (1, "", refusal)
            with connect(dsn) as db:
                assert db.execute("SELECT to_regnamespace('agent_chat') IS NULL AS absent").fetchone()["absent"]
                migrate(db)  # An earlier release migrated such a database.
            with TestClient(create_app(dsn, enabled=True)) as client:
                answer = client.get("/readyz")
            assert (answer.status_code, answer.json()["error"]["code"]) == (503, "DATABASE_ENCODING")
        finally:
            admin.execute(f"DROP DATABASE {name} WITH (FORCE)")


def _record_legacy_digests(database):
    with connect(database) as db:
        for version in sorted(storage.LEGACY_DIGESTS):
            db.execute(
                "UPDATE agent_chat.schema_migrations SET digest = %s WHERE version = %s",
                (min(storage.LEGACY_DIGESTS[version]), version),
            )


def test_a_reviewed_legacy_digest_is_accepted_and_left_in_place(workdir, database):
    environ = write_dsn(workdir, database)
    config = write_config(workdir)
    assert run(["migrate", "--config", config], environ=environ)[0] == 0
    _record_legacy_digests(database)
    assert run(["migrate", "--config", config], environ=environ) == (0, "applied=none current=21\n", "")
    with connect(database) as db:
        recorded = {
            row["version"]: row["digest"]
            for row in db.execute("SELECT version, digest FROM agent_chat.schema_migrations")
        }
        assert {version: recorded[version] for version in storage.LEGACY_DIGESTS} == {
            version: min(digests) for version, digests in storage.LEGACY_DIGESTS.items()
        }


def test_an_unreviewed_digest_is_refused_on_a_version_with_legacy_values(workdir, database):
    environ = write_dsn(workdir, database)
    config = write_config(workdir)
    assert run(["migrate", "--config", config], environ=environ)[0] == 0
    with connect(database) as db:
        db.execute("UPDATE agent_chat.schema_migrations SET digest = repeat('0', 64) WHERE version = 9")
    assert run(["migrate", "--config", config], environ=environ) == (1, "", "sessionyard-admin: SCHEMA_MISMATCH\n")


def test_a_legacy_digest_recorded_for_another_version_is_refused(workdir, database):
    environ = write_dsn(workdir, database)
    config = write_config(workdir)
    assert run(["migrate", "--config", config], environ=environ)[0] == 0
    with connect(database) as db:
        db.execute(
            "UPDATE agent_chat.schema_migrations SET digest = %s WHERE version = 9",
            (min(storage.LEGACY_DIGESTS[11]),),
        )
    assert run(["migrate", "--config", config], environ=environ) == (1, "", "sessionyard-admin: SCHEMA_MISMATCH\n")


_REVIEWED_LEGACY_DIGESTS = {
    9: "39ba29970ae65754207d4ef985715aea1fad9c3b8b5b6cbe7789de7170ebb2ab",
    11: "e4e5ea6f47acebb4d33b226651f613fdabe36ce443ac907c1a6066d3c15bda29",
}


def test_the_legacy_map_is_exactly_the_two_reviewed_digests():
    assert {version: sorted(values) for version, values in storage.LEGACY_DIGESTS.items()} == {
        version: [digest] for version, digest in _REVIEWED_LEGACY_DIGESTS.items()
    }


def test_a_legacy_prefix_still_applies_the_pending_migrations(workdir, database, monkeypatch):
    environ = write_dsn(workdir, database)
    config = write_config(workdir)
    with monkeypatch.context() as patch:
        patch.setattr(storage, "MIGRATIONS", storage.MIGRATIONS[:9])
        assert run(["migrate", "--config", config], environ=environ)[0] == 0
    with connect(database) as db:
        db.execute(
            "UPDATE agent_chat.schema_migrations SET digest = %s WHERE version = 9",
            (_REVIEWED_LEGACY_DIGESTS[9],),
        )
    assert run(["migrate", "--config", config], environ=environ) == (
        0, "applied=10,11,12,13,14,15,16,17,18,19,20,21 current=21\n", ""
    )
    with connect(database) as db:
        recorded = {row["version"]: row["digest"]
                    for row in db.execute("SELECT version, digest FROM agent_chat.schema_migrations")}
    assert recorded[9] == _REVIEWED_LEGACY_DIGESTS[9]
    assert recorded[10] == _digest("010_quota_backfill.sql")
    assert recorded[11] == _digest("011_roles_and_work.sql")
    assert recorded[12] == _digest("012_session_model.sql")
    assert recorded[13] == _digest("013_delivery_attempts.sql")
    assert recorded[14] == _digest("014_antigravity_vibe_harness_admission.sql")
    assert recorded[15] == _digest("015_connection_key.sql")
    assert recorded[16] == _digest("016_open_harness_names.sql")
    assert recorded[17] == _digest("017_delivery_attempt_messages.sql")
    assert recorded[18] == _digest("018_connection_key_history_index.sql")
    assert recorded[19] == _digest("019_connection_key_owners.sql")
    assert recorded[20] == _digest("020_principal_quotas.sql")
    assert recorded[21] == _digest("021_instance_wake_ready.sql")


def test_an_interior_gap_in_the_ledger_is_refused(workdir, database):
    environ = write_dsn(workdir, database)
    config = write_config(workdir)
    assert run(["migrate", "--config", config], environ=environ)[0] == 0
    with connect(database) as db:
        db.execute("DELETE FROM agent_chat.schema_migrations WHERE version = 5")
    assert run(["migrate", "--config", config], environ=environ) == (1, "", "sessionyard-admin: SCHEMA_MISMATCH\n")


def test_legacy_digests_swapped_between_versions_are_refused(workdir, database):
    environ = write_dsn(workdir, database)
    config = write_config(workdir)
    assert run(["migrate", "--config", config], environ=environ)[0] == 0
    with connect(database) as db:
        db.execute("UPDATE agent_chat.schema_migrations SET digest = %s WHERE version = 9",
                   (_REVIEWED_LEGACY_DIGESTS[11],))
        db.execute("UPDATE agent_chat.schema_migrations SET digest = %s WHERE version = 11",
                   (_REVIEWED_LEGACY_DIGESTS[9],))
    assert run(["migrate", "--config", config], environ=environ) == (1, "", "sessionyard-admin: SCHEMA_MISMATCH\n")


def _digest(name):
    return sha256((Path(admin.__file__).parent / name).read_bytes()).hexdigest()


def _reviewed(*lines):
    return "reviewed=" + sha256("".join(f"{line}\n" for line in lines).encode()).hexdigest()


def test_migrate_check_lists_every_pending_file_with_its_digest_and_creates_nothing(workdir, database):
    environ = write_dsn(workdir, database)
    code, out, err = run(["migrate", "--config", write_config(workdir), "--check"], environ=environ)
    assert (code, err) == (0, "")
    lines = [f"{version} {name} sha256={_digest(name)}" for version, name in enumerate(storage.MIGRATIONS, 1)]
    # The reviewed digest is the sha256 of the exact pending lines, each followed by a newline.
    assert out.splitlines() == ["pending=21", *lines, _reviewed(*lines)]
    with connect(database) as db:
        assert db.execute("SELECT 1 FROM pg_namespace WHERE nspname = 'agent_chat'").fetchone() is None


def test_migrate_check_lists_only_the_pending_files_and_applies_none_of_them(workdir, database, monkeypatch):
    environ = write_dsn(workdir, database)
    config = write_config(workdir)
    with connect(database) as db, monkeypatch.context() as patch:
        patch.setattr(storage, "MIGRATIONS", storage.MIGRATIONS[:8])
        storage.migrate(db)
    code, out, err = run(["migrate", "--config", config, "--check"], environ=environ)
    assert (code, err) == (0, "")
    line9 = f"9 009_pm_mark.sql sha256={_digest('009_pm_mark.sql')}"
    line10 = f"10 010_quota_backfill.sql sha256={_digest('010_quota_backfill.sql')}"
    line11 = f"11 011_roles_and_work.sql sha256={_digest('011_roles_and_work.sql')}"
    line12 = f"12 012_session_model.sql sha256={_digest('012_session_model.sql')}"
    line13 = f"13 013_delivery_attempts.sql sha256={_digest('013_delivery_attempts.sql')}"
    name14 = "014_antigravity_vibe_harness_admission.sql"
    line14 = f"14 {name14} sha256={_digest(name14)}"
    line15 = f"15 015_connection_key.sql sha256={_digest('015_connection_key.sql')}"
    line16 = f"16 016_open_harness_names.sql sha256={_digest('016_open_harness_names.sql')}"
    line17 = f"17 017_delivery_attempt_messages.sql sha256={_digest('017_delivery_attempt_messages.sql')}"
    line18 = f"18 018_connection_key_history_index.sql sha256={_digest('018_connection_key_history_index.sql')}"
    line19 = f"19 019_connection_key_owners.sql sha256={_digest('019_connection_key_owners.sql')}"
    line20 = f"20 020_principal_quotas.sql sha256={_digest('020_principal_quotas.sql')}"
    line21 = f"21 021_instance_wake_ready.sql sha256={_digest('021_instance_wake_ready.sql')}"
    lines = (line9, line10, line11, line12, line13, line14, line15, line16, line17, line18, line19, line20, line21)
    assert out.splitlines() == ["pending=13", *lines, _reviewed(*lines)]
    with connect(database) as db:
        assert [row["version"] for row in db.execute("SELECT version FROM agent_chat.schema_migrations")] == [
            1, 2, 3, 4, 5, 6, 7, 8,
        ]
        table = db.execute("SELECT to_regclass('agent_chat.room_pm') AS name").fetchone()
        assert table is not None and table["name"] is None
    # What the check listed is what the apply then runs.
    assert run(["migrate", "--config", config], environ=environ) == (
        0, "applied=9,10,11,12,13,14,15,16,17,18,19,20,21 current=21\n", ""
    )


def _reviewed_digest(environ, config):
    code, out, err = run(["migrate", "--config", config, "--check"], environ=environ)
    assert (code, err) == (0, "")
    return [line for line in out.splitlines() if line.startswith("reviewed=")]


def test_the_reviewed_digest_changes_with_the_content_the_set_and_the_order_of_the_migrations(
    workdir, database, monkeypatch
):
    environ = write_dsn(workdir, database)
    config = write_config(workdir)
    baseline = _reviewed_digest(environ, config)
    assert len(baseline) == 1
    assert _reviewed_digest(environ, config) == baseline  # stable across runs
    # A private copy of the migration files, so one can change without touching the source tree.
    copy = workdir / "migrations"
    copy.mkdir()
    for name in storage.MIGRATIONS:
        (copy / name).write_bytes((Path(storage.__file__).parent / name).read_bytes())
    monkeypatch.setattr(storage, "__file__", str(copy / "storage.py"))
    assert _reviewed_digest(environ, config) == baseline  # the copy is the same set
    # One byte in one file.
    (copy / "003_harness_admission.sql").write_bytes((copy / "003_harness_admission.sql").read_bytes() + b"\n")
    changed = _reviewed_digest(environ, config)
    assert len(changed) == 1 and changed != baseline
    (copy / "003_harness_admission.sql").write_bytes(
        (Path(admin.__file__).parent / "003_harness_admission.sql").read_bytes()
    )
    # A migration file added to the set.
    (copy / "010_extra.sql").write_text("SELECT 1;\n", encoding="utf-8")
    monkeypatch.setattr(storage, "MIGRATIONS", (*storage.MIGRATIONS, "010_extra.sql"))
    added = _reviewed_digest(environ, config)
    assert len(added) == 1 and added not in (baseline, changed)
    # The same files in another order.
    monkeypatch.setattr(storage, "MIGRATIONS", (storage.MIGRATIONS[1], storage.MIGRATIONS[0], *storage.MIGRATIONS[2:]))
    reordered = _reviewed_digest(environ, config)
    assert len(reordered) == 1 and reordered not in (baseline, changed, added)


def _schema_state(database):
    with connect(database) as db:
        schema = db.execute("SELECT 1 FROM pg_namespace WHERE nspname = 'agent_chat'").fetchone()
        if schema is None:
            return None
        return [row["version"] for row in db.execute(
            "SELECT version FROM agent_chat.schema_migrations ORDER BY version"
        )]


def _apply_reviewed(environ, config, line):
    return run(["migrate", "--config", config, "--reviewed", line.removeprefix("reviewed=")], environ=environ)


def test_migrate_applies_when_the_reviewed_digest_matches_the_pending_set(workdir, database, monkeypatch):
    environ = write_dsn(workdir, database)
    config = write_config(workdir)
    with connect(database) as db, monkeypatch.context() as patch:
        patch.setattr(storage, "MIGRATIONS", storage.MIGRATIONS[:8])
        storage.migrate(db)
    (digest,) = _reviewed_digest(environ, config)
    code, out, err = _apply_reviewed(environ, config, digest)
    assert (code, out, err) == (0, "applied=9,10,11,12,13,14,15,16,17,18,19,20,21 current=21\n", "")
    assert _schema_state(database) == [
        1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21,
    ]


def test_migrate_refuses_a_mismatching_reviewed_digest_without_running_any_ddl(workdir, database):
    environ = write_dsn(workdir, database)
    config = write_config(workdir)
    for wrong in ("0" * 64, sha256(b"").hexdigest()):
        code, out, err = run(["migrate", "--config", config, "--reviewed", wrong], environ=environ)
        assert (code, out, err) == (1, "", "sessionyard-admin: REVIEW_MISMATCH\n")
        assert wrong not in err
        # Even the bookkeeping schema stays absent: the refusal comes before any DDL.
        assert _schema_state(database) is None


def test_migrate_refuses_when_a_migration_is_added_between_the_check_and_the_apply(workdir, database, monkeypatch):
    environ = write_dsn(workdir, database)
    config = write_config(workdir)
    with connect(database) as db, monkeypatch.context() as patch:
        patch.setattr(storage, "MIGRATIONS", storage.MIGRATIONS[:5])
        storage.migrate(db)
    (digest,) = _reviewed_digest(environ, config)
    # A deploy lands a new migration after the review: the editable install reads it from the checkout.
    copy = workdir / "migrations"
    copy.mkdir()
    for name in storage.MIGRATIONS:
        (copy / name).write_bytes((Path(storage.__file__).parent / name).read_bytes())
    (copy / "010_extra.sql").write_text("CREATE TABLE agent_chat.unreviewed (id integer);\n", encoding="utf-8")
    monkeypatch.setattr(storage, "__file__", str(copy / "storage.py"))
    monkeypatch.setattr(storage, "MIGRATIONS", (*storage.MIGRATIONS, "010_extra.sql"))
    code, out, err = _apply_reviewed(environ, config, digest)
    assert (code, out, err) == (1, "", "sessionyard-admin: REVIEW_MISMATCH\n")
    assert _schema_state(database) == [1, 2, 3, 4, 5]
    with connect(database) as db:
        row = db.execute("SELECT to_regclass('agent_chat.unreviewed') AS name").fetchone()
        assert row is not None and row["name"] is None


def test_migrate_refuses_a_reviewed_digest_once_the_pending_set_was_applied_elsewhere(workdir, database):
    environ = write_dsn(workdir, database)
    config = write_config(workdir)
    (digest,) = _reviewed_digest(environ, config)
    assert run(["migrate", "--config", config], environ=environ)[0] == 0
    code, out, err = _apply_reviewed(environ, config, digest)
    assert (code, out, err) == (1, "", "sessionyard-admin: REVIEW_MISMATCH\n")
    assert _schema_state(database) == [
        1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21,
    ]


@pytest.mark.parametrize("value", ["", "abc", "A" * 64, "g" * 64, "0" * 63, "0" * 65])
def test_migrate_rejects_a_malformed_reviewed_digest_as_usage(workdir, value):
    code, out, err = run(["migrate", "--config", write_config(workdir), "--reviewed", value])
    assert (code, out, err) == (2, "", "sessionyard-admin: USAGE (see --help)\n")


def test_migrate_check_prints_pending_zero_when_current(workdir, database):
    environ = write_dsn(workdir, database)
    config = write_config(workdir)
    assert run(["migrate", "--config", config], environ=environ)[0] == 0
    assert run(["migrate", "--config", config, "--check"], environ=environ) == (0, "pending=0\n", "")


def test_migrate_check_reports_a_schema_mismatch_by_code(workdir, database):
    environ = write_dsn(workdir, database)
    config = write_config(workdir)
    assert run(["migrate", "--config", config], environ=environ)[0] == 0
    with connect(database) as db:
        db.execute("UPDATE agent_chat.schema_migrations SET digest = repeat('0', 64) WHERE version = 1")
    assert run(["migrate", "--config", config, "--check"], environ=environ) == (
        1, "", "sessionyard-admin: SCHEMA_MISMATCH\n",
    )


def test_migrate_check_takes_the_migration_lock(workdir, database):
    environ = write_dsn(workdir, database)
    config = write_config(workdir)
    with connect(database) as holder:
        holder.execute("BEGIN")
        holder.execute("SELECT pg_advisory_xact_lock(617204831095)")
        # connect() bounds lock waits at 3s; a second migrator cannot proceed while the lock is held.
        code, out, err = run(["migrate", "--config", config, "--check"], environ=environ)
        holder.execute("ROLLBACK")
    assert (code, out) == (1, "")
    assert err == "sessionyard-admin: DATABASE_UNAVAILABLE\n"


def test_concurrent_migrate_reports_applied_once(workdir, database, monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    environ = write_dsn(workdir, database)
    config = write_config(workdir)
    barrier = threading.Barrier(2, timeout=10.0)
    real_migrate = admin.migrate

    def synced_migrate(db, *, check=False, reviewed=None):
        barrier.wait()
        return real_migrate(db, check=check, reviewed=reviewed)

    monkeypatch.setattr(admin, "migrate", synced_migrate)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: run(["migrate", "--config", config], environ=environ), range(2)))
    assert [(code, err) for code, _, err in results] == [(0, ""), (0, "")]
    assert sorted(out for _, out, _ in results) == [APPLIED_ALL, "applied=none current=21\n"]


def test_prune_on_an_empty_database_stops_after_one_batch(workdir, db, database):
    environ = write_dsn(workdir, database)
    assert run(["prune", "--config", write_config(workdir)], environ=environ) == (
        0,
        "batches=1 events=0 redacted=0 deleted=0 ended_instances=0 memberships=0 expired_undelivered=0 "
        "reservations=0 delivery_batches=0 browser_sessions=0 room_state=0 principal_toggle_ledger=0\n",
        "",
    )


def test_prune_removes_expired_rows_and_terminates(workdir, db, database, actors):
    room, sender, _, _ = actors
    message = publish(db, sender, room, uuid4(), Publication(kind="message", body="expired body"))
    db.execute(
        "UPDATE agent_chat.messages SET expires_at = clock_timestamp() - interval '1 hour' WHERE id = %s",
        (message["id"],),
    )
    db.execute(
        "UPDATE agent_chat.events SET created_at = clock_timestamp() - interval '721 hours' WHERE message_id = %s",
        (message["id"],),
    )
    environ = write_dsn(workdir, database)
    code, out, err = run(["prune", "--config", write_config(workdir), "--limit", "1"], environ=environ)
    assert (code, err) == (0, "")
    fields = dict(part.split("=") for part in out.split())
    assert int(fields["events"]) == 1 and int(fields["redacted"]) == 1 and int(fields["deleted"]) == 1
    assert "expired body" not in out
    assert db.execute("SELECT count(*) AS n FROM agent_chat.messages").fetchone()["n"] == 0


def test_prune_is_bounded_by_max_batches(workdir, database, monkeypatch):
    calls = []

    def always_removes(_db, limit):
        calls.append(limit)
        return {
            "events": 1, "redacted": 2, "deleted": 3, "ended_instances": 4, "memberships": 5, "expired_undelivered": 6,
            "reservations": 7, "delivery_batches": 8, "browser_sessions": 9, "room_state": 10,
            "principal_toggle_ledger": 11,
        }

    monkeypatch.setattr(retention, "prune", always_removes)
    environ = write_dsn(workdir, database)
    code, out, _ = run(
        ["prune", "--config", write_config(workdir), "--limit", "7", "--max-batches", "3"], environ=environ
    )
    # The original keys keep their order: the journal line is read by key with LogQL.
    assert (code, out) == (
        0,
        "batches=3 events=3 redacted=6 deleted=9 ended_instances=12 memberships=15 expired_undelivered=18 "
        "reservations=21 delivery_batches=24 browser_sessions=27 room_state=30 principal_toggle_ledger=33\n",
    )
    assert calls == [7, 7, 7]


def test_prune_stops_on_the_first_empty_batch(workdir, database, monkeypatch):
    keys = (
        "events", "redacted", "deleted", "ended_instances", "memberships", "expired_undelivered",
        "reservations", "delivery_batches", "browser_sessions", "room_state", "principal_toggle_ledger",
    )
    quiet = dict.fromkeys(keys, 0)
    results = iter([{**quiet, "events": 2, "expired_undelivered": 1}, quiet])
    monkeypatch.setattr(retention, "prune", lambda _db, limit: next(results))
    environ = write_dsn(workdir, database)
    assert run(["prune", "--config", write_config(workdir)], environ=environ)[1] == (
        "batches=2 events=2 redacted=0 deleted=0 ended_instances=0 memberships=0 expired_undelivered=1 "
        "reservations=0 delivery_batches=0 browser_sessions=0 room_state=0 principal_toggle_ledger=0\n"
    )


def test_prune_drains_auxiliary_rows_within_the_batch_budget(workdir, db, database, actors):
    _, _, _, operator = actors
    for index in range(3):
        db.execute(
            "INSERT INTO agent_chat.browser_sessions(token_hash, principal_id, expires_at) "
            "VALUES (%s, %s, clock_timestamp() - interval '1 hour')",
            (sha256(f"expired-{index}".encode()).hexdigest(), operator.principal_id),
        )
    environ = write_dsn(workdir, database)
    code, out, err = run(
        ["prune", "--config", write_config(workdir), "--limit", "1", "--max-batches", "10"], environ=environ
    )
    assert (code, err) == (0, "")
    fields = dict(part.split("=") for part in out.split())
    assert int(fields["browser_sessions"]) == 3
    assert db.execute("SELECT count(*) AS n FROM agent_chat.browser_sessions").fetchone()["n"] == 0


@pytest.mark.parametrize("flags", [["--limit", "0"], ["--limit", "1001"], ["--max-batches", "0"], ["--limit", "x"]])
def test_prune_rejects_out_of_range_bounds_before_reading_the_dsn(workdir, flags):
    code, out, err = run(["prune", "--config", write_config(workdir), *flags])
    assert (code, out) == (2, "")
    assert err.startswith("sessionyard-admin: USAGE")


def test_module_entry_point_prints_usage_without_a_traceback():
    result = subprocess.run(
        [sys.executable, "-I", "-m", "agent_chat.admin", "--help"],
        capture_output=True, text=True, timeout=60, check=False,
    )
    assert result.returncode == 0
    assert "serve" in result.stdout and "Traceback" not in result.stderr
    failure = subprocess.run(
        [sys.executable, "-I", "-m", "agent_chat.admin", "serve"],
        capture_output=True, text=True, timeout=60, check=False,
    )
    assert failure.returncode == 2
    assert failure.stderr == "sessionyard-admin: USAGE (see --help)\n"


# The limits of an applying `migrate`. The request limit is lowered instead of waiting for the real 5 s.


@pytest.fixture
def pending_statement(workdir, database, monkeypatch):
    """Apply the shipped migrations, then return a function that makes one synthetic SQL text the only pending one."""
    environ = write_dsn(workdir, database)
    argv = ["migrate", "--config", write_config(workdir)]
    assert run(argv, environ=environ)[0] == 0
    copy = workdir / "migrations"
    copy.mkdir()
    for name in storage.MIGRATIONS:
        (copy / name).write_bytes((Path(storage.__file__).parent / name).read_bytes())
    monkeypatch.setattr(storage, "STATEMENT_TIMEOUT_MS", 300)

    def migrate_with(sql):
        (copy / "022_synthetic.sql").write_text(sql, encoding="utf-8")
        monkeypatch.setattr(storage, "__file__", str(copy / "storage.py"))
        monkeypatch.setattr(storage, "MIGRATIONS", (*storage.MIGRATIONS, "022_synthetic.sql"))
        return run(argv, environ=environ)

    return migrate_with


def test_migrate_statement_outlasts_the_request_limit_and_keeps_the_lock_limit(pending_statement, database):
    result = pending_statement(
        """CREATE TABLE agent_chat.synthetic_limits AS SELECT
        current_setting('statement_timeout') AS statement, current_setting('lock_timeout') AS lock;
        SELECT pg_sleep(0.6);"""
    )
    assert result == (0, "applied=22 current=22\n", "")
    with connect(database) as db:
        assert db.execute("SELECT * FROM agent_chat.synthetic_limits").fetchall() == [
            {"statement": "10min", "lock": "3s"}
        ]


def test_migrate_statement_timeout_has_its_own_code_and_applies_nothing(pending_statement, database, monkeypatch):
    monkeypatch.setattr(admin, "MIGRATE_STATEMENT_TIMEOUT_MS", 200)
    result = pending_statement("CREATE TABLE agent_chat.synthetic (id integer); SELECT pg_sleep(30);")
    assert result == (1, "", "sessionyard-admin: MIGRATE_TIMEOUT (statement)\n")
    assert _schema_state(database) == list(range(1, 22))
    with connect(database) as db:
        found = db.execute("SELECT to_regclass('agent_chat.synthetic') AS name").fetchone()
        assert found is not None and found["name"] is None


def test_migrate_lock_timeout_has_its_own_code(pending_statement, database, monkeypatch):
    monkeypatch.setattr(admin, "LOCK_TIMEOUT_MS", 200)
    with connect(database) as holder, holder.transaction():
        holder.execute("LOCK TABLE agent_chat.rooms IN ACCESS SHARE MODE")
        result = pending_statement("ALTER TABLE agent_chat.rooms ADD COLUMN synthetic integer;")
    assert result == (1, "", "sessionyard-admin: MIGRATE_TIMEOUT (lock wait)\n")
    assert _schema_state(database) == list(range(1, 22))


# Principal provisioning. A name maps to uuid5(PRINCIPAL_NAMESPACE, name); the schema stores no name.


def ensure(workdir, database, token, *flags, name="alpha"):
    argv = ["principal", "ensure", "--config", write_config(workdir), "--name", name, *flags]
    return run(argv, environ=write_dsn(workdir, database), stdin=token + "\n")


def revoke(workdir, database, name="alpha"):
    argv = ["principal", "revoke", "--config", write_config(workdir), "--name", name]
    return run(argv, environ=write_dsn(workdir, database))


def expected_id(name):
    return uuid5(admin.PRINCIPAL_NAMESPACE, name)


def row(db, name="alpha"):
    return db.execute("SELECT * FROM agent_chat.principals WHERE id = %s", (expected_id(name),)).fetchone()


def is_member(db, name="alpha"):
    return (
        db.execute(
            """SELECT 1 FROM agent_chat.principal_rooms pr JOIN agent_chat.rooms r ON r.id = pr.room_id
            WHERE pr.principal_id = %s AND r.slug = 'homelab'""",
            (expected_id(name),),
        ).fetchone()
        is not None
    )


AGENT = ("--kind", "agent", "--host", "node-a", "--harness", "pi")


def test_namespace_and_id_derivation_are_pinned():
    # Changing the namespace would orphan every provisioned principal.
    assert admin.PRINCIPAL_NAMESPACE == UUID("6b5a50e4-028b-4409-874a-46b9e4a3b372")
    assert expected_id("alpha") == uuid5(UUID("6b5a50e4-028b-4409-874a-46b9e4a3b372"), "alpha")
    assert admin._principal_id("alpha") == admin._principal_id("alpha") != admin._principal_id("beta")


def test_ensure_creates_an_agent_that_authenticates_and_joins_homelab(workdir, db, database):
    token = secrets.token_hex(32)
    code, out, err = ensure(workdir, database, token, *AGENT)
    assert (code, err) == (0, "")
    assert out == f"alpha {expected_id('alpha')} created\n"
    stored = row(db)
    assert (stored["kind"], stored["host"], stored["harness"], stored["producer"], stored["revoked"]) == (
        "agent",
        "node-a",
        "pi",
        None,
        False,
    )
    assert stored["credential_hash"] == sha256(token.encode()).hexdigest()
    assert authenticate(db, token, registration=True).principal_id == expected_id("alpha")
    with pytest.raises(ChatError, match="^UNAUTHENTICATED$"):
        authenticate(db, token)  # an agent token is not an operator token
    assert is_member(db)


def test_ensure_creates_an_operator(workdir, db, database):
    token = secrets.token_hex(32)
    code, out, _ = ensure(workdir, database, token, "--kind", "operator", name="ops.admin")
    assert (code, out) == (0, f"ops.admin {expected_id('ops.admin')} created\n")
    assert authenticate(db, token).principal_id == expected_id("ops.admin")
    assert is_member(db, "ops.admin")


def test_ensure_is_unchanged_on_repeat(workdir, db, database):
    token = secrets.token_hex(32)
    ensure(workdir, database, token, *AGENT)
    before = row(db)
    assert ensure(workdir, database, token, *AGENT)[1] == f"alpha {expected_id('alpha')} unchanged\n"
    assert row(db) == before
    assert db.execute("SELECT count(*) AS n FROM agent_chat.principal_rooms").fetchone()["n"] == 1


def test_ensure_rotates_the_token_and_clears_revocation(workdir, db, database):
    old, new = secrets.token_hex(32), secrets.token_hex(32)
    ensure(workdir, database, old, *AGENT)
    assert revoke(workdir, database)[0] == 0
    assert ensure(workdir, database, new, *AGENT)[1] == f"alpha {expected_id('alpha')} rotated\n"
    assert row(db)["revoked"] is False
    assert authenticate(db, new, registration=True).principal_id == expected_id("alpha")
    with pytest.raises(ChatError, match="^UNAUTHENTICATED$"):
        authenticate(db, old, registration=True)


def test_ensure_restores_a_revoked_principal_with_the_same_token(workdir, db, database):
    token = secrets.token_hex(32)
    ensure(workdir, database, token, *AGENT)
    revoke(workdir, database)
    assert ensure(workdir, database, token, *AGENT)[1] == f"alpha {expected_id('alpha')} restored\n"
    assert authenticate(db, token, registration=True).principal_id == expected_id("alpha")


def test_ensure_restores_membership_removed_out_of_band(workdir, db, database):
    token = secrets.token_hex(32)
    ensure(workdir, database, token, *AGENT)
    db.execute("DELETE FROM agent_chat.principal_rooms WHERE principal_id = %s", (expected_id("alpha"),))
    assert ensure(workdir, database, token, *AGENT)[1].endswith(" unchanged\n")
    assert is_member(db)


@pytest.mark.parametrize("harness", ["deepseek", "opencode", "antigravity", "vibe"])
def test_ensure_admits_the_later_harnesses(workdir, db, database, harness):
    code, out, err = ensure(
        workdir, database, secrets.token_hex(32), "--kind", "agent", "--host", "node-a", "--harness", harness
    )
    assert (code, err) == (0, "")
    assert out == f"alpha {expected_id('alpha')} created\n"
    assert (row(db)["kind"], row(db)["harness"], row(db)["revoked"]) == ("agent", harness, False)
    assert is_member(db)


@pytest.mark.parametrize(
    "flags",
    [
        ("--kind", "operator"),
        ("--kind", "agent", "--host", "other", "--harness", "pi"),
        ("--kind", "agent", "--host", "node-a", "--harness", "codex"),
    ],
)
def test_ensure_refuses_a_different_shape_under_the_same_name(workdir, db, database, flags):
    token = secrets.token_hex(32)
    ensure(workdir, database, token, *AGENT)
    before = row(db)
    code, out, err = ensure(workdir, database, secrets.token_hex(32), *flags)
    assert (code, out, err) == (1, "", "sessionyard-admin: PRINCIPAL_CONFLICT\n")
    assert row(db) == before


def test_ensure_refuses_a_token_used_by_another_principal(workdir, db, database):
    token = secrets.token_hex(32)
    ensure(workdir, database, token, *AGENT, name="alpha")
    code, out, err = ensure(workdir, database, token, *AGENT, name="beta")
    assert (code, out, err) == (1, "", "sessionyard-admin: TOKEN_IN_USE\n")
    assert row(db, "beta") is None
    # Rotation onto a token another principal owns is refused and changes nothing.
    other = secrets.token_hex(32)
    ensure(workdir, database, other, *AGENT, name="gamma")
    before = row(db, "gamma")
    assert ensure(workdir, database, token, *AGENT, name="gamma")[2] == "sessionyard-admin: TOKEN_IN_USE\n"
    assert row(db, "gamma") == before


@pytest.mark.parametrize(
    "token",
    [
        "",
        "short",
        "A" * 64,
        "g" * 64,
        "a" * 63,
        "a" * 65,
        "a" * 64 + "\n\n",
        " " + "a" * 64,
        "a" * 64 + " ",
        "a" * 64 + "\r\n",
    ],
)
def test_ensure_rejects_a_malformed_stdin_token(workdir, db, database, token):
    code, out, err = run(
        ["principal", "ensure", "--config", write_config(workdir), "--name", "alpha", *AGENT],
        environ=write_dsn(workdir, database),
        stdin=token,
    )
    assert (code, out, err) == (2, "", "sessionyard-admin: TOKEN_INVALID\n")
    assert row(db) is None


def test_ensure_accepts_a_token_without_a_trailing_newline(workdir, db, database):
    token = secrets.token_hex(32)
    code, out, _ = run(
        ["principal", "ensure", "--config", write_config(workdir), "--name", "alpha", *AGENT],
        environ=write_dsn(workdir, database),
        stdin=token,
    )
    assert (code, out) == (0, f"alpha {expected_id('alpha')} created\n")


def test_token_and_digest_never_appear_in_output(workdir, db, database):
    token = secrets.token_hex(32)
    digest = sha256(token.encode()).hexdigest()
    outputs = []
    for step in (
        lambda: ensure(workdir, database, token, *AGENT),
        lambda: ensure(workdir, database, token, *AGENT),
        lambda: ensure(workdir, database, token, *AGENT, name="beta"),
        lambda: ensure(workdir, database, token, "--kind", "operator"),
        lambda: ensure(workdir, database, token[:-1] + "Z", *AGENT),
        lambda: revoke(workdir, database),
    ):
        outputs.extend(step()[1:])
    text = "\n".join(outputs)
    assert token not in text and digest not in text and token[:16] not in text


@pytest.mark.parametrize(
    "flags",
    [
        ("--kind", "agent"),
        ("--kind", "agent", "--host", "node-a"),
        ("--kind", "agent", "--harness", "pi"),
        ("--kind", "agent", "--host", "Bad_Host", "--harness", "pi"),
        ("--kind", "agent", "--host", "node-a", "--harness", ""),
        ("--kind", "agent", "--host", "node-a", "--harness", "Cursor"),
        ("--kind", "agent", "--host", "node-a", "--harness", "1cursor"),
        ("--kind", "agent", "--host", "node-a", "--harness", "a" * 33),
        ("--kind", "agent", "--host", "node-a", "--harness", "cursor\n"),
        ("--kind", "operator", "--host", "node-a"),
        ("--kind", "operator", "--harness", "pi"),
        ("--kind", "producer", "--host", "node-a"),
    ],
)
def test_ensure_mirrors_the_principal_shape(workdir, db, database, flags):
    code, out, err = ensure(workdir, database, secrets.token_hex(32), *flags)
    assert (code, out) == (2, "")
    assert err.startswith("sessionyard-admin: USAGE")
    assert db.execute("SELECT count(*) AS n FROM agent_chat.principals").fetchone()["n"] == 0


def test_producer_provision_rotate_revoke_and_shape_conflicts(workdir, db, database):
    from agent_chat.auth import authenticate_producer

    token, rotated = secrets.token_hex(32), secrets.token_hex(32)
    flags = ("--kind", "producer", "--host", "node-a", "--producer", "validation-lease")
    assert ensure(workdir, database, token, *flags)[0] == 0
    stored = row(db)
    assert (stored["kind"], stored["host"], stored["harness"], stored["producer"]) == (
        "producer", "node-a", None, "validation-lease"
    )
    assert is_member(db)
    assert authenticate_producer(db, token).principal_id == expected_id("alpha")
    with pytest.raises(ChatError, match="^UNAUTHENTICATED$"):
        authenticate(db, token, registration=True)
    assert ensure(workdir, database, token, *flags)[1].endswith(" unchanged\n")
    assert ensure(workdir, database, rotated, *flags)[1].endswith(" rotated\n")
    with pytest.raises(ChatError, match="^UNAUTHENTICATED$"):
        authenticate_producer(db, token)
    assert revoke(workdir, database)[0] == 0
    with pytest.raises(ChatError, match="^UNAUTHENTICATED$"):
        authenticate_producer(db, rotated)
    assert ensure(workdir, database, rotated, *flags)[1].endswith(" restored\n")
    for conflicting in (AGENT, ("--kind", "producer", "--host", "other", "--producer", "validation-lease")):
        code, out, err = ensure(workdir, database, rotated, *conflicting)
        assert (code, out, err) == (1, "", "sessionyard-admin: PRINCIPAL_CONFLICT\n")


@pytest.mark.parametrize(
    "flags",
    [
        ("--kind", "producer", "--producer", "validation-lease"),
        ("--kind", "producer", "--host", "Bad_Host", "--producer", "validation-lease"),
        ("--kind", "producer", "--host", "node-a", "--producer", "Bad_Producer"),
        ("--kind", "producer", "--host", "node-a", "--producer", "validation-lease", "--harness", "pi"),
        (*AGENT, "--producer", "validation-lease"),
        ("--kind", "operator", "--producer", "validation-lease"),
    ],
)
def test_producer_flags_cannot_widen_principal_shape(workdir, db, database, flags):
    code, out, err = ensure(workdir, database, secrets.token_hex(32), *flags)
    assert (code, out) == (2, "")
    assert err.startswith("sessionyard-admin: USAGE")
    assert db.execute("SELECT count(*) AS n FROM agent_chat.principals").fetchone()["n"] == 0


@pytest.mark.parametrize(
    "flags",
    [AGENT, ("--kind", "operator"), ("--kind", "producer", "--host", "node-a", "--producer", "validation-lease")],
)
def test_principal_json_reports_only_granted_metadata(workdir, db, database, flags):
    token = secrets.token_hex(32)
    code, out, err = ensure(workdir, database, token, *flags, "--json")
    room = db.execute("SELECT id FROM agent_chat.rooms WHERE slug = 'homelab'").fetchone()["id"]
    assert code == 0 and err == ""
    assert json.loads(out) == {"principal_id": str(expected_id("alpha")), "room_id": str(room), "outcome": "created"}
    assert token not in out
    assert json.loads(ensure(workdir, database, token, *flags, "--json")[1])["outcome"] == "unchanged"


def test_principal_json_bad_arguments_never_echo_the_token(workdir, db, database):
    token = secrets.token_hex(32)
    code, out, err = ensure(
        workdir, database, token, "--kind", "producer", "--host", "node-a", "--json", "--token", token
    )
    assert (code, out, err) == (2, "", "sessionyard-admin: USAGE (see --help)\n")
    assert token not in out + err
    assert db.execute("SELECT count(*) AS n FROM agent_chat.principals").fetchone()["n"] == 0


@pytest.mark.parametrize("name", ["", "Alpha", "-alpha", ".alpha", "a b", "a/b", "a" * 65, "alpha\n", "ünï"])
def test_principal_names_are_validated(workdir, db, database, name):
    refused = ensure(workdir, database, secrets.token_hex(32), *AGENT, name=name)[2]
    assert refused.startswith("sessionyard-admin: USAGE")
    assert revoke(workdir, database, name)[2].startswith("sessionyard-admin: USAGE")
    assert db.execute("SELECT count(*) AS n FROM agent_chat.principals").fetchone()["n"] == 0


@pytest.mark.parametrize("name", ["a", "alpha", "a.b_c-d", "0" + "x" * 63])
def test_valid_principal_names_are_accepted(workdir, db, database, name):
    assert ensure(workdir, database, secrets.token_hex(32), *AGENT, name=name)[0] == 0


def test_same_name_always_gives_the_same_id_across_processes():
    ids = {
        subprocess.run(
            [sys.executable, "-I", "-c", "from agent_chat.admin import _principal_id; print(_principal_id('alpha'))"],
            capture_output=True, text=True, timeout=60, check=True,
        ).stdout.strip()
        for _ in range(2)
    }
    assert ids == {str(expected_id("alpha"))}


def test_ensure_never_reads_the_token_from_argv(workdir, db, database):
    token = secrets.token_hex(32)
    argv = ["principal", "ensure", "--config", write_config(workdir), "--name", "alpha", *AGENT, "--token", token]
    code, out, err = run(argv, environ=write_dsn(workdir, database), stdin=token)
    assert (code, out, err) == (2, "", "sessionyard-admin: USAGE (see --help)\n")


def test_revoke_blocks_authentication_and_is_idempotent(workdir, db, database):
    token = secrets.token_hex(32)
    ensure(workdir, database, token, *AGENT)
    assert revoke(workdir, database) == (0, f"alpha {expected_id('alpha')} revoked\n", "")
    with pytest.raises(ChatError, match="^UNAUTHENTICATED$"):
        authenticate(db, token, registration=True)
    assert revoke(workdir, database) == (0, f"alpha {expected_id('alpha')} already_revoked\n", "")
    assert row(db)["revoked"] is True
    assert is_member(db)  # history and grants stay


def test_revoke_blocks_an_operator_token(workdir, db, database):
    token = secrets.token_hex(32)
    ensure(workdir, database, token, "--kind", "operator", name="ops")
    revoke(workdir, database, "ops")
    with pytest.raises(ChatError, match="^UNAUTHENTICATED$"):
        authenticate(db, token)


def test_revoke_of_an_unknown_name_is_coded(workdir, db, database):
    assert revoke(workdir, database, "nobody") == (1, "", "sessionyard-admin: PRINCIPAL_NOT_FOUND\n")


def test_revoke_cannot_reach_a_principal_created_outside_the_tool(workdir, db, database, credentials):
    # Names are not stored, so a hand-made principal has no name this tool can resolve.
    assert revoke(workdir, database, "agent")[2] == "sessionyard-admin: PRINCIPAL_NOT_FOUND\n"
    assert db.execute("SELECT count(*) AS n FROM agent_chat.principals WHERE revoked").fetchone()["n"] == 0


def test_revoke_by_id_rejects_invalid_target_arguments_before_database_access(workdir):
    config = write_config(workdir)
    for bad_args in (
        ["principal", "revoke", "--config", config],
        ["principal", "revoke", "--config", config, "--name", "alpha", "--id", str(expected_id("alpha"))],
        ["principal", "revoke", "--config", config, "--id", "not-a-uuid"],
    ):
        assert run(bad_args) == (2, "", "sessionyard-admin: USAGE (see --help)\n")


def test_revoke_by_id_revokes_ensured_and_external_principals_and_browser_sessions(workdir, db, database, credentials):
    config = write_config(workdir)
    environ = write_dsn(workdir, database)
    token = secrets.token_hex(32)
    ensure(workdir, database, token, *AGENT)
    ensured_id = expected_id("alpha")
    assert run(["principal", "revoke", "--config", config, "--id", str(ensured_id)], environ=environ) == (
        0, f"- {ensured_id} revoked\n", ""
    )
    assert run(["principal", "revoke", "--config", config, "--id", str(ensured_id)], environ=environ) == (
        0, f"- {ensured_id} already_revoked\n", ""
    )
    with pytest.raises(ChatError, match="^UNAUTHENTICATED$"):
        authenticate(db, token, registration=True)

    code, listing, err = run(["principal", "list", "--config", config], environ=environ)
    assert (code, err) == (0, "")
    external_id = next(
        line.split()[0]
        for line in listing.splitlines()
        if line.split()[0] != str(ensured_id) and line.split()[1] == "agent"
    )
    assert external_id == str(credentials.principal)
    assert run(["principal", "revoke", "--config", config, "--id", external_id], environ=environ) == (
        0, f"- {external_id} revoked\n", ""
    )
    assert db.execute("SELECT revoked FROM agent_chat.principals WHERE id = %s", (external_id,)).fetchone() == {
        "revoked": True
    }
    with pytest.raises(ChatError, match="^UNAUTHENTICATED$"):
        authenticate(db, credentials.agent, registration=True)

    op_token = secrets.token_hex(32)
    ensure(workdir, database, op_token, "--kind", "operator", name="op-id")
    op_session = browser.login(db, op_token).token
    other_session = browser.login(db, credentials.operator).token
    op_id = expected_id("op-id")
    assert run(["principal", "revoke", "--config", config, "--id", str(op_id)], environ=environ) == (
        0, f"- {op_id} revoked\n", ""
    )
    with pytest.raises(ChatError, match="^UNAUTHENTICATED$"):
        browser.authenticate_cookie(db, op_session)
    assert browser.authenticate_cookie(db, other_session)

    missing = uuid4()
    assert run(["principal", "revoke", "--config", config, "--id", str(missing)], environ=environ) == (
        1, "", "sessionyard-admin: PRINCIPAL_NOT_FOUND\n"
    )


def test_principal_help_documents_rotation_vs_revocation(capsys):
    assert run(["principal", "ensure", "--help"]) == (0, "", "")
    ensure_help = " ".join(capsys.readouterr().out.split())
    assert run(["principal", "revoke", "--help"]) == (0, "", "")
    revoke_help = " ".join(capsys.readouterr().out.split())
    assert "Rotating or restoring a principal ends its browser sessions." in ensure_help
    assert "Rotating an active agent token keeps its running instances live" in ensure_help
    assert "clearing revocation on a revoked agent principal (same token or new) ends any unended instances" in (
        ensure_help
    )
    assert "Ends active instances and browser sessions" in revoke_help


def test_revoke_and_restore_end_active_instances_while_rotation_keeps_them(workdir, db, database):
    token, rotated, recovered = secrets.token_hex(32), secrets.token_hex(32), secrets.token_hex(32)
    ensure(workdir, database, token, *AGENT)
    app = create_app(database, enabled=True, delivery_enabled=True)
    with TestClient(app) as client:
        def register(bearer: str, native: str, conn_key: str | None = None) -> tuple[str, str]:
            inst_token = secrets.token_hex(32)
            headers = {"Authorization": f"Bearer {bearer}"}
            if conn_key is not None:
                headers["Agent-Chat-Connection-Key-Digest"] = sha256(conn_key.encode()).hexdigest()
            reg = client.post(
                "/v1/sessions",
                headers=headers,
                json={
                    "native_session_id": native,
                    "boot_id": str(uuid4()),
                    "instance_token_hash": sha256(inst_token.encode()).hexdigest(),
                },
            )
            assert reg.status_code == 200
            return inst_token, reg.json()["instance_id"]

        conn_key = "ack_" + "A" * 44
        inst_token, inst_id = register(token, "revoke-end-session", conn_key)
        assert client.post(
            "/v1/instance/heartbeat",
            headers={"Authorization": f"Bearer {inst_token}"},
            json={"native_state": "idle", "stopped": False, "plan_mode": False},
        ).status_code == 200
        assert ensure(workdir, database, rotated, *AGENT)[1].endswith(" rotated\n")
        assert client.get("/v1/instance/status", headers={"Authorization": f"Bearer {inst_token}"}).status_code == 200
        assert client.get(
            "/v1/instance/status",
            headers={"Authorization": f"Bearer {conn_key}", "Agent-Chat-Native-Session": "revoke-end-session"},
        ).status_code == 200
        assert db.execute(
            "SELECT ended_at, native_state, stopped, plan_mode FROM agent_chat.instances WHERE id = %s", (inst_id,)
        ).fetchone() == {"ended_at": None, "native_state": "idle", "stopped": False, "plan_mode": False}

        assert revoke(workdir, database)[0] == 0
        ended = db.execute(
            "SELECT ended_at, native_state, stopped, plan_mode FROM agent_chat.instances WHERE id = %s", (inst_id,)
        ).fetchone()
        assert ended is not None and ended["ended_at"] is not None
        assert (ended["native_state"], ended["stopped"], ended["plan_mode"]) == ("unknown", True, True)
        assert ensure(workdir, database, rotated, *AGENT)[1].endswith(" restored\n")
        assert client.get("/v1/instance/status", headers={"Authorization": f"Bearer {inst_token}"}).status_code == 409
        assert client.get(
            "/v1/instance/status",
            headers={"Authorization": f"Bearer {conn_key}", "Agent-Chat-Native-Session": "revoke-end-session"},
        ).json()["error"]["code"] == "NOT_JOINED"

        for native, next_token, expected_outcome in (
            ("revoke-end-2", rotated, "restored"),
            ("revoke-end-3", recovered, "rotated"),
        ):
            old_tok, old_id = register(rotated, native)
            db.execute("UPDATE agent_chat.principals SET revoked = true WHERE id = %s", (expected_id("alpha"),))
            assert ensure(workdir, database, next_token, *AGENT)[1].endswith(f" {expected_outcome}\n")
            row = db.execute("SELECT ended_at FROM agent_chat.instances WHERE id = %s", (old_id,)).fetchone()
            assert row is not None and row["ended_at"] is not None
            assert client.get("/v1/instance/status", headers={"Authorization": f"Bearer {old_tok}"}).json()[
                "error"
            ]["code"] == "STALE_INSTANCE"


def test_revoke_and_recovery_reconcile_open_delivery_attempts_in_bounded_txs(
    workdir, db, database, credentials, monkeypatch
):
    token, rotated = secrets.token_hex(32), secrets.token_hex(32)
    ensure(workdir, database, token, *AGENT, name="alpha")
    app = create_app(database, enabled=True, delivery_enabled=True)
    with TestClient(app) as client:
        def register_ready(principal_token: str, native: str = "alpha-rec") -> tuple[str, str, str]:
            inst_token = secrets.token_hex(32)
            reg = client.post(
                "/v1/sessions",
                headers={"Authorization": f"Bearer {principal_token}"},
                json={
                    "native_session_id": native,
                    "boot_id": str(uuid4()),
                    "instance_token_hash": sha256(inst_token.encode()).hexdigest(),
                },
            )
            assert reg.status_code == 200
            assert client.post(
                "/v1/instance/heartbeat",
                headers={"Authorization": f"Bearer {inst_token}"},
                json={"native_state": "idle", "stopped": False, "plan_mode": False},
            ).status_code == 200
            return inst_token, reg.json()["session_id"], reg.json()["instance_id"]

        def publish_and_claim(inst_token: str, session_id: str) -> tuple[str, str]:
            msg = client.post(
                f"/v1/rooms/{credentials.room}/messages",
                headers={"Authorization": f"Bearer {credentials.operator}", "Idempotency-Key": str(uuid4())},
                json={"kind": "question", "body": "check reconcile", "recipients": [session_id]},
            )
            assert msg.status_code == 200
            claimed = client.post(
                "/v1/instance/deliveries/claim",
                headers={"Authorization": f"Bearer {inst_token}", "Idempotency-Key": str(uuid4())},
                json={"messages": [msg.json()["id"]]},
            )
            assert claimed.status_code == 200
            return msg.json()["id"], claimed.json()["attempt"]["id"]

        def assert_expired(session_id: str, msg_id: str, attempt_id: str) -> None:
            assert db.execute(
                "SELECT outcome, reason FROM agent_chat.delivery_attempts WHERE id = %s", (attempt_id,)
            ).fetchone() == {"outcome": "uncertain", "reason": "claim_expired"}
            assert db.execute(
                "SELECT uncertainty_reason FROM agent_chat.recipients WHERE message_id = %s AND session_id = %s",
                (msg_id, session_id),
            ).fetchone() == {"uncertainty_reason": "claim_expired"}

        # Two separate sessions with open claims settle in two separate clock-first transactions on revoke.
        t1, s1, _ = register_ready(token, "alpha-rec-1")
        t2, s2, _ = register_ready(token, "alpha-rec-2")
        m1, a1 = publish_and_claim(t1, s1)
        m2, a2 = publish_and_claim(t2, s2)
        real_lock = admin.events.lock
        locks = 0

        def counting_lock(conn):
            nonlocal locks
            locks += 1
            return real_lock(conn)

        monkeypatch.setattr(admin.events, "lock", counting_lock)
        assert revoke(workdir, database, name="alpha")[0] == 0
        assert locks == 2
        assert_expired(s1, m1, a1)
        assert_expired(s2, m2, a2)

        assert ensure(workdir, database, token, *AGENT, name="alpha")[1].endswith(" restored\n")
        assert locks == 2
        t3, s3, _ = register_ready(token, "alpha-rec-1")
        status = client.get("/v1/instance/status", headers={"Authorization": f"Bearer {t3}"}).json()
        assert (status["pending"], status["uncertain"]) == (0, 1)

        # Pre-upgrade revoked recovery with rotated token settles open claims.
        m3, a3 = publish_and_claim(t3, s3)
        db.execute("UPDATE agent_chat.principals SET revoked = true WHERE id = %s", (expected_id("alpha"),))
        assert ensure(workdir, database, rotated, *AGENT, name="alpha")[1].endswith(" rotated\n")
        assert_expired(s3, m3, a3)

        # Interrupted recovery retry (principal active, outcome unchanged) still settles ended instance attempts.
        t4, s4, i4 = register_ready(rotated, "alpha-rec-3")
        m4, a4 = publish_and_claim(t4, s4)
        db.execute("UPDATE agent_chat.instances SET ended_at = clock_timestamp() WHERE id = %s", (i4,))
        assert ensure(workdir, database, rotated, *AGENT, name="alpha")[1].endswith(" unchanged\n")
        assert_expired(s4, m4, a4)

        # Retry after partial revoke (`already_revoked`) still settles open attempts on pre-ended instances.
        t5, s5, i5 = register_ready(rotated, "alpha-rec-4")
        m5, a5 = publish_and_claim(t5, s5)
        db.execute("UPDATE agent_chat.instances SET ended_at = clock_timestamp() WHERE id = %s", (i5,))
        db.execute("UPDATE agent_chat.principals SET revoked = true WHERE id = %s", (expected_id("alpha"),))
        assert revoke(workdir, database, name="alpha")[1].endswith(" already_revoked\n")
        assert_expired(s5, m5, a5)


def test_principal_commands_before_migrate_report_a_missing_schema(workdir, database):
    code, out, err = ensure(workdir, database, secrets.token_hex(32), *AGENT)
    assert (code, out) == (1, "")
    assert err == "sessionyard-admin: SCHEMA_MISSING (run migrate)\n"


def test_principal_commands_hide_database_details(workdir):
    token = secrets.token_hex(32)
    code, out, err = ensure(workdir, SECRET_DSN, token, *AGENT)
    assert (code, out, err) == (1, "", "sessionyard-admin: DATABASE_UNAVAILABLE\n")


def test_concurrent_ensure_calls_serialize(workdir, db, database):
    from concurrent.futures import ThreadPoolExecutor

    token = secrets.token_hex(32)
    argv = ["principal", "ensure", "--config", write_config(workdir), "--name", "alpha", *AGENT]
    environ = write_dsn(workdir, database)
    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(lambda _: run(argv, environ=environ, stdin=token), range(4)))
    assert [result[0] for result in results] == [0, 0, 0, 0]
    assert sorted(result[1].split()[2] for result in results) == ["created", "unchanged", "unchanged", "unchanged"]
    assert db.execute("SELECT count(*) AS n FROM agent_chat.principals").fetchone()["n"] == 1


def test_viewer_ensure_reconciles_only_explicit_existing_room_grants(
    workdir: Path, db: Connection[dict[str, Any]], database: str,
) -> None:
    token = secrets.token_hex(32)
    first, second = uuid4(), uuid4()
    for room, slug in ((first, "first"), (second, "second")):
        db.execute("INSERT INTO agent_chat.rooms VALUES (%s, %s, %s)", (room, slug, slug))
    before_rooms = db.execute("SELECT * FROM agent_chat.rooms ORDER BY id").fetchall()
    assert ensure(workdir, database, token, "--kind", "viewer")[0] == 2
    assert row(db) is None
    assert ensure(workdir, database, token, "--kind", "viewer", "--room", str(uuid4())) == (
        1, "", "sessionyard-admin: ROOM_NOT_FOUND\n",
    )
    assert row(db) is None
    flags = ("--kind", "viewer", "--room", str(first), "--room", str(second), "--room", str(first), "--json")
    code, out, err = ensure(workdir, database, token, *flags)
    assert (code, err) == (0, "")
    assert json.loads(out) == {
        "principal_id": str(expected_id("alpha")), "room_ids": sorted([str(first), str(second)]), "outcome": "created",
    }
    assert (row(db)["host"], row(db)["harness"], row(db)["producer"]) == (None, None, None)
    assert not is_member(db)
    assert json.loads(ensure(workdir, database, token, *flags)[1])["outcome"] == "unchanged"
    session = browser.login(db, token)
    assert ensure(workdir, database, token, "--kind", "viewer", "--room", str(second))[1].endswith(" updated\n")
    assert db.execute("SELECT room_id FROM agent_chat.principal_rooms WHERE principal_id = %s",
                      (expected_id("alpha"),)).fetchall() == [{"room_id": second}]
    assert browser.authenticate_cookie(db, session.token).principal_id == expected_id("alpha")
    assert db.execute("SELECT * FROM agent_chat.rooms ORDER BY id").fetchall() == before_rooms
    assert db.execute("SELECT * FROM agent_chat.sessions").fetchall() == []


def listed(workdir: Path, database: str, what: str) -> tuple[int, str, str]:
    return run([what, "list", "--config", write_config(workdir)], environ=write_dsn(workdir, database))


def test_room_list_counts_active_grants_and_keeps_each_label_on_one_line(
    workdir: Path, db: Connection[dict[str, Any]], database: str, make_viewer: Any,
) -> None:
    room = uuid4()
    label = 'Zażółć "talk" \\ \n\u2028\u202e end'
    db.execute("INSERT INTO agent_chat.rooms VALUES (%s, 'attic', %s)", (room, label))
    make_viewer(room)
    ensure(workdir, database, secrets.token_hex(32), *AGENT)
    ensure(workdir, database, secrets.token_hex(32), *AGENT, name="gone")
    revoke(workdir, database, "gone")

    code, out, err = listed(workdir, database, "room")
    assert (code, err) == (0, "")
    assert out == (
        f'attic {room} 1 "Zażółć \\"talk\\" \\\\ \\n\\u2028\\u202e end"\n'
        'homelab 00000000-0000-4000-8000-000000000001 1 "Homelab"\n'
    )
    assert json.loads(out.splitlines()[0].split(" ", 3)[3]) == label


def test_principal_list_shows_every_principal_and_no_credential(
    workdir: Path, db: Connection[dict[str, Any]], database: str, make_viewer: Any,
) -> None:
    room = uuid4()
    db.execute("INSERT INTO agent_chat.rooms VALUES (%s, 'attic', 'Attic')", (room,))
    token = secrets.token_hex(32)
    ensure(workdir, database, token, *AGENT)
    db.execute("INSERT INTO agent_chat.principal_rooms VALUES (%s, %s)", (expected_id("alpha"), room))
    producer = ("--kind", "producer", "--host", "node-a", "--producer", "validation-lease")
    ensure(workdir, database, secrets.token_hex(32), *producer, name="lease")
    revoke(workdir, database, "lease")
    viewer = make_viewer()

    result = listed(workdir, database, "principal")
    assert result == (0, (
        f"{expected_id('alpha')} agent node-a pi - active attic,homelab\n"
        f"{expected_id('lease')} producer node-a - validation-lease revoked homelab\n"
        f"{viewer.principal} viewer - - - active -\n"
    ), "")
    assert token not in result[1] and sha256(token.encode()).hexdigest() not in result[1]


@pytest.mark.parametrize("what", ["room", "principal"])
def test_a_list_does_not_wait_for_the_locks_of_the_writers(
    workdir: Path, db: Connection[dict[str, Any]], database: str, what: str,
) -> None:
    ensure(workdir, database, secrets.token_hex(32), *AGENT)
    with connect(database) as holder, holder.transaction():
        holder.execute("SELECT pg_advisory_xact_lock(%s)", (admin.PRINCIPAL_LOCK,))
        holder.execute("SELECT 1 FROM agent_chat.principals FOR UPDATE")
        holder.execute("SELECT 1 FROM agent_chat.rooms FOR UPDATE")
        assert listed(workdir, database, what)[0] == 0


@pytest.mark.parametrize("what", ["room", "principal"])
def test_a_list_reports_database_failures_by_code(workdir: Path, database: str, what: str) -> None:
    assert listed(workdir, SECRET_DSN, what) == (1, "", "sessionyard-admin: DATABASE_UNAVAILABLE\n")
    assert listed(workdir, database, what) == (1, "", "sessionyard-admin: SCHEMA_MISSING (run migrate)\n")


def test_principal_list_reports_an_older_schema_as_a_mismatch(
    workdir: Path, database: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(storage, "MIGRATIONS", storage.MIGRATIONS[:1])
    with connect(database) as old:
        migrate(old)
    assert listed(workdir, database, "principal") == (1, "", "sessionyard-admin: SCHEMA_MISMATCH\n")


class UnreadableInput(io.StringIO):
    def read(self, size: int | None = -1, /) -> str:
        raise AssertionError("room ensure read stdin")


def ensure_room(workdir: Path, database: str, repository: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    code = admin.main(
        ["room", "ensure", "--config", write_config(workdir), "--repository", repository],
        stdin=UnreadableInput(), stdout=out, stderr=err, environ=write_dsn(workdir, database),
    )
    return code, out.getvalue(), err.getvalue()


def ensure_named_room(
    workdir: Path, database: str, slug: str, label: str | None = None
) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    argv = ["room", "ensure", "--config", write_config(workdir), "--slug", slug]
    if label is not None:
        argv.extend(["--label", label])
    code = admin.main(
        argv, stdin=UnreadableInput(), stdout=out, stderr=err, environ=write_dsn(workdir, database)
    )
    return code, out.getvalue(), err.getvalue()


def granted(db: Connection[dict[str, Any]], slug: str) -> set[UUID]:
    rows = db.execute(
        """SELECT pr.principal_id FROM agent_chat.principal_rooms pr JOIN agent_chat.rooms r ON r.id = pr.room_id
        WHERE r.slug = %s""", (slug,),
    ).fetchall()
    return {item["principal_id"] for item in rows}


@pytest.mark.parametrize(("repository", "slug"), [
    ("acme/widgets", "widgets"), ("mirror/Widgets", "widgets"), ("acme/widgets.example", "widgets-example"),
    ("acme/_big__Widget.-kit.", "big-widget-kit"), ("group/sub/widgets", "widgets"), ("acme/...", ""),
])
def test_repository_slug_is_the_normalised_name_without_the_owner(repository: str, slug: str) -> None:
    assert repository_slug(repository) == slug


def test_room_ensure_grants_every_operator_and_agent_and_nobody_else(
    workdir: Path, db: Connection[dict[str, Any]], database: str, credentials: Any, make_viewer: Any,
    make_producer: Any,
) -> None:
    make_viewer(credentials.room)
    make_producer()
    ensure(workdir, database, secrets.token_hex(32), *AGENT, name="gone")
    assert revoke(workdir, database, "gone")[0] == 0
    cookie = browser.login(db, credentials.operator).token
    principals = db.execute("SELECT * FROM agent_chat.principals ORDER BY id").fetchall()
    present = {item["id"] for item in principals if item["kind"] in ("operator", "agent") and not item["revoked"]}

    code, out, err = ensure_room(workdir, database, "acme/widgets")
    room = db.execute("SELECT * FROM agent_chat.rooms WHERE slug = 'widgets'").fetchone()
    assert room is not None and room["label"] == "widgets"
    assert (code, out, err) == (0, f"widgets {room['id']} created\n", "")
    assert len(present) >= 2 and granted(db, "widgets") == present
    # The other owner names the same room.
    assert ensure_room(workdir, database, "mirror/widgets") == (0, f"widgets {room['id']} unchanged\n", "")

    assert db.execute("SELECT * FROM agent_chat.principals ORDER BY id").fetchall() == principals
    assert browser.authenticate_cookie(db, cookie)
    assert db.execute("SELECT 1 FROM agent_chat.memberships").fetchone() is None

    # `principal ensure` shares the action name and must still reach its own handler.
    assert ensure(workdir, database, secrets.token_hex(32), *AGENT)[1].endswith(" created\n")
    assert ensure_room(workdir, database, "acme/widgets") == (0, f"widgets {room['id']} updated\n", "")
    assert granted(db, "widgets") == present | {expected_id("alpha")}


def test_room_ensure_opens_an_existing_room_and_keeps_its_label(
    workdir: Path, db: Connection[dict[str, Any]], database: str, actors: Any,
) -> None:
    room, operator = uuid4(), actors[3]
    db.execute("INSERT INTO agent_chat.rooms VALUES (%s, 'widgets', 'Widget talk')", (room,))
    db.execute("INSERT INTO agent_chat.principal_rooms VALUES (%s, %s)", (operator.principal_id, room))
    assert ensure_room(workdir, database, "acme/widgets") == (0, f"widgets {room} updated\n", "")
    stored = db.execute("SELECT label FROM agent_chat.rooms WHERE id = %s", (room,)).fetchone()
    assert stored == {"label": "Widget talk"}
    assert granted(db, "widgets") == {actor.principal_id for actor in actors[1:]}


@pytest.mark.parametrize(
    "repository", ["widgets", "acme/a/b/c/d/extra", "acme/wid gets", "acme/...", "acme/" + "w" * 64]
)
def test_room_ensure_refuses_a_name_without_a_valid_slug(
    workdir: Path, db: Connection[dict[str, Any]], database: str, repository: str,
) -> None:
    assert ensure_room(workdir, database, repository) == (2, "", "sessionyard-admin: USAGE (see --help)\n")
    assert db.execute("SELECT slug FROM agent_chat.rooms").fetchall() == [{"slug": "homelab"}]


def test_room_ensure_slug_creates_updates_label_and_is_idempotent(
    workdir: Path, db: Connection[dict[str, Any]], database: str, credentials: Any,
) -> None:
    code, out, err = ensure_named_room(workdir, database, "github", "GitHub Repositories")
    room = db.execute("SELECT id, label FROM agent_chat.rooms WHERE slug = 'github'").fetchone()
    assert room is not None and room["label"] == "GitHub Repositories"
    assert (code, out, err) == (0, f"github {room['id']} created\n", "")
    assert ensure_named_room(workdir, database, "github", "GitHub Repositories") == (
        0, f"github {room['id']} unchanged\n", ""
    )
    assert ensure_named_room(workdir, database, "github") == (0, f"github {room['id']} unchanged\n", "")
    assert ensure_named_room(workdir, database, "github", "GitHub Repos") == (
        0, f"github {room['id']} updated\n", ""
    )
    assert db.execute("SELECT label FROM agent_chat.rooms WHERE id = %s", (room["id"],)).fetchone() == {
        "label": "GitHub Repos"
    }


@pytest.mark.parametrize(
    "args",
    [
        ["--slug", "homelab", "--label", "Home"],
        ["--slug", "BAD_SLUG"],
        ["--slug", "github", "--label", "line\nbreak"],
        ["--repository", "acme/widgets", "--label", "Widgets"],
        ["--repository", "acme/widgets", "--slug", "widgets"],
        [],
    ],
    ids=["homelab", "bad-slug", "control-label", "label-with-repo", "both-modes", "no-mode"],
)
def test_room_ensure_refuses_invalid_named_room_arguments(
    workdir: Path, db: Connection[dict[str, Any]], database: str, args: list[str],
) -> None:
    code, out, err = run(
        ["room", "ensure", "--config", write_config(workdir), *args],
        environ=write_dsn(workdir, database),
    )
    assert (code, out, err) == (2, "", "sessionyard-admin: USAGE (see --help)\n")
    assert db.execute("SELECT slug FROM agent_chat.rooms").fetchall() == [{"slug": "homelab"}]


def test_valid_room_routes_configuration_parses(workdir: Path) -> None:
    path = write_config(
        workdir,
        room_routes={
            "team-a": {"repositories": ["acme/app", "acme/web"]},
            "github": {"forges": ["github"]},
        },
    )
    loaded = admin.load_config(path)
    assert set(loaded.room_routes) == {"team-a", "github"}
    assert loaded.room_routes["team-a"].repositories == ["acme/app", "acme/web"]
    assert loaded.room_routes["github"].forges == ["github"]


def test_a_second_operator_can_mute_a_session_that_is_in_a_repository_room(
    workdir: Path, db: Connection[dict[str, Any]], database: str, actors: Any,
) -> None:
    _, agent, _, first = actors
    token = secrets.token_hex(32)
    ensure(workdir, database, token, "--kind", "operator", name="second")
    room = UUID(ensure_room(workdir, database, "acme/widgets")[1].split()[1])
    rooms.join(db, first, room, agent.session_id)
    assert sessions.mute(db, authenticate(db, token), agent.session_id, True)["muted"] is True


@pytest.mark.parametrize("flags", [
    ("--host", "node-a"), ("--harness", "pi"), ("--producer", "validation-lease"),
])
def test_viewer_administration_refuses_native_or_producer_metadata(
    workdir: Path, db: Connection[dict[str, Any]], database: str, flags: tuple[str, ...],
) -> None:
    room = db.execute("SELECT id FROM agent_chat.rooms").fetchone()
    assert room is not None
    result = ensure(workdir, database, secrets.token_hex(32), "--kind", "viewer", "--room", str(room["id"]), *flags)
    assert result == (2, "", "sessionyard-admin: USAGE (see --help)\n")
    assert row(db) is None


def test_viewer_rotation_and_revocation_invalidate_only_its_cookies(
    workdir: Path, db: Connection[dict[str, Any]], database: str, credentials: Any,
) -> None:
    token, rotated, other = (secrets.token_hex(32) for _ in range(3))
    room = credentials.room
    flags = ("--kind", "viewer", "--room", room)
    assert ensure(workdir, database, token, *flags)[0] == 0
    assert ensure(workdir, database, other, *flags, name="other")[0] == 0
    old = [browser.login(db, token).token for _ in range(2)]
    unrelated = [browser.login(db, other).token, browser.login(db, credentials.operator).token]
    assert ensure(workdir, database, rotated, *flags)[1].endswith(" rotated\n")
    assert db.execute("SELECT 1 FROM agent_chat.browser_sessions WHERE principal_id = %s",
                      (expected_id("alpha"),)).fetchone() is None
    for cookie in old:
        with pytest.raises(ChatError, match="^UNAUTHENTICATED$"):
            browser.authenticate_cookie(db, cookie)
    with pytest.raises(ChatError, match="^UNAUTHENTICATED$"):
        browser.login(db, token)
    current = browser.login(db, rotated).token
    assert revoke(workdir, database)[0] == 0
    with pytest.raises(ChatError, match="^UNAUTHENTICATED$"):
        browser.authenticate_cookie(db, current)
    assert ensure(workdir, database, rotated, *flags)[1].endswith(" restored\n")
    with pytest.raises(ChatError, match="^UNAUTHENTICATED$"):
        browser.authenticate_cookie(db, current)
    for cookie in unrelated:
        assert browser.authenticate_cookie(db, cookie)
    assert ensure(workdir, database, rotated, "--kind", "operator")[2] == "sessionyard-admin: PRINCIPAL_CONFLICT\n"
    assert ensure(workdir, database, other, *flags)[2] == "sessionyard-admin: TOKEN_IN_USE\n"
    assert ensure(workdir, database, credentials.agent, *flags, name="host-token")[2] == (
        "sessionyard-admin: TOKEN_IN_USE\n"
    )


@pytest.mark.parametrize("kind", ["operator", "viewer"])
@pytest.mark.parametrize(
    ("change", "outcomes"),
    [("rotate", ["rotated"]), ("revoke", ["revoked"]), ("restore", ["revoked", "restored"])],
)
def test_a_credential_change_ends_the_browser_sessions_of_that_principal_only(
    workdir: Path, db: Connection[dict[str, Any]], database: str, credentials: Any,
    kind: str, change: str, outcomes: list[str],
) -> None:
    token = secrets.token_hex(32)
    flags = ("--kind", kind, *(("--room", credentials.room) if kind == "viewer" else ()))
    assert ensure(workdir, database, token, *flags)[1].endswith(" created\n")
    session = browser.login(db, token).token
    unrelated = browser.login(db, credentials.operator).token
    if change == "rotate":
        results = [ensure(workdir, database, secrets.token_hex(32), *flags)]
    else:
        results = [revoke(workdir, database)]
        if change == "restore":
            results.append(ensure(workdir, database, token, *flags))
    assert [out.split()[-1] for _, out, _ in results] == outcomes
    with pytest.raises(ChatError, match="^UNAUTHENTICATED$"):
        browser.authenticate_cookie(db, session)
    assert db.execute(
        "SELECT 1 FROM agent_chat.browser_sessions WHERE principal_id = %s", (expected_id("alpha"),)
    ).fetchone() is None
    assert browser.authenticate_cookie(db, unrelated)


@pytest.mark.parametrize("kind", ["operator", "viewer"])
def test_restore_ends_a_browser_session_that_outlived_the_revocation(
    workdir: Path, db: Connection[dict[str, Any]], database: str, credentials: Any, kind: str,
) -> None:
    # A revocation recorded by an earlier release can leave the session row behind.
    token = secrets.token_hex(32)
    flags = ("--kind", kind, *(("--room", credentials.room) if kind == "viewer" else ()))
    assert ensure(workdir, database, token, *flags)[0] == 0
    session = browser.login(db, token).token
    db.execute("UPDATE agent_chat.principals SET revoked = true WHERE id = %s", (expected_id("alpha"),))
    assert ensure(workdir, database, token, *flags)[1].endswith(" restored\n")
    with pytest.raises(ChatError, match="^UNAUTHENTICATED$"):
        browser.authenticate_cookie(db, session)


@pytest.mark.parametrize("kind", ["operator", "viewer"])
def test_an_unchanged_ensure_keeps_the_browser_session(
    workdir: Path, db: Connection[dict[str, Any]], database: str, credentials: Any, kind: str,
) -> None:
    token = secrets.token_hex(32)
    flags = ("--kind", kind, *(("--room", credentials.room) if kind == "viewer" else ()))
    assert ensure(workdir, database, token, *flags)[0] == 0
    session = browser.login(db, token).token
    assert ensure(workdir, database, token, *flags)[1].endswith(" unchanged\n")
    assert browser.authenticate_cookie(db, session).principal_id == expected_id("alpha")


def test_agent_rotation_keeps_live_instances_and_revocation_refuses_them(
    workdir: Path, db: Connection[dict[str, Any]], database: str,
) -> None:
    from agent_chat import sessions
    from agent_chat.models import Registration

    token, instance = secrets.token_hex(32), secrets.token_hex(32)
    assert ensure(workdir, database, token, *AGENT)[0] == 0
    sessions.register(db, authenticate(db, token, registration=True), Registration(
        native_session_id="synthetic-instance", boot_id=uuid4(),
        instance_token_hash=sha256(instance.encode()).hexdigest(),
    ))
    assert ensure(workdir, database, secrets.token_hex(32), *AGENT)[1].endswith(" rotated\n")
    assert authenticate(db, instance).principal_id == expected_id("alpha")
    assert revoke(workdir, database)[0] == 0
    with pytest.raises(ChatError, match="^UNAUTHENTICATED$"):
        authenticate(db, instance)


@pytest.mark.parametrize("flags", [
    ("--kind", "viewer", "--room"), ("--kind", "operator"), AGENT,
    ("--kind", "producer", "--host", "node-a", "--producer", "validation-lease"),
], ids=["viewer", "operator", "agent", "producer"])
def test_ensure_does_not_reclassify_an_instance_credential(
    workdir: Path, db: Connection[dict[str, Any]], database: str, credentials: Any, flags: tuple[str, ...],
) -> None:
    from agent_chat import sessions
    from agent_chat.models import Registration

    token = secrets.token_hex(32)
    sessions.register(db, authenticate(db, credentials.agent, registration=True), Registration(
        native_session_id="synthetic-instance", boot_id=uuid4(),
        instance_token_hash=sha256(token.encode()).hexdigest(),
    ))
    if flags[-1] == "--room":
        flags = (*flags, credentials.room)
    assert ensure(workdir, database, token, *flags) == (1, "", "sessionyard-admin: TOKEN_IN_USE\n")
    assert row(db) is None
    assert authenticate(db, token).instance_id is not None


def test_viewer_migration_upgrades_004_preserves_principals_and_refuses_unknown_versions(
    database: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import psycopg.errors

    with connect(database) as db:
        with monkeypatch.context() as patch:
            patch.setattr(storage, "MIGRATIONS", storage.MIGRATIONS[:4])
            storage.migrate(db)
        for kind, host, harness, producer in (
            ("operator", None, None, None), ("agent", "node-a", "deepseek", None),
            ("producer", "node-a", None, "validation-lease"),
        ):
            db.execute("INSERT INTO agent_chat.principals(id, kind, credential_hash, host, harness, producer) "
                       "VALUES (%s, %s, %s, %s, %s, %s)",
                       (uuid4(), kind, secrets.token_hex(32), host, harness, producer))
        before = db.execute("SELECT * FROM agent_chat.principals ORDER BY id").fetchall()
        storage.migrate(db)
        storage.migrate(db)
        assert db.execute("SELECT * FROM agent_chat.principals ORDER BY id").fetchall() == before
        db.execute("INSERT INTO agent_chat.principals(id, kind, credential_hash) VALUES (%s, 'viewer', %s)",
                   (uuid4(), secrets.token_hex(32)))
        for column in ("host", "harness", "producer"):
            with pytest.raises(psycopg.errors.CheckViolation):
                db.execute(f"INSERT INTO agent_chat.principals(id, kind, credential_hash, {column}) "
                           "VALUES (%s, 'viewer', %s, 'invalid')", (uuid4(), secrets.token_hex(32)))
        db.execute("INSERT INTO agent_chat.schema_migrations(version, digest) VALUES (999, %s)", ("0" * 64,))
        with pytest.raises(ChatError, match="^SCHEMA_MISMATCH$"):
            storage.migrate(db)


@pytest.mark.parametrize(
    ("level", "priority"),
    [(logging.CRITICAL, 2), (logging.ERROR, 3), (logging.WARNING, 4), (logging.INFO, 6), (logging.DEBUG, 7)],
)
def test_journal_formatter_prefixes_the_syslog_priority_on_every_line(level, priority):
    formatter = admin.LOG_CONFIG["formatters"]["plain"]["()"](fmt="%(levelname)s %(message)s")
    record = logging.LogRecord("agent_chat.api", level, __file__, 1, "first\nsecond", None, None)
    assert formatter.format(record) == f"<{priority}>{record.levelname} first\n<{priority}>second"


def test_log_config_sends_agent_chat_api_to_stderr_with_the_priority_prefix():
    # The real consumer: dictConfig in a child, so the parent's logging state is untouched.
    program = (
        "import logging, logging.config\n"
        "from agent_chat import admin\n"
        "logging.config.dictConfig(admin.LOG_CONFIG)\n"
        "logging.getLogger('agent_chat.api').warning('code=X route=/r status=403 exc=ChatError')\n"
        "logging.getLogger('agent_chat.api').error('code=Y route=/r status=503 exc=OperationalError')\n"
        "logging.getLogger('uvicorn.error').info('Started')\n"
    )
    child = subprocess.run([sys.executable, "-I", "-c", program], capture_output=True, text=True, timeout=60)
    lines = child.stderr.splitlines()
    assert (child.returncode, child.stdout, len(lines)) == (0, "", 3)
    assert lines[0].startswith("<4>")
    assert lines[0].endswith("WARNING agent_chat.api code=X route=/r status=403 exc=ChatError")
    assert lines[1].startswith("<3>") and "ERROR agent_chat.api code=Y" in lines[1]
    assert lines[2].startswith("<6>") and lines[2].endswith("INFO uvicorn.error Started")


@pytest.mark.parametrize("journal", ["names-stderr", "names-another-stream", "absent"])
def test_serve_log_lines_carry_the_priority_prefix_only_on_the_journal_stream(workdir, journal):
    # The real `serve` in a child whose stderr is a real file. A taken port ends it at once: uvicorn has logged its
    # start-up lines through the log config by then, and `_diagnose` prints the final code after them.
    environ = {**os.environ, **write_dsn(workdir, SECRET_DSN)}
    environ.pop("JOURNAL_STREAM", None)
    with socket.socket() as occupied, open(workdir / "stderr.log", "w+", encoding="utf-8") as err:
        occupied.bind(("127.0.0.1", 0))
        occupied.listen(1)
        config = write_config(workdir, enabled=True, port=occupied.getsockname()[1])
        status = os.fstat(err.fileno())
        if journal == "names-stderr":
            environ["JOURNAL_STREAM"] = f"{status.st_dev}:{status.st_ino}"
        elif journal == "names-another-stream":
            environ["JOURNAL_STREAM"] = "1:1"
        result = subprocess.run(
            [sys.executable, "-I", "-m", "agent_chat.admin", "serve", "--config", config],
            env=environ, stdout=subprocess.DEVNULL, stderr=err, timeout=60, check=False,
        )
        err.seek(0)
        lines = err.read().splitlines()
    assert result.returncode == 1, lines
    started = [line for line in lines if " INFO uvicorn.error " in line]
    assert started, lines
    if journal == "names-stderr":
        assert all(line.startswith("<6>") for line in started), lines
        assert lines[-1] == "<3>sessionyard-admin: LISTENER_UNAVAILABLE", lines
    else:
        assert not any(line.startswith("<") for line in lines), lines
        assert lines[-1] == "sessionyard-admin: LISTENER_UNAVAILABLE", lines


def run_on_journal_stderr(argv, workdir, *, environ, journal=True):
    """`main` with a real file as stderr; `journal` makes JOURNAL_STREAM name that file, as systemd does."""
    out = io.StringIO()
    with open(workdir / "stderr.log", "w+", encoding="utf-8") as err:
        status = os.fstat(err.fileno())
        stream = f"{status.st_dev}:{status.st_ino}" if journal else "1:1"
        code = admin.main(argv, stdout=out, stderr=err, environ={**environ, "JOURNAL_STREAM": stream})
        err.seek(0)
        return code, out.getvalue(), err.read()


@pytest.mark.parametrize("command", [["prune"], ["migrate"]])
def test_unreachable_database_diagnostic_carries_the_error_priority(workdir, command, monkeypatch):
    # Fails before Uvicorn's formatter exists: the process prefixes its own line. A zero budget keeps migrate's
    # output to that line; the waiting lines have their own test.
    monkeypatch.setattr(admin, "MIGRATE_WAIT_SECONDS", 0)
    environ = write_dsn(workdir, SECRET_DSN)
    code, out, err = run_on_journal_stderr([*command, "--config", write_config(workdir)], workdir, environ=environ)
    assert (code, out, err) == (1, "", "<3>sessionyard-admin: DATABASE_UNAVAILABLE\n")
    assert "sentinel-dsn" not in err and "nonexistent" not in err


def test_invalid_server_configuration_diagnostic_carries_the_error_priority(workdir):
    config = write_config(workdir, enabled=True, public_origin="http://sentinel-config-secret.test/x")
    environ = write_dsn(workdir, SECRET_DSN)
    code, out, err = run_on_journal_stderr(["serve", "--config", config], workdir, environ=environ)
    assert (code, out, err) == (
        2, "", "<3>sessionyard-admin: CONFIG_INVALID (public_origin: must be a canonical HTTPS origin)\n",
    )
    assert "sentinel" not in err and "secret" not in err


def test_unusable_server_credential_diagnostic_carries_the_error_priority(workdir):
    code, out, err = run_on_journal_stderr(
        ["serve", "--config", write_config(workdir, enabled=True)], workdir, environ={}
    )
    assert (code, out, err) == (2, "", "<3>sessionyard-admin: CREDENTIALS_DIRECTORY_MISSING\n")


def test_disabled_server_notice_is_informational(workdir):
    code, out, err = run_on_journal_stderr(["serve", "--config", write_config(workdir)], workdir, environ={})
    assert (code, out, err) == (0, "", "<6>sessionyard-admin: DISABLED\n")


def test_diagnostic_has_no_priority_prefix_outside_the_journal_stream(workdir):
    # A terminal, a pipe, a captured stream, or another file than systemd's: no `<N>` noise.
    environ = write_dsn(workdir, SECRET_DSN)
    code, out, err = run_on_journal_stderr(
        ["prune", "--config", write_config(workdir)], workdir, environ=environ, journal=False
    )
    assert (code, out, err) == (1, "", "sessionyard-admin: DATABASE_UNAVAILABLE\n")


# An applying `migrate` waits for a late database. `admin.monotonic`, `admin.sleep` and `admin.connect` are replaced
# in the module under test only: the database fixtures keep real time and nothing here sleeps.


class FakeClock:
    """A sleep only moves the clock, so a wait of minutes takes no time and its length is exact."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.slept: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        # A loop that never ends fails here instead of spinning.
        assert len(self.slept) < 1000, "the wait did not end"
        self.slept.append(seconds)
        self.now += seconds


@pytest.fixture
def clock(monkeypatch):
    fake = FakeClock()
    monkeypatch.setattr(admin, "monotonic", fake.monotonic)
    monkeypatch.setattr(admin, "sleep", fake.sleep)
    return fake


def refuse_connections(monkeypatch, times=None):
    """Make `admin.connect` raise OperationalError `times` times (every time when None), then connect for real.

    Returns the list of attempts. The error text is a marker that no output may carry.
    """
    attempts = []
    real = admin.connect

    def refusing(dsn):
        attempts.append(dsn)
        if times is None or len(attempts) <= times:
            raise psycopg.OperationalError("sentinel-libpq-text host=sentinel-host")
        return real(dsn)

    monkeypatch.setattr(admin, "connect", refusing)
    return attempts


APPLIED_ALL = "applied=1,2,3,4,5,6,7,8,9,10,11,12,13,14,15,16,17,18,19,20,21 current=21\n"


def test_migrate_waits_for_a_database_that_becomes_reachable(workdir, database, clock, monkeypatch):
    attempts = refuse_connections(monkeypatch, times=3)
    environ = write_dsn(workdir, database)
    code, out, err = run(["migrate", "--config", write_config(workdir)], environ=environ)
    assert (code, out) == (0, APPLIED_ALL)
    assert err == "".join(f"sessionyard-admin: WAITING_FOR_DATABASE (attempt {n})\n" for n in (1, 2, 3))
    assert (len(attempts), clock.slept) == (4, [1, 2, 4])
    assert _schema_state(database) == list(range(1, len(storage.MIGRATIONS) + 1))


def test_a_reviewed_apply_waits_for_the_database_too(workdir, database, clock, monkeypatch):
    environ = write_dsn(workdir, database)
    config = write_config(workdir)
    (digest,) = _reviewed_digest(environ, config)
    attempts = refuse_connections(monkeypatch, times=1)
    code, out, err = _apply_reviewed(environ, config, digest)
    assert (code, out) == (0, APPLIED_ALL)
    assert err == "sessionyard-admin: WAITING_FOR_DATABASE (attempt 1)\n"
    assert (len(attempts), clock.slept) == (2, [1])


def test_migrate_gives_up_after_the_wait_budget_with_the_unchanged_failure(workdir, clock, monkeypatch):
    attempts = refuse_connections(monkeypatch)
    environ = write_dsn(workdir, SECRET_DSN)
    code, out, err = run(["migrate", "--config", write_config(workdir)], environ=environ)
    assert (code, out) == (1, "")
    *waiting, failure = err.splitlines()
    # Same line and exit status as a single failed attempt; one retry line per wait before it.
    assert failure == "sessionyard-admin: DATABASE_UNAVAILABLE"
    assert waiting == [f"sessionyard-admin: WAITING_FOR_DATABASE (attempt {n})" for n in range(1, len(attempts))]
    assert len(clock.slept) == len(attempts) - 1
    # The delay doubles from 1 s to the 10 s limit, and the waits add up to the budget and no more.
    assert clock.slept[:6] == [1, 2, 4, 8, 10, 10] and max(clock.slept) == 10
    assert sum(clock.slept) == admin.MIGRATE_WAIT_SECONDS
    assert "sentinel" not in err and "nonexistent" not in err


def test_slow_attempts_end_the_wait_inside_the_budget(workdir, clock, monkeypatch):
    # A DSN with many addresses, or a slow name lookup, makes one attempt take far longer than 3 s.
    attempts = []

    def slow_refusal(dsn):
        attempts.append(clock.now)
        clock.now += 90
        raise psycopg.OperationalError("sentinel-libpq-text")

    monkeypatch.setattr(admin, "connect", slow_refusal)
    started = clock.now
    environ = write_dsn(workdir, SECRET_DSN)
    code, out, err = run(["migrate", "--config", write_config(workdir)], environ=environ)
    assert (code, out) == (1, "")
    assert err.splitlines()[-1] == "sessionyard-admin: DATABASE_UNAVAILABLE"
    # Attempts at 0, 91 and 183 s; a fourth would end after the budget, so the wait stops at 273 s.
    assert [at - started for at in attempts] == [0, 91, 183]
    assert clock.now - started <= admin.MIGRATE_WAIT_SECONDS


def test_a_zero_wait_budget_is_a_single_attempt_without_a_waiting_line(workdir, clock, monkeypatch):
    monkeypatch.setattr(admin, "MIGRATE_WAIT_SECONDS", 0)
    attempts = refuse_connections(monkeypatch)
    environ = write_dsn(workdir, SECRET_DSN)
    result = run(["migrate", "--config", write_config(workdir)], environ=environ)
    assert result == (1, "", "sessionyard-admin: DATABASE_UNAVAILABLE\n")
    assert (len(attempts), clock.slept) == (1, [])


def test_a_failure_after_the_connection_is_not_retried(workdir, database, clock, monkeypatch):
    # Only the connect is retried. It runs no statement, so a retry cannot repeat or half-apply a migration.
    attempts = refuse_connections(monkeypatch, times=0)

    def lose_the_connection(*_args, **_kwargs):
        raise psycopg.OperationalError("sentinel-libpq-text")

    monkeypatch.setattr(admin, "migrate", lose_the_connection)
    environ = write_dsn(workdir, database)
    result = run(["migrate", "--config", write_config(workdir)], environ=environ)
    assert result == (1, "", "sessionyard-admin: DATABASE_UNAVAILABLE\n")
    assert (len(attempts), clock.slept) == (1, [])


def test_a_dsn_libpq_cannot_parse_fails_at_once(workdir, clock):
    environ = write_dsn(workdir, "this is not a connection string")
    result = run(["migrate", "--config", write_config(workdir)], environ=environ)
    assert result == (1, "", "sessionyard-admin: DATABASE_UNAVAILABLE\n")
    assert clock.slept == []


@pytest.mark.parametrize(
    ("command", "flags"),
    [
        (["migrate"], ["--check"]),
        (["prune"], []),
        (["principal", "revoke"], ["--name", "alpha"]),
        (["principal", "ensure"], ["--name", "alpha", "--kind", "operator"]),
    ],
)
def test_only_an_applying_migrate_waits_for_the_database(workdir, clock, monkeypatch, command, flags):
    attempts = refuse_connections(monkeypatch)
    environ = write_dsn(workdir, SECRET_DSN)
    argv = [*command, "--config", write_config(workdir), *flags]
    result = run(argv, environ=environ, stdin=secrets.token_hex(32) + "\n")
    assert result == (1, "", "sessionyard-admin: DATABASE_UNAVAILABLE\n")
    assert (len(attempts), clock.slept) == (1, [])


def test_released_migration_files_match_pinned_digests():
    policy_path = Path(__file__).resolve().parents[1] / "test_workflow_policy.py"
    spec = importlib.util.spec_from_file_location("workflow_policy_digests", policy_path)
    assert spec is not None and spec.loader is not None
    policy = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(policy)
    ordered = tuple(name for _, (name, _) in sorted(policy.RELEASED_MIGRATION_DIGESTS.items()))
    assert storage.MIGRATIONS[: len(ordered)] == ordered
    package = Path(admin.__file__).parent
    for version, (name, expected_digest) in sorted(policy.RELEASED_MIGRATION_DIGESTS.items()):
        path = package / name
        assert path.is_file(), f"missing released migration {version}: {name}"
        assert sha256(path.read_bytes()).hexdigest() == expected_digest, f"released migration {name} changed"


def test_migrate_wait_lines_are_informational_and_the_final_failure_an_error_on_the_journal(
    workdir, clock, monkeypatch
):
    refuse_connections(monkeypatch)
    environ = write_dsn(workdir, SECRET_DSN)
    code, out, err = run_on_journal_stderr(["migrate", "--config", write_config(workdir)], workdir, environ=environ)
    *waiting, failure = err.splitlines()
    assert (code, out) == (1, "")
    assert failure == "<3>sessionyard-admin: DATABASE_UNAVAILABLE"
    assert waiting and all(
        line == f"<6>sessionyard-admin: WAITING_FOR_DATABASE (attempt {n})" for n, line in enumerate(waiting, 1)
    )


def test_pg_dump_restore_list_and_revoke_principal(workdir, database, postgres_cluster):
    from psycopg import sql

    from tests.agent_chat.conftest import _resolve_postgres_binaries

    pg_bin = _resolve_postgres_binaries()
    with connect(database) as conn:
        migrate(conn)
    token = secrets.token_hex(32)
    ensured = ensure(workdir, database, token, *AGENT)
    assert ensured[0] == 0 and ensured[2] == "", ensured
    ensured_id = expected_id("alpha")
    dump_file = workdir / "sessionyard.dump"
    subprocess.run(
        [
            str(pg_bin / "pg_dump"),
            "--format=custom",
            "--schema=agent_chat",
            "--no-owner",
            "--no-privileges",
            f"--file={dump_file}",
            f"--dbname={database}",
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    )
    restored_name = f"dr_{uuid4().hex[:12]}"
    restored_dsn = make_conninfo(postgres_cluster, dbname=restored_name)
    with psycopg.connect(postgres_cluster, autocommit=True) as admin_conn:
        admin_conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(restored_name)))
        try:
            subprocess.run(
                [
                    str(pg_bin / "pg_restore"),
                    "--no-owner",
                    "--no-privileges",
                    "--exit-on-error",
                    f"--dbname={restored_dsn}",
                    str(dump_file),
                ],
                check=True,
                capture_output=True,
                text=True,
                timeout=60,
            )
            config = write_config(workdir)
            restored_env = write_dsn(workdir, restored_dsn)
            code, listing, err = run(["principal", "list", "--config", config], environ=restored_env)
            assert (code, err) == (0, "")
            assert str(ensured_id) in listing
            assert run(["principal", "revoke", "--config", config, "--id", str(ensured_id)], environ=restored_env) == (
                0,
                f"- {ensured_id} revoked\n",
                "",
            )
            with connect(restored_dsn) as restored_db:
                with pytest.raises(ChatError, match="^UNAUTHENTICATED$"):
                    authenticate(restored_db, token, registration=True)
        finally:
            drop_stmt = sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(restored_name))
            admin_conn.execute(drop_stmt)
