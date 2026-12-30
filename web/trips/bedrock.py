import json

from django.conf import settings

from trips.narrative import MONEY, audit, narrate


def converse(messages, system, tool_config=None, max_tokens=700, config=None):
    """One Bedrock Converse call. The request and response shapes are the same for every model."""
    import boto3

    request = {
        "modelId": settings.BEDROCK_MODEL_ID,
        "system": [{"text": system}],
        "messages": messages,
        "inferenceConfig": {"maxTokens": max_tokens, "temperature": 0},
    }
    if tool_config:
        request["toolConfig"] = tool_config
    options = {"config": config} if config else {}
    client = boto3.client("bedrock-runtime", region_name=settings.AWS_REGION, **options)
    return client.converse(**request)


def response_text(response):
    blocks = response["output"]["message"]["content"]
    return "".join(block.get("text", "") for block in blocks).strip()


SYSTEM = (
    "Write a short trip itinerary from the JSON only. "
    "Every rupee amount must appear in the JSON. Do not invent prices, hotels, or trains. "
    "Say that trains are an IRCTC check and are not booked."
)


def narrate_with_bedrock(plan):
    fallback = narrate(plan)
    messages = [{"role": "user", "content": [{"text": json.dumps(plan)}]}]
    text = response_text(converse(messages, SYSTEM))
    if not text or not audit(text, plan) or MONEY.search(text) is None:
        return fallback, "template"
    return text, "bedrock"
