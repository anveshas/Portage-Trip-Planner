from django.conf import settings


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
