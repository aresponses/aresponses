import gc

import pytest
import pytest_socket


@pytest.fixture(autouse=True)
def _collect_garbage():
    """Fail a leak (an unclosed session, say) in the test that made it.

    Otherwise it surfaces whenever the collector next runs, in a random test.
    """
    yield
    gc.collect()


@pytest.fixture
def home_assistant_socket_guard() -> None:
    """Block sockets the way Home Assistant's test plugin does before every test.

    pytest-socket lifts the block itself after each test.
    """
    pytest_socket.socket_allow_hosts(["127.0.0.1"])
    pytest_socket.disable_socket(allow_unix_socket=True)
