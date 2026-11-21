from langgraph.checkpoint.postgres import PostgresSaver
from your_graph_module import graph

DB_URI = "postgresql://user:pass@localhost:5432/mydb"

with PostgresSaver.from_conn_string(DB_URI) as checkpointer:
    checkpointer.setup()  # 第一次使用时建表，之后可以不调
    app = graph.compile(checkpointer=checkpointer)
    config = {"configurable": {"thread_id": "user-123"}}

    # 当前最新状态
    snapshot = app.get_state(config)
    print(snapshot.values)  # 例如 messages 等你定义的状态字段

    # 这个 thread 的全部历史检查点（从新到旧）
    for s in app.get_state_history(config):
        print(s.config["configurable"]["checkpoint_id"], s.values)
