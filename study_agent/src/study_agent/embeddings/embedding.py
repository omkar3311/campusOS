from langchain_huggingface import (
    HuggingFaceEmbeddings
)

from study_agent.config import settings
from study_agent.logger import LOGGER


class EmbeddingModel:

    def __init__(self):

        LOGGER.info(
            "Loading embedding model: %s",
            settings.embedding_model_name
        )

        try:

            # Original model load kept for reference and disabled to avoid repeated startup downloads.
            # self.model = HuggingFaceEmbeddings(
            #     model_name=(
            #         settings.embedding_model_name
            #     ),
            #     model_kwargs={
            #         "device": settings.embedding_device
            #     },
            #     encode_kwargs={
            #         "normalize_embeddings": (
            #             settings.normalize_embeddings
            #         )
            #     }
            # )
            try:
                import sys
                from pathlib import Path

                root_dir = str(Path(__file__).resolve().parents[4])
                if root_dir not in sys.path:
                    sys.path.append(root_dir)

                from shared_models import (
                    SHARED_EMBEDDING_MODEL_NAME,
                    get_shared_embedding_model,
                )

                if settings.embedding_model_name == SHARED_EMBEDDING_MODEL_NAME:
                    self.model = get_shared_embedding_model()
                    if self.model is not None:
                        LOGGER.info(
                            "Reusing shared embedding model: %s",
                            settings.embedding_model_name,
                        )
                else:
                    self.model = None
            except Exception as exc:
                LOGGER.warning(
                    "Could not load shared embedding model: %s",
                    exc,
                )
                self.model = None

            if self.model is None:
                LOGGER.warning(
                    "Falling back to loading dedicated HuggingFaceEmbeddings: %s",
                    settings.embedding_model_name,
                )
                self.model = HuggingFaceEmbeddings(
                    model_name=(
                        settings.embedding_model_name
                    ),
                    model_kwargs={
                        "device": settings.embedding_device
                    },
                    encode_kwargs={
                        "normalize_embeddings": (
                            settings.normalize_embeddings
                        )
                    }
                )

            LOGGER.info(
                "Embedding model loaded successfully."
            )

        except Exception:

            LOGGER.exception(
                "Failed to load embedding model."
            )

            raise

    def get_model(self):

        return self.model