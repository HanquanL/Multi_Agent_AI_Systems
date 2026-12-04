"""Experimental CPU-only lexical retriever from PR #1, kept only for the retrieval replays (F41).

Hashed word unigrams and character 3-/4-grams, no model. Not part of the gateway: searched in an
index, it sent about twice as many unrelated candidates to the judge as embeddings and reused
fewer answers, so it cost more overall.
"""

import hashlib
import math
import re
from collections import Counter

_TOKEN = re.compile(r"\w+", re.UNICODE)


class LocalNLPEmbedder:
    """A dependency-free lexical alternative to a remote embedding provider.

    The feature-space version is part of model_version so incompatible vectors
    are not mixed in the index. This vector is used only to shortlist questions.
    """

    def __init__(self, *, dimensions: int = 512):
        if dimensions < 32:
            raise ValueError("dimensions must be at least 32")
        self.dimensions = dimensions

    async def model_version(self) -> str:
        return f"local-nlp:word-char3-4:v1:d{self.dimensions}"

    async def embed(self, text: str) -> tuple[float, ...]:
        counts: Counter[str] = Counter()
        for token in _TOKEN.findall(text.casefold()):
            counts[f"word:{token}"] += 3
            padded = f" {token} "
            for n in (3, 4):
                for start in range(len(padded) - n + 1):
                    counts[f"char{n}:{padded[start:start + n]}"] += 1

        vector = [0.0] * self.dimensions
        for feature, count in counts.items():
            digest = hashlib.blake2b(feature.encode("utf-8"), digest_size=8).digest()
            position = int.from_bytes(digest, "big") % self.dimensions
            vector[position] += count

        norm = math.sqrt(sum(value * value for value in vector))
        return tuple(value / norm for value in vector) if norm else tuple(vector)
