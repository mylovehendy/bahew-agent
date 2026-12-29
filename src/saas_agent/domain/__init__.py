"""Domain models and repository abstractions.

Strictly separates the 7 core entities:
1. App
2. User
3. Agent
4. Conversation (business conversation)
5. ADK Session (AdkSessionBinding -> maps to ADK DatabaseSessionService)
6. Run (decoupled execution lifecycle)
7. Event (RunEvent -> ordered AG-UI protocol events)
"""
