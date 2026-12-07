# ProjectOps Agent

ProjectOps Agent is a Python demonstration application for asking questions
about the fictional Atlas software project and carrying out a small set of
project actions. A centralized LangGraph agent selects informational tools or
MCP action tools; the terminal interface does not classify requests or execute
actions.

## Capabilities

- Answer questions from Atlas documentation, structured project relationships,
  or both.
- Assign work items, update their status, and create work items through MCP
  tools.
- Discover MCP action tools and their schemas at runtime.
- Exercise the UI, retrieval, and action boundaries with automated tests.

## Architecture

```text
User
 |
 v
Passive terminal UI (run_cli)
 |
 v
AgentOrchestrator / LangGraph
 |                         \
 |                          \ MCP tool discovery and calls
 |                           v
 |                    Independent MCP action server
 |                           |
 |                           v
 |                    Neo4j business-data writes
 |
 +-- QdrantRAGReader --------> Qdrant document corpus
 |
 +-- Neo4jKnowledgeGraphReader -> Neo4j project facts (read path)
```

The UI forwards input to the agent and displays its response. The agent
orchestrates both informational adapters and discovers action capabilities
from the independently executable MCP server. Retrieval performs application-
level reads; state-changing operations are implemented by MCP action tools.
The project does not configure database-level read-only permissions, so the
application boundary and its tests are not a database authorization guarantee.

## Technology stack

- Python 3.11 or 3.12
- LangGraph for agent orchestration
- Neo4j and its Python driver for structured Atlas data
- Qdrant for document retrieval (RAG)
- MCP Python SDK for the independent action server and client
- OpenAI API for chat completions and document/query embeddings
- Pydantic Settings for environment-based configuration
- pytest and Ruff for development checks

## Prerequisites

- Python `>=3.11,<3.13`
- Reachable Neo4j and Qdrant services
- OpenAI credentials for the configured chat and embedding operations
- Atlas graph data loaded into Neo4j before graph lookups or actions

The repository does not include a Dockerfile or Docker Compose configuration;
provision Neo4j and Qdrant separately.

## Installation

In PowerShell, with the Python Launcher installed:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
```

Use a Python 3.11 interpreter in place of `-3.12` if needed.

## Configuration

[`.env.example`](./.env.example) lists the supported settings. Copy it as a
local reference and provide the values in the process environment (or use a
local environment loader). `Settings` reads environment variables; the current
configuration does not automatically load a `.env` file.

Settings cover:

- `LLM_PROVIDER`, `LLM_MODEL`, and `LLM_API_KEY`
- `EMBEDDING_PROVIDER`, `EMBEDDING_MODEL`, and `EMBEDDING_API_KEY`
- `NEO4J_URI`, `NEO4J_USERNAME`, `NEO4J_PASSWORD`, and `NEO4J_DATABASE`
- `QDRANT_URL`, `QDRANT_API_KEY`, and `QDRANT_COLLECTION`
- `MCP_SERVER_COMMAND` and `MCP_SERVER_ARGS`

The embedding API key may be omitted when the chat and embedding clients share
the same OpenAI credential; in that case the implementation falls back to
`LLM_API_KEY`. MCP command and argument settings are blank in the example file
and must be configured by an application that constructs the agent.

## Tests

After installing the development extra:

```powershell
.\.venv\Scripts\python.exe -m pytest
.\.venv\Scripts\python.exe -m pytest tests\integration\test_agent_routing.py -q
.\.venv\Scripts\ruff.exe check .
.\.venv\Scripts\ruff.exe format --check .
```

## Current limitations

- There is no top-level command that assembles and launches the agent and UI.
  The code exposes `AgentOrchestrator.from_readers(...)` and `run_cli(...)` for
  a consuming application to compose.
- `src/data/atlas_seed.py` contains in-memory seed definitions, but no
  automated Neo4j seed loader is provided.
- `QdrantRAGReader.ingest_atlas_documents()` can embed and upsert the document
  seed, but it must be called by an application or other async setup code.
- The MCP server is independently runnable, but its command is not configured
  by default in `.env.example`.
- Docker and database initialization are not packaged with this repository.

For service configuration, ingestion details, available entry points, and
retrieval/action scenarios, see the [detailed quickstart](./specs/001-projectops-agent/quickstart.md).
