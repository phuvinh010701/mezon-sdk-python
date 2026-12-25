"""
Exceptions raised by the Mezon SDK.
"""


class MezonError(Exception):
    """Base class of the errors raised by the SDK."""


class SocketNotConnectedError(MezonError, ConnectionError):
    """The socket is not connected, or the connection was lost before a response."""


class ServerError(MezonError):
    """The server refused a request sent over the socket."""

    def __init__(self, code: int, message: str):
        """
        Initialize a ServerError.

        Args:
            code: Error code returned by the server
            message: Error message returned by the server
        """
        super().__init__(f"Server error {code}: {message}")
        self.code = code
        self.message = message


class UnexpectedResponseError(MezonError):
    """The server answered a request with something other than its response."""
