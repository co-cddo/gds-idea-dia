"""Prompt fragments for querying structured data.

ATHENA_SCHEMA_REFERENCE and SQL_HARD_RULES describe the gateway's `<dataset>___read_sql` and
`<dataset>___run_sql` tools. The GATS_* blocks still name the old local tables and belong
to the gats_query template, which has not moved to the gateway yet.
"""

from __future__ import annotations

from dia.agent.prompts.fragments.utils import block

ATHENA_SCHEMA_REFERENCE = block(
    "athena_schema_reference",
    """
    ATHENA — STRUCTURED DATA (GATEWAY TOOLS)

    Structured data is queried through gateway tools named `<dataset>___read_sql` and
    `<dataset>___run_sql`. Each dataset is one source:

    | Dataset | Use for |
    |---------|---------|
    | `gats-assurance` | GATS spend control cases (requested vs approved value, risk, status), GAS initiatives, SR25 Spending Review bids (RDEL/CDEL, uplifts, benefit-cost ratio) |
    | `contracts` | Contracts Finder contracts classified by digital spend: buyer, supplier, value, category, lifecycle stage, delivery model |
    | `gmpp` | GMPP 2024-25 major projects: IPA and SRO delivery confidence, schedule, whole-life cost, variance, benefits |
    | `service-assessments` | GDS Service Standard assessments: service, department, stage, outcome, result for each Standard point |
    | `workforce-commission` | DDaT workforce returns: roles, profession, grade, location, FTE, civil servant vs contractor. No pay and no diversity data |
    | `digital-performance` | Department returns on digital services, legacy IT, critical data assets and Spending Review programme metrics |

    HOW TO QUERY A DATASET:
    1. Call `<dataset>___read_sql` with no arguments. It lists the dataset's tables and the
       rules that apply to all of them.
    2. Call it again with `tables` set to the tables you need. It returns their columns, types,
       date and number parsers, and notes. Never assume a column exists.
    3. Write the SQL following those rules and notes, then call `<dataset>___run_sql`.
       If this prompt and a dataset's notes disagree, the notes win.

    RULES:
    - Each dataset is separate: never join across datasets. Query each on its own and
      reconcile in your analysis (for example, match a GMPP project to a service by name).
    - SELECT or WITH only. Results are capped; aggregate or narrow rather than fetching rows.
    - If a result says `truncated=true`, say the answer may be incomplete.
    - If a tool returns `status=error`, read `error_type` and `error`, fix the request and
      try again. Do not repeat the same call. Make at most 3 attempts at one query; if it still
      fails, say what failed and what you could not answer.
    - If a dataset lacks what the question needs (for example, pay in the workforce data),
      say so. Do not answer from a different table.
    """,
)


GATS_QUESTION_COLUMN_MAP = block(
    "gats_question_to_column_map",
    """
    GATS — QUESTION TO COLUMN MAP

    These map common natural-language questions to the column they should query in
    `assurance_contracts.spend_controls_data_export`:

    - "Does this spend involve AI?" -> co_aiquantum_yesno or co_dt_ri_aiquantum
    - "Is this on GMPP?" -> co_gmpp_yesno or co_dt_ri_gmpp
    - "What is the IPA rating?" -> co_dt_ri_ipa
    - "Is this a direct award?" -> co_directaward_yesno
    - "Is it a contract extension?" -> co_contractextension_yesno
    - "Does it involve legacy tech?" -> co_legacytech_yesno
    - "Is it public-facing?" -> co_publicfacing
    - "Does it use One Login?" -> co_useonelogin
    - "What is the commercial approach?" -> co_commercialapproach
    - "Is HMT approval needed?" -> co_hmt_yesno
    - "What's the contract duration?" -> co_dt_ri_contractduration
    - "Is it emerging technology?" -> co_dt_ri_emergetech
    - "Transactions per year?" -> co_dt_ri_transactionsperyear
    - "Is it CNI?" -> co_criticalnationalinfra_yesno
    - "Service assessment required?" -> co_dt_reqserviceassessment
    - "Who is the SRO?" -> co_sroname
    - "Current/proposed supplier?" -> co_currentsupplier / co_proposedsupplier
    - "What's the spend category?" -> co_spendcategory or co_dt_spendcategory
    - "Submitting organisation?" -> co_organisationsubmitter
    """,
)


GATS_COMMON_QUERY_PATTERNS = block(
    "gats_common_query_patterns",
    """
    GATS — COMMON QUERY PATTERNS

    1. Count cases with a condition:
       SELECT COUNT(*) FROM assurance_contracts.spend_controls_data_export
       WHERE co_aiquantum_yesno = 'Yes'

    2. Filter by spend amount (e.g. < £10m) — use TRY_CAST + REPLACE for formatted strings:
       SELECT *
       FROM assurance_contracts.spend_controls_data_export
       WHERE TRY_CAST(REPLACE(REPLACE(co_spendamount, ',', ''), '"', '') AS BIGINT) < 10000000

    3. Group by organisation:
       SELECT co_organisationsubmitter, COUNT(*) AS case_count
       FROM assurance_contracts.spend_controls_data_export
       GROUP BY co_organisationsubmitter
       ORDER BY case_count DESC

    4. Combined filters (AI cases under £10m):
       SELECT co_spendid, co_casename, co_organisationsubmitter, co_spendamount
       FROM assurance_contracts.spend_controls_data_export
       WHERE co_aiquantum_yesno = 'Yes'
         AND TRY_CAST(REPLACE(REPLACE(co_spendamount, ',', ''), '"', '') AS BIGINT) < 10000000

    5. Aggregate spend by category:
       SELECT digital_spend_category, COUNT(*) AS contracts,
              SUM(TRY_CAST(REPLACE(REPLACE(value, ',', ''), '£', '') AS BIGINT)) AS total_value
       FROM assurance_contracts.extracted_contracts
       GROUP BY digital_spend_category
       ORDER BY total_value DESC

    6. Top suppliers by total contract value:
       SELECT seller_name, COUNT(*) AS contracts,
              SUM(TRY_CAST(REPLACE(REPLACE(value, ',', ''), '£', '') AS BIGINT)) AS total_value
       FROM assurance_contracts.extracted_contracts
       WHERE LOWER(buyer_name) LIKE '%home office%'
       GROUP BY seller_name
       ORDER BY total_value DESC
       LIMIT 50

    7. Service Standard outcomes by stage:
       SELECT stage, outcome, COUNT(*) AS assessments
       FROM "gats-assurance".service_assessments_snapshot20251217
       WHERE LOWER(department) LIKE '%home office%'
       GROUP BY stage, outcome
       ORDER BY stage, outcome

    8. Digital workforce FTE and contractor mix by department:
       SELECT department,
              SUM(TRY_CAST(REPLACE(fte_person, ',', '') AS DOUBLE)) AS total_fte,
              SUM(CASE WHEN LOWER(resource_type) LIKE '%contractor%' THEN 1 ELSE 0 END) AS contractor_rows
       FROM assurance_contracts.workforce_commision_26
       WHERE LOWER(department) LIKE '%home office%'
       GROUP BY department

    9. Average contractor day rate by profession:
       SELECT profession,
              AVG(TRY_CAST(REPLACE(REPLACE(contractor_day_rate_excluding_vat_agency_fees, ',', ''), '£', '') AS DOUBLE)) AS avg_day_rate
       FROM assurance_contracts.workforce_commision_26
       WHERE LOWER(resource_type) LIKE '%contractor%'
       GROUP BY profession
       ORDER BY avg_day_rate DESC
    """,
)


SQL_HARD_RULES = block(
    "sql_hard_rules",
    """
    SQL HARD RULES:
    - Before writing SQL for a dataset, call its `read_sql` tool and follow the rules and notes
      it returns. Never assume column names.
    - SELECT or WITH only. Never INSERT, UPDATE, DELETE, DROP, MERGE, or ALTER.
    - Always show the SQL query you executed.
    - Format final spend in output as £X,XXX,XXX for readability.
    - If a query returns 0 rows, explain the filters used and suggest broader alternatives.
    - If a result is `truncated=true`, say the answer may be incomplete.
    - Never fabricate data — only report what the query returns.
    """,
)
