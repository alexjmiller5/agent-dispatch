"""The runtime error every backend raises, keyed by a stable code."""


class BackendError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
