"""relkit: make scheduled jobs observable without a monitoring platform."""

__version__ = "0.1.0"

from relkit.clock import FakeClock, SystemClock
from relkit.config import ConfigError, load_config
from relkit.heartbeat import monitored, run

__all__ = [
    "ConfigError",
    "FakeClock",
    "SystemClock",
    "__version__",
    "load_config",
    "monitored",
    "run",
]
