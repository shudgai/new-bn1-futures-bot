"""Global HARD SAFETY test isolation for account state files.

1. Per-test guard: any BinanceTestnetAccount whose state path resolves to the
   production default (data/testnet_account.json) raises immediately, so a
   test can never read or write production account state. Patching is on the
   class method within the test process only (no shared file, no race).
2. Session sentinel: SHA256 / mtime / size / existence of the production
   testnet state file are recorded at session start and verified at the end;
   any difference fails the session.
"""
import hashlib
import ipaddress
import os
import socket
import tempfile

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PRODUCTION_TESTNET_STATE_FILE = os.path.join(REPO_ROOT, "data", "testnet_account.json")
_PROTECTED = (
    PRODUCTION_TESTNET_STATE_FILE,
    PRODUCTION_TESTNET_STATE_FILE + ".tmp",
    PRODUCTION_TESTNET_STATE_FILE + ".staged",
)
PRODUCTION_TELEMETRY_FILE = os.path.join(REPO_ROOT, "logs", "profit_exit_telemetry.jsonl")
PRODUCTION_PAPER_TRADE_LOG_FILE = os.path.join(REPO_ROOT, "logs", "paper_trades.jsonl")
PRODUCTION_WAIT_ENTRY_STATE_FILE = os.path.join(REPO_ROOT, "data", "wait_entry_state.json")
PRODUCTION_PAPER_ACCOUNT_FILE = os.path.join(REPO_ROOT, "data", "paper_account.json")
PRODUCTION_PAPER_ACCOUNT_BACKUP = os.path.join(
    REPO_ROOT, "data", "paper_account_backup_20261122_124157.json",
)
_SENTINEL_PATHS = _PROTECTED + (
    PRODUCTION_TELEMETRY_FILE,
    PRODUCTION_PAPER_TRADE_LOG_FILE,
    PRODUCTION_WAIT_ENTRY_STATE_FILE,
    PRODUCTION_PAPER_ACCOUNT_FILE,
    PRODUCTION_PAPER_ACCOUNT_BACKUP,
)
TELEMETRY_LOGGER_NAME = "ProfitExitTelemetry"
_sentinel_before = {}
_test_state_dir = tempfile.TemporaryDirectory(prefix="aidan-pytest-state-")
_state_isolation_installed = False


def _is_within(path, root):
    try:
        return os.path.commonpath(
            (os.path.realpath(os.fspath(path)), os.path.realpath(os.fspath(root))),
        ) == os.path.realpath(os.fspath(root))
    except (TypeError, ValueError, OSError):
        return False


def _is_local_endpoint(address):
    if not isinstance(address, (tuple, list)) or not address:
        return False
    host = address[0]
    if host is None:
        return True
    if isinstance(host, bytes):
        host = host.decode("ascii", errors="ignore")
    if not isinstance(host, str):
        return False
    if host.lower().rstrip(".") == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.split("%", 1)[0]).is_loopback
    except ValueError:
        return False


def pytest_configure(config):
    """Redirect module-level account/WAIT singletons before test modules import them."""
    global _state_isolation_installed
    if _state_isolation_installed:
        return

    import core.paper_account as paper_account
    from core.models.paper_account_tracker import (
        PaperAccountTracker,
        resolve_log_file_path,
    )
    from core.services.wait_entry_authority import WaitEntryAuthority

    isolated_paper_state = os.path.join(_test_state_dir.name, "paper_account.json")
    paper_account.STATE_FILE = isolated_paper_state
    production_paper_real = os.path.realpath(PRODUCTION_PAPER_ACCOUNT_FILE)

    def redirect_paper_state(method):
        def guarded(self, *args, **kwargs):
            if os.path.realpath(paper_account.STATE_FILE) == production_paper_real:
                paper_account.STATE_FILE = isolated_paper_state
            return method(self, *args, **kwargs)
        return guarded

    for method_name in ("load_state", "save_state", "reset_state"):
        setattr(
            paper_account.PaperAccount,
            method_name,
            redirect_paper_state(getattr(paper_account.PaperAccount, method_name)),
        )

    original_tracker_init = PaperAccountTracker.__init__
    isolated_paper_ledger = os.path.join(_test_state_dir.name, "paper_trades.jsonl")

    def isolated_tracker_init(
        self,
        initial_balance=None,
        order_fraction=None,
        min_order_usdt=5.0,
        max_order_usdt=None,
        log_file_path="logs/paper_trades.jsonl",
        auto_resume=False,
    ):
        resolved_path = resolve_log_file_path(log_file_path)
        if not _is_within(resolved_path, tempfile.gettempdir()):
            resolved_path = isolated_paper_ledger
        return original_tracker_init(
            self,
            initial_balance=initial_balance,
            order_fraction=order_fraction,
            min_order_usdt=min_order_usdt,
            max_order_usdt=max_order_usdt,
            log_file_path=resolved_path,
            auto_resume=auto_resume,
        )

    PaperAccountTracker.__init__ = isolated_tracker_init

    original_wait_init = WaitEntryAuthority.__init__
    original_wait_save = WaitEntryAuthority._save
    production_wait_real = os.path.realpath(PRODUCTION_WAIT_ENTRY_STATE_FILE)
    isolated_wait_state = os.path.join(_test_state_dir.name, "wait_entry_state.json")

    def isolated_wait_init(self, state_path=None):
        if state_path is None:
            state_path = isolated_wait_state
        elif os.path.realpath(os.fspath(state_path)) == production_wait_real:
            raise RuntimeError(
                "[TEST_ISOLATION] WaitEntryAuthority resolved the production state "
                "path; pass an isolated state_path in tests"
            )
        return original_wait_init(self, state_path=state_path)

    def guarded_wait_save(self):
        if os.path.realpath(self._path) == production_wait_real:
            raise RuntimeError(
                "[TEST_ISOLATION] WaitEntryAuthority attempted to write production state"
            )
        return original_wait_save(self)

    WaitEntryAuthority.__init__ = isolated_wait_init
    WaitEntryAuthority._save = guarded_wait_save
    _state_isolation_installed = True


def _fingerprint(path):
    if not os.path.exists(path):
        return {"exists": False}
    if os.path.isdir(path):
        return {"exists": True, "dir": True, "mtime_ns": os.stat(path).st_mtime_ns}
    with open(path, "rb") as handle:
        digest = hashlib.sha256(handle.read()).hexdigest()
    stat = os.stat(path)
    return {"exists": True, "sha256": digest, "mtime_ns": stat.st_mtime_ns, "size": stat.st_size}


def pytest_sessionstart(session):
    for path in _SENTINEL_PATHS:
        _sentinel_before[path] = _fingerprint(path)


def pytest_sessionfinish(session, exitstatus):
    changed = [p for p in _SENTINEL_PATHS if _fingerprint(p) != _sentinel_before.get(p)]
    if changed:
        session.exitstatus = 1
        print(f"\n[TEST_ISOLATION] PRODUCTION STATE CHANGED DURING TEST SESSION: {changed}")
    _test_state_dir.cleanup()


def _is_protected(path):
    real = os.path.realpath(str(path))
    return any(real == os.path.realpath(p) for p in _PROTECTED)


@pytest.fixture(autouse=True)
def _forbid_production_testnet_state(monkeypatch):
    try:
        from core.testnet_account import BinanceTestnetAccount
    except Exception:
        yield
        return
    original = BinanceTestnetAccount.__dict__["_state_path"]

    def guarded(self):
        path = original(self)
        if _is_protected(path):
            raise RuntimeError(
                "[TEST_ISOLATION] BinanceTestnetAccount resolved the production state "
                "path; pass state_file=<tmp_path> in tests")
        return path

    monkeypatch.setattr(BinanceTestnetAccount, "_state_path", guarded)
    yield


@pytest.fixture(autouse=True)
def _isolate_reverse_window_registry(monkeypatch):
    """Structure-exit reverse windows are process state; never leak them between tests."""
    import core.gates.master_gate_funnel as funnel

    monkeypatch.setattr(funnel, "_STRUCTURE_EXITS", {})


@pytest.fixture(autouse=True)
def _default_ai_regime_for_entry_unit_tests(monkeypatch):
    """Keep unrelated entry tests independent of the asynchronous local AI service."""
    from core.gates.pipeline import pipeline

    monkeypatch.setattr(
        pipeline, "market_regime_provider", lambda _symbol: "TRENDING",
    )


@pytest.fixture(autouse=True)
def _isolate_wait_entry_state(monkeypatch, tmp_path):
    """Redirect default WaitEntryAuthority() to per-test tmp_path so data/wait_entry_state.json is never mutated."""
    try:
        from core.services.wait_entry_authority import WaitEntryAuthority
    except Exception:
        yield
        return

    original_init = WaitEntryAuthority.__init__
    prod_real = os.path.realpath(PRODUCTION_WAIT_ENTRY_STATE_FILE)

    def guarded_init(self, state_path=None):
        if state_path is None:
            state_path = tmp_path / "wait_entry_state.json"
        elif os.path.realpath(os.fspath(state_path)) == prod_real:
            raise RuntimeError(
                "[TEST_ISOLATION] WaitEntryAuthority resolved the production state "
                "path; pass state_path=<tmp_path> in tests"
            )
        return original_init(self, state_path=state_path)

    monkeypatch.setattr(WaitEntryAuthority, "__init__", guarded_init)
    yield


@pytest.fixture(autouse=True)
def _isolate_paper_account_tracker_ledger(monkeypatch, tmp_path):
    """Keep PaperAccountTracker defaults and explicit repo paths inside this test's tmp_path."""
    from core.models.paper_account_tracker import (
        PaperAccountTracker,
        resolve_log_file_path,
    )

    original_init = PaperAccountTracker.__init__
    test_ledger = tmp_path / "paper_trades.jsonl"

    def isolated_init(
        self,
        initial_balance=None,
        order_fraction=None,
        min_order_usdt=5.0,
        max_order_usdt=None,
        log_file_path="logs/paper_trades.jsonl",
        auto_resume=False,
    ):
        resolved_path = resolve_log_file_path(log_file_path)
        if not _is_within(resolved_path, tempfile.gettempdir()):
            resolved_path = str(test_ledger)
        return original_init(
            self,
            initial_balance=initial_balance,
            order_fraction=order_fraction,
            min_order_usdt=min_order_usdt,
            max_order_usdt=max_order_usdt,
            log_file_path=resolved_path,
            auto_resume=auto_resume,
        )

    monkeypatch.setattr(PaperAccountTracker, "__init__", isolated_init)
    yield


@pytest.fixture(autouse=True)
def _offline_network_guard(monkeypatch):
    """Allow loopback-only sockets during offline tests."""
    original_connect = socket.socket.connect
    original_connect_ex = socket.socket.connect_ex
    original_create_connection = socket.create_connection
    original_getaddrinfo = socket.getaddrinfo

    def guarded_connect(sock, address):
        if sock.family != socket.AF_UNIX and not _is_local_endpoint(address):
            raise RuntimeError("[TEST_NETWORK_ISOLATION] external socket connection blocked")
        return original_connect(sock, address)

    def guarded_connect_ex(sock, address):
        if sock.family != socket.AF_UNIX and not _is_local_endpoint(address):
            raise RuntimeError("[TEST_NETWORK_ISOLATION] external socket connection blocked")
        return original_connect_ex(sock, address)

    def guarded_create_connection(address, *args, **kwargs):
        if not _is_local_endpoint(address):
            raise RuntimeError("[TEST_NETWORK_ISOLATION] external socket connection blocked")
        return original_create_connection(address, *args, **kwargs)

    def guarded_getaddrinfo(host, *args, **kwargs):
        if host is not None and not _is_local_endpoint((host,)):
            raise RuntimeError("[TEST_NETWORK_ISOLATION] external DNS lookup blocked")
        return original_getaddrinfo(host, *args, **kwargs)

    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", guarded_connect_ex)
    monkeypatch.setattr(socket, "create_connection", guarded_create_connection)
    monkeypatch.setattr(socket, "getaddrinfo", guarded_getaddrinfo)
    yield


@pytest.fixture
def testnet_state_file(tmp_path):
    """Per-test isolated state path for BinanceTestnetAccount(state_file=...)."""
    return str(tmp_path / "testnet_account.json")


def _is_production_telemetry(path):
    try:
        return os.path.realpath(os.fspath(path)) == os.path.realpath(PRODUCTION_TELEMETRY_FILE)
    except Exception:
        return False


@pytest.fixture(autouse=True)
def _isolate_profit_exit_telemetry(monkeypatch, tmp_path):
    """Global test-only isolation for ProfitExitTelemetry (no production change).

    - TELEMETRY_DIR / TELEMETRY_FILE module globals are redirected to tmp_path,
      so get_telemetry_logger() builds its FileHandler on a per-test file.
    - logging.FileHandler is fail-closed against the production telemetry path.
    - Logger handlers / level / propagate / disabled and ProfitExitTelemetry.ENABLED
      are snapshotted and restored; handlers created during the test are closed.
    """
    import logging

    logger = logging.getLogger(TELEMETRY_LOGGER_NAME)
    saved_handlers = list(logger.handlers)
    saved_level, saved_propagate, saved_disabled = logger.level, logger.propagate, logger.disabled

    telemetry_cls = None
    saved_enabled = None
    try:
        import core.services.exits.profit_exit_telemetry as telemetry_mod
    except Exception:
        telemetry_mod = None
    if telemetry_mod is not None:
        test_dir = tmp_path / "telemetry_logs"
        monkeypatch.setattr(telemetry_mod, "TELEMETRY_DIR", str(test_dir))
        monkeypatch.setattr(telemetry_mod, "TELEMETRY_FILE", str(test_dir / "profit_exit_telemetry.jsonl"))
        telemetry_cls = telemetry_mod.ProfitExitTelemetry
        saved_enabled = telemetry_cls.ENABLED

    real_file_handler = logging.FileHandler

    class _GuardedFileHandler(real_file_handler):
        def __init__(self, filename, *args, **kwargs):
            if _is_production_telemetry(filename):
                raise RuntimeError(
                    "[TEST_ISOLATION] attempted to open production telemetry log")
            # Explicit base call: stdlib BaseRotatingHandler invokes
            # logging.FileHandler.__init__(self, ...) on non-subclass instances.
            real_file_handler.__init__(self, filename, *args, **kwargs)

    monkeypatch.setattr(logging, "FileHandler", _GuardedFileHandler)

    import logging.handlers
    real_rotating_handler = logging.handlers.RotatingFileHandler

    class _GuardedRotatingFileHandler(real_rotating_handler):
        def __init__(self, filename, *args, **kwargs):
            if _is_production_telemetry(filename):
                raise RuntimeError(
                    "[TEST_ISOLATION] attempted to open production telemetry log")
            real_rotating_handler.__init__(self, filename, *args, **kwargs)

    monkeypatch.setattr(logging.handlers, "RotatingFileHandler", _GuardedRotatingFileHandler)

    # Start every test with no inherited telemetry handlers.
    logger.handlers = []
    try:
        yield
    finally:
        for handler in list(logger.handlers):
            if handler not in saved_handlers:
                logger.removeHandler(handler)
                try:
                    handler.close()
                except Exception:
                    pass
        logger.handlers = saved_handlers
        logger.setLevel(saved_level)
        logger.propagate = saved_propagate
        logger.disabled = saved_disabled
        if telemetry_cls is not None:
            telemetry_cls.ENABLED = saved_enabled


@pytest.fixture
def telemetry_log_file():
    """Path of the per-test isolated telemetry file (for payload assertions)."""
    import core.services.exits.profit_exit_telemetry as telemetry_mod
    return telemetry_mod.TELEMETRY_FILE
