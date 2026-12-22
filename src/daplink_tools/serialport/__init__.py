"""Serial ports held by the worker (docs/serial-api.md).

Not named ``serial``, which would shadow pyserial. No Qt imports; pyserial is imported only when a real
port is listed or opened.
"""

DRIVER_UNAVAILABLE = "SERIAL_DRIVER_UNAVAILABLE"
PORT_NOT_FOUND = "SERIAL_PORT_NOT_FOUND"
PORT_BUSY = "SERIAL_PORT_BUSY"
CONFIG_REJECTED = "SERIAL_CONFIG_REJECTED"
ALREADY_OPEN = "SERIAL_ALREADY_OPEN"
LIMIT = "SERIAL_LIMIT"
NOT_OPEN = "SERIAL_NOT_OPEN"
IO_ERROR = "SERIAL_IO_ERROR"
IN_USE = "SERIAL_IN_USE"
