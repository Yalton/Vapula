"""Errors shared by Vapula HTTP route families."""


class BadInput(Exception):
    """A refused request body; the router answers 400 {"error": message, "field": field}."""

    def __init__(self, field, message):
        super().__init__(message)
        self.field, self.message = field, message
