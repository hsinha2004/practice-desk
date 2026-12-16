class PermanentError(Exception):
    """Retrying cannot help (corrupt file, unsupported content, limits exceeded). Fail immediately."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


class TransientError(Exception):
    """Retrying may help (OCR engine hiccup, timeout, simulated fault). Retried with backoff up to the cap."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
