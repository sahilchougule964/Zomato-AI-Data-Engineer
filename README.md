
Zomato AI Data Engineering — End-to-End Project
A complete batch data pipeline that takes Zomato-style food delivery data from raw CSVs all the way to AI-powered analytics:

Zomato/Food Delivery Dataset → Amazon S3 → Snowflake → dbt → Airflow → AI (Google Gemini)

The dataset lands in an S3 data lake and flows into Snowflake through a storage integration, where dbt transforms it through medallion layers — RAW (Bronze) tables loaded via COPY INTO, cleaned STAGING (Silver) views, and business-ready MARTS (Gold) with dimensions, incremental facts, and aggregate marts. Apache Airflow orchestrates the whole pipeline as one daily DAG. On top of the warehouse sits an AI lane powered by Google Gemini API: LLM enrichment turns free-text reviews into structured, queryable columns; RAG lets you chat with your reviews; and text-to-SQL lets you query the warehouse in plain English. Streamlit serves the dashboards and AI apps.
![image alt](https://github.com/sahilchougule964/Zomato-AI-Data-Engineer/blob/ee83d475048c2d07f0868f6c943d08c1e6ce2807/architecture_1.png)
