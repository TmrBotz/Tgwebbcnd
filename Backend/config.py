from os import environ, getenv, path
from dotenv import load_dotenv
from Backend import LOGGER
from Backend.helper.titles import parse_collections


load_dotenv(path.join(path.dirname(path.dirname(__file__)), "config.env"))


class Telegram:
    API_ID = int(getenv("API_ID", "0"))
    API_HASH = getenv("API_HASH", "")
    BOT_TOKEN = getenv("BOT_TOKEN", "")
    PORT = int(getenv("PORT", "8000"))
    BASE_URL = getenv("BASE_URL", "0.0.0.0").rstrip('/')
    AUTH_CHANNEL = [channel.strip() for channel in (getenv("AUTH_CHANNEL") or "").split(",") if channel.strip()]
    DATABASE = getenv("DATABASE", "").split(", ")
    UPSTREAM_REPO = getenv("UPSTREAM_REPO", "")
    UPSTREAM_BRANCH = getenv("UPSTREAM_BRANCH", "main")
    MULTI_CLIENT = getenv("MULTI_CLIENT", "False").lower() == "true"
    OWNER_ID = int(getenv("OWNER_ID", "5422223708"))

    # Extra download bots: MULTI_TOKEN1, MULTI_TOKEN2, ...  (can be replaced from the admin panel)
    MULTI_TOKENS = [
        value.strip()
        for key, value in sorted(environ.items())
        if key.startswith("MULTI_TOKEN") and value.strip()
    ]

    # Collections: "name: keyword1, keyword2 | other name: keyword | tv: re:S\d+E\d+"
    COLLECTIONS_RAW = getenv("COLLECTIONS", "")
    COLLECTIONS = parse_collections(COLLECTIONS_RAW)
    # Files that match no collection go here
    DEFAULT_COLLECTION = (getenv("DEFAULT_COLLECTION") or "new videos").strip() or "new videos"

    # ---- Admin panel -------------------------------------------------
    ADMIN_USERNAME = (getenv("ADMIN_USERNAME") or "").strip()
    ADMIN_PASSWORD = getenv("ADMIN_PASSWORD") or ""
    JWT_SECRET = getenv("JWT_SECRET") or ""

    # ---- Frontend-only access (defaults, then managed from the panel) -
    FRONTEND_URLS = [
        u.strip()
        for u in (getenv("FRONTEND_URLS") or "https://tgweb-fon.vercel.app").split(",")
        if u.strip()
    ]
    ORIGIN_CHECK = getenv("ORIGIN_CHECK", "True").lower() == "true"
    ALLOW_EMPTY_REFERER = getenv("ALLOW_EMPTY_REFERER", "False").lower() == "true"


LOGGER.info(
    "Collections loaded: "
    + (", ".join(c.name for c in Telegram.COLLECTIONS) or "none")
    + f" | default: {Telegram.DEFAULT_COLLECTION}"
)


# Values saved from the admin panel win over the environment (bot token, API id/hash, extra bots).
from Backend.helper.boot import apply_boot_overrides  # noqa: E402

apply_boot_overrides(Telegram)
