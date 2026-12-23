class WorkflowError(Exception):
    """
    Exception raised when an error occurs in the workflow.
    """

    def __init__(self, message: str = ""):
        super().__init__(message)
        self.message = message


class LLMAdapterError(Exception):
    """
    Exception raised when an error occurs in the LLM adapter.
    """

    def __init__(self, message: str = ""):
        super().__init__(message)
        self.message = message


class LLMRefusalError(LLMAdapterError):
    """
    Exception raised when the provider refuses to answer for a safety reason.

    `code` is "content_filter", the code an OpenAI-compatible provider sets on the same
    refusal, so a caller can match both providers on one code.
    """

    code = "content_filter"


class FormatterAdapterError(Exception):
    """
    Exception raised when an error occurs in the formatter adapter.
    """

    def __init__(self, message: str = ""):
        super().__init__(message)
        self.message = message


class ClassifierAdapterError(Exception):
    """
    Exception raised when an error occurs in the classifier adapter.
    """

    def __init__(self, message: str = ""):
        super().__init__(message)
        self.message = message
