import os
import re
import time
import numpy as np
import pandas as pd
import streamlit as st
import snowflake.connector
from google import genai
from google.genai import errors
from dotenv import load_dotenv

load_dotenv()

EMBEDDING_MODEL = "gemini-embedding-001"
CHAT_MODEL = "gemini-3.5-flash"
TOP_K = 30
BATCH_SIZE = 100
CACHE_FILE = "review_embeddings.parquet"

client = genai.Client(api_key=os.getenv("GEMINI_API_KEY"))


def read_reviews_from_snowflake() -> pd.DataFrame:
    conn = snowflake.connector.connect(
        account=os.getenv("SNOWFLAKE_ACCOUNT"),
        user=os.getenv("SNOWFLAKE_USER"),
        password=os.getenv("SNOWFLAKE_PASSWORD"),
        warehouse=os.getenv("SNOWFLAKE_WAREHOUSE"),
        database=os.getenv("SNOWFLAKE_DATABASE"),
        schema=os.getenv("SNOWFLAKE_SCHEMA"),
    )
    try:
        query = """
        SELECT REVIEW_ID, DATE(REVIEW_DATE) AS REVIEW_DATE, CITY, RATING, COMMENT
        FROM ZOMATO.STAGING.STG_REVIEWS
        WHERE DATE(REVIEW_DATE) = (
            SELECT MAX(DATE(REVIEW_DATE)) FROM ZOMATO.STAGING.STG_REVIEWS
        )
        """
        df = conn.cursor().execute(query).fetch_pandas_all()
    finally:
        conn.close()

    df.columns = [col.lower() for col in df.columns]
    return df


def _parse_retry_seconds(message: str, default_wait: float = 40.0) -> float:
    match = re.search(r"retry in ([0-9]+(?:\.[0-9]+)?)s", message)
    if match:
        return float(match.group(1)) + 1.0
    return default_wait


def embed(texts: list[str]) -> list[list[float]]:
    embeddings: list[list[float]] = []
    progress_bar = st.progress(0, text="Generating embeddings...")
    total_batches = max(1, (len(texts) + BATCH_SIZE - 1) // BATCH_SIZE)

    for batch_idx, i in enumerate(range(0, len(texts), BATCH_SIZE), start=1):
        batch = texts[i : i + BATCH_SIZE]

        for attempt in range(5):
            try:
                response = client.models.embed_content(
                    model=EMBEDDING_MODEL,
                    contents=batch,
                )
                embeddings.extend([item.values for item in response.embeddings])
                break
            except errors.ClientError as e:
                if e.code == 429 and attempt < 4:
                    wait_sec = _parse_retry_seconds(str(e), default_wait=40.0)
                    progress_bar.progress(
                        min(batch_idx / total_batches, 1.0),
                        text=f"Rate limited (429). Waiting {wait_sec:.0f}s before retrying batch {batch_idx}/{total_batches}...",
                    )
                    time.sleep(wait_sec)
                else:
                    progress_bar.empty()
                    raise

        progress_bar.progress(
            min(batch_idx / total_batches, 1.0),
            text=f"Embedded batch {batch_idx}/{total_batches}",
        )
        if i + BATCH_SIZE < len(texts):
            time.sleep(1.0)

    progress_bar.empty()
    return embeddings


@st.cache_data
def load_reviews() -> pd.DataFrame:
    if os.path.exists(CACHE_FILE):
        cached_df = pd.read_parquet(CACHE_FILE)
        if (
            not cached_df.empty
            and "embedding" in cached_df.columns
            and "review_date" in cached_df.columns
        ):
            return cached_df

    df = read_reviews_from_snowflake()
    if df.empty:
        df["embedding"] = []
        return df

    df["embedding"] = embed(df["comment"].fillna("").tolist())
    df.to_parquet(CACHE_FILE, index=False)
    return df


def cosine_similarity_batch(query_vec: list[float], doc_vecs: list[list[float]]) -> np.ndarray:
    q = np.asarray(query_vec, dtype=np.float32)
    m = np.asarray(doc_vecs, dtype=np.float32)
    q_norm = np.linalg.norm(q)
    m_norms = np.linalg.norm(m, axis=1)
    denom = np.maximum(q_norm * m_norms, 1e-12)
    return (m @ q) / denom


@st.cache_data(show_spinner=False)
def embed_question(question: str) -> list[float]:
    return embed([question])[0]


def find_similar_reviews(question: str, df: pd.DataFrame) -> pd.DataFrame:
    if df.empty:
        return df

    working_df = df.copy()
    complaint_keywords = (
        "complaint",
        "complaints",
        "issue",
        "issues",
        "problem",
        "problems",
        "bad",
        "worst",
    )
    if any(word in question.lower() for word in complaint_keywords):
        low_rated = working_df[working_df["rating"] <= 3]
        if not low_rated.empty:
            working_df = low_rated

    if len(working_df) <= TOP_K:
        return working_df.sort_values("rating", ascending=True)

    question_vector = embed_question(question)
    scores = cosine_similarity_batch(question_vector, working_df["embedding"].tolist())
    working_df["score"] = scores
    return working_df.nlargest(TOP_K, "score")


@st.cache_data(show_spinner=False)
def ask_llm_cached(question: str, context_text: str, model_name: str) -> str:
    system_prompt = (
        "You are a Zomato customer review analyst. "
        "Analyze the provided customer reviews carefully. "
        "Identify the most common complaints and group similar issues together. "
        "Mention the number of reviews supporting each complaint. "
        "Answer using only the reviews provided. "
        "If the data is insufficient, clearly mention that."
    )
    user_prompt = f"Question: {question}\n\nReviews:\n{context_text}"

    for attempt in range(3):
        try:
            response = client.models.generate_content(
                model=model_name,
                contents=user_prompt,
                config={
                    "system_instruction": system_prompt,
                    "temperature": 0.2,
                },
            )
            return response.text or ""
        except errors.ClientError as e:
            if e.code == 429:
                return (
                    "⚠️ Gemini API quota limit (429 RESOURCE_EXHAUSTED) reached. "
                    "Wait for quota reset, switch API keys/models, or check billing."
                )
            return f"⚠️ Gemini API ClientError ({e.code}): {e.message}"
        except Exception as e:
            if "503" in str(e) or "UNAVAILABLE" in str(e):
                time.sleep(5 * (attempt + 1))
            else:
                return f"⚠️ Error calling Gemini API: {e}"

    return "Gemini API is temporarily unavailable. Please try again later."


def ask_llm(question: str, top_reviews: pd.DataFrame) -> str:
    context_text = "".join(
        f"({row['city']}, {row['rating']} stars) {row['comment']}\n"
        for _, row in top_reviews.iterrows()
    )
    return ask_llm_cached(question, context_text, CHAT_MODEL)


st.title("Chat with your Zomato Reviews")
review_df = load_reviews()

if not review_df.empty and "review_date" in review_df.columns:
    latest_date = str(review_df["review_date"].iloc[0])[:10]
else:
    latest_date = "N/A"

st.caption(f"Loaded {len(review_df)} reviews (Date: {latest_date}) | Model: {CHAT_MODEL}")

with st.form("rag_form"):
    question = st.text_input(
        "Ask a question about your reviews:",
        placeholder="e.g. What are the top complaints?",
    )
    submitted = st.form_submit_button("Analyze Reviews")

if submitted:
    if not question.strip():
        st.warning("Please enter a question first.")
    elif review_df.empty:
        st.error("ZOMATO.STAGING.STG_REVIEWS is completely empty in Snowflake.")
    else:
        with st.spinner("Analyzing reviews..."):
            top_reviews = find_similar_reviews(question.strip(), review_df)
            answer = ask_llm(question.strip(), top_reviews)

        st.markdown("**Answer:**")
        st.write(answer)

        display_cols = [
            c for c in ["review_date", "city", "rating", "comment"] if c in top_reviews.columns
        ]
        with st.expander(f"Reviews used to build this answer ({len(top_reviews)} rows)"):
            st.dataframe(top_reviews[display_cols], hide_index=True)
