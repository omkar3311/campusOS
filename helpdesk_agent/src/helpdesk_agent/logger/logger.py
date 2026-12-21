from __future__ import annotations

import logging
import os
from datetime import datetime
from pathlib import Path


class LoggerConfig:

    def __init__(self):

        self.project_root = (
            Path(__file__)
            .resolve()
            .parents[3]
        )

        self.log_dir = (
            self.project_root / "logs"
        )

        self.log_dir.mkdir(
            parents=True,
            exist_ok=True,
        )

        timestamp = datetime.now().strftime(
            "%H-%M-%S_%d-%m-%Y"
        )

        self.log_file = (
            self.log_dir
            / f"{timestamp}.log"
        )


class Logger:

    def __init__(
        self,
        config: LoggerConfig | None = None,
    ):

        self.config = (
            config
            or LoggerConfig()
        )

        self._configure()

    def _configure(self):

        root_logger = logging.getLogger()

        log_level = getattr(
            logging,
            os.getenv("LOG_LEVEL", "INFO").upper(),
            logging.INFO,
        )
        root_logger.setLevel(log_level)

        formatter = logging.Formatter(
            "%(asctime)s - "
            "%(name)s - "
            "%(levelname)s - "
            "%(message)s"
        )

        console_exists = any(
            getattr(
                handler,
                "_helpdesk_agent_console",
                False,
            )
            for handler in root_logger.handlers
        )

        if not console_exists:

            console_handler = (
                logging.StreamHandler()
            )

            console_handler.setLevel(
                logging.INFO
            )

            console_handler.setFormatter(
                formatter
            )

            console_handler._helpdesk_agent_console = True

            root_logger.addHandler(
                console_handler
            )

        file_exists = any(
            getattr(
                handler,
                "_helpdesk_agent_file",
                False,
            )
            for handler in root_logger.handlers
        )

        if not file_exists:

            file_handler = logging.FileHandler(
                self.config.log_file,
                encoding="utf-8",
            )

            file_handler.setLevel(
                log_level
            )

            file_handler.setFormatter(
                formatter
            )

            file_handler._helpdesk_agent_file = True

            root_logger.addHandler(
                file_handler
            )

        logging.getLogger(
            "httpcore"
        ).setLevel(logging.WARNING)

        logging.getLogger(
            "httpx"
        ).setLevel(logging.WARNING)

        logging.getLogger(
            "hpack"
        ).setLevel(logging.WARNING)

        logging.getLogger(
            "h2"
        ).setLevel(logging.WARNING)

        logging.getLogger(
            "hyper"
        ).setLevel(logging.WARNING)

        logging.getLogger(
            "huggingface_hub"
        ).setLevel(logging.WARNING)

        logging.getLogger(
            "sentence_transformers"
        ).setLevel(logging.WARNING)

        logging.getLogger(
            "transformers"
        ).setLevel(logging.WARNING)

        logging.getLogger(
            "chromadb"
        ).setLevel(logging.WARNING)

        logging.getLogger(
            "urllib3"
        ).setLevel(logging.WARNING)

        logging.getLogger(
            "groq"
        ).setLevel(logging.WARNING)

        logging.getLogger(
            "groq._base_client"
        ).setLevel(logging.WARNING)

        logging.getLogger(
            "openai"
        ).setLevel(logging.WARNING)

        logging.getLogger(
            "google"
        ).setLevel(logging.WARNING)

        logging.getLogger(
            "langchain"
        ).setLevel(logging.INFO)

        logging.getLogger(
            "langgraph"
        ).setLevel(logging.INFO)


_logger = Logger()

LOGGER = logging.getLogger(
    "helpdesk_agent"
)