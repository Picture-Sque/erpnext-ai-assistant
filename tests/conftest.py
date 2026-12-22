"""
Shared test configuration.

The write registry (mcp_erpnext/write_registry.py) only lists Sales Order and Purchase
Order, because those are the doctypes the assistant is set up to write. Many older tests
exercise the generic crud mechanics (HTTP status mapping, envelopes, transport errors)
with Customer and Item records. Those tests are about transport behaviour, not about what
the assistant may write, so this fixture registers Customer and Item for them.

Tests that check the registry itself must see the real one. Mark them with
``@pytest.mark.real_write_registry`` (or set ``pytestmark`` at module level).
"""

import copy
import os
import tempfile

import pytest

# Tests must never touch the developer's real audit database: one test deletes and
# recreates the file at AUDIT_DB_PATH. Set before audit_logger is first imported.
# Both conftest files use the same path so one test session sees one database.
os.environ["SQLITE_AUDIT_DB_PATH"] = os.path.join(tempfile.gettempdir(), "erpnext_assistant_test_audit.db")

# load_dotenv does not override a variable that is already set, even when it is empty,
# so setting these here prevents tests from picking up OAuth settings from a local agent/.env.
for _name in ("MCP_OAUTH_ALLOWED_CLIENT_IDS", "MCP_ALLOW_INSECURE_DEV", "MCP_AUTH_MODE", "ERPNEXT_PUBLIC_BASE_URL"):
    os.environ[_name] = ""

_ALL_OPS = ("create", "update", "submit", "cancel", "delete")
_TEST_ROLES = ["System Manager", "Administrator"]

_LEGACY_TEST_DOCTYPES = {
    "Customer": {
        "duplicate_keys": ["customer_name"],
        "operations": {
            op: {
                "roles": list(_TEST_ROLES),
                "fields": ["customer_name", "phone", "email_id", "customer_group", "territory", "customer_type"],
                "child_fields": {},
            }
            for op in _ALL_OPS
        },
    },
    "Item": {
        "duplicate_keys": ["item_code"],
        "operations": {
            op: {
                "roles": list(_TEST_ROLES),
                "fields": ["item_code", "item_name", "item_group", "stock_uom"],
                "child_fields": {},
            }
            for op in _ALL_OPS
        },
    },
}


@pytest.fixture(autouse=True)
def _mcp_audit_never_touches_the_real_database(monkeypatch):
    """
    MCP calls are audited. A test that clears os.environ (or starts a server with its own environment) would fall back
    to the real agent/audit_log.db, so pin the path to the test database whatever the environment says.
    """
    from mcp_erpnext import audit

    test_path = os.environ.get("SQLITE_AUDIT_DB_PATH") or os.path.join(tempfile.gettempdir(), "erpnext_assistant_test_audit.db")
    monkeypatch.setattr(audit, "audit_db_path", lambda: os.environ.get("MCP_AUDIT_DB_PATH") or test_path)


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "real_write_registry: run against the real write registry, without the legacy test doctypes",
    )


@pytest.fixture(autouse=True)
def _legacy_write_doctypes(request, monkeypatch):
    if "real_write_registry" in request.keywords:
        yield
        return
    import mcp_erpnext.write_registry as write_registry

    extended = copy.deepcopy(write_registry.WRITE_REGISTRY)
    # These stand-ins REPLACE a real entry of the same name (Customer is now registered for real,
    # with a narrower field list and no delete) so the old tests of crud mechanics keep running.
    # A test of the real entry is marked real_write_registry and does not get this fixture.
    for name, spec in _LEGACY_TEST_DOCTYPES.items():
        extended[name] = copy.deepcopy(spec)
    monkeypatch.setattr(write_registry, "WRITE_REGISTRY", extended)
    yield


@pytest.fixture(autouse=True)
def _stub_erpnext_permission_check(monkeypatch):
    """Answer the graph's ERPNext permission question with "allowed" so no test goes to the network.
    Tests of the check itself patch graph.check_permission (or call mcp_erpnext.permissions directly)."""
    import sys

    from mcp_erpnext.permissions import ALLOWED, PermissionCheck

    for module_name in ("workflow.graph", "agent.workflow.graph"):
        module = sys.modules.get(module_name)
        if module is not None and hasattr(module, "check_permission"):
            monkeypatch.setattr(module, "check_permission", lambda *a, **k: PermissionCheck(ALLOWED))
    yield
