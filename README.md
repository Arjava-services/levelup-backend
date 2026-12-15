# LevelUp Academy Python API

FastAPI + SQLAlchemy REST API for all 47 tables in `levelup_academy`.

## Setup

1. Create and activate a virtual environment:
   ```powershell
   python -m venv .venv
   .\.venv\Scripts\Activate.ps1
   ```

2. Install dependencies:
   ```powershell
   pip install -r requirements.txt
   ```

3. Copy `.env.example` to `.env` and fill in your MySQL credentials:
   ```powershell
   Copy-Item .env.example .env
   ```

4. Run the server:
   ```powershell
   uvicorn main:app --reload
   ```

5. Open Swagger UI at `http://127.0.0.1:8000/docs` to test all endpoints.
