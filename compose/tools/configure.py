"""Generate private local Compose credentials; never include .env in submissions."""
import os
import secrets
from pathlib import Path

root=Path(__file__).resolve().parents[1]
target=root/".env"
if target.exists():
    raise SystemExit(".env already exists; keeping existing credentials")
keys=["USER_KEY","ATTACKER_KEY","SD_KEY","SV_KEY","ADMIN_KEY",
    "APP_DB_PASSWORD",
    "POSTGRES_PASSWORD"]
target.write_text("\n".join(f"{k}={secrets.token_urlsafe(32)}" for k in keys)+"\n")
target.chmod(0o600)
(root/"results").mkdir(exist_ok=True)
print("Created private .env. Start with: docker compose up -d --build")
