"""
Toxicity classifier using the AlgoShield-Algospeak-Detection HuggingFace model.
"""

from typing import Any
import logging

logger = logging.getLogger(__name__)


def _is_toxic_label(raw_label: str) -> bool:
    """
    Map a HuggingFace label name to "is this the toxic class?".

    WHY exact matches: a substring check ("toxic" in label) is also true for
    "non-toxic", which would turn the benign class into the toxic one.
    """
    return raw_label.lower() in ("toxic", "label_1", "1", "positive")


class ToxicityClassifier:
    """
    Wrapper around the fine-tuned DistilBERT toxicity model.

    WHY lazy loading: calling _load_model() inside __init__ triggers a 250MB
    model download at import time, before uvicorn binds to port 7860.
    HuggingFace Spaces sees no response and kills the container with no logs.
    Instead, main.py calls _load_model() explicitly inside lifespan(), after
    the server is already up and logging.
    """

    _instance: "ToxicityClassifier | None" = None

    def __new__(cls) -> "ToxicityClassifier":
        # WHY singleton: the model is ~250MB, so every caller must share one copy.
        # main.py loads it and seed_if_empty() reuses it. Without this, the
        # seeder gets its own instance that was never loaded and always gives up.
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._instance._pipeline = None
        return cls._instance

    def _load_model(self) -> None:
        """Load the HuggingFace pipeline. Called once by lifespan() in main.py."""
        if self._pipeline is not None:
            return

        try:
            import torch  # noqa: F401
            from transformers import pipeline

            logger.info("Loading AlgoShield-Algospeak-Detection model...")
            self._pipeline = pipeline(
                "text-classification",
                model="odeliyach/AlgoShield-Algospeak-Detection",
            )
            logger.info("Model loaded successfully")
        except Exception as exc:
            logger.error("Failed to load model: %s", exc, exc_info=True)
            self._pipeline = None

    @property
    def is_ready(self) -> bool:
        """True once the pipeline is loaded and predictions are real."""
        return self._pipeline is not None

    def predict(self, text: str) -> dict[str, Any]:
        """Classify a single text. `score` is always P(toxic)."""
        if not text or not text.strip():
            return {"label": "non-toxic", "score": 0.0}
        # WHY delegate: one code path means /predict and /fetch-and-analyze can
        # never disagree about what a score means.
        results = self.predict_batch([text])
        return results[0] if results else {"label": "non-toxic", "score": 0.0}

    def predict_batch(self, texts: list[str]) -> list[dict[str, Any]]:
        """
        Classify a list of texts in a single forward pass.

        Returns one result per input, in order, or an empty list on failure.
        `score` is always P(toxic), and `label` is the model's own argmax.
        """
        if not texts or self._pipeline is None:
            return []

        try:
            outputs = self._pipeline(
                texts,
                # WHY top_k=None: by default the pipeline returns only the winning
                # class and ITS confidence. A harmless post then comes back as
                # ("LABEL_0", 0.95), and comparing 0.95 to the toxicity threshold
                # flags it as toxic. Asking for every class lets us always read
                # the probability of the toxic one.
                top_k=None,
                # WHY explicit batch_size: passing a list is not enough. The
                # pipeline's default batch_size is 1, which silently runs one
                # forward pass per text.
                batch_size=len(texts),
                truncation=True,
                max_length=512,
            )
        except Exception as exc:
            logger.error("predict_batch() failed: %s", exc, exc_info=True)
            return []

        results: list[dict[str, Any]] = []
        for class_scores in outputs:
            toxic_score = next(
                (float(c["score"]) for c in class_scores if _is_toxic_label(c["label"])),
                None,
            )
            if toxic_score is None:
                # WHY fail loudly: guessing would store wrong scores that look real.
                logger.error("No toxic class among model labels: %s", class_scores)
                return []
            label = "toxic" if toxic_score >= 0.5 else "non-toxic"
            results.append({"label": label, "score": toxic_score})

        logger.info("predict_batch: classified %d texts", len(results))
        return results
