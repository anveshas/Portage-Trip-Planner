"""A scripted model, so the loop can be tested with no AWS account and no cost."""

import copy


def _response(content, stop_reason):
    return {"output": {"message": {"role": "assistant", "content": content}}, "stopReason": stop_reason}


def answer(text, stop_reason="end_turn"):
    """The model replies with text and stops."""
    return _response([{"text": text}], stop_reason)


def use_tools(*calls):
    """The model asks for one or more tools. Each call is (tool_use_id, name, arguments)."""
    return _response(
        [{"toolUse": {"toolUseId": use_id, "name": name, "input": arguments}} for use_id, name, arguments in calls],
        "tool_use",
    )


class FakeModel:
    def __init__(self, *responses):
        self._responses = list(responses)
        self.calls = []  # what each converse() call was given

    def converse(self, messages, system, tool_config):
        # Copied, because the loop keeps appending to the same list.
        self.calls.append({"messages": copy.deepcopy(messages), "system": system, "tool_config": tool_config})
        if not self._responses:
            raise AssertionError("the loop called the model more times than the test scripted")
        return self._responses.pop(0)
