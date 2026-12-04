"""Import the HTTP stand-in before the demo bot opens its API sessions."""

from __future__ import annotations

import logging

import tests.green_api_standin  # noqa: F401
import bot  # noqa: F401

logging.getLogger("whatsapp_demo_bot").setLevel(logging.ERROR)
logging.getLogger("whatsapp-chatbot-python").setLevel(logging.ERROR)
logging.getLogger("whatsapp-api-client-python").setLevel(logging.ERROR)
