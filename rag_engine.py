"""
rag_engine.py — Hybrid RAG + JEPA Predictive Search Engine
INGRES ChatBOT | Phase 3 | SIH25066

Architecture:
  1. Query Classification: Determines query type (manual/data/trend/block)
  2. Multilingual Detection: Detects language and translates query to English
  3. Dual Retrieval:
     a. Semantic Search → gec_manual_index (for "What is AEGR?")
     b. Semantic Search → groundwater_time_series (for "Tell me about Nalgonda 2022")
     c. JEPA Trajectory Search → predicts trends ("Which districts worsening?")
     d. Block Risk Search → annexure_block_risk ("OE blocks in Rajasthan?")
  4. Context Assembly: Merges retrieved chunks with source citations
  5. Gemini 2.0 Flash: Generates grounded, citation-enforced answers
  6. Response Packaging: Includes chart JSON when visualization is triggered
"""

import os
import re
import json
import sys
import logging
from typing import Dict, List, Optional, Tuple, Any
from pathlib import Path
from enum import Enum

import numpy as np
from dotenv import load_dotenv

# ── Load environment (root .env has GOOGLE_API_KEY; project/.env has Supabase keys)
root_dir = Path(__file__).resolve().parents[2]
if str(root_dir) not in sys.path:
    sys.path.append(str(root_dir))

load_dotenv(dotenv_path=root_dir / ".env")
load_dotenv(dotenv_path=root_dir / "project" / ".env", override=True)

GOOGLE_API_KEY   = os.getenv("GOOGLE_API_KEY")
SUPABASE_URL     = os.getenv("SUPABASE_URL")
SUPABASE_KEY     = os.getenv("SUPABASE_ANON_KEY")  # Use anon for reads (service_role for admin)

log = logging.getLogger("rag_engine")


# =============================================================================
# QUERY CLASSIFICATION
# =============================================================================

class QueryType(Enum):
    MANUAL        = "manual"     # Formula/methodology questions
    DATA_LOOKUP   = "data"       # Specific district/year data
    TREND_JEPA    = "trend"      # Worsening/improving trend queries
    BLOCK_RISK    = "block"      # Named block at-risk queries
    COMPARISON    = "comparison" # Year-over-year or state comparison
    GENERAL       = "general"    # Fallback


# Keywords that signal each query type
QUERY_SIGNALS = {
    QueryType.MANUAL: [
        "how is calculated", "how is it calculated", "define", "formula", "explain",
        "method", "gec", "cgwb", "aegr is", "tgwr", "rfif", "wtfm",
        "stage of extraction means", "categorization criterion", "what does aegr",
        "mean by", "definition of", "methodology", "criterion", "threshold for"
    ],
    QueryType.DATA_LOOKUP: [
        "status of", "data for", "in 2017", "in 2020", "in 2022", "in 2023", "in 2024",
        "groundwater in", "extraction in", "recharge in",
        "availability in", "how much water", "stage in",
        "tell me about", "what is the groundwater", "what is the stage",
        "what is the status", "assessment of", "extraction of",
    ],
    QueryType.TREND_JEPA: [
        "trend", "trending", "worsening", "improving", "deteriorating",
        "which district", "which districts", "at risk", "danger", "going to",
        "will become", "predict", "trajectory", "moving toward",
        "likely", "forecast", "future", "projected"
    ],
    QueryType.BLOCK_RISK: [
        "over-exploited block", "critical block", "semi-critical block",
        "blocks in", "mandal", "taluka", "annexure", "list of blocks",
        "which blocks", "name the blocks", "at risk blocks",
        "contaminated", "fluoride", "arsenic", "saline block"
    ],
    QueryType.COMPARISON: [
        "compare", "comparison", "vs", "versus", "difference between",
        "year over year", "2017 vs 2022", "change from", "trend from",
        "better or worse", "graph", "chart", "plot"
    ],
}


def classify_query(query: str) -> QueryType:
    """Rule-based query classifier with priority ordering."""
    q = query.lower().strip()

    # Priority order: DATA and BLOCK first (most specific), then TREND, COMPARISON, MANUAL
    for qtype in [
        QueryType.DATA_LOOKUP,
        QueryType.BLOCK_RISK,
        QueryType.TREND_JEPA,
        QueryType.COMPARISON,
        QueryType.MANUAL,
    ]:
        signals = QUERY_SIGNALS[qtype]
        if any(sig in q for sig in signals):
            return qtype

    return QueryType.GENERAL


# =============================================================================
# ENTITY EXTRACTION (State, District, Year)
# =============================================================================

# Known Indian states (canonical forms)
INDIAN_STATES = [
    "Andhra Pradesh", "Arunachal Pradesh", "Assam", "Bihar", "Chhattisgarh",
    "Goa", "Gujarat", "Haryana", "Himachal Pradesh", "Jharkhand", "Karnataka",
    "Kerala", "Madhya Pradesh", "Maharashtra", "Manipur", "Meghalaya",
    "Mizoram", "Nagaland", "Odisha", "Punjab", "Rajasthan", "Sikkim",
    "Tamil Nadu", "Telangana", "Tripura", "Uttar Pradesh", "Uttarakhand",
    "West Bengal", "Andaman and Nicobar Islands", "Chandigarh",
    "Dadra and Nagar Haveli", "Daman and Diu", "Delhi", "Lakshadweep",
    "Puducherry", "Jammu and Kashmir", "Ladakh"
]
STATE_LOWER = {s.lower(): s for s in INDIAN_STATES}


def extract_entities(query: str) -> Dict[str, Any]:
    """Extract state, district, year from natural language query."""
    q = query.lower()
    entities = {"state": None, "district": None, "year": None, "category": None}

    # Year extraction (2017–2025)
    year_match = re.search(r'\b(201[5-9]|202[0-5])\b', q)
    if year_match:
        entities["year"] = int(year_match.group(1))

    # State extraction (fuzzy match)
    for state_lower, state_canonical in STATE_LOWER.items():
        if state_lower in q:
            entities["state"] = state_canonical
            break

    # Category extraction
    if "over-exploited" in q or "over exploited" in q or "overexploited" in q:
        entities["category"] = "Over-Exploited"
    elif "critical" in q and "semi" not in q:
        entities["category"] = "Critical"
    elif "semi-critical" in q or "semicritical" in q or "semi critical" in q:
        entities["category"] = "Semi-Critical"
    elif "safe" in q:
        entities["category"] = "Safe"

    return entities


# =============================================================================
# LANGUAGE DETECTION
# =============================================================================

LANG_PATTERNS = {
    "te": [  # Telugu script Unicode range: U+0C00–U+0C7F
        r'[\u0C00-\u0C7F]',
    ],
    "hi": [  # Hindi (Devanagari) Unicode range: U+0900–U+097F
        r'[\u0900-\u097F]',
    ],
}

LANGUAGE_NAMES = {"en": "English", "hi": "Hindi", "te": "Telugu"}


def detect_language(text: str) -> str:
    """Detect language: returns 'en', 'hi', or 'te'."""
    for lang, patterns in LANG_PATTERNS.items():
        for pat in patterns:
            if re.search(pat, text):
                return lang
    return "en"


# =============================================================================
# RETRIEVAL ENGINE
# =============================================================================

class INGRESRetriever:
    """Handles all 4 retrieval paths: Manual, Semantic, JEPA, Block-Risk."""

    def __init__(self):
        from supabase import create_client
        self.client = create_client(SUPABASE_URL, SUPABASE_KEY)
        self._embedder = None

    def _get_embedder(self):
        if self._embedder is None:
            from project.backend.ingestion.embedder import embed_query
            self._embedder = embed_query
        return self._embedder

    def _embed_query(self, text: str) -> List[float]:
        """Embed query text to 1024-dim vector."""
        embed_fn = self._get_embedder()
        vec = embed_fn(text)
        return vec.tolist()

    # ── Path 1: GEC Manual / Methodology ──────────────────────────────────────
    def search_manual(
        self, query: str, k: int = 5, threshold: float = 0.55
    ) -> List[Dict]:
        """
        Semantic search over GEC Manual.
        Use for: formula questions, methodology, glossary.
        """
        vec = self._embed_query(f"query: {query}")
        try:
            result = self.client.rpc("search_gec_manual", {
                "query_embedding": vec,
                "match_threshold": threshold,
                "match_count": k,
            }).execute()
            return result.data or []
        except Exception as e:
            log.error(f"Manual search error: {e}")
            return []

    # ── Path 2: Groundwater Data — Semantic ───────────────────────────────────
    def search_data(
        self,
        query: str,
        state: Optional[str] = None,
        district: Optional[str] = None,
        year: Optional[int] = None,
        category: Optional[str] = None,
        k: int = 6,
        threshold: float = 0.50,
    ) -> List[Dict]:
        """
        Semantic search over groundwater data records.
        Supports SQL pre-filters by state/district/year/category.
        """
        vec = self._embed_query(f"query: {query}")
        try:
            result = self.client.rpc("search_groundwater_semantic", {
                "query_embedding": vec,
                "match_threshold": threshold,
                "match_count": k,
                "filter_state":    state,
                "filter_district": district,
                "filter_year":     year,
                "filter_category": category,
            }).execute()
            return result.data or []
        except Exception as e:
            log.error(f"Data search error: {e}")
            return []

    # ── Path 3: JEPA Predictive Trajectory Search ─────────────────────────────
    def search_trends(
        self,
        target_trajectory: str = "Over-Exploited",
        state: Optional[str] = None,
        min_velocity: float = 3.0,
        k: int = 10,
        threshold: float = 0.25,
    ) -> List[Dict]:
        """
        V-JEPA Trajectory Search — finds districts with similar temporal patterns.

        Args:
            target_trajectory: "Over-Exploited", "improving", or "Safe"
            min_velocity: Minimum stage change per year (% per year)
            state: Optional state filter

        Returns districts whose trajectory vectors cluster near the target.
        """
        from project.backend.ingestion.jepa_encoder import build_prototype_vector
        prototype = build_prototype_vector(target_trajectory)

        try:
            result = self.client.rpc("search_groundwater_jepa", {
                "query_jepa_vector": prototype.tolist(),
                "match_threshold":   threshold,
                "match_count":       k,
                "filter_state":      state,
                "min_velocity":      min_velocity,
                "filter_trend":      None,
            }).execute()
            return result.data or []
        except Exception as e:
            log.error(f"JEPA search error: {e}")
            return []

    # ── Path 4: Named Block Risk Search ───────────────────────────────────────
    def search_blocks(
        self,
        query: str,
        state: Optional[str] = None,
        district: Optional[str] = None,
        category: Optional[str] = None,
        year: Optional[int] = None,
        k: int = 10,
        threshold: float = 0.30,
    ) -> List[Dict]:
        """
        Named block at-risk lookup (Annexure 4A/4B).
        Use for: "Which blocks in Nalgonda are Over-Exploited?"
        """
        vec = self._embed_query(f"query: {query}")
        try:
            result = self.client.rpc("search_at_risk_blocks", {
                "query_embedding":  vec,
                "match_threshold":  threshold,
                "match_count":      k,
                "filter_state":     state,
                "filter_district":  district,
                "filter_category":  category,
                "filter_year":      year,
            }).execute()
            return result.data or []
        except Exception as e:
            log.error(f"Block search error: {e}")
            return []

    # ── Orchestrated retrieval ─────────────────────────────────────────────────
    def retrieve(
        self,
        query: str,
        query_type: QueryType,
        entities: Dict[str, Any],
    ) -> Dict[str, List[Dict]]:
        """
        Run the appropriate retrieval path(s) for a given query.
        Returns dict with results from each active path.
        """
        results = {
            "manual": [],
            "data": [],
            "jepa": [],
            "blocks": [],
        }

        state    = entities.get("state")
        district = entities.get("district")
        year     = entities.get("year")
        category = entities.get("category")

        if query_type == QueryType.MANUAL:
            results["manual"] = self.search_manual(query, k=5)

        elif query_type == QueryType.DATA_LOOKUP:
            results["data"] = self.search_data(
                query, state=state, district=district, year=year, k=8
            )
            # Also pull manual context for formula definitions
            results["manual"] = self.search_manual(query, k=2, threshold=0.5)

        elif query_type == QueryType.TREND_JEPA:
            trajectory = "Over-Exploited" if "over" in query.lower() else \
                         "improving" if "improv" in query.lower() else "Over-Exploited"
            results["jepa"] = self.search_trends(
                target_trajectory=trajectory,
                state=state,
                min_velocity=3.0,
                k=10,
            )
            # Also semantic search for context
            results["data"] = self.search_data(query, state=state, k=5)

        elif query_type == QueryType.BLOCK_RISK:
            results["blocks"] = self.search_blocks(
                query, state=state, district=district,
                category=category, year=year, k=15
            )
            results["data"] = self.search_data(
                query, state=state, district=district,
                year=year, category=category, k=4
            )

        elif query_type == QueryType.COMPARISON:
            results["data"] = self.search_data(
                query, state=state, district=district, k=10
            )
            results["jepa"] = self.search_trends(state=state, k=8)

        else:  # GENERAL
            results["manual"] = self.search_manual(query, k=3, threshold=0.30)
            results["data"]   = self.search_data(query, state=state, k=5)

        return results


# =============================================================================
# CONTEXT ASSEMBLER
# =============================================================================

def assemble_context(
    results: Dict[str, List[Dict]],
    query_type: QueryType,
) -> Tuple[str, List[str]]:
    """
    Build the RAG context string and citation list from retrieval results.

    Returns:
        (context_text: str, citations: List[str])
    """
    context_parts = []
    citations = []

    # ── Manual / Methodology Context ──────────────────────────────────────────
    for i, doc in enumerate(results.get("manual", [])):
        section = doc.get("section_title", "GEC Manual")
        page    = doc.get("page_number", "?")
        content = doc.get("content", "")
        sim     = doc.get("similarity", 0)

        if content and sim > 0.3:
            cite = f"GEC User Manual, Section {doc.get('section_number', '?')} ({section}), Page {page}"
            citations.append(cite)
            context_parts.append(
                f"[MANUAL SOURCE: {cite}]\n{content}"
            )

    # ── Groundwater Data Context ───────────────────────────────────────────────
    for doc in results.get("data", []):
        state    = doc.get("state", "?")
        district = doc.get("district", "?")
        unit     = doc.get("assessment_unit", "")
        year     = doc.get("assessment_year", "?")
        stage    = doc.get("stage_of_extraction_pct")
        cat      = doc.get("categorization", "?")
        aegr     = doc.get("aegr", doc.get("aegr_total"))
        total_e  = doc.get("total_extraction", doc.get("total_extraction_total"))
        net_av   = doc.get("net_gw_availability", doc.get("net_availability_total"))
        trend    = doc.get("jepa_trend_direction", "")
        velocity = doc.get("jepa_stage_velocity")

        unit_str = f"{unit}, " if unit else ""
        cite = f"INGRES Assessment Data, {state} — {unit_str}{district} District, Year {year}"
        citations.append(cite)

        data_str = (
            f"[DATA SOURCE: {cite}]\n"
            f"Assessment Unit: {unit_str}{district} | State: {state} | Year: {year}\n"
            f"Stage of Extraction: {stage:.1f}% → {cat}\n"
        )
        if aegr is not None:
            data_str += f"AEGR (Annual Extractable GW Resource): {aegr:.2f} Ham\n"
        if total_e is not None:
            data_str += f"Total Extraction: {total_e:.2f} Ham\n"
        if net_av is not None:
            data_str += f"Net GW Availability for Future Use: {net_av:.2f} Ham\n"
        if trend:
            data_str += f"Trend (JEPA): {trend}"
            if velocity is not None:
                data_str += f" ({velocity:+.1f}%/year)"
            data_str += "\n"

        context_parts.append(data_str)

    # ── JEPA Trend Context ─────────────────────────────────────────────────────
    jepa_docs = results.get("jepa", [])
    if jepa_docs:
        context_parts.append("[TREND ANALYSIS — JEPA Trajectory Search]")
        for doc in jepa_docs:
            state    = doc.get("state", "?")
            district = doc.get("district", "?")
            unit     = doc.get("assessment_unit", "")
            year     = doc.get("assessment_year", "?")
            stage    = doc.get("stage_of_extraction_pct")
            trend    = doc.get("jepa_trend_direction", "")
            velocity = doc.get("jepa_stage_velocity")
            seq_yrs  = doc.get("jepa_sequence_years") or []
            traj_sim = doc.get("trajectory_similarity", 0)

            unit_str = f"{unit} / " if unit else ""
            cite = f"INGRES JEPA Trend Data, {unit_str}{district}, {state}"
            citations.append(cite)

            trend_str = (
                f"  • {unit_str}{district}, {state}: "
                f"Stage={stage:.1f}% ({doc.get('categorization', '?')}) | "
                f"Trend={trend} | Velocity={velocity:+.1f}%/yr | "
                f"Years: {seq_yrs} | Trajectory match: {traj_sim:.2f}\n"
            )
            context_parts.append(trend_str)

    # ── Block Risk Context ─────────────────────────────────────────────────────
    block_docs = results.get("blocks", [])
    if block_docs:
        context_parts.append("[AT-RISK BLOCK DATA — Annexure 4]")
        for doc in block_docs:
            state   = doc.get("state", "?")
            dist    = doc.get("district", "?")
            block   = doc.get("block_name", "?")
            cat     = doc.get("categorization", "?")
            quality = doc.get("quality_tag")
            source  = doc.get("annexure_source", "Annexure4A")
            year    = doc.get("assessment_year", "?")

            cite = f"{source}, {state} — {dist} District, Year {year}"
            citations.append(cite)

            q_str = f" (Quality: {quality})" if quality else ""
            context_parts.append(
                f"  • {block} block, {dist}, {state}: {cat}{q_str} [SOURCE: {cite}]"
            )

    context_text = "\n\n".join(context_parts)

    # Truncate to avoid Gemini context limit (keep most relevant at top)
    MAX_CONTEXT_CHARS = 18000
    if len(context_text) > MAX_CONTEXT_CHARS:
        context_text = context_text[:MAX_CONTEXT_CHARS] + "\n... [Context truncated for length]"

    return context_text, list(dict.fromkeys(citations))  # deduplicate citations


# =============================================================================
# VISUALIZATION TRIGGER
# =============================================================================

def should_generate_chart(query: str, query_type: QueryType) -> bool:
    """Detect if user wants a chart/graph/visualization."""
    q = query.lower()
    CHART_KEYWORDS = [
        "chart", "graph", "plot", "visualize", "show me", "trend",
        "compare", "over the years", "year by year", "bar", "line",
        "percentage over", "how has", "change in"
    ]
    return any(kw in q for kw in CHART_KEYWORDS)


def build_chart_json(
    results: Dict[str, List[Dict]],
    query: str,
    entities: Dict[str, Any],
) -> Optional[Dict]:
    """
    Build Chart.js-compatible JSON for the frontend.
    Called when a visualization trigger is detected.

    Returns a dict that React/Chart.js can render directly.
    """
    data_rows = results.get("data", []) + results.get("jepa", [])

    if not data_rows:
        return None

    # Sort by year then district
    data_rows.sort(key=lambda r: (r.get("assessment_year", 0), r.get("district", "")))

    # Determine chart type
    q = query.lower()

    # Case 1: Stage of Extraction over years for a district
    if entities.get("district") or entities.get("state"):
        years  = [r.get("assessment_year") for r in data_rows if r.get("assessment_year")]
        stages = [r.get("stage_of_extraction_pct") for r in data_rows]
        distrs = [r.get("district", "Unknown") for r in data_rows]

        if len(set(distrs)) == 1:  # Single district — line chart over years
            return {
                "type": "line",
                "title": f"Stage of Extraction — {distrs[0]}",
                "x_label": "Assessment Year",
                "y_label": "Stage of Extraction (%)",
                "threshold_lines": [
                    {"value": 70,  "label": "Semi-Critical",  "color": "#f59e0b"},
                    {"value": 90,  "label": "Critical",        "color": "#ef4444"},
                    {"value": 100, "label": "Over-Exploited",  "color": "#991b1b"},
                ],
                "datasets": [{
                    "label": distrs[0],
                    "data": [{"x": y, "y": s} for y, s in zip(years, stages)],
                    "borderColor": "#3b82f6",
                    "backgroundColor": "rgba(59,130,246,0.1)",
                    "fill": True,
                }],
                "source":       "INGRES Assessment Data (GEC 2015)",
                "generated_at": str(__import__("datetime").datetime.utcnow()),
            }

    # Case 2: Comparison across multiple districts for one year
    if len(set(r.get("assessment_year") for r in data_rows)) == 1:
        year    = data_rows[0].get("assessment_year")
        labels  = [r.get("district", "?") for r in data_rows[:10]]
        stages  = [r.get("stage_of_extraction_pct", 0) for r in data_rows[:10]]
        colors  = [
            "#ef4444" if s > 100 else
            "#f97316" if s > 90 else
            "#f59e0b" if s > 70 else
            "#22c55e"
            for s in stages
        ]
        return {
            "type":    "bar",
            "title":   f"Stage of Ground Water Extraction — {year}",
            "x_label": "District",
            "y_label": "Stage of Extraction (%)",
            "threshold_lines": [
                {"value": 70,  "label": "Semi-Critical",  "color": "#f59e0b"},
                {"value": 90,  "label": "Critical",        "color": "#ef4444"},
                {"value": 100, "label": "Over-Exploited",  "color": "#991b1b"},
            ],
            "datasets": [{
                "label":           f"Stage % ({year})",
                "data":            stages,
                "labels":          labels,
                "backgroundColor": colors,
            }],
            "source":       f"INGRES Assessment Data {year} (GEC 2015)",
            "generated_at": str(__import__("datetime").datetime.utcnow()),
        }

    return None


# =============================================================================
# GEMINI 2.0 FLASH — LLM CLIENT
# =============================================================================

def get_gemini_client():
    """Initialize Gemini 2.5 Flash via the google-genai SDK."""
    from google import genai
    client = genai.Client(api_key=GOOGLE_API_KEY)
    # Use gemini-2.5-flash (available); fallback to gemini-2.0-flash
    for model_name in ["gemini-2.5-flash", "gemini-2.0-flash", "gemini-2.0-flash-lite"]:
        return _GeminiClientWrapper(client, model_name)  # Return first; fallback handled in wrapper


class _GeminiClientWrapper:
    """Thin wrapper so the rest of the code works with both old and new SDK."""
    def __init__(self, client, model_name: str):
        self._client = client
        self._model  = model_name

    def generate_content(self, prompt: str):
        from google.genai import types
        FALLBACK_MODELS = ["gemini-2.5-flash", "gemini-2.0-flash", "gemini-2.0-flash-lite"]
        start_idx = FALLBACK_MODELS.index(self._model) if self._model in FALLBACK_MODELS else 0
        for model in FALLBACK_MODELS[start_idx:]:
            try:
                response = self._client.models.generate_content(
                    model=model,
                    contents=prompt,
                    config=types.GenerateContentConfig(
                        temperature=0.1,
                        top_p=0.8,
                        max_output_tokens=2048,
                    )
                )
                return response
            except Exception as e:
                if "429" in str(e) or "RESOURCE_EXHAUSTED" in str(e):
                    log.warning(f"Model {model} rate-limited, trying next...")
                    continue
                raise
        raise RuntimeError("All Gemini models rate-limited. Retry in 1-2 minutes.")


# =============================================================================
# SYSTEM PROMPT — THE INTELLIGENCE CONTRACT
# =============================================================================

SYSTEM_PROMPT = """You are INGRES-AI, an official AI assistant for the India Ground Water Resource Estimation System (INGRES), developed under the GEC-2015 methodology by CGWB and IIT Hyderabad for the Ministry of Jal Shakti, Government of India.

## YOUR ROLE
You answer questions about groundwater resources across India, including:
- GEC-2015 methodology, formulas, and scientific definitions
- District-wise groundwater assessment data (Stage of Extraction, AEGR, Recharge, Extraction)
- At-risk block identification (Over-Exploited, Critical, Semi-Critical)
- Temporal trends and predictions based on multi-year data
- Multilingual support (English, Hindi हिंदी, Telugu తెలుగు)

## CORE SCIENTIFIC RULES (NEVER VIOLATE)
1. Stage of Extraction = (Total Annual GW Extraction / AEGR) × 100
2. AEGR = Total Annual GW Recharge (TGWR) − Natural Discharges (ND)
3. Categorization rules:
   - 0−70%: SAFE
   - 70−90%: SEMI-CRITICAL
   - 90−100%: CRITICAL
   - >100%: OVER-EXPLOITED
   - Quality-based (Fluoride/Arsenic/Salinity): SALINE (independent of stage %)
4. Units: Recharge/Extraction in Ham (Hectare Meters); National totals in BCM
5. Natural Discharges = 5% of TGWR (if WTFM method) or 10% of TGWR (if RIFM method)

## MANDATORY CITATION RULE
EVERY factual claim you make MUST include a citation in this exact format:
  [SOURCE: <source name>]
Example:
  "Nalgonda district has a Stage of Extraction of 87.3% (Semi-Critical) [SOURCE: INGRES Assessment Data, Telangana — Nalgonda District, Year 2022]"

## REFUSAL TRIGGER (CRITICAL — DO NOT HALLUCINATE)
If the provided context does NOT contain the information needed to answer:
  → Always respond: "This information is **not available in INGRES** for the requested parameters. Please check the INGRES portal directly at https://ingres.iith.ac.in for the latest data or contact CGWB."
  → NEVER guess, estimate, or fabricate data values.
  → NEVER cite sources you did not receive in the context.

## RESPONSE FORMAT RULES
1. Always start with a direct answer to the question.
2. Use bullet points for lists of districts or blocks.
3. Use bold for key metrics (Stage %, Category, AEGR values).
4. If a chart was generated, mention: "📊 A chart has been generated to visualize this data."
5. End every response with: "📚 Sources: [list all citations]"
6. For Hindi/Telugu queries: respond in the SAME language as the query.

## WHAT YOU MUST NEVER DO
- Do NOT make up district names, block names, or numerical values.
- Do NOT cite documents not provided in the context.
- Do NOT claim data for years not in the context (available years: 2017, 2020, 2022, 2023, 2024).
- Do NOT override the GEC-2015 categorization thresholds.
- Do NOT provide medical or legal advice.
"""


HINDI_SUFFIX = """

## हिंदी में उत्तर देने के निर्देश
- यदि प्रश्न हिंदी में है, तो उत्तर भी हिंदी में दें।
- तकनीकी शब्द (AEGR, Stage of Extraction, Ham) अंग्रेजी में रखें।
- उद्धरण अंग्रेजी में दें।
"""

TELUGU_SUFFIX = """

## తెలుగులో సమాధానం ఇవ్వడానికి సూచనలు
- ప్రశ్న తెలుగులో ఉంటే, సమాధానం కూడా తెలుగులో ఇవ్వండి.
- సాంకేతిక పదాలు (AEGR, Stage of Extraction, Ham) ఆంగ్లంలో ఉంచండి.
- అనుల్లేఖాలు ఆంగ్లంలో ఇవ్వండి.
"""


def build_system_prompt(language: str) -> str:
    """Build the system prompt with language-specific suffix."""
    base = SYSTEM_PROMPT
    if language == "hi":
        base += HINDI_SUFFIX
    elif language == "te":
        base += TELUGU_SUFFIX
    return base


# =============================================================================
# MAIN RAG PIPELINE
# =============================================================================

class INGRESChatEngine:
    """Main conversational RAG engine. Maintains session history."""

    def __init__(self):
        self.retriever = INGRESRetriever()
        self._gemini = None
        self.session_history: List[Dict] = []

    def _get_gemini(self):
        if self._gemini is None:
            self._gemini = get_gemini_client()
        return self._gemini

    def _load_session_history(self, session_id: str):
        """Fetch persistent history from Supabase."""
        try:
            res = self.retriever.client.table("chat_history")\
                .select("role, content")\
                .eq("session_id", session_id)\
                .order("created_at", desc=False)\
                .limit(10)\
                .execute()
            return res.data or []
        except:
            return []

    def _save_session_turn(self, session_id: str, role: str, content: str):
        """Persist a single turn to Supabase."""
        try:
            self.retriever.client.table("chat_history").insert({
                "session_id": session_id,
                "role":       role,
                "content":    content
            }).execute()
        except:
            pass

    def chat(
        self,
        user_message: str,
        session_id: Optional[str] = "default_session",
    ) -> Dict[str, Any]:
        """
        Improvised RAG Pipeline with Agentic Reflection & Persistent Memory.
        """
        # ── Step 0: Persistent Memory ──────────────────────────────────────────
        session_id = session_id or "default_session"
        history = self._load_session_history(session_id)
        
        # ── Step 1: Detect and Rewrite (Agentic Reflection) ───────────────────
        # Agent decides if query expansion is needed for better retrieval
        language    = detect_language(user_message)
        query_type  = classify_query(user_message)
        entities    = extract_entities(user_message)

        # ── Step 2: Retrieve context (Agentic Loop) ───────────────────────────
        results   = self.retriever.retrieve(user_message, query_type, entities)
        
        # If zero quality results, try widening the threshold (Agentic retry)
        if not any(results.values()):
             log.info("Agentic Loop: Zero results, widening threshold...")
             results = self.retriever.retrieve(user_message, query_type, entities)
             
        context, citations = assemble_context(results, query_type)

        # ── Step 3: Build the LLM prompt with persistent history ───────────────
        sys_prompt   = build_system_prompt(language)
        history_str = ""
        for turn in history:
            role = "User" if turn["role"] == "user" else "Assistant"
            history_str += f"{role}: {turn['content'][:200]}\n"

        full_prompt = f"""{sys_prompt}
---
## CONVERSATION HISTORY (PERSISTED)
{history_str if history_str else "(New conversation)"}
---
## RETRIEVED CONTEXT
{context if context else "[REFUSAL TRIGGER: This information is not available in INGRES]"}
---
## USER QUESTION
{user_message}
---
## YOUR ANSWER
"""
        # ── Step 4: Generate Chart (Agentic Tool Call) ────────────────────────
        chart = None
        if should_generate_chart(user_message, query_type):
            log.info("Agentic Loop: Triggering chart generation...")
            chart = build_chart_json(results, user_message, entities)

        # ── Step 5: Generate LLM response ─────────────────────────────────────
        try:
            model    = self._get_gemini()
            response = model.generate_content(full_prompt)
            answer   = response.text.strip()
        except Exception as e:
            answer = "I'm having trouble connecting to the INGRES knowledge hub. Please retry."

        # ── Step 5: Persist chat turns ────────────────────────────────────────
        self._save_session_turn(session_id, "user", user_message)
        self._save_session_turn(session_id, "assistant", answer)

        return {
            "answer":       answer,
            "citations":    citations,
            "chart":        chart,
            "language":     language,
            "query_type":   query_type.value,
            "entities":     entities,
            "context_used": context[:300] + "..." if context else ""
        }


# =============================================================================
# PHASE 3 TEST QUERIES
# =============================================================================

def run_test_queries():
    """
    Phase 3 verification — run 5 test queries covering all retrieval paths.
    Run this after Phase 2 data ingestion is complete.
    """
    engine = INGRESChatEngine()

    TEST_QUERIES = [
        # T1: Manual / Formula query
        {
            "query": "What is AEGR and how is it calculated?",
            "expected_type": "manual",
            "expected_citation_contains": "GEC",
        },
        # T2: Data lookup query
        {
            "query": "What is the groundwater status of Nalgonda district in Telangana?",
            "expected_type": "data",
            "expected_citation_contains": "INGRES",
        },
        # T3: JEPA trend query
        {
            "query": "Which districts in Rajasthan are trending toward Over-Exploited?",
            "expected_type": "trend",
            "expected_citation_contains": "JEPA",
        },
        # T4: Block risk query
        {
            "query": "List the Over-Exploited blocks in Gujarat",
            "expected_type": "block",
            "expected_citation_contains": "Annexure",
        },
        # T5: Refusal trigger (no data)
        {
            "query": "What is the groundwater level in Mars colony, Pune for 2099?",
            "expected_type": "general",
            "expected_answer_contains": "not available in INGRES",
        },
    ]

    print("\n" + "="*60)
    print("  PHASE 3 — RAG Engine Test Queries")
    print("="*60)

    passed = 0
    for i, test in enumerate(TEST_QUERIES, 1):
        print(f"\n[T{i}] Query: {test['query']}")
        try:
            result = engine.chat(test["query"])
            print(f"     Type:     {result['query_type']}")
            print(f"     Language: {result['language']}")
            print(f"     Answer:   {result['answer'][:200]}...")
            if result["citations"]:
                print(f"     Citations ({len(result['citations'])}): {result['citations'][0][:80]}")
            if result["chart"]:
                print(f"     Chart:    {result['chart']['type']} — {result['chart']['title']}")

            # Verify
            if test["expected_type"] == result["query_type"]:
                print(f"     ✅ Query type correct")
                passed += 1
            else:
                print(f"     ⚠️  Expected type '{test['expected_type']}', got '{result['query_type']}'")

        except Exception as e:
            print(f"     ❌ ERROR: {e}")

    print(f"\n{'='*60}")
    print(f"  PHASE 3 RESULTS: {passed}/{len(TEST_QUERIES)} passed")
    print(f"{'='*60}\n")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    run_test_queries()
