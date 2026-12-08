# INGRES ChatBOT (JalSathi)

An AI-powered groundwater intelligence chatbot built for **Smart India Hackathon 2025 (SIH25066)** to help policymakers, researchers, and citizens query India's groundwater resources using natural language.

---

## Overview

India's groundwater assessment data (published by the Ministry of Jal Shakti / Central Ground Water Board) is locked in massive, complex Excel files and PDFs. **INGRES (India National Groundwater Resources Expert System)** uses **Retrieval-Augmented Generation (RAG)** to make this data easily queryable without hallucinating numbers.

### Key Features
- **Natural Language Queries:** Ask questions about groundwater recharge, extraction stages, and block categorizations (Safe, Semi-Critical, Critical, Over-Exploited, Saline).
- **Grounded Answers:** Retrieves real assessment data via vector search before generating responses, ensuring factual accuracy.
- **Multi-Year Insights:** Supports groundwater trends across assessment years (2017–2025).
- **Secure Access:** Built-in JWT authentication and input sanitization for safe deployment.

---

## Tech Stack

- **Frontend:** React, TypeScript, Vite
- **Backend:** FastAPI (Python)
- **Database & Vector Store:** Supabase (PostgreSQL + `pgvector`)
- **AI & Embeddings:** 
  - Embeddings: `all-MiniLM-L6-v2` (SentenceTransformers)
  - LLM: Gemini 2.0 Flash (via OpenRouter)

---

## Architecture

1. **Offline Data Ingestion:** Raw GEC assessment reports are parsed, normalized, chunked, and embedded into 384-dimensional vectors stored in Supabase.
2. **Query & Retrieval:** User questions are embedded and matched against stored groundwater records using cosine similarity (`pgvector`).
3. **Response Generation:** Relevant data chunks are passed as strict context to Gemini 2.0 Flash to generate clear, cited answers.

---

## Getting Started

### Prerequisites
- Python 3.10+
- Node.js 18+
- Supabase account (with `pgvector` enabled)
# Navigate to backend directory and install dependencies
pip install -r requirements.txt

# Configure environment variables (.env)
SUPABASE_URL=your_supabase_url
SUPABASE_KEY=your_supabase_key
OPENROUTER_API_KEY=your_openrouter_key
JWT_SECRET=your_secret_key

# Run the FastAPI server
uvicorn main:app --reload

# Navigate to frontend directory and install dependencies
npm install

# Start the development server
npm run dev

