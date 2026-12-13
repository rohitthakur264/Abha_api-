# ============================================================
# ProDoc ABDM Middleware Quick-Start (PowerShell)
# Credentials & URLs are loaded automatically from .env
# ============================================================

if (-not (Test-Path ".env") -and (Test-Path ".env.example")) {
    Copy-Item ".env.example" ".env"
    Write-Host "[SETUP] Created .env from .env.example. Edit .env with your ABDM & MySQL credentials before starting!" -ForegroundColor Yellow
}

pip install -r requirements.txt

Write-Host ""
Write-Host "=================================================" -ForegroundColor Cyan
Write-Host "  ProDoc ABDM Middleware starting on port 8000" -ForegroundColor Cyan
Write-Host "  Inbox UI    : http://localhost:8000/inbox" -ForegroundColor Green
Write-Host "  HIP Console : http://localhost:8000/hip-transfer" -ForegroundColor Green
Write-Host "  Swagger     : http://localhost:8000/docs" -ForegroundColor Green
Write-Host "=================================================" -ForegroundColor Cyan
Write-Host ""

uvicorn main:app --host 0.0.0.0 --port 8000 --reload
