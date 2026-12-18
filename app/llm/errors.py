class LLMError(Exception):
    retryable = False


class LLMRateLimited(LLMError):
    retryable = True

    def __init__(self, retry_after: float | None = None):
        super().__init__("429 from provider")
        self.retry_after = retry_after


class LLMServerError(LLMError):
    retryable = True


class LLMTimeout(LLMError):
    retryable = True


class LLMBadRequest(LLMError):
    retryable = False
