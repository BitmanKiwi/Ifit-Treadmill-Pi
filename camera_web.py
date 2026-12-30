"""Camera-specific FastAPI routes; no motor control."""
import asyncio
from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse

def camera_router(camera, static_dir):
    router = APIRouter()
    lock = asyncio.Lock()

    @router.get("/camera")
    async def page():
        return FileResponse(static_dir / "treadmill_camera.html")

    @router.get("/api/camera/status")
    async def status():
        return camera.status()

    @router.get("/api/camera/settings")
    async def settings():
        return camera.settings

    @router.put("/api/camera/settings")
    async def update(data: dict):
        async with lock:
            try:
                await camera.configure(data)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
            except OSError as exc:
                raise HTTPException(500, "Could not save camera settings") from exc
        return camera.settings

    return router
