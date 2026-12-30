from unittest import mock

import boto3
from botocore.stub import Stubber
from django.test import SimpleTestCase, override_settings

from trips.agent import fake
from trips.agent.loop import SYSTEM
from trips.agent.model import BedrockModel
from trips.agent.tools import TOOL_CONFIG, TOOL_NAMES, run_tool
from trips.bedrock import narrate_with_bedrock, response_text


def stubbed_client():
    """A real boto3 client that checks requests against the Converse API and sends nothing."""
    client = boto3.client("bedrock-runtime", region_name="us-east-1", aws_access_key_id="x", aws_secret_access_key="x")
    return client, Stubber(client)


def converse_response(text):
    return {
        **fake.answer(text),
        "usage": {"inputTokens": 1, "outputTokens": 1, "totalTokens": 2},
        "metrics": {"latencyMs": 1},
    }


@override_settings(BEDROCK_MODEL_ID="amazon.nova-lite-v1:0", AWS_REGION="ap-south-1")
class ConverseTests(SimpleTestCase):
    def test_agent_model_sends_exactly_this_converse_request(self):
        messages = [{"role": "user", "content": [{"text": "hi"}]}]
        client, stubber = stubbed_client()
        stubber.add_response("converse", converse_response("hello"), expected_params={
            "modelId": "amazon.nova-lite-v1:0",
            "system": [{"text": SYSTEM}],
            "messages": messages,
            "inferenceConfig": {"maxTokens": 2000, "temperature": 0},
            "toolConfig": TOOL_CONFIG,
        })
        with stubber, mock.patch("boto3.client", return_value=client) as make_client:
            response = BedrockModel().converse(messages, SYSTEM, TOOL_CONFIG)
        make_client.assert_called_once_with("bedrock-runtime", region_name="ap-south-1")
        self.assertEqual(response_text(response), "hello")
        stubber.assert_no_pending_responses()

    def test_narration_uses_converse_and_keeps_the_price_audit(self):
        plan = {"budget": 100, "total": 90, "fits_budget": True, "valid": True, "route": "A → B → A"}
        for reply, source in (("Total ₹90.", "bedrock"), ("Total ₹91.", "template")):
            client, stubber = stubbed_client()
            stubber.add_response("converse", converse_response(reply))
            with stubber, mock.patch("boto3.client", return_value=client):
                self.assertEqual(narrate_with_bedrock(plan)[1], source)


class ToolDispatchTests(SimpleTestCase):
    def test_the_three_tools(self):
        self.assertEqual(TOOL_NAMES, ["search_city", "plan_trip", "check_budget"])

    def test_unknown_tool_never_reaches_the_gate(self):
        with mock.patch("trips.gate.call_tool") as call:
            result = run_tool("../health", {})
        self.assertTrue(result.is_error)
        call.assert_not_called()

    def test_gate_failures_become_error_results(self):
        with mock.patch("trips.gate.call_tool", side_effect=OSError("connection refused")):
            result = run_tool("search_city", {"query": "goa"})
        self.assertEqual((result.is_error, result.content), (True, {"error": "connection refused"}))
