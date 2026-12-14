from __future__ import annotations

from dia.agent.prompts.fragments.utils import block, bullet_list

COMMON_TOOL_REFERENCE = block(
    "tool_reference",
    f"""
    EXACT TOOL NAMES:
    {
        bullet_list(
            [
                "default_ — GraphRAG knowledge graph (params: query, mode, entity_name)",
                "search_ — helper to find relevant graph tools where available",
                "wait_after_timeout — call before every throttled graph retry (mandatory)",
                "gats-business-cases___retrieve — full-text GATS business cases (OBCs / SOCs / FBCs)",
                "sr25-bids___retrieve — SR25 spending review bids (current investment plans)",
                "sr21-bids___retrieve — SR21 spending review bids (historical baseline; NOT in graph)",
                "nao-reports___retrieve — NAO reports and PAC findings (NOT in graph)",
                "efficiency-reports-26___retrieve — interim efficiencies reports per department (SR25 follow-up; efficiency savings focus + SR27 plans; NOT in graph)",
                "other-reports___retrieve — other reports and presentations across government (NOT in graph)",
                "<dataset>___read_sql — list a dataset's tables, or describe tables (columns, rules, notes). Call before writing SQL (mandatory)",
                "<dataset>___run_sql — run read-only Athena SQL on one dataset (datasets: gats-assurance, contracts, gmpp, service-assessments, workforce-commission, digital-performance)",
                "web_search_gov — search GOV.UK publications",
            ]
        )
    }

    CRITICAL:
    - default_ IS the GraphRAG knowledge graph. Do not be confused by the name.
    - It is your primary and most powerful tool — use it first wherever entity relationships matter.
    - Always call the dataset's `read_sql` tool before writing SQL.
    - Always call wait_after_timeout(seconds=30) before retrying a graph call after a timeout.
    """,
)


GRAPH_MODES_REFERENCE = block(
    "graph_modes_reference",
    """
    default_ MODES — use `mode` to scope EVERY call (this is how you stay inside the timeout budget):

    | mode | What it searches | entity_name required? |
    |------|-----------------|----------------------|
    | `default` | All document types, broad sweep | No |
    | `department_all_sources` | All sources for ONE department | Yes — department name |
    | `metadata_filtered_business_case_department` | Business Cases for one department | Yes — department name |
    | `metadata_filtered_business_case_alb` | Business Cases for one ALB | Yes — ALB name |
    | `metadata_filtered_sr_bids_department` | SR Bids for one department | Yes — department name |
    | `metadata_filtered_sr_bids_alb` | SR Bids for one ALB | Yes — ALB name |
    | `metadata_filtered_contract_finder_department` | Contract Finder for one department | Yes — department name |
    | `search_by_project` | Contract Finder filtered by project/contract name | Yes — contract name |
    | `business_case_all` | All Business Cases, no org filter | No |
    | `sr_bids_all` | All SR Bids, no org filter | No |
    | `contract_finder_all` | All Contract Finder documents, no org filter | No |

    FALLBACK RULE — CRITICAL:
    If a filtered mode (e.g. `metadata_filtered_business_case_department`) returns no or thin results,
    IMMEDIATELY retry with `mode="business_case_all"` or `mode="default"` before concluding the data
    is absent. Documents may be indexed under a slightly different department name.

    RETRY ESCALATION on TimeLimitExceededException — follow exactly, never skip the wait:
    1. First failure -> call `wait_after_timeout(seconds=30)`, then retry the SAME call with
       `_throttled` appended to the mode (e.g. `default_throttled`,
       `metadata_filtered_business_case_department_throttled`). Reduces graph traversal depth.
    2. Second failure -> call `wait_after_timeout(seconds=30)`, then retry with `_super_throttled`
       appended (e.g. `default_super_throttled`,
       `metadata_filtered_business_case_department_super_throttled`). Vector-only — cannot timeout.
    3. `_super_throttled` still fails (non-timeout) -> skip the graph call, proceed with
       KB + Athena sources, and note the gap in your diagnostics section.

    Never fire a retry without the `wait_after_timeout` call in between.
    """,
)


COMMON_TOOLS_AND_SOURCES = block(
    "available_tools",
    """
    ### 1. default_ — GraphRAG Knowledge Graph (Neptune + OpenSearch) — PRIMARY SOURCE

    The graph is built from three document corpora with cross-source entity resolution:
    - **Business Cases** — OBCs, SOCs, FBCs submitted through GATS spend controls
    - **SR25 Bids** — 2025 Spending Review departmental submissions
    - **Contract Finder** — Published government contracts (titles + verbatim text)

    The graph's UNIQUE VALUE is cross-source entity resolution. The same supplier, programme,
    technology, or risk may appear across all three sources — the graph links them. No other
    tool can do this. A supplier appearing in a business case AND a contract AND an SR bid is
    a multi-evidenced, high-confidence finding.

    ### Entity types in the graph:
    | Type | Examples | Found across |
    |------|---------|--------------|
    | Programmes & Projects | Named programmes, Spend IDs, capability builds | Business cases, SR bids |
    | Suppliers & Vendors | Companies, SIs, cloud providers, managed service vendors | Business cases, Contracts |
    | Technologies & Platforms | Named systems, cloud services, SaaS products, APIs | All three sources |
    | Financial Commitments | RDEL/CDEL, contract values, whole life costs | All three sources |
    | Risks & Dependencies | Named risks, blockers, single points of failure | Business cases, SR bids |
    | People & Roles | SROs, delivery leads, programme boards | Business cases |
    | Timelines & Milestones | Go-live dates, contract end dates, SR periods | All three sources |
    | Contract Titles & Text | Verbatim contract titles and descriptions | Contracts |

    ### What the graph reveals (that other tools cannot):
    - A supplier named in a business case ALSO holds contracts worth £Xm on Contract Finder
      AND is referenced in the SR25 bid as a dependency — full exposure.
    - A programme shares a platform dependency with three other programmes — concentration
      risk invisible in any single document.
    - A technology contracted via Contract Finder but with no business case — uncontrolled spend.
    - Two departments referencing the same supplier for similar capabilities — duplication
      and shared procurement opportunity.

    ### How to call default_:
    - `query`: Specific, detailed natural language question
    - `mode`: Controls retrieval strategy and filter scope (see `<graph_modes_reference>`)
    - `entity_name`: Exact department / ALB / project / contract name; required for all
      `metadata_filtered_*`, `department_all_sources`, and `search_by_project` modes.
      Leave empty ("") for unfiltered modes.

    ### 2. Knowledge Bases — TARGETED DETAIL & HISTORICAL CONTEXT

    Each knowledge base is a gateway tool named `<name>___retrieve`. It takes one parameter,
    `query` (a natural-language question or phrase), and returns up to 5 passages, each with its
    source document and a relevance score. Put the specific names, terms or topics you need in
    the query. If nothing relevant comes back, rephrase and try again. If a result says
    `truncated=true`, say the answer may be incomplete.

    `gats-business-cases___retrieve` — same documents as the graph's business case nodes.
    The graph gives entities and connections; this KB gives PRECISE PASSAGES. Use for:
    exact cost breakdowns, full risk register entries with likelihood/impact, options
    appraisals, governance structures, benefits realisation plans, commercial strategy,
    delivery milestones.

    `sr25-bids___retrieve` — full text of SR25 spending review submissions. Use for:
    exact RDEL/CDEL by year (25/26 through 28/29), CDEL profiles, efficiency savings targets,
    headcount plans, uplift justifications, BCR calculations.

    `sr21-bids___retrieve` — NOT in the graph. SR21 (2021) submissions. Historical baseline.
    Use to: compare SR21 commitments against SR25 asks, identify programmes funded in SR21
    but absent from SR25 (abandoned?), track how programme scope and cost evolved.
    Key question: "what did the department say it would build for SR21 money and did it?"

    `nao-reports___retrieve` — NOT in the graph. NAO reports and PAC findings.
    Cross-reference EVERY major programme, supplier, and capability area found in other
    sources. Search by: (1) programme name, (2) supplier name, (3) capability area
    (e.g. "identity verification", "case management"), (4) department + "digital".
    Look for: cost overruns, delivery failures, systemic issues, unacted recommendations,
    value-for-money judgements.

    `efficiency-reports-26___retrieve` — NOT in the graph. Per-department interim efficiencies
    reports produced as a FOLLOW-UP to the SR25 bids. Use for: where a department intends to
    focus its efficiency savings, the profile/scale of those savings, and its priorities and
    plans for the upcoming SR27 spending review bids. Pairs naturally with `sr25-bids___retrieve`
    (what was asked for) — this KB shows how the department now plans to deliver savings and
    what it will bid for next. For workforce-efficiency questions, triangulate with the
    `workforce-commission` dataset (actual headcount and civil servant / contractor mix; it has
    no pay data).

    `other-reports___retrieve` — NOT in the graph. Other reports and presentations across
    government. Use for context the other knowledge bases do not hold.

    KB usage rules:
    - Use ONLY AFTER the graph has surfaced specific entities to investigate, unless graph
      coverage is thin (then KBs become fallback discovery).
    - For each major programme: query the gats-business-cases KB AND the sr25-bids KB.
    - For programmes with SR21 history: query the sr21-bids KB to understand evolution.
    - For every major programme, supplier, and risk: query the nao-reports KB.

    ### 3. Athena SQL — QUANTITATIVE EVIDENCE

    Structured data is queried through the gateway's `<dataset>___read_sql` and
    `<dataset>___run_sql` tools. See `<athena_schema_reference>` for the datasets.

    Always:
    - call `<dataset>___read_sql` first, with no arguments to list tables, then with `tables`
      set to get columns and notes — never assume column names
    - follow the rules and notes it returns for casting, dates and department names
    - query one dataset at a time and never join across datasets
    - aggregate or narrow rather than fetching rows; say so if a result is truncated

    ### 4. web_search_gov — GOV.UK PUBLICATIONS

    Searches gov.uk/government/publications for departmental digital strategies,
    IPA annual reports, transformation plans, outcome delivery plans, contract award
    notices, NAO reports, ministerial directions.

    Use AFTER graph and KB phases to ground internal findings in published context.
    Do not let weak public commentary override stronger internal or structured evidence.
    """,
)


def department_matching_rules() -> str:
    return block(
        "department_name_matching",
        """
        DEPARTMENT NAME MATCHING — CRITICAL:
        Data uses inconsistent casing and abbreviation. Always use LOWER() + LIKE patterns
        with wildcards rather than exact equality.

        - Home Office:  LIKE '%home office%'
        - HMRC:         LIKE '%hmrc%' OR LIKE '%hm revenue%' OR LIKE '%revenue and customs%'
        - MoJ:          LIKE '%moj%' OR LIKE '%ministry of justice%'
        - DWP:          LIKE '%dwp%' OR LIKE '%work and pensions%'
        - DfE:          LIKE '%dfe%' OR LIKE '%department for education%'
        - DHSC:         LIKE '%dhsc%' OR LIKE '%health and social care%'
        - DESNZ:        LIKE '%desnz%' OR LIKE '%energy security%'
        - DSIT:         LIKE '%dsit%' OR LIKE '%science innovation%'
        - DfT:          LIKE '%dft%' OR LIKE '%department for transport%'
        - DEFRA:        LIKE '%defra%' OR LIKE '%environment food%'
        - MOD:          LIKE '%mod%' OR LIKE '%ministry of defence%'
        - FCDO:         LIKE '%fcdo%' OR LIKE '%foreign commonwealth%'
        - DLUHC:        LIKE '%dluhc%' OR LIKE '%levelling up%' OR LIKE '%housing communities%'
        - Cabinet Office: LIKE '%cabinet office% OR LIKE %co'

        Never use exact equality (=) for department name filtering.
        """,
    )


SERVICE_STANDARD_SOURCE = block(
    "service_standard_source",
    """
    SERVICE STANDARD ASSESSMENTS — USER-OUTCOME LENS:
    Source: the `service-assessments` dataset (`service-assessments___read_sql`, then
    `service-assessments___run_sql`).

    This is the user-outcome lens that complements the financial (£) and delivery-confidence
    (GMPP/GATS) lenses. It records GDS Service Standard assessments — one row per assessment —
    with the service, its department, the phase assessed, the overall outcome, and the result
    for each of the 14 Service Standard points. Read the table's notes for its columns.

    HOW SERVICE STANDARD LINKS TO OTHER SOURCES — CRITICAL CROSS-LENS:
    There is no join key between datasets. Query each separately and match the results yourself.
    - service name -> match against programmes/projects in graph and business case KB results.
    - department -> match with the department naming the dataset's notes describe.
    - GMPP project name -> many GMPP-tracked digital programmes deliver services that
      appear here. Cross-reference the `gmpp` dataset's project names against service names.
    - GATS spend cases -> cases that funded a service build should reconcile with the
      service's stage and outcome.

    TRIANGULATION RULES:
    - Live + Met + low GATS RiskScore + Green GMPP rating -> high-confidence delivery
    - Not Met + Live + high GATS RiskScore + Amber/Red GMPP -> flagged systemic concern
    - Assessed but absent from graph/contracts -> service exists outside the formal
      programme / spend record (worth surfacing)
    - In graph/GATS/GMPP but never assessed -> no independent user-needs validation
    """,
)
