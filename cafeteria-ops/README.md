# Cafeteria Ops Floor

An Open Floor Protocol (OFP) multi-agent system for corporate cafeteria lunch menu planning and supply-chain operations. A user asks about a menu, ingredient, or sourcing question, and the convener routes it to the right specialist(s).

![Cafeteria Ops Planner UI](UI.png)

## What Runs

The stack starts these services:

| Service | Port | Team | Purpose |
|---|---|---|---|
| Convener | 8300 | — | Stateless decision service: tells the floor manager who to invite/grant next |
| Menu Designer | 8301 | Menu Planning | Lunch menu concepts, weekly variety, theme -- illustrated with an AI-generated image per meal |
| Nutrition Specialist | 8302 | Menu Planning | Calories/macros/sodium using real USDA FoodData Central data |
| Recipe & Portion Specialist | 8303 | Menu Planning | Real recipe ideas (TheMealDB) and cafeteria-scale portion sizing |
| Menu Optimization Specialist | 8304 | Menu Planning | Cost, ingredient reuse, and waste reduction across the menu mix |
| Inventory Specialist | 8305 | Supply Chain | Par levels, stockout/overstock risk |
| Procurement Specialist | 8306 | Supply Chain | Sourcing decisions grounded in real USDA wholesale data, with a real web-search fallback for items USDA doesn't track |
| Shopping List Specialist | 8310 | Supply Chain | Sums a week's menu into total ingredient quantities, estimated costs, and cost-per-plate, using real per-dish ingredient data |
| Allergy Sentinel | 8307 | — (sentinel) | Watches every reply; speaks only when a dish breaks an allergy restriction in the request, or contains peanuts, tree nuts, shellfish or sesame |
| Recall Sentinel | 8308 | — (sentinel) | Watches every reply; speaks only when an ingredient on the menu is involved in an active food recall (live openFDA data, plus a saved copy of USDA FSIS's for meat and poultry) |

Supplier, Receiving & Storage, and Supply Optimization Specialists were removed: they were pure LLM-reasoning advisory agents (vendor risk, storage/FIFO conditions, delivery scheduling) that didn't produce anything usable toward this project's actual deliverable -- a concrete, itemized shopping list. Ports 8307 and 8308 are now the Allergy and Recall Sentinels; 8309 is free.

**Allergy Sentinel.** A sentinel, not a specialist: the convener never asks it anything or includes it in a sweep. It reads allergy restrictions from the request ("nut-free", "no shellfish", "gluten-free", "allergic to sesame") and checks every specialist reply against a fixed ingredient keyword map for the nine major US allergens -- no LLM. It speaks up when a dish breaks a stated restriction, or contains one of the four most dangerous allergens (peanuts, tree nuts, shellfish, sesame) even with no restriction stated; ordinary wheat/dairy/egg dishes stay quiet unless restricted. Each item is reported once per menu. If you override an alert, neither sentinel raises the same ingredient (or, for an allergen, the same dish) again in that conversation, even on a new menu; a different ingredient is still flagged, and so is an overridden allergen if you later add a restriction that rules it out. Getting the floor is a request/decision handshake (OFP 1.1.1 sections 1.19-1.21), with no sentinel list in the convener: on finding an issue the sentinel holds its alert back and sends a `requestFloor` (to itself, with a reason that opens with the `@issueDetected` token and then describes the problem, e.g. `@issueDetected these items conflict with the request (no tree nuts)`). The floor manager delegates it to the convener, which answers `grantFloor` for an `@issueDetected` reason with a description (or a plain-prose reason that reports a problem), and `revokeFloor` with a `declined: ...` reason otherwise (`_decide_floor_request` in `convener.py`). OFP 1.1.1 defines `@` reason tokens for other events but none yet for `requestFloor`; `@issueDetected` follows the same style and is a candidate to propose. On `grantFloor` the sentinel sends the held alert -- several findings that arrived while it waited go out together -- and the convener then revokes its floor, as it does after any non-specialist agent speaks; on `revokeFloor` it drops the alert. With no convener, the floor manager grants every request, per the spec's routing table. The Planner page invites the sentinel automatically and never grants it the floor up front.

## System Architecture

### Components

```mermaid
flowchart TB
    Browser["Browser UI"]
    Gateway["web-floor Gateway<br/>Flask, :8090"]
    Router["floor_router.py<br/>conversant + floor state"]
    Convener["Cafeteria Ops Convener<br/>:8300 — stateless routing"]

    Browser <--> Gateway
    Gateway <--> Router
    Router <-->|"delegate utterance /<br/>courtesy-copy reply"| Convener

    subgraph MenuPlanning ["Menu Planning Team"]
        MenuDesigner["Menu Designer<br/>:8301"]
        RecipePortion["Recipe & Portion Specialist<br/>:8303"]
        Nutrition["Nutrition Specialist<br/>:8302"]
        MenuOpt["Menu Optimization Specialist<br/>:8304"]
    end

    subgraph SupplyChain ["Supply Chain Team"]
        Inventory["Inventory Specialist<br/>:8305"]
        Procurement["Procurement Specialist<br/>:8306"]
        ShoppingList["Shopping List Specialist<br/>:8310"]
    end

    Router <-->|"invite / grantFloor /<br/>revokeFloor / utterance"| MenuPlanning
    Router <-->|"invite / grantFloor /<br/>revokeFloor / utterance"| SupplyChain

    MenuDesigner -.->|"image prompt"| ImageGen[("Hugging Face or<br/>OpenAI Images")]
    Nutrition -->|"nutrient lookup"| FDC[("USDA FoodData<br/>Central")]
    RecipePortion -->|"recipe lookup"| MealDB[("TheMealDB")]
    RecipePortion -.->|"portion context"| FDC
    ShoppingList -->|"ingredient lookup"| MealDB
    Procurement -->|"wholesale prices"| AMS[("USDA AMS<br/>Market News")]
    Procurement -.->|"retail fallback"| Tavily[("Tavily<br/>Web Search")]

    LLM["Ollama or<br/>OpenAI-compatible LLM"]
    MenuPlanning -.-> LLM
    SupplyChain -.-> LLM
    Convener -.-> LLM
```

Every service is a plain OFP `BotAgent` (`agents/base_strategy_agent.py`) or, for the convener, a stateless Flask decision endpoint (`convener_service/convener.py`) -- there is no orchestrator process. The floor manager (web-floor's gateway, or any spec-compliant OFP floor manager) owns all conversation/floor state and drives every exchange by delegating each event to whichever agent should act on it next.

### A Typical Round

Specialists don't call each other directly -- they ground their answers in what an *earlier* specialist already said by watching the floor manager's own Pass-Through broadcasts (`on_observed_utterance` in `base_strategy_agent.py`) and saving what they need. This is what lets, e.g., the Shopping List Specialist total up real per-dish ingredient amounts instead of re-deriving them from scratch:

```mermaid
sequenceDiagram
    actor Human
    participant FM as Floor Manager
    participant Conv as Convener
    participant MD as Menu Designer
    participant RP as Recipe & Portion
    participant Nu as Nutrition
    participant SL as Shopping List

    Human->>FM: "Plan a 5-day menu for 450 people,<br/>then work out the shopping list."
    FM->>Conv: delegate utterance (roundHistory, roster)
    Conv-->>FM: grant Menu Designer, ask
    FM->>MD: utterance (grantFloor + question)
    MD-->>FM: reply: 5-day menu + AI meal images

    FM-->>RP: Pass-Through broadcast (Menu Designer's reply)
    Note over RP: on_observed_utterance saves<br/>the proposed menu for this conversation
    FM->>Conv: courtesy-copy (Menu Designer's reply)
    Conv-->>FM: revoke Menu Designer, grant Recipe & Portion

    FM->>RP: utterance (grantFloor)
    RP-->>FM: reply: one-serving recipe + amounts for EVERY dish

    FM-->>Nu: Pass-Through broadcast (Recipe & Portion's reply)
    FM-->>SL: Pass-Through broadcast (Recipe & Portion's reply)
    Note over Nu,SL: each saves Recipe & Portion's<br/>amounts via its own on_observed_utterance
    FM->>Conv: courtesy-copy (Recipe & Portion's reply)
    Conv-->>FM: revoke Recipe & Portion, grant Nutrition

    FM->>Nu: utterance (grantFloor)
    Nu-->>FM: reply: per-dish nutrition, grounded in real USDA data

    Note over Conv,SL: ...round continues through Menu<br/>Optimization, Inventory, Procurement...

    FM->>Conv: courtesy-copy (Procurement's reply)
    Conv-->>FM: revoke Procurement, grant Shopping List
    FM->>SL: utterance (grantFloor)
    SL-->>FM: reply: consolidated list + cost/plate,<br/>using Recipe & Portion's saved amounts

    FM-->>Human: every reply streamed as it completes
```

(Simplified for clarity -- exact Pass-Through fan-out to every invited conversant, and the private-vs-broadcast distinction on each hop, are elided; see "Current Routing Behavior" below.)

Each specialist's turn can itself take 15-45s (LLM plus MCP lookups). With progress streaming enabled (`FLOOR_HOLDER`, off by default -- see "Agent Behaviour Toggles"), a specialist whose work overruns a short deadline first returns a transient status utterance ("checking the nutrition levels") that the gateway shows as a live "working on it" note, then hands back the finished answer when the gateway re-requests it. The work runs once; nothing is recomputed.

Two more things every specialist gets automatically, beyond this targeted save-what-I-need pattern:

- **Full conversation history.** `base_strategy_agent.py` records every utterance it observes (and its own replies) into a per-conversation transcript, and prepends it to every LLM prompt (`self._history_block()`) -- so a follow-up like "make day 3 vegetarian instead" is understood as revising the menu already on the table, not a fresh request.
- **AI-generated meal images.** The Menu Designer illustrates each proposed dish (Hugging Face free tier first, falling back to OpenAI's image endpoint) -- purely an illustration, since no free recipe-image catalog reliably matches an LLM-invented dish name.

## Current Routing Behavior

The convener is a **stateless decision service**, not an orchestrator: it makes no outbound HTTP calls of its own. A floor manager calls it for a decision on each delegated event, driven by the roster of currently-invited/granted conversants the floor manager itself supplies.

**One unified convener covers two conceptual teams.** web-floor's floor manager supports exactly one convener per conversation, so Menu Planning and Supply Chain are not separate convener processes -- they survive as organizational groupings via team-scoped invites and per-specialist aliases:

- "invite the menu planning team" invites only Menu Designer, Nutrition, Recipe & Portion, and Menu Optimization.
- "invite the supply chain team" invites only Inventory, Procurement, and Shopping List.
- "invite the [specialist name]" (e.g. "invite the menu designer") invites only that one specialist.
- "invite your specialists" / "invite everyone" invites all 7.
- A question that doesn't name a team or a single specialist routes by keyword/LLM classification across all 7, same as any other convener-driven floor.

**Directly addressing one specialist by name** (e.g. "Nutrition Specialist, how many calories in rice?") is still broadcast to every invited specialist -- each folds it into its own conversation history -- but the convener revokes floor from every OTHER currently-granted specialist first, so only the one actually addressed replies.

**Scope gate.** Naming a specialist doesn't force it to answer something outside its domain. When a specialist is addressed directly by name, or handed a cold first-turn question with no conversation context yet, it checks the request against its own expertise before answering (`ENFORCE_SCOPE_GATE`, on by default). A hit in the agent's own keyphrases passes with no LLM call -- unless the text *also* hits another specialist's keyphrase (a `AGENT_KEYPHRASES_BY_PORT` registry, e.g. "is Friday's menu balanced across protein and carbs" matches Menu Designer's "menu" but also Nutrition's "protein"/"carbs"), in which case a one-word YES/NO classifier call decides, failing *open* on any timeout. An out-of-scope request gets a short decline when this agent is the only conversant on the floor, or silence when others are present (one of them can presumably handle it, and every specialist answering "not my department" would just be noise). A mid-round convener forward always carries prior context, so it is never gated -- that's what lets a specialist answer a broad "plan five days of lunches" from the menu already on the floor.

**Round-robin turns are asked publicly.** For each turn the convener grants one specialist the floor and asks the question as an ordinary broadcast utterance -- every conversant hears it, but only the one holding the floor answers, since all the others are revoked and hearing an utterance doesn't oblige a reply. Floor control alone keeps the turn order, so the whole exchange stays visible to every agent and in the Planner's event log. Because a public question would reach a specialist still holding a stale grant (say, one that timed out mid-reply), each turn also revokes any other specialist that's still granted; guest agents are left alone, since they may still be answering the request itself. The OFP `private` flag is still honored: a question the user sends privately to one specialist is never re-broadcast -- the convener skips classification, grants that specialist the floor, and re-asks it privately (`_private_specialist_key` / `_grant_and_ask_events(..., private=True)` in `convener.py`).

**The user is asked about the menu before anyone builds on it.** In a round, once the Menu Designer has answered and the sentinels have had their chance to speak, the convener asks "Would you like to make any changes to this menu?" and waits: the Planner page moves on by itself after every other specialist's answer, but not after this one. Changes go to the Menu Designer, whose revised menu is checked and asked about again; "yes" on its own gets "What would you like to change?"; "no" or "continue" goes on to the next specialist. If a sentinel raises an alert, the question comes after the user has decided on it. To get that order right, the floor manager's copy of each answer tells the convener which agents asked for the floor because of it (`pendingFloorRequests`); an older floor manager doesn't send that, and the question then comes before the alert.

**Round-robin order is deliberate, not alphabetical.** Recipe & Portion runs immediately after Menu Designer (before Nutrition), since it's the one that turns a proposed menu into real one-serving amounts that Nutrition, Procurement, and Shopping List all depend on -- see the sequence diagram above.

### Known deviations from the OFP spec

- **floorGranted default on invite**: the spec's curation rule defaults a newly-invited conversant to `floorGranted: true`. The floor manager immediately reconciles this down to `false` via an explicit `revokeFloor` right after each invite, and every specialist agent's own local floor gate (`agents/base_strategy_agent.py`'s `_handle_invite`) independently defaults the same way -- deliberate defense-in-depth against double-answering, not an oversight.
- **Concurrency**: the spec's normative sequential-processing rule governs the floor manager's event *queue* (processed one at a time, in order), not fan-out to multiple recipients of one Pass-Through event. A "grant floor to everyone and broadcast one utterance" round delivers to every specialist concurrently; only the queue itself is strictly sequential.

## Prerequisites

- Python 3.11+
- Virtual environment support
- Dependencies in requirements.txt
- One LLM provider:
  - Ollama, or
  - OpenAI-compatible API via environment variables

## Setup

Windows PowerShell:

```powershell
cd implementation-examples/cafeteria-ops
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env
```

Then edit `.env` and set your model/provider variables, plus (optionally) `FDC_API_KEY`, `AMS_API_KEY`, `TAVILY_API_KEY`, and image-generation variables -- see LLM Configuration and Data Sources below.

## Start the Stack

Recommended (Windows):

```powershell
.\run_stack.bat
```

This calls `reset_and_run_stack.ps1`, clears existing listeners for the cafeteria-ops ports (8300-8308, 8310), and starts all 10 services.

## Endpoints

- Convener endpoint (raw manual pokes / floor-manager delegation target): http://127.0.0.1:8300/
- Convener health: http://127.0.0.1:8300/health

Convener holds no conversant/floor state of its own, so there is no "invited snapshot" endpoint on it -- that state lives on whichever floor manager is driving the conversation. If you're using web-floor's gateway, query `GET http://localhost:8090/api/floor/state?conversationId=<id>`.

## Example Prompts

```text
Invite your specialists.
```

```text
Invite the menu planning team.
```

```text
Design a Mediterranean-themed lunch menu for next week.
```

```text
How many calories and how much sodium is in a grilled chicken caesar wrap?
```

```text
Nutrition Specialist, what's the protein content of black bean tacos?
```

```text
Invite the supply chain team and evaluate our produce sourcing for next month.
```

```text
Shopping List Specialist, this week's menu for 450 people is Grilled Chicken Caesar Salad,
Beef and Vegetable Stir-Fry, and Lentil Soup -- how much of each ingredient do I need to buy
and what will it cost?
```

```text
Procurement Specialist, what's the current price of quinoa?
```

## LLM Configuration

The shared LLM client in `llm_utils.py` supports:

- Ollama (default auto path)
- OpenAI-compatible chat completions

Key environment variables:

- `LLM_PROVIDER` = auto | ollama | openai
- `OLLAMA_HOST`
- `OLLAMA_MODEL`
- `LLM_BASE_URL`
- `LLM_API_KEY`
- `LLM_MODEL`
- `CLASSIFIER_LLM_MODEL` / `CLASSIFIER_OLLAMA_MODEL` -- optional smaller/faster model for the convener's own routing decisions only; falls back to a regex classifier on any failure.
- `LOOKUP_LLM_MODEL` / `LOOKUP_OLLAMA_MODEL` -- optional mid ("lookup") tier for the six specialists that mostly retrieve and format data (Nutrition, Recipe & Portion, Menu Optimization, Inventory, Procurement, Shopping List) and for the per-agent scope classifier (see "Scope gate" above). Only the Menu Designer always uses the full `LLM_MODEL` / `OLLAMA_MODEL`.

Image generation (Menu Designer only) is configured separately -- `HF_API_KEY`/`HF_IMAGE_MODEL`, `IMAGE_PROVIDER`, `IMAGE_MAX_DIMENSION` -- see `.env.example`. A line with no image just shows text if left unconfigured.

## Agent Behaviour Toggles

Sensible defaults; override in `.env` for tuning or isolated testing.

- `ENFORCE_SCOPE_GATE` (default on) -- the domain scope gate described under "Scope gate" above.
- `ENFORCE_FLOOR_GATE` (default on) -- require a `grantFloor` before an agent answers a directed utterance.
- `FLOOR_HOLDER` (default **off**) -- opt into progress streaming: work that misses `FLOOR_HOLDER_DEADLINE` (seconds, default 1.5) returns a transient "checking the nutrition levels" status, and the finished answer is handed back when the gateway re-requests it (`FLOOR_HOLDER_RESUME_TIMEOUT`, default 180). Requires a matching web-floor gateway **and** browser client -- an older gateway forwards the status as if it were the answer, so turn it on across the whole stack at once.

## Data Sources

- **Recall Sentinel** -- openFDA food enforcement reports (`mcp/food_recalls_mcp.py`): ongoing Class I/II FDA food recalls from the last 90 days. It looks for recall-prone ingredients named on the floor (lettuce, jalapeños, cheese, mangoes, sprouts, ...) and alerts only when a recall is about the ingredient itself -- it's the product, or the recall reason names it -- and for a hazard the ingredient carries (Salmonella, Listeria, E. coli, Cyclospora, lead, ...). Labeling-only ("undeclared ...") and foreign-object recalls, and products where the ingredient is just a component ("salad with shrimp"), are skipped. Alerts say a recall *involves* the ingredient and ask to check the supplier's brand and lot -- recalls name brands and lots, menus don't. No key needed at low volume (`OPENFDA_API_KEY` raises the limit). Meat, poultry and processed eggs are USDA FSIS's: its recall API (https://www.fsis.usda.gov/fsis/api/recall/v/1) blocks automated clients (as do usda.gov, foodsafety.gov and recalls.gov), so open that URL in a browser, save the JSON as `data/fsis_recalls.json` (git-ignored; `FSIS_RECALLS_FILE` points elsewhere), and re-save it to refresh. The sentinel searches it for active recalls and open public health alerts from the last 90 days, and alerts that use it say when the copy was saved. For a rehearsed demo, `RECALL_FIXTURE` replays saved recalls instead of calling openFDA. It gets the floor with the same `@issueDetected` request/decision handshake as the Allergy Sentinel.

Four specialists ground their answers in real external data via MCP, matching the pattern in the `startup-strategy` project (`mcp_client.py`/`mcp/*.py`):

- **Nutrition Specialist** -- USDA FoodData Central (`mcp/usda_fdc_mcp.py`). Free key at https://fdc.nal.usda.gov/api-key-signup; falls back to the shared rate-limited `DEMO_KEY` if `FDC_API_KEY` is unset.
- **Procurement Specialist** -- USDA AMS MARS / My Market News API (`mcp/usda_ams_mcp.py`) for wholesale commodity pricing. Free registration required (no anonymous fallback -- confirmed via testing) at https://mymarketnews.ams.usda.gov/mars-api/getting-started; set `AMS_API_KEY`. For specialty/manufactured items USDA AMS has no wholesale report for (quinoa, shrimp, soy sauce), it falls back to a real web search for current retail pricing via Tavily (`mcp/web_search_mcp.py`) -- free tier, no credit card required, key at https://tavily.com. Left unset, Procurement falls back to general guidance, honestly labeled as such.
- **Recipe & Portion Specialist** -- TheMealDB (`mcp/themealdb_mcp.py`) for recipe ideas, plus USDA FoodData Central for portion/serving context. The shared test key `1` (the default) works immediately with no signup for prototype use.
- **Shopping List Specialist** -- TheMealDB (`mcp/themealdb_mcp.py`): a two-stage lookup per dish (`search_by_name` for the meal id, then `get_recipe_details` for its real ingredient list) so total quantities are summed from real per-serving ingredient data, not invented. Prefers the Recipe & Portion Specialist's already-determined amounts when available in the conversation (see "A Typical Round" above) since its own direct TheMealDB search frequently can't match an LLM-invented dish name. Cost estimates (including cost-per-plate) are LLM general knowledge, stated as such -- USDA AMS's report-level commodity data doesn't have the per-ingredient granularity to ground a grocery-style cost estimate.

The remaining three specialists (Menu Designer, Menu Optimization, Inventory) are LLM-reasoning-primary with no MCP integration -- their domains (weekly variety/theme, cost/waste tradeoffs, live inventory levels) don't have a realistic free public API to ground them in, the same situation as several of `startup-strategy`'s own specialists. Menu Designer additionally generates an illustrative AI image per proposed meal (see "A Typical Round" above).

## Client Integration

Since convener makes no outbound calls of its own, invite it into a conversation through a **floor manager** rather than pointing a client directly at it. web-floor's gateway (`implementations/web-floor` in the `floor-implementations` repo) implements a spec-compliant floor manager; point its browser client at:

```text
http://localhost:8090/
```

and invite the Cafeteria Ops Convener (`http://127.0.0.1:8300/`) into the conversation like any other agent -- the floor manager detects it as convener automatically via its manifest's `openFloorRoles.convener` flag.

Convener's own endpoint (`http://127.0.0.1:8300/`) still answers raw, non-delegated pokes directly (e.g. a plain `getManifests`), useful for manual testing without a floor manager in front of it.

## Project Files

- convener service: `convener_service/convener.py`
- shared agent base class (OFP event routing + Flask): `agents/base_strategy_agent.py`
- shared LLM client: `llm_utils.py`
- shared MCP client: `mcp_client.py`
- startup script: `run_stack.bat`
- stack reset/start logic: `reset_and_run_stack.ps1`
- specialist entrypoints: `agents/*/`
- MCP servers: `mcp/usda_fdc_mcp.py`, `mcp/usda_ams_mcp.py`, `mcp/themealdb_mcp.py`, `mcp/web_search_mcp.py`

Each specialist agent file is deliberately self-contained (hand-duplicated port constants, small extraction helpers, and prompt fragments rather than importing from a sibling agent) -- a project-wide convention, not accidental duplication. Tests under `tests/` follow the same convention: each agent's test file is self-contained rather than sharing fixtures across agents.
