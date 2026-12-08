"""Validate the separate CRM deployment target before migrations or bootstrap."""
import os
import re
from sqlalchemy.engine import make_url

FALSE = (
    "META_ENABLED", "AGENT_V2_ENABLED", "AI_PAID_PROCESSING_APPROVED",
    "GOOGLE_SCHEMA_ENABLED", "GOOGLE_CALENDAR_ENABLED",
    "GOOGLE_CALENDAR_WRITE_ENABLED", "DISCOVERY_RADIUS_ENABLED",
    "FOCUS_RETENTION_ENABLED", "OFFSITE_BACKUP_ENABLED",
)
TRUE = (
    "WORKER_PAUSED", "FOCUS_CALENDAR_SCHEMA_ENABLED", "FOCUS_CALENDAR_ENABLED",
    "VISIT_PLANNER_ENABLED", "SALES_WORKFLOW_ENABLED",
)
SECRET_PATTERN = re.compile(r"^(META_(APP_|ENCRYPTION_KEY|VERIFY_TOKEN)|GOOGLE_(CLIENT_|ENCRYPTION_KEY)|OPENAI_API_KEY|BACKUP_PASSPHRASE|RESTORE_DATABASE_URL)")


def verify(env):
    url = make_url(env["DATABASE_URL"])
    if (
        env.get("APP_ENV") != "production"
        or not re.fullmatch(r"https://focus-3-clean-crm(?:-[a-z0-9]+)?\.onrender\.com", env.get("APP_ORIGIN", ""))
        or env.get("APP_ORIGIN") != env.get("RENDER_EXTERNAL_URL")
        or url.drivername not in ("postgres", "postgresql", "postgresql+psycopg")
        or url.database != "focus3_clean_crm"
        or url.username != "focus3_clean_app"
        or not url.password
        or not re.fullmatch(r"dpg-[a-z0-9]+-a", url.host or "")
        or url.port not in (None, 5432)
        or url.query
        or any(env.get(k) != "false" for k in FALSE)
        or any(env.get(k) != "true" for k in TRUE)
        or any(value and SECRET_PATTERN.match(k) for k, value in env.items())
        or bool(env.get("BOOTSTRAP_EMAIL")) != bool(env.get("BOOTSTRAP_PASSWORD"))
    ):
        raise ValueError("invalid isolated deployment configuration")
    return url.set(query={"sslmode": "require"}).render_as_string(hide_password=False)


def main():
    try:
        os.environ["DATABASE_URL"] = verify(os.environ)
    except Exception:
        raise SystemExit("Clean CRM guard rejected the runtime configuration before migration.") from None
    os.execvp("sh", ["sh", "scripts/start.sh"])


if __name__ == "__main__":
    main()
