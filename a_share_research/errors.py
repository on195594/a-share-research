"""The public request failure shared by services, read models and task admission."""


class RequestError(ValueError):
    """A request failure with its public HTTP status."""

    def __init__(self, message: str, status: int = 422):
        super().__init__(message)
        self.status = status
