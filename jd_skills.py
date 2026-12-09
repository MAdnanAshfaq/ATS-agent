"""Strict job-description skill extraction.

The keyword list decides what goes in the Skills section and what the writer
works into bullets, so every term on it must be a real skill the job asks for,
spelled exactly as the posting spells it (exact-match ATS platforms only credit
the posting's own spelling).

Two sources, one gate:
1. A curated skills vocabulary is scanned over the job content (requirements,
   responsibilities, qualifications; never the company intro, benefits or legal
   text). This is deterministic, so a skill the posting names is never missed
   because an AI call skipped it ("R", "dbt", "data governance", "star schema").
2. Terms from the AI extractor (or the Simplify extension) are kept only if they
   pass the same gate: written in the job content, in the posting's spelling,
   not the company's own name or products from its intro, not a fragment of a
   longer skill ("star" from "star and snowflake schemas"), not a vague phrase
   ("data solutions", "pipeline support", "visualization layers").
"""
from __future__ import annotations

import re
from typing import Iterable, Optional

# ── Vocabulary ───────────────────────────────────────────────────────────────
# One entry per skill: its spellings separated by "|". Matching is case-
# insensitive and whole-term; the output is always the posting's own spelling.
_VOCAB_TEXT = """
# Languages
Python|Python 3|SQL|T-SQL|TSQL|PL/SQL|Spark SQL|R|Scala|Java|JavaScript|TypeScript|Go|Golang|Rust|C++|C#|C|Ruby|PHP
Kotlin|Swift|Bash|Shell scripting|PowerShell|MATLAB|SAS|Julia|Perl|Groovy|DAX|M query|Power Query|VBA|HTML|CSS|YAML|JSON|XML|XSL|XSLT
# Data warehouses, databases, storage
Snowflake|Databricks|BigQuery|Big Query|Redshift|Amazon Redshift|Synapse|Azure Synapse|Azure Synapse Analytics|Teradata|Vertica|ClickHouse|DuckDB
PostgreSQL|Postgres|Aurora|Aurora PostgreSQL|MySQL|SQL Server|Microsoft SQL Server|MS SQL|Azure SQL|Azure SQL Database|Oracle|Oracle Database|DB2|SQLite
MongoDB|Cassandra|DynamoDB|Cosmos DB|Azure Cosmos DB|Redis|Elasticsearch|OpenSearch|Neo4j|HBase|Couchbase|Firestore|Bigtable
Delta Lake|Apache Iceberg|Iceberg|Apache Hudi|Hudi|Parquet|Avro|ORC|S3|Amazon S3|ADLS|ADLS Gen2|Azure Data Lake|Azure Data Lake Storage|GCS|Google Cloud Storage|HDFS|OneLake
Microsoft Fabric|Fabric|Fabric Data Factory|Fabric Warehouse|Fabric Lakehouse|Unity Catalog|Hive|Apache Hive|Hive Metastore|Presto|Trino|Athena|Amazon Athena|Impala
# Processing, streaming, orchestration, integration
Apache Spark|Spark|PySpark|Spark Structured Streaming|Structured Streaming|Databricks Jobs|Delta Live Tables|Auto Loader|Hadoop|MapReduce|Apache Flink|Flink|Apache Beam|Beam|Dataflow|Google Dataflow|Dataproc|EMR|Amazon EMR|Glue|AWS Glue|Kinesis|Amazon Kinesis|Lambda|AWS Lambda
Apache Kafka|Kafka|Confluent|Kafka Streams|Pub/Sub|Google Pub/Sub|Event Hubs|Azure Event Hubs|RabbitMQ|SQS|SNS|Spark Streaming
Apache Airflow|Airflow|Cloud Composer|Google Cloud Composer|Dagster|Prefect|Luigi|Oozie|Azure Data Factory|ADF|Data Factory|Step Functions|AWS Step Functions|Control-M|Autosys
dbt|dbt Cloud|dbt Core|Fivetran|Airbyte|Stitch|Matillion|Informatica|Informatica PowerCenter|Talend|SSIS|SSRS|SSAS|SSMS|Alteryx|Boomi|MuleSoft|Qlik Replicate|Debezium|Kafka Connect|Logic Apps|Azure Functions
# Cloud and DevOps
AWS|Amazon Web Services|Azure|Microsoft Azure|GCP|Google Cloud|Google Cloud Platform|Oracle Cloud|IBM Cloud
EC2|ECS|EKS|Fargate|CloudFormation|CloudWatch|IAM|VPC|Azure DevOps|Azure Boards|Azure Functions|Azure Key Vault|Key Vault|Azure Monitor|Purview|Microsoft Purview|Cloud Run|GKE|Cloud Functions
Docker|Kubernetes|K8s|Helm|Terraform|Pulumi|Ansible|Chef|Puppet|CloudFormation|Bicep|ARM templates
Git|GitHub|GitLab|Bitbucket|GitHub Actions|GitLab CI|Jenkins|CircleCI|Travis CI|ArgoCD|Argo|Azure Pipelines|Octopus Deploy
Linux|Unix|Windows Server|Datadog|Prometheus|Grafana|Splunk|New Relic|PagerDuty|Sentry|ELK|Monte Carlo|Great Expectations|Soda|OpenLineage|DataHub|Collibra|Alation|Atlan
# BI and analytics
Power BI|PowerBI|Tableau|Looker|LookML|Looker Studio|Google Looker Studio|Data Studio|Qlik|Qlik Sense|QlikView|MicroStrategy|Cognos|SSRS|Sigma|Hex|Mode|Metabase|Superset|Apache Superset|ThoughtSpot|Domo|Sisense|Excel|Microsoft Excel|Google Sheets|Power Automate|Power Apps|SharePoint
Jupyter|Jupyter Notebooks|pandas|NumPy|SciPy|Polars|Matplotlib|Seaborn|Plotly|Streamlit|scikit-learn|sklearn|TensorFlow|PyTorch|Keras|XGBoost|LightGBM|MLflow|Kubeflow|SageMaker|Amazon SageMaker|Vertex AI|Azure Machine Learning|Azure ML|Databricks ML
Hugging Face|LangChain|LlamaIndex|OpenAI|Azure OpenAI|Bedrock|Amazon Bedrock|Pinecone|Weaviate|Chroma|FAISS|pgvector|Copilot|GitHub Copilot|ChatGPT
# Apps, APIs, tools
REST|REST APIs|REST API|RESTful APIs|GraphQL|gRPC|OData|SOAP|SFTP|FTP|API integration|Postman|Swagger|OpenAPI|Node.js|React|Angular|Vue|Django|Flask|FastAPI|Spring|Spring Boot|.NET|ASP.NET
JIRA|Jira|Confluence|ServiceNow|Asana|Trello|Notion|Salesforce|HubSpot|Workday|SAP|SAP HANA|NetSuite|Dynamics 365|Epic|Cerner|Veeva|Guidewire
# Concepts and practices
data modeling|data modelling|dimensional modeling|dimensional modelling|data models|star schema|star schemas|snowflake schema|snowflake schemas|data vault|Kimball|Inmon|normalization|schema design|entity relationship|ERD|data dictionary
data warehousing|data warehouse|data warehouses|enterprise data warehouse|EDW|data lake|data lakes|data lakehouse|lakehouse|medallion architecture|data mesh|data fabric|data marts|data mart|OLAP|OLTP
orchestration|data orchestration|pipeline orchestration|workflow orchestration|containerization|automation|scripting|error handling|source-to-target mapping|data mapping|operational excellence
ETL|ELT|ETL/ELT|ETL pipelines|ELT pipelines|ETL development|data pipelines|data pipeline|data integration|data ingestion|data transformation|batch processing|stream processing|real-time processing|real-time data|streaming data|event-driven architecture|change data capture|CDC|incremental loads
data quality|data validation|data governance|data lineage|metadata management|master data management|MDM|data catalog|data cataloging|data stewardship|data privacy|data security|data observability|observability|data contracts|data profiling|data reconciliation|data migration|cloud migration|data architecture|solution architecture|solution design|technical design|pipeline design|system design|distributed systems|distributed computing|microservices|serverless
query optimization|query tuning|performance tuning|performance optimization|indexing|partitioning|stored procedures|window functions|CTEs|cost optimization|capacity planning
CI/CD|continuous integration|continuous delivery|continuous deployment|version control|code review|code reviews|pull requests|unit testing|unit tests|integration testing|automated testing|test automation|TDD|test-driven development|BDD|DevOps|DataOps|MLOps|infrastructure as code|IaC|release management|change management|incident management|on-call|root cause analysis|runbooks|monitoring|alerting|logging|SLAs|SLOs|troubleshooting|debugging|documentation|technical documentation
machine learning|deep learning|predictive modeling|predictive analytics|statistical modeling|statistics|statistical analysis|A/B testing|experimentation|hypothesis testing|regression|time series|forecasting|feature engineering|natural language processing|NLP|computer vision|generative AI|GenAI|large language models|LLMs|LLM|RAG|retrieval-augmented generation|prompt engineering|AI agents|recommendation systems|anomaly detection|optimization
business intelligence|BI|analytics|data analysis|data analytics|ad hoc analysis|exploratory data analysis|EDA|data visualization|dashboards|dashboard development|reporting|self-service analytics|self-service BI|KPIs|metrics|business metrics|semantic layer|semantic models|data storytelling|analytics engineering|data engineering|data science|data products
Agile|Scrum|Kanban|SDLC|Waterfall|project management|program management|product management|stakeholder management|stakeholder communication|requirements gathering|business requirements|user acceptance testing|UAT|cross-functional collaboration|mentoring|mentorship|technical leadership|team leadership|people management
HIPAA|HITRUST|SOC 2|SOX|PCI|PCI DSS|GDPR|CCPA|FERPA|FedRAMP|ISO 27001|NIST|regulatory compliance|compliance|risk management|audit|PHI|PII|access control|RBAC|row-level security|encryption|identity and access management
"""

def _parse_vocab(text: str) -> list[list[str]]:
    out = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        out.append([s.strip() for s in line.split("|") if s.strip()])
    return out


# The vocabulary lines are lists of independent skills; spellings of ONE skill
# are grouped here so they are counted once and the posting's form is used.
_SAME_SKILL = [
    ["SQL Server", "Microsoft SQL Server", "MS SQL"], ["T-SQL", "TSQL"], ["Golang", "Go"],
    ["BigQuery", "Big Query"], ["Redshift", "Amazon Redshift"], ["Synapse", "Azure Synapse", "Azure Synapse Analytics"],
    ["PostgreSQL", "Postgres"], ["Azure SQL", "Azure SQL Database"], ["Oracle", "Oracle Database"],
    ["Cosmos DB", "Azure Cosmos DB"], ["Iceberg", "Apache Iceberg"], ["Hudi", "Apache Hudi"], ["S3", "Amazon S3"],
    ["ADLS", "ADLS Gen2", "Azure Data Lake", "Azure Data Lake Storage"], ["GCS", "Google Cloud Storage"],
    ["Hive", "Apache Hive"], ["Athena", "Amazon Athena"], ["Spark", "Apache Spark"],
    ["Structured Streaming", "Spark Structured Streaming"], ["Flink", "Apache Flink"], ["Beam", "Apache Beam"],
    ["Dataflow", "Google Dataflow"], ["EMR", "Amazon EMR"], ["Glue", "AWS Glue"], ["Kinesis", "Amazon Kinesis"],
    ["Lambda", "AWS Lambda"], ["Kafka", "Apache Kafka"], ["Pub/Sub", "Google Pub/Sub"],
    ["Event Hubs", "Azure Event Hubs"], ["Airflow", "Apache Airflow"], ["Cloud Composer", "Google Cloud Composer"],
    ["Azure Data Factory", "ADF"], ["Step Functions", "AWS Step Functions"], ["Informatica", "Informatica PowerCenter"],
    ["AWS", "Amazon Web Services"], ["Azure", "Microsoft Azure"], ["GCP", "Google Cloud", "Google Cloud Platform"],
    ["Purview", "Microsoft Purview"], ["Key Vault", "Azure Key Vault"], ["Kubernetes", "K8s"],
    ["Power BI", "PowerBI"], ["Looker Studio", "Google Looker Studio", "Data Studio"], ["Superset", "Apache Superset"],
    ["Excel", "Microsoft Excel"], ["Jupyter", "Jupyter Notebooks"], ["scikit-learn", "sklearn"],
    ["SageMaker", "Amazon SageMaker"], ["Azure Machine Learning", "Azure ML"], ["Bedrock", "Amazon Bedrock"],
    ["Copilot", "GitHub Copilot"], ["REST APIs", "REST API", "RESTful APIs", "REST"], ["JIRA", "Jira"],
    ["data modeling", "data modelling", "data models"], ["dimensional modeling", "dimensional modelling"],
    ["star schema", "star schemas"], ["snowflake schema", "snowflake schemas"],
    ["data warehousing", "data warehouse", "data warehouses"], ["data lake", "data lakes"],
    ["data lakehouse", "lakehouse"], ["data marts", "data mart"], ["ETL pipelines", "ETL development"],
    ["data pipelines", "data pipeline"], ["code review", "code reviews"], ["unit testing", "unit tests"],
    ["automated testing", "test automation"], ["TDD", "test-driven development"], ["IaC", "infrastructure as code"],
    ["CDC", "change data capture"], ["MDM", "master data management"], ["data catalog", "data cataloging"],
    ["query optimization", "query tuning"], ["performance tuning", "performance optimization"],
    ["continuous integration", "continuous delivery", "continuous deployment"],
    ["technical documentation", "documentation"], ["predictive modeling", "predictive analytics"],
    ["statistics", "statistical analysis"], ["NLP", "natural language processing"], ["generative AI", "GenAI"],
    ["large language models", "LLMs", "LLM"], ["RAG", "retrieval-augmented generation"],
    ["business intelligence", "BI"], ["data analysis", "data analytics"], ["EDA", "exploratory data analysis"],
    ["dashboards", "dashboard development"], ["self-service analytics", "self-service BI"],
    ["semantic layer", "semantic models"], ["UAT", "user acceptance testing"], ["mentoring", "mentorship"],
    ["PCI", "PCI DSS"], ["Microsoft Fabric", "Fabric"], ["OneLake"], ["dbt", "dbt Core"],
]

VOCAB: list[str] = list(dict.fromkeys(s for line in _parse_vocab(_VOCAB_TEXT) for s in line))
_GROUP_OF: dict[str, int] = {}
for _i, _g in enumerate(_SAME_SKILL):
    for _s in _g:
        _GROUP_OF[_s.lower()] = _i
_VOCAB_LOWER = {v.lower() for v in VOCAB}

# Short or common-word terms that are a skill only in a list of skills
# ("Python, R, or other scripting languages"; "Go or Rust"), never in prose.
_AMBIGUOUS = {"r", "c", "go", "mode", "hex", "sigma", "chef", "puppet", "spring", "argo", "stitch", "soda", "beam",
              "glue", "lambda", "fabric", "hive", "epic", "audit", "regression", "optimization", "statistics",
              "analytics", "reporting", "metrics", "monitoring", "alerting", "logging", "compliance", "bi",
              "react", "notion", "linear", "excel", "orc", "avro", "debugging", "indexing", "partitioning",
              "normalization", "lakehouse", "observability", "documentation", "troubleshooting", "kanban"}
# Recognised when the AI extractor lists them, but never added by the scan: the
# field's own name ("8+ years in data engineering") or a word too broad to be a
# skill a recruiter searches for.
_SCAN_SKIP = {"data engineering", "data science", "analytics engineering", "business intelligence", "bi",
              "software engineering", "analytics", "data analytics", "data analysis", "reporting", "compliance",
              "monitoring", "optimization", "metrics", "audit", "logging", "alerting", "debugging",
              "troubleshooting", "statistics", "regression", "devops", "data products", "data security",
              "data pipeline", "data pipelines", "real-time data", "streaming data", "kpis", "on-call",
              "automation", "scripting", "operational excellence"}
_LIST_CONTEXT = re.compile(r"[,(/]|\b(?:or|and|in|with|using|like|such as|including|e\.g\.)\b", re.I)


# ── Job content: where requirements are, and where they are not ──────────────
_JOB_START = re.compile(
    r"^\s*(?:key\s+|core\s+|primary\s+|essential\s+)?(?:responsibilities|requirements|qualifications|duties|"
    r"what you(?:'ll|’ll| will)? \w+|what we(?:'re| are) looking for|who you are|you will|you have|"
    r"skills|required|preferred|nice[- ]to[- ]haves?|must[- ]haves?|about (?:the|this) (?:role|job|position)|"
    r"the role|your role|in this role|job description|experience|minimum qualifications|basic qualifications|"
    r"technical skills|tech stack|our stack|description$|the opportunity|the impact you will have|"
    r"knowledge,? skills,? and abilities)\b", re.I)
# A sentence about what the company itself builds or sells ("our teams have built
# platforms such as SchoolTool"): its product names are not the candidate's skills.
_COMPANY_SENTENCE = re.compile(
    r"\b(?:our|we)\b[^.]{0,60}\b(?:built|build|offer|sell|launched|products?|platforms? such as|solutions? (?:like|such as)|"
    r"clients|customers|portfolio)\b", re.I)
_STOP_SECTION = re.compile(
    r"^\s*(?:compensation|salary|pay (?:range|transparency)|benefits|perks|what we offer|equal (?:employment )?"
    r"opportunity|eeo\b|accommodations?|privacy|disclaimer|legal|application limit|us applicants|data privacy|"
    r"about (?:us|the company|our company)|who we are|our (?:values|mission|story)|why (?:join|work)|life at)\b", re.I)


_MARKUP = re.compile(r"^[#*\-•\s>]+|[*_]{2,}")
_DEGREE_LINE = re.compile(r"\b(?:bachelor'?s?|master'?s?|ph\.?d|degree|b\.?s\.?|m\.?s\.?|b\.?a\.?|mba)\b.{0,40}"
                          r"\b(?:in|of)\b", re.I)
_BOILER_SENTENCE = re.compile(
    r"equal (?:employment )?opportunity|discriminat|reasonable accommodation|salary|base pay|compensation|"
    r"401\(?k\)?|benefits|pay transparency|protected veteran|background check|e-verify|privacy notice|"
    r"arbitration|sponsorship|visa", re.I)


def _lines(jd_text: str) -> list[str]:
    """Posting lines without markdown. A posting scraped as one long line is cut
    into sentences, so a salary sentence does not take the whole posting with it."""
    raw = [l for l in (jd_text or "").splitlines() if l.strip()]
    raw = [s for l in raw for s in re.split(r"(?<=[.!?])\s+(?=[A-Z])", l)]
    return [_MARKUP.sub("", l).strip() for l in raw if _MARKUP.sub("", l).strip()]


def job_content(jd_text: str, company: str = "") -> str:
    """The requirement and responsibility text of a posting. The company intro
    before the first job heading, benefits / legal sections, and degree lines are
    dropped: tools a company merely uses ("we trade crypto", "our product
    ClearTrack") are not skills asked of the candidate. Without any job heading
    the whole posting (minus boilerplate) is used."""
    lines = _lines(jd_text)
    has_heading = any(len(l) <= 80 and _JOB_START.search(l) for l in lines)
    out, on = [], not has_heading
    for line in lines:
        short = len(line) <= 80
        if short and _STOP_SECTION.search(line):
            on = False
            continue
        if short and _JOB_START.search(line):
            on = True
        if not on or _BOILER_SENTENCE.search(line) or _DEGREE_LINE.search(line):
            continue
        # Drop only the company's own sentences inside a line, keep the rest of it.
        kept = [s for s in re.split(r"(?<=[.!?])\s+", line) if not _COMPANY_SENTENCE.search(s)]
        if kept:
            out.append(" ".join(kept))
    text = "\n".join(out) if out else "\n".join(l for l in lines if not _BOILER_SENTENCE.search(l))
    name = (company or "").strip()
    if len(name) > 2 and not name.lower().startswith("http"):
        text = re.sub(re.escape(name), " ", text, flags=re.I)
    return text


# ── Matching ─────────────────────────────────────────────────────────────────
def _term_pattern(term: str) -> re.Pattern:
    parts = []
    for ch in term.lower():
        if ch.isspace():
            parts.append(r"[\s\-]+")
        elif ch == "-":
            parts.append(r"[\s\-]?")
        elif ch == "/":
            parts.append(r"\s*/\s*")
        else:
            parts.append(re.escape(ch))
    body = "".join(parts)
    # Plural of a practice ("data pipeline(s)"); never for product names ("Workday"
    # is not "workdays"), acronyms or symbols.
    if term.islower() and re.search(r"[a-z]$", term) and len(term) > 3 and not term.endswith("s"):
        body += r"s?"
    # Whole term only; a slash may join two skills ("Agile/Product", "ETL/ELT": the
    # longer slashed skills are matched first, so "CI" never comes out of "CI/CD").
    return re.compile(r"(?<![\w+#.-])" + body + r"(?![\w+#]|\.\w)", re.I)


_PATTERNS: dict[str, re.Pattern] = {}


def _pat(term: str) -> re.Pattern:
    p = _PATTERNS.get(term)
    if p is None:
        p = _PATTERNS[term] = _term_pattern(term)
    return p


def _spans(term: str, text: str) -> list[tuple[int, int]]:
    return [(m.start(), m.end()) for m in _pat(term).finditer(text)]


def _in_list(text: str, start: int, end: int) -> bool:
    """An ambiguous word used as a skill: next to a separator or list word."""
    before, after = text[max(0, start - 18):start], text[end:end + 18]
    return bool(_LIST_CONTEXT.search(before[-6:]) or _LIST_CONTEXT.search(after[:6]))


def _expand_shared_head(text: str) -> str:
    """'star and snowflake schemas' -> also 'star schemas and snowflake schemas',
    so both skills are found ('unit and integration tests', 'AWS and Azure DevOps'
    are left alone unless the expansion is itself a vocabulary skill)."""
    def rep(m: re.Match) -> str:
        a, conj, b, head = m.group(1), m.group(2), m.group(3), m.group(4)
        first = f"{a} {head}"
        if first.lower() in _VOCAB_LOWER or re.sub(r"s$", "", first.lower()) in _VOCAB_LOWER:
            return f"{first} {conj} {b} {head} ({m.group(0)})"
        return m.group(0)
    return re.sub(r"\b([A-Za-z]+)\s+(and|or)\s+([A-Za-z]+)\s+([a-z]+s)\b", rep, text)


def _split_shared_head(term: str) -> list[str]:
    """'star and snowflake schemas' -> ['star schemas', 'snowflake schemas'] when
    the first half is a vocabulary skill; otherwise [] (the term stays whole)."""
    m = re.fullmatch(r"\s*([A-Za-z]+)\s+(?:and|or|&|/)\s+([A-Za-z]+)\s+([a-z]+s)\s*", term or "")
    if not m:
        return []
    first = f"{m.group(1)} {m.group(3)}"
    if first.lower() in _VOCAB_LOWER or re.sub(r"s$", "", first.lower()) in _VOCAB_LOWER:
        return [first, f"{m.group(2)} {m.group(3)}"]
    return []


def scan(jd_text: str, company: str = "") -> list[str]:
    """Every vocabulary skill the job content names, in the posting's spelling,
    most-mentioned first. Longer skills win over the words inside them
    ('Azure Data Factory' is not also 'Data Factory'; 'snowflake schemas' is not
    the Snowflake warehouse) unless the short form also appears on its own."""
    content = _expand_shared_head(job_content(jd_text, company))
    taken: list[tuple[int, int]] = []
    found: dict[int | str, tuple[str, int, int]] = {}   # group -> (spelling, count, first position)
    for term in sorted(VOCAB, key=len, reverse=True):
        if term.lower() in _SCAN_SKIP:
            # Still consumes its text, so "data pipelines" is not read as other skills.
            taken.extend(_spans(term, content))
            continue
        hits = []
        for s, e in _spans(term, content):
            if any(s >= a and e <= b for a, b in taken):
                continue   # inside a longer skill already found
            if term.lower() in _AMBIGUOUS and not _in_list(content, s, e):
                continue
            if len(term) <= 2 and content[s:e] != term and term.lower() not in ("go",):
                continue   # "r", "c" only as the capital letter itself
            hits.append((s, e))
        if not hits:
            continue
        taken.extend(hits)
        key = _GROUP_OF.get(term.lower(), term.lower())
        spelled = content[hits[0][0]:hits[0][1]].strip()
        prev = found.get(key)
        if prev is None:
            found[key] = (spelled, len(hits), hits[0][0])
        else:
            # Several spellings of one skill: keep the one the posting uses most.
            best = spelled if len(hits) > prev[1] else prev[0]
            found[key] = (best, prev[1] + len(hits), min(prev[2], hits[0][0]))
    ordered = sorted(found.values(), key=lambda v: (-v[1], v[2]))
    return [v[0] for v in ordered]


# ── Validating terms from the AI extractor or Simplify ───────────────────────
_VAGUE_HEAD = re.compile(
    r"\b(?:support|solutions?|assessments?|layers?|initiatives?|efforts?|needs|objectives?|activities|tasks?|"
    r"insights?|outcomes?|opportunit(?:y|ies)|capabilities|excellence|environment|landscape|ecosystem|space|"
    r"scripts?|work|items?|deliverables?|movement|tools?|technologies|platforms?|systems?|projects?|programs?|"
    r"teams?|initiatives|standards|patterns|processes|functions?|areas?|domains?|methods?|approaches?|skills?|"
    r"abilit(?:y|ies)|knowledge|experience|understanding|background|mindset|culture)$", re.I)
_SOFT = re.compile(
    r"^(?:communication|teamwork|curiosity|ownership|attention to detail|problem[- ]solving|critical thinking|"
    r"self[- ]starter|work ethic|adaptability|creativity|leadership|collaboration|initiative|integrity|passion|"
    r"strategic thinking|time management|organization|organizational skills|interpersonal skills|"
    r"written communication|verbal communication|presentation skills|technical|non-technical|business|"
    r"data|analytics|engineering|development|processing|integration|design|testing|reporting|"
    r"[a-z]+ing)$", re.I)
_MAX_WORDS = 4


def _compact(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (s or "").lower())


def _company_tokens(company: str) -> set[str]:
    """The company's name and site words ("OneSix" from onesixsolutions.com)."""
    c = (company or "").lower()
    c = re.sub(r"^https?://", "", c)
    c = re.sub(r"^www\.", "", c)
    c = re.sub(r"\.(?:com|io|ai|co|org|net|us)(?:/.*)?$", "", c)
    toks = {t for t in re.split(r"[^a-z0-9]+", c) if len(t) >= 3}
    toks -= {"inc", "llc", "ltd", "corp", "corporation", "company", "group", "the", "and", "solutions",
             "technologies", "technology", "labs", "systems", "services", "holdings", "global", "partners"}
    whole = _compact(c)
    return toks | ({whole} if len(whole) >= 4 else set())


def _is_company_term(term: str, company: str) -> bool:
    t = _compact(term)
    if not t:
        return False
    for tok in _company_tokens(company):
        if t == tok or (len(t) >= 4 and t in tok):
            return True
    return False


def _standalone(term: str, content: str) -> bool:
    """The posting names this term on its own somewhere, not only inside a longer skill."""
    low = term.lower()
    longer = [sp for v in VOCAB if len(v) > len(term) and low in v.lower() for sp in _spans(v, content)]
    return any(not any(a <= s and e <= b for a, b in longer) for s, e in _spans(term, content))


def vet(term: str, jd_text: str, company: str = "", content: Optional[str] = None) -> Optional[str]:
    """The term in the posting's spelling if it is a real skill the job asks for,
    else None."""
    t = re.sub(r"\s+", " ", str(term or "")).strip(" .,;:-*\"'`")
    if not t or len(t) > 60 or len(t.split()) > _MAX_WORDS:
        return None
    content = content if content is not None else job_content(jd_text, company)
    if _is_company_term(t, company):
        return None
    low = t.lower()
    known = low in _VOCAB_LOWER
    spans = _spans(t, content)
    if not spans and "(" in t:
        # "Google Cloud (GCP)": either name, as the posting writes it.
        outer, inner = t.split("(", 1)[0].strip(), t.split("(", 1)[1].rstrip(")").strip()
        valid = [v for v in (vet(p, jd_text, company, content) for p in (outer, inner) if p) if v]
        # Prefer the name the posting writes on its own ("GCP"), not one that only
        # occurs inside a longer skill ("Google Cloud" in "Google Cloud Composer").
        valid.sort(key=lambda v: not _standalone(v, content))
        return valid[0] if valid else None
    if not spans:
        # Not written in the job content: an alias of a skill that is (posting
        # says "Azure", the extractor wrote "Microsoft Azure") is kept in the
        # posting's form; anything else is dropped.
        g = _GROUP_OF.get(low)
        if g is not None:
            for alias in _SAME_SKILL[g]:
                sp = _spans(alias, content)
                if sp:
                    return content[sp[0][0]:sp[0][1]].strip()
        return None
    spelled = content[spans[0][0]:spans[0][1]].strip()
    if known:
        if low in _AMBIGUOUS and not any(_in_list(content, s, e) for s, e in spans):
            return None
        return spelled
    # Not in the vocabulary: stricter.
    if _SOFT.match(t) or _VAGUE_HEAD.search(t):
        return None
    words = t.split()
    if len(words) == 1 and t.islower() and len(t) < 4:
        return None
    # A fragment of a longer skill written around it ("star" in "star and snowflake
    # schemas", "schemas") is not a skill on its own.
    expanded = _expand_shared_head(content)
    longer = [v for v in VOCAB if len(v) > len(t) and low in v.lower() and _spans(v, expanded)]
    if longer and all(any(a <= s and e <= b for a, b in
                          [sp for v in longer for sp in _spans(v, content)]) for s, e in spans):
        return None
    if len(words) == 1 and not re.search(r"[A-Z0-9+#./]", t[1:] if len(t) > 1 else t) and t.islower():
        return None   # a plain lowercase word outside the vocabulary ("technical", "governance")
    return spelled


def finalize(keywords: Iterable[str], jd_text: str, company: str = "", add_scanned: bool = True) -> list[str]:
    """The job's skill list: the given terms that pass the gate (in the posting's
    spelling) plus every vocabulary skill the job content names."""
    content = _expand_shared_head(job_content(jd_text, company))
    out, seen_groups, seen = [], set(), set()

    def add(term: str) -> None:
        low = term.lower()
        key = _GROUP_OF.get(low, low)
        if low in seen or key in seen_groups:
            return
        seen.add(low)
        seen_groups.add(key)
        out.append(term)

    for k in keywords or []:
        # "star and snowflake schemas" names two skills; as one keyword no resume
        # could ever match it, so it becomes each skill on its own.
        parts = _split_shared_head(str(k))
        for part in parts or [k]:
            v = vet(part, jd_text, company, content)
            if v:
                add(v)
    if add_scanned:
        for k in scan(jd_text, company):
            if not _is_company_term(k, company):
                add(k)
    # A term contained in a longer listed term that covers every mention of it
    # ("Spark" when the posting only ever says "Spark Structured Streaming").
    final = []
    for k in out:
        ks = _spans(k, content)
        longer = [o for o in out if o != k and len(o) > len(k) and _pat(k).search(o)]
        if longer and ks and all(any(a <= s and e <= b for a, b in [sp for o in longer for sp in _spans(o, content)])
                                 for s, e in ks):
            continue
        final.append(k)
    return final
