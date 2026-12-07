# Quickstart

This guide describes the components and setup APIs that currently exist in
ProjectOps Agent. It is not a turnkey deployment: the repository does not
include container orchestration, a Neo4j seed loader, or a top-level
agent/UI launcher.

## Prerequisites

- Python `>=3.11,<3.13` (Python 3.11 or 3.12)
- A reachable Neo4j service and an existing Atlas graph for graph retrieval
  and MCP actions
- A reachable Qdrant service for document retrieval
- OpenAI credentials for chat and embeddings
- An MCP-compatible client runtime; the project provides an MCP stdio client
  and server

There is no Dockerfile or Docker Compose configuration in the repository.
Provision Neo4j and Qdrant separately. The default local endpoints in
`.env.example` are Neo4j at `bolt://localhost:7687` and Qdrant at
`http://localhost:6333`.

## Install

From the repository root, in PowerShell with the Python Launcher installed:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
```

Use a Python 3.11 interpreter in place of `-3.12` if needed. The development
extra installs pytest, pytest-asyncio, and Ruff along with the application
dependencies declared in `pyproject.toml`.

## Configure environment

Use `.env.example` as the list and template of settings. Copying it to `.env`
does not, by itself, load values into this application: `Settings` reads the
process environment and does not configure automatic `.env` loading. Export
the required variables in the process environment or use a local tool that
loads `.env` values into that environment. Keep real credentials out of
committed files.

For example, in PowerShell, copy the template and set values in the current
process before launching a consuming application:

```powershell
Copy-Item .env.example .env
$env:LLM_API_KEY = "<your-openai-key>"
$env:NEO4J_PASSWORD = "<your-neo4j-password>"
```

The copied file is a local reference; setting `$env:` variables (or using a
tool that loads the file into the environment) is what makes them available to
`Settings`.

| Purpose | Settings |
|---|---|
| Application and chat | `PROJECTOPS_ENV`, `LLM_PROVIDER`, `LLM_MODEL`, `LLM_API_KEY` |
| Embeddings | `EMBEDDING_PROVIDER`, `EMBEDDING_MODEL`, `EMBEDDING_API_KEY` |
| Neo4j | `NEO4J_URI`, `NEO4J_USERNAME`, `NEO4J_PASSWORD`, `NEO4J_DATABASE` |
| Qdrant | `QDRANT_URL`, `QDRANT_API_KEY`, `QDRANT_COLLECTION` |
| MCP process | `MCP_SERVER_COMMAND`, `MCP_SERVER_ARGS` |

The implemented chat and embedding clients use the OpenAI API. The defaults
are `LLM_MODEL=gpt-4o-mini` and
`EMBEDDING_MODEL=text-embedding-3-small`. If the embedding API key is empty,
the embedding client falls back to `LLM_API_KEY`.

Neo4j retrieval and MCP actions use the Neo4j connection settings. Retrieval
uses reader methods and read queries; MCP tools perform business-data writes.
This is an application-level boundary, not database-level read-only
authorization. The example defaults are `NEO4J_USERNAME=neo4j` and
`NEO4J_DATABASE=neo4j`; configure a password for the Neo4j service.

Qdrant stores document vectors in `QDRANT_COLLECTION` (default
`project-documents`). `QDRANT_URL` points to the service, and `QDRANT_API_KEY`
is optional for deployments that require it. The configured embedding model
and API key are used to embed documents and search queries.

## Atlas data and document ingestion

`src/data/atlas_seed.py` defines in-memory Atlas project, people, work-item,
technology, and documentation seed records. It does not write those records to
Neo4j; the repository currently has no automated Neo4j seed loader. Load the
required Atlas graph nodes and relationships into your Neo4j service manually
before trying graph questions or MCP actions.

The RAG reader does provide document ingestion. In async setup code, construct
a configured `QdrantRAGReader` and call:

```python
from config.settings import settings
from retrieval.rag import QdrantRAGReader

# Within an async setup function in the consuming application:
reader = QdrantRAGReader(settings)
await reader.ingest_atlas_documents()
```

This embeds the Atlas document definitions, creates the configured collection
if it is missing, and upserts the documents. It is a setup/indexing operation;
`search_documents` performs retrieval.

## MCP action server

The independently executable MCP server module is:

```powershell
.\.venv\Scripts\python.exe -m projectops_mcp.server
```

It communicates over stdio and exposes the configured action tools. An agent
client can launch it using the settings below (the values are blank in
`.env.example`):

```powershell
$env:MCP_SERVER_COMMAND = ".\.venv\Scripts\python.exe"
$env:MCP_SERVER_ARGS = '["-m","projectops_mcp.server"]'
```

`MCP_SERVER_ARGS` is a JSON list of arguments. Running the server module alone
does not provide an interactive chat interface; it expects an MCP client on
its stdio transport.

## Agent and terminal UI

The repository exposes `AgentOrchestrator.from_readers(...)` to construct the
LangGraph agent from RAG and Knowledge Graph readers, and `run_cli(agent)` for
the passive terminal UI. There is no top-level executable that assembles and
starts them. A consuming application must create the readers and orchestrator,
provide environment configuration (including MCP command settings), and call
`run_cli`. This repository therefore does not currently have a complete
end-to-end launch command.

The MCP server is an independent process boundary. The UI only forwards user
messages to the agent and displays responses; the agent discovers MCP tools
dynamically. The informational pipeline uses RAG and Knowledge Graph readers,
while business-data mutations are performed through MCP tools.

## Validation scenarios

These are intended application scenarios, not standalone commands. They
require the relevant services and Atlas data described above.

### Informational request via RAG

Ask: "What are the deployment requirements for the Atlas project?"

Expected result:

- The LLM-powered agent determines that document retrieval is required and
  invokes the RAG capability.
- The answer is grounded in deployment documentation.
- No action tool is called.

### Informational request via knowledge graph

Ask: "Who is assigned to PBI-102?"

Expected result:

- The LLM-powered agent determines that structured project information is
  required and invokes the Knowledge Graph capability.
- The answer is produced from the graph relationship between WorkItem and
  Person.
- No state change occurs.

### Combined retrieval

Ask: "Who owns the Atlas API migration and what does the migration
documentation say about it?"

Expected result:

- The orchestrator uses the graph to determine ownership and the document
  corpus to retrieve migration guidance.
- The final answer synthesizes both sources in one response.

### Action request via MCP

Ask: "Assign PBI-102 to Alice." or "Change PBI-102 to In Progress."

Expected result:

- The orchestrator selects the matching MCP tool via schema discovery.
- The MCP server validates inputs and returns a success or failure result.
- The agent reports the action only after the MCP server confirms execution.

## Tests

Run the complete test suite:

```powershell
.\.venv\Scripts\python.exe -m pytest
```

Run focused integration tests:

```powershell
.\.venv\Scripts\python.exe -m pytest tests\integration\test_agent_routing.py -q
.\.venv\Scripts\python.exe -m pytest tests\integration\test_mcp_actions.py -q
```

Run lint and formatting checks:

```powershell
.\.venv\Scripts\ruff.exe check .
.\.venv\Scripts\ruff.exe format --check .
```

## Verification checklist

- UI remains passive and does not classify intent.
- No action executes without an MCP tool call.
- The toolset can be extended without modifying the routing logic.
- The answer is grounded in the correct source or a combination of both sources.
