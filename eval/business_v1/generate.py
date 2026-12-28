"""使用本机只读图谱和 Ollama，逐题通过应用的 SQL 生成及校验链。"""

import hashlib
import json
from contextlib import contextmanager
from types import SimpleNamespace
from urllib.parse import urlsplit

import requests
from dotenv import dotenv_values
from neo4j import READ_ACCESS, GraphDatabase

from core.app_context import ApplicationContext
from core.chain.sql_chain import SQLGenerationChain
from core.embedding_factory import EmbeddingFactory
from core.knowledge.neo4j_client import Neo4jClient
from core.retrieval.bm25_tfidf import KnowledgeRetriever
from core.sql.generator import SQLGenerator

from . import HERE, ROOT, dialect, digest

API = "http://127.0.0.1:11434"
MODEL = "gemma4:E4B"
EMBEDDING = "bge-m3:latest"
OPTIONS = {"temperature": 0, "seed": 42, "num_ctx": 8192, "num_predict": 1024}


def _hash(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


class _ReadGraph(Neo4jClient):
    # 常规 connect() 会创建约束，这里不触发初始化，也不写回历史。
    def execute_query(self, query, parameters=None, raise_on_error=False):
        with self.driver.session(
            database=self.database, default_access_mode=READ_ACCESS
        ) as session:
            return session.execute_read(
                lambda tx: [r.data() for r in tx.run(query, parameters or {})]
            )


@contextmanager
def local_graph():
    config = dotenv_values(ROOT / ".env")
    uri = config["NEO4J_URI"]
    if urlsplit(uri).hostname not in ("localhost", "127.0.0.1", "::1"):
        raise ValueError("评测只连接本机图谱")
    graph = _ReadGraph(
        uri, config["NEO4J_USER"], config["NEO4J_PASSWORD"], config.get("NEO4J_DATABASE", "neo4j")
    )
    with GraphDatabase.driver(
        uri, auth=(graph.user, graph.password), connection_timeout=5
    ) as driver:
        graph.driver = driver
        yield graph


def _targets(graph):
    tables = json.loads((HERE / "warehouse_schema.json").read_text())["tables"]
    required = {
        "mysql": {"users", "user_account", "risk_blacklist", "transaction_record"},
        "hive": {t["table_name"] for t in tables},
    }
    sources = graph.execute_query("""
        MATCH (d:Database)-[:CONTAINS|HAS_TABLE]->(t:Table)
        RETURN coalesce(d.database_id, d.id) AS db, d.db_type AS dialect, collect(t.name) AS tables
    """)
    targets = {}
    for kind, names in required.items():
        matches = [
            row["db"]
            for row in sources
            if row["dialect"] == kind and row["db"] is not None and names <= set(row["tables"])
        ]
        if len(matches) != 1:
            raise ValueError(f"{kind} 无法唯一定位题库对应的本机图谱")
        targets[kind] = matches[0]
    return targets


class LocalChat:
    def reset(self):
        self.info = {"calls": 0}

    def invoke(self, msgs):
        if self.info["calls"]:
            raise ValueError("每题只能发送一次生成请求")
        messages = [
            {"role": {"system": "system", "human": "user"}[m.type], "content": m.content}
            for m in msgs
        ]
        length = sum(len(m.content) for m in msgs)
        if length > 4000:
            raise ValueError("超过 4000 字符上限")
        self.info.update(
            calls=1,
            chars=length,
            prompt_sha256=hashlib.sha256(json.dumps(messages).encode()).hexdigest(),
        )
        response = requests.post(
            API + "/api/chat",
            timeout=90,
            allow_redirects=False,
            json=dict(model=MODEL, stream=False, think=False, messages=messages, options=OPTIONS),
        )
        response.raise_for_status()
        output = response.json()
        self.info.update(
            tokens=output.get("eval_count"),
            stop=output.get("done_reason"),
            seconds=round(output.get("total_duration", 0) / 1e9, 3),
        )
        return SimpleNamespace(content=output["message"]["content"])


def pipeline(graph, chat):
    targets = _targets(graph)
    factory = EmbeddingFactory(provider="ollama", model=EMBEDDING, api_base=API, dimensions=1024)
    retriever = KnowledgeRetriever(
        config={"embedding_dim": 1024, "bm25_weight": 0.6, "dense_weight": 0.4},
        embedding_factory=factory,
    )
    ctx = SimpleNamespace(_neo4j_client=graph, _db_client=None)
    ApplicationContext._index_knowledge(
        ctx, retriever, dict(neo4j_enabled=True, faiss_enabled=True, faiss_embedding_dim=1024)
    )
    chain = SQLGenerationChain(chat, dialect="sqlite", prompt_max_length=4000, retrieval_top_k=5)
    generator = SQLGenerator(
        chat,
        retriever,
        chain,
        neo4j_client=graph,
        config={"few_shot_enabled": False, "history_auto_save": False, "sql_dialect": "sqlite"},
    )
    return generator, targets


def provenance(generator, targets):
    tags = requests.get(API + "/api/tags", timeout=5, allow_redirects=False).json()["models"]
    models = {m["name"]: m["digest"] for m in tags if m["name"] in (MODEL, EMBEDDING)}
    if len(models) != 2:
        raise ValueError("本机未就绪，请核对生成与向量模型")
    code = {
        p.relative_to(ROOT).as_posix(): digest(p)
        for part in ("app", "core")
        for p in (ROOT / part).rglob("*.py")
        if p.is_file()
    }
    schemas = {k: generator._get_schema_info(v) for k, v in targets.items()}
    if any(not s["columns"] for s in schemas.values()):
        raise ValueError("本机图谱字段为空")
    return {
        "models": models,
        "options": OPTIONS,
        "think": False,
        "source": _hash(code),
        "schemas": _hash(schemas),
        "metadata": _hash(generator.neo4j_client.get_schema_metadata()["tables"]),
    }


def answer(generator, chat, targets, case_id, question):
    chat.reset()
    kind = dialect(case_id)
    result = generator.generate_sql(
        question,
        target_database_id=targets[kind],
        target_dialect=kind,
        use_few_shot=False,
        auto_save_history=False,
    )
    validation = result.get("validation") or {}
    return dict(
        id=case_id,
        status=result.get("status"),
        sql=result.get("sql"),
        valid=validation.get("valid") is True,
        **chat.info,
    )


def run(cases, directory):
    """只在新目录创建记录。每题都写一行，包括失败的调用。"""
    questions = [(c["id"], c["question"]) for c in cases]
    chat = LocalChat()
    with local_graph() as graph:
        generator, targets = pipeline(graph, chat)
        # v1 的评分协议只接受有一次实际生成请求的 SQL。保留生成后的本地候选复核，
        # 禁止提前跳过模型或在初稿后发起第二次请求。其他调用方仍使用应用的默认路径。
        generator.config.update(sql_compile_steps=False, sql_feedback_retry=False)
        start = provenance(generator, targets)
        directory.mkdir(parents=True, exist_ok=False)
        info = dict(start, manifest=digest(HERE / "manifest.json"), questions=_hash(questions),
                    sql_compile_steps=False, sql_feedback_retry=False)
        (directory / "run.json").write_text(json.dumps(info, indent=2) + "\n")
        with (directory / "answers.jsonl").open("x", encoding="utf-8") as out:
            for index, (key, question) in enumerate(questions, start=1):
                try:
                    record = answer(generator, chat, targets, key, question)
                except Exception as exc:
                    record = dict(
                        id=key,
                        status="error",
                        valid=False,
                        sql=None,
                        error_type=type(exc).__name__,
                        **chat.info,
                    )
                print(json.dumps(record, ensure_ascii=False), file=out, flush=True)
                print(f"{index}/{len(questions)} {key}", flush=True)
        if (
            provenance(generator, targets) != start
            or digest(HERE / "manifest.json") != info["manifest"]
        ):
            raise ValueError("评测中模型、代码或图谱发生变化，结果不可直接比较")
