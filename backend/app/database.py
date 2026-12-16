from motor.motor_asyncio import AsyncIOMotorClient
from beanie import init_beanie
from .config import settings
from . import models

async def init_db():
    """Initializes the MongoDB database connection and Beanie."""
    if settings.MONGO_MOCK:
        from mongomock_motor import AsyncMongoMockClient

        client = AsyncMongoMockClient()
        database = client.get_database("financial_e2e")
    else:
        client = AsyncIOMotorClient(settings.MONGO_URI)
        database = client.get_default_database()
    
    # Initialize Beanie with the Document models
    await init_beanie(
        database=database,
        document_models=[
            models.User,
            models.Upload,
            models.Transaction,
            models.Correction,
            models.ProcessingJob,
            models.ObservabilityTrace,
            models.ChatConversation,
            models.ChatMessage,
        ]
    )

    # Enforce case-insensitive-unique emails at the database level (emails are
    # normalized to lowercase before storage). Tolerate failure so a legacy
    # database with duplicate accounts can still boot until it is cleaned up.
    try:
        await database["users"].create_index("email", unique=True, name="uniq_users_email")
    except Exception as exc:
        print(f"WARNING: could not create unique email index: {exc}")

    print("Database connection initialized with authentication support.")
