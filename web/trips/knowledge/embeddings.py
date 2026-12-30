"""Turns text into vectors.

"bedrock" uses an embedding model through Amazon Bedrock and costs money.
"demo" is a stand-in that only counts shared words: it is free and repeatable,
so demo mode and the tests work with no AWS account, but it is not semantic.
"""

import hashlib
import json
import math
import re

from django.conf import settings

_STOPWORDS = frozenset(
    "a about an and are as at be been but by can do for from had has have if in into is it its of on or so "
    "some than that the their them then there these they this to was were which will with you your".split()
)


def _words(text):
    for word in re.findall(r"[a-z0-9]+", text.lower()):
        if word not in _STOPWORDS and len(word) > 1:
            yield word[:-1] if len(word) > 3 and word.endswith("s") else word


class DemoEmbedder:
    """Hashed bag of words, normalised to length 1."""

    min_score = 0.15

    def __init__(self, dimensions=1024):
        self.dimensions = dimensions
        self.name = f"demo-words-v1:{dimensions}"
        self.tokens = None  # no model is called, so there is nothing to count

    def related(self, query, text):
        """Hashing can give two texts with no word in common a score. Those are not matches."""
        return bool(set(_words(query)) & set(_words(text)))

    def embed(self, text):
        counts = {}
        for word in _words(text):
            slot = int.from_bytes(hashlib.sha256(word.encode()).digest()[:4], "big") % self.dimensions
            counts[slot] = counts.get(slot, 0) + 1
        vector = [0.0] * self.dimensions
        for slot, count in counts.items():
            vector[slot] = 1 + math.log(count)
        length = math.sqrt(sum(value * value for value in vector))
        return [value / length for value in vector] if length else vector


class BedrockEmbedder:
    """An Amazon Titan Text Embeddings V2 model, one text per call."""

    def __init__(self, model_id, dimensions, min_score):
        self.model_id = model_id
        self.dimensions = dimensions
        self.min_score = min_score
        self.name = f"{model_id}:{dimensions}"
        self.tokens = 0  # as reported by Bedrock, across this object's calls
        self._client = None

    def related(self, query, text):
        return True  # similarity is judged by the score alone

    def embed(self, text):
        if self._client is None:
            import boto3
            from botocore.config import Config

            self._client = boto3.client(
                "bedrock-runtime", region_name=settings.AWS_REGION,
                config=Config(connect_timeout=3, read_timeout=10, retries={"max_attempts": 1}),
            )
        response = self._client.invoke_model(
            modelId=self.model_id,
            body=json.dumps({"inputText": text, "dimensions": self.dimensions, "normalize": True}),
            contentType="application/json",
            accept="application/json",
        )
        body = json.loads(response["body"].read())
        vector = body["embedding"]
        if len(vector) != self.dimensions or not all(isinstance(value, (int, float)) for value in vector):
            raise ValueError("the embedding model returned an unexpected vector")
        self.tokens += body.get("inputTextTokenCount", 0)
        return vector


def make_embedder():
    """The configured embedder, or None when destination notes are switched off."""
    provider = settings.EMBEDDING_PROVIDER
    if provider == "demo":
        return DemoEmbedder(settings.EMBEDDING_DIMENSIONS)
    if provider == "bedrock":
        return BedrockEmbedder(
            settings.BEDROCK_EMBED_MODEL_ID, settings.EMBEDDING_DIMENSIONS, settings.RAG_MIN_SCORE
        )
    return None
