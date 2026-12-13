"""Single-process ASGI host for the Download dashboard and Factory adapter."""

from contextlib import asynccontextmanager

import gradio as gr
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from services import factory_api, media_api, mini_admin

SITE_ORIGINS = [
    "https://kj7bot.pages.dev",
    "http://localhost:8080",
    "http://127.0.0.1:8080",
]


def create_hosting_app(*, dashboard: gr.Blocks, dashboard_auth, temp_dir: str) -> FastAPI:
    """Mount Factory routes regardless of whether the optional dashboard is locked.

    The Telegram bot and its clone pollers keep running in the existing bot
    thread. This ASGI host only serves the dashboard and authenticated API.
    """
    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        await factory_api.initialize_shared_schema()
        yield

    web_app = FastAPI(title="Download Hosting", lifespan=lifespan)

    # The landing site is a different origin; the media API is public and
    # read-only, so it gets a narrow CORS allowance for that one origin.
    web_app.add_middleware(
        CORSMiddleware,
        allow_origins=SITE_ORIGINS,
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["content-type"],
        max_age=600,
    )

    # Register the Factory API route objects before Gradio mounts its root
    # path. This preserves exact paths and handler dependencies while avoiding
    # a nested FastAPI router/app being swallowed by the root mount.
    web_app.router.routes.extend(factory_api.router.routes)
    web_app.include_router(mini_admin.router)
    web_app.include_router(media_api.router)

    return gr.mount_gradio_app(
        web_app,
        dashboard,
        path="/",
        auth=dashboard_auth,
        show_error=False,
        # The locked dashboard contains no file browser or local file content.
        allowed_paths=[temp_dir] if dashboard_auth else [],
    )
