"""relay_core: a small Twilio Conversation Relay server core shared by Awaab Line and Pretexter.

Vendored into each project at a tagged version (see VERSION). Change it upstream in awaab-line
and re-sync; do not edit vendored copies.
"""

from pathlib import Path

from .call import BaseHandler, Handler, RelayCall
from .server import RelaySettings, create_app
from .twiml import RelayOptions, connect_relay

__version__ = Path(__file__).with_name("VERSION").read_text().strip()

__all__ = [
    "BaseHandler",
    "Handler",
    "RelayCall",
    "RelayOptions",
    "RelaySettings",
    "__version__",
    "connect_relay",
    "create_app",
]
