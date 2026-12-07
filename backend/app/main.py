from fastapi import FastAPI

from app.api.routes.health import router as health_router

app = FastAPI()
app.include_router(health_router)

@app.get("/")
def read_root():
    return {"message": "Hello Traza!"}
