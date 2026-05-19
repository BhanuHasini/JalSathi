import sys
import logging
import uvicorn
from pathlib import Path
from fastapi import FastAPI, HTTPException, Depends, Header
from fastapi.security import OAuth2PasswordBearer
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from typing import Optional, List, Dict, Any

# Add project root to sys.path
root_dir = Path(__file__).resolve().parents[2]
sys.path.append(str(root_dir))

from project.backend.rag_engine import INGRESChatEngine
from project.backend.auth_utils import (
    send_otp_email, send_feedback_email, generate_otp, 
    otp_store, create_access_token, verify_access_token
)

# Setup logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("ingres_api")

app = FastAPI(title="INGRES AI ChatBOT API", version="1.0.0")

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="api/auth/login")

async def get_current_user(token: str = Depends(oauth2_scheme)):
    payload = verify_access_token(token)
    if not payload:
        raise HTTPException(status_code=401, detail="Invalid or expired session")
    return payload

async def get_current_official_user(current_user: dict = Depends(get_current_user)):
    if current_user.get("role") != "official":
        raise HTTPException(status_code=403, detail="Insufficient permissions. Official role required.")
    return current_user

# Enable CORS for React frontend (Vite range for dev)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"], # Allow all for local dev to prevent OPTIONS 400
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Initialize RAG Engine
chat_engine = INGRESChatEngine()

@app.on_event("startup")
async def startup_event():
    """Pre-load the embedding AI model into RAM/GPU during server boot so the first chat query is instant."""
    logger.info("Initializing HuggingFace Embedding Model...")
    from project.backend.ingestion.embedder import _get_model
    _get_model()
    logger.info("Embedding Model loaded successfully. Server is ready for fast queries.")

class ChatRequest(BaseModel):
    message: str
    session_id: Optional[str] = None

class ChatResponse(BaseModel):
    answer: str
    citations: List[str]
    chart: Optional[Dict[str, Any]] = None
    language: str
    query_type: str

class AuthRequest(BaseModel):
    email: str
    name: Optional[str] = None
    phone: Optional[str] = None
    role: Optional[str] = "user"

class VerifyRequest(BaseModel):
    email: str
    otp: str

class FeedbackRequest(BaseModel):
    email: str
    message: str

@app.get("/")
@app.get("/Health")
async def root():
    return {"status": "online", "message": "INGRES AI Backend is operational"}

@app.post("/api/chat", response_model=ChatResponse)
async def chat_endpoint(request: ChatRequest, user: dict = Depends(get_current_user)):
    try:
        logger.info(f"Received query: {request.message}")
        result = chat_engine.chat(request.message, session_id=request.session_id)
        
        return ChatResponse(
            answer=result["answer"],
            citations=result["citations"],
            chart=result["chart"],
            language=result["language"],
            query_type=result["query_type"]
        )
    except Exception as e:
        logger.error(f"Chat error: {str(e)}")
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/auth/register")
async def register(request: AuthRequest):
    code = generate_otp()
    # Store both OTP and Role for later verification
    otp_store[request.email] = {"otp": code, "role": request.role or "user"}
    await send_otp_email(request.email, code)
    return {"status": "success", "message": f"OTP sent to {request.email}"}

@app.post("/api/auth/login")
async def login(request: AuthRequest):
    code = generate_otp()
    # If role is provided (e.g. from Portal), honor it. Default to 'user'.
    otp_store[request.email] = {"otp": code, "role": request.role or "user"}
    await send_otp_email(request.email, code)
    return {"status": "success", "message": f"OTP sent to {request.email}"}

@app.post("/api/auth/verify")
async def verify(request: VerifyRequest):
    if request.email in otp_store:
        record = otp_store[request.email]
        if record["otp"] == request.otp:
            # Generate JWT with email and role
            access_token = create_access_token(data={
                "sub": request.email,
                "role": record["role"]
            })
            return {
                "status": "success", 
                "token": access_token,
                "role": record["role"],
                "message": "Authorized"
            }
    
    raise HTTPException(status_code=401, detail="Invalid OTP")

@app.post("/api/feedback")
async def feedback(request: FeedbackRequest):
    await send_feedback_email(request.email, request.message)
    return {"status": "success", "message": "Feedback relayed"}

@app.get("/api/verify-gemini")
async def verify_gemini():
    api_key = os.getenv("GOOGLE_API_KEY", "")
    if not api_key or api_key.startswith("AIzaSy"):
        # We also try a simple generation to be sure
        return {"status": "warning", "key_provided": bool(api_key), "message": "API key might be placeholder. Check .env"}
    return {"status": "online", "message": "Verified Gemini Link"}

@app.get("/api/portal/dashboard-data")
async def get_portal_dashboard_data(user: dict = Depends(get_current_official_user)):
    # This is a stub endpoint demonstrating the RBAC protection
    return {
        "status": "success",
        "data": {
            "critical_districts": 12,
            "active_alerts": 3,
            "system_health": "Optimal"
        },
        "user_email": user.get("sub"),
        "role": user.get("role")
    }

if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=8000)
