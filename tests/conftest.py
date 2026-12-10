import pytest

from daplink_tools.backends.demo import DemoBackend
from daplink_tools.core.models import ConnectionConfig, OperationContext
from daplink_tools.core.service import OperationService


@pytest.fixture
def context():
    return OperationContext()


@pytest.fixture
def service():
    backend = DemoBackend()
    backend.connect(ConnectionConfig(probe_id="DEMO-CMSIS-DAP-001"))
    return OperationService(backend)
