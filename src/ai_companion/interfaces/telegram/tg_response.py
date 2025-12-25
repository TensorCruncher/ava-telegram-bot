import logging
import os
from io import BytesIO
from typing import Dict, Optional

import httpx
from fastapi import APIRouter, Request, Response
from langchain_core.messages import HumanMessage
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

from ai_companion.graph import graph_builder
from ai_companion.modules.image import ImageToText
from ai_companion.modules.speech import SpeechToText, TextToSpeech
from ai_companion.settings import settings

logger = logging.getLogger(__name__)

# Global module instances
speech_to_text = SpeechToText()
text_to_speech = TextToSpeech()
image_to_text = ImageToText()

# Router for Telegram respo
telegram_router = APIRouter()

# Telegram API credentials
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
TELEGRAM_API_BASE = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}"


@telegram_router.api_route("/telegram_response", methods=["POST"])
async def telegram_handler(request: Request) -> Response:
    """Handles incoming message updates from the Telegram Bot API."""

    try:
        data = await request.json()
        message = data.get("message")

        if message:
            chat_id = message["chat"]["id"]
            session_id = str(chat_id)

            # Get user message and handle different message types
            content = ""

            if "voice" in message:
                content = await process_audio_message(message)

            elif "photo" in message:
                # Get image caption if any
                content = message.get("caption", "")
                photo = message["photo"][-1]
                
                # Download and analyze image
                image_bytes = await download_media(photo["file_id"])

                try:
                    description = await image_to_text.analyze_image(
                        image_bytes,
                        "Please describe what you see in this image in the context of our conversation.",
                    )
                    content += f"\n[Image Analysis: {description}]"
                except Exception as e:
                    logger.warning(f"Failed to analyze image: {e}")
            
            elif "text" in message:
                content = message["text"]
            
            else:
                return Response(content="Unsupported message type", status_code=200)

            # Process message through the graph agent
            async with AsyncSqliteSaver.from_conn_string(settings.SHORT_TERM_MEMORY_DB_PATH) as short_term_memory:
                graph = graph_builder.compile(checkpointer=short_term_memory)
                await graph.ainvoke(
                    {"messages": [HumanMessage(content=content)]},
                    {"configurable": {"thread_id": session_id}},
                )

                # Get the workflow type and response from the state
                output_state = await graph.aget_state(config={"configurable": {"thread_id": session_id}})

            workflow = output_state.values.get("workflow", "conversation")
            response_message = output_state.values["messages"][-1].content

            # Handle different response types based on workflow
            if workflow == "audio":
                audio_buffer = output_state.values["audio_buffer"]
                success = await send_response(chat_id, response_message, "audio", audio_buffer)
            elif workflow == "image":
                image_path = output_state.values["image_path"]
                with open(image_path, "rb") as f:
                    image_data = f.read()
                success = await send_response(chat_id, response_message, "image", image_data)
            else:
                success = await send_response(chat_id, response_message, "text")

            if not success:
                return Response(content="Failed to send message", status_code=500)

            return Response(content="Message processed", status_code=200)

        elif "edited_message" in data:
            return Response(content="Edited message ignored", status_code=200)

        else:
            return Response(content="Unsupported update type", status_code=200)

    except Exception as e:
        logger.error(f"Error processing message: {e}", exc_info=True)
        return Response(content="Internal server error", status_code=500)


async def download_media(file_id: str) -> bytes:
    """Download media from Telegram."""
    get_file_url = f"{TELEGRAM_API_BASE}/getFile"
    params = {"file_id": file_id}

    async with httpx.AsyncClient() as client:
        # Step 1: get file path
        response = await client.get(get_file_url, params=params)
        response.raise_for_status()
        file_path = response.json()["result"]["file_path"]

        # Step 2: download the file
        download_url = f"https://api.telegram.org/file/bot{TELEGRAM_BOT_TOKEN}/{file_path}"
        media_response = await client.get(download_url)
        media_response.raise_for_status()

        return media_response.content


async def process_audio_message(message: Dict) -> str:
    """Download and transcribe audio message."""
    file_id = message["voice"]["file_id"]

    # Download audio bytes from Telegram
    audio_data = await download_media(file_id)

    return await speech_to_text.transcribe(audio_data)


async def send_response(
    chat_id: int,
    response_text: str,
    message_type: str = "text",
    media_content: Optional[bytes] = None,
) -> bool:
    """Send response to user via Telegram Bot API."""

    async with httpx.AsyncClient() as client:
            # TEXT
            if message_type == "text":
                url = f"{TELEGRAM_API_BASE}/sendMessage"
                payload = {
                    "chat_id": chat_id,
                    "text": response_text,
                }
                response = await client.post(url, json=payload)

            # IMAGE
            elif message_type == "image":
                url = f"{TELEGRAM_API_BASE}/sendPhoto"
                files = {
                    "photo": ("image.png", media_content),
                }
                data = {
                    "chat_id": chat_id,
                    "caption": response_text,
                }
                response = await client.post(url, data=data, files=files)

            # AUDIO
            elif message_type == "audio":
                url = f"{TELEGRAM_API_BASE}/sendVoice"
                files = {
                    "voice": ("voice.ogg", media_content),
                }
                data = {
                    "chat_id": chat_id,
                    "caption": response_text,
                }
                response = await client.post(url, data=data, files=files)

            else:
                logger.warning(f"Unsupported message_type: {message_type}")
                return False

            return response.status_code == 200