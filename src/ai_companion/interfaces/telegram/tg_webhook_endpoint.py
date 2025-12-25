from dotenv import load_dotenv
load_dotenv()

from fastapi import FastAPI
from ai_companion.interfaces.telegram.tg_response import telegram_router


app = FastAPI()
app.include_router(telegram_router)