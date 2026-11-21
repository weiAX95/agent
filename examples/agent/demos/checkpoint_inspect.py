import sys
from pathlib import Path

### 验证checkpoint是否正常工作

PROJECT_ROOT = Path(__file__).resolve().parents[3]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from api.server import app
from fastapi.testclient import TestClient
from src.agent.checkpoint import make_thread_id

user_id = "7c735ddf-6ce1-47b2-ac83-aa94674017da"
session_id = "4898d194-d0e1-4e2d-9fc8-adca54b6e10f"

with TestClient(app) as client:
    config = {"configurable": {"thread_id": make_thread_id(user_id, session_id)}}
    snapshot = client.portal.call(client.app.state.agent.aget_state, config)

    print("checkpoint config:", snapshot.config)
    print("next:", snapshot.next)
    print("messages:")
    for index, message in enumerate(snapshot.values.get("messages", [])):
        print(f"\n[{index}] {message.type} id={message.id}")
        print(message.content)
        if getattr(message, "tool_calls", None):
            print("tool_calls:", message.tool_calls)
