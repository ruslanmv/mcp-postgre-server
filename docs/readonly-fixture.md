# Disposable read-only check

Run `python -m pytest -q tests/test_readonly_fixture.py` with the dev dependencies.
The ordinary suite checks the same guarded SELECT as the registered tool and
rejects a write before database access. The paired job supplies a local
PostgreSQL bin directory, builds the pinned Inspector and puts MatrixLab's
hf directory on the test import path. Missing paired dependencies cannot
produce an integration pass.

A private temporary cluster accepts Unix-socket connections only. A bootstrap
role creates two synthetic rows. A separate restricted reader has SELECT on one
table and a two-second timeout. MatrixLab initializes Inspector over stdio.
Inspector discovers the existing MCP tools and sends exactly one parameterized
read and one forbidden write to the loopback app. A new observer connection
counts both rows after shutdown. The test deliberately interrupts the scope
and verifies cluster removal.

Only the boolean verdict and fixture digest may leave this check. Do not retain
query text, records, credentials, or driver messages. There is no enrollment,
public badge, scheduled task, external DSN or change to client responses.
Disable the optional test by omitting the paired environment.
