import tradingagents.default_config as default_config
from contextvars import ContextVar
from typing import Dict, Optional

# Use default config but allow it to be overridden
_config: Optional[Dict] = None

# The web server runs several analyses at once, each in its own thread. LangGraph copies
# this context into its worker threads, so every run keeps the settings it started with.
_run_config: ContextVar[Optional[Dict]] = ContextVar("tradingagents_run_config", default=None)


def initialize_config():
    """Initialize the configuration with default values."""
    global _config
    if _config is None:
        _config = default_config.DEFAULT_CONFIG.copy()


def set_config(config: Dict):
    """Update the configuration with custom values."""
    global _config
    if _config is None:
        _config = default_config.DEFAULT_CONFIG.copy()
    _config.update(config)
    _run_config.set({**(_run_config.get() or _config), **config})


def get_config() -> Dict:
    """Get the configuration of the current run, or the process-wide one outside a run."""
    run_config = _run_config.get()
    if run_config is not None:
        return run_config.copy()
    if _config is None:
        initialize_config()
    return _config.copy()


# Initialize with default config
initialize_config()
