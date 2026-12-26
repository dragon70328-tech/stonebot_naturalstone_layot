class NatureStoneError(Exception):
    code = "naturestone_error"
    status_code = 400

    def __init__(self, message: str, *, details: dict | None = None):
        super().__init__(message)
        self.message = message
        self.details = details or {}


class NotFound(NatureStoneError):
    code = "not_found"
    status_code = 404


class Conflict(NatureStoneError):
    code = "conflict"
    status_code = 409


class InvalidGeometry(NatureStoneError):
    code = "invalid_geometry"
    status_code = 422


class Forbidden(NatureStoneError):
    code = "forbidden"
    status_code = 403


class AssistantUnavailable(NatureStoneError):
    code = "assistant_unavailable"
    status_code = 503

