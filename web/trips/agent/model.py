"""What the agent loop talks to.

A model is anything with converse(messages, system, tool_config) that returns a
Bedrock Converse response. FakeModel in fake.py is the other implementation.
"""

from trips import bedrock


class BedrockModel:
    def __init__(self, config=None):
        self._config = config  # botocore timeouts and retries

    def converse(self, messages, system, tool_config):
        return bedrock.converse(messages, system, tool_config, max_tokens=2000, config=self._config)
