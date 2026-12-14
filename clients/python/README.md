# GraphMind Python client

```sh
pip install ./clients/python
```

Ask the server's operator to create your app. The command prints its private
details once; save them as `app.json`.

```python
from graphmind_client import GraphMind

rag = GraphMind.from_file("app.json")
rag.upload("contract.pdf")                       # waits until it can be searched

answer = rag.ask("When does the contract end?")
for sentence in answer.sentences:
    where = ", ".join(f"{source.document} {source.locator}" for source in sentence.sources)
    print(f"[{sentence.support}] {sentence.text} ({where})")
```

| Call | Does |
| --- | --- |
| `rag.ask(question, collections=, documents=, remove_unsupported=, use_graph=)` | Answers from your documents |
| `rag.search(question, collections=, documents=, limit=, use_graph=)` | Passages for your own model, best first |
| `rag.verify(sentences, sources, question=)` | Checks sentences written anywhere against sources you give |
| `rag.upload(path)` or `rag.upload(data, "name.pdf")` | Adds a document, or replaces one with the same name |
| `rag.documents()`, `rag.document(id)`, `rag.delete(id)` | Lists, checks, erases |
| `rag.collections()`, `rag.create_collection(name)` | Groups documents |

`answer.found` is false when your documents do not contain an answer.
Each sentence is `supported`, `unsupported` or `unchecked`; only show `supported`
ones as fact. Errors are `GraphMindError` with a `status` and a `code`.

Instead of a file, `GraphMind.from_env()` reads `GRAPHMIND_URL`,
`GRAPHMIND_CLIENT_ID`, `GRAPHMIND_CLIENT_SECRET` and `GRAPHMIND_TOKEN_URL`.

An app in its own container, on the same computer as a local-mode GraphMind,
needs the computer's own network: `docker run --network host ...`. In public mode
it needs nothing special.
