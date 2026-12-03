import os, json, tempfile, subprocess
from pathlib import Path
from fastapi import Depends, FastAPI, UploadFile, File, Form, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from typing import Any, List, Literal, Optional
from google import genai
from google.genai import types
import pdfplumber
from docx import Document as DocxDocument

from auth import ALLOWED_ORIGINS, CurrentUser, get_current_user

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
if not GEMINI_API_KEY:
    raise ValueError("Environment variable 'GEMINI_API_KEY' is not set")

client_genai = genai.Client(api_key=GEMINI_API_KEY)

app = FastAPI()
# CORS is restricted to the approved frontend origins (see auth.py).
app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type"],
)

class FeedbackRequest(BaseModel):
    results: dict
    feedback_type: str
    learner_name: str = "the learner"

# ── Structured Output Schemas ─────────────────────────────────────────────────
# These constrain Gemini responses via response_schema so we never have to
# string-parse or guess at output shape. The SDK validates against these.

class KSBGradingSchema(BaseModel):
    """Schema for a single KSB grading response from Gemini."""
    grade: Literal["MERIT", "PASS", "REFERRAL"]
    confidence: Literal["HIGH", "MEDIUM", "LOW"]
    pass_criteria_met: bool
    merit_criteria_met: bool
    evidence: List[str]
    strengths: List[str]
    improvements: List[str]
    rationale: str


class ReferencingSchema(BaseModel):
    """Schema for the Harvard referencing check response from Gemini."""
    has_references_section: bool
    harvard_style_used: bool
    in_text_citations_present: bool
    in_text_citation_count: int
    reference_list_count: int
    source_quality: Literal["STRONG", "ADEQUATE", "WEAK", "NONE"]
    consistency: Literal["CONSISTENT", "MOSTLY_CONSISTENT", "INCONSISTENT", "N/A"]
    issues: List[str]
    overall_rating: Literal["EXCELLENT", "GOOD", "ADEQUATE", "POOR", "MISSING"]
    summary: str


class OverallEvaluationSchema(BaseModel):
    """Schema for the post-grading synthesis response from Gemini."""
    overall_summary: str
    overall_rationale: str
    report_strengths: List[str]
    priority_improvements: List[str]
    coherence_rating: Literal["STRONG", "ADEQUATE", "WEAK"]
    evidence_quality_rating: Literal["STRONG", "MIXED", "WEAK"]
    confidence_in_recommendation: Literal["HIGH", "MEDIUM", "LOW"]

# ── KSB Rubrics — Level 5 Data Engineer Apprenticeship ────────────────────

# Fundamentals of Data Engineering (1.5)
ACTIVITY_1_5_RUBRIC = [
    {"code":"K3","title":"Data normalisation principles and their advantages","pass_criteria":"Names a specific system or database in the organisation and describes how normalisation is applied to support data protection, reduce redundancy, or address inconsistent dependency.","merit_criteria":"Reasons through the impact of removing normalisation from the named system, demonstrating understanding of how normal forms protect data integrity. Links normalisation decisions to organisational outcomes.","referral_criteria":"Provides only a textbook definition of normalisation without grounding it in a real organisational system, or the explanation contains factual errors about normal forms."},
    {"code":"K5","title":"Inherent risks of data including incomplete data, ethical sources, and data quality","pass_criteria":"Identifies at least two plausible data quality risks relevant to the organisation\'s data infrastructure and proposes basic mitigations.","merit_criteria":"Provides a structured analysis of data quality risks across the infrastructure, linking each risk to its potential organisational impact and demonstrating a systematic quality assurance mindset.","referral_criteria":"Data quality risks are absent, generic, or not connected to the learner\'s organisational context."},
    {"code":"K10","title":"Data governance concepts including regulatory requirements, data privacy, security, and quality control","pass_criteria":"Identifies the key regulatory requirements (e.g. GDPR) and governance standards that apply to the organisation, and explains how the organisation ensures compliance at a basic level.","merit_criteria":"Demonstrates compliance-by-design thinking: links specific governance standards to concrete organisational procedures, tools, or controls. Explains the learner\'s own role in maintaining governance.","referral_criteria":"Governance and compliance are described in generic terms only, with no grounding in the learner\'s specific organisation or role."},
    {"code":"K16","title":"Principles of data including open, public, administrative, and research data; value of external data sources","pass_criteria":"Describes the types of data used across the organisation\'s backend infrastructure and explains at a basic level how different data principles apply.","merit_criteria":"Demonstrates understanding of the value of external data sources and how data acquisition strategies support or augment business operations. Links data principles to infrastructure design decisions.","referral_criteria":"Data principles are not addressed, or the description is too vague to demonstrate understanding of how different data types are managed."},
    {"code":"K27","title":"Principles of descriptive, predictive, and prescriptive analytics","pass_criteria":"Defines all three analytics types (descriptive, predictive, and prescriptive) and provides at least one organisational example for each.","merit_criteria":"Links each analytics type to specific business decisions or outcomes within the organisation, demonstrating how each serves a distinct purpose in the data value chain.","referral_criteria":"One or more analytics types are missing, or examples are generic/hypothetical rather than drawn from the learner\'s own organisation."},
    {"code":"S12","title":"Maintain a working knowledge of data use cases within organisations","pass_criteria":"Documents data use cases from more than one department or business unit, including what data is used, by whom, and for what purpose. Includes at least one pictorial example (screenshot, diagram, or chart).","merit_criteria":"Provides rich, evidenced use case documentation across multiple departments with clear links between data applications and operational objectives. Visual evidence is informative and well-explained.","referral_criteria":"Use cases are limited to one team, lack visual evidence, or are described at such a high level that the specific data use is unclear."},
    {"code":"S13","title":"Use data systems securely to meet requirements and in line with organisational procedures and legislation","pass_criteria":"Describes the security protocols in place to prevent unauthorised access and data breaches, and explains the learner\'s own responsibilities in maintaining data security.","merit_criteria":"Demonstrates security-by-design thinking: names specific tools or controls used, explains how data integrity and confidentiality are maintained across systems, and links practice to organisational policy and legislation.","referral_criteria":"Security responsibilities are described generically or not connected to the learner\'s actual role and organisational systems."},
]

# Data Storage and Management (2.3)
ACTIVITY_2_3_RUBRIC = [
    {"code":"K1","title":"Processes to monitor and optimise the performance of data products","pass_criteria":"Describes the monitoring and optimisation processes the organisation uses for a specific tool, application, or data product the learner has access to.","merit_criteria":"Evaluates the effectiveness of those monitoring processes and links specific metrics or KPIs to data product performance outcomes.","referral_criteria":"Monitoring processes are described generically or not grounded in a specific organisational system the learner uses."},
    {"code":"K3","title":"Data normalisation principles and the advantages they achieve","pass_criteria":"Names a specific organisational system and describes how normalisation principles support data protection, reduce redundancy, and address inconsistent dependency.","merit_criteria":"Reasons through what would happen to the named system and the organisation if the data were not normalised, demonstrating understanding of how normalisation protects integrity at scale.","referral_criteria":"Normalisation is defined in abstract terms only, with no named organisational system or reasoning about impact."},
    {"code":"K18","title":"How to use streaming, batching, and on-demand services to move data","pass_criteria":"Describes how the organisation uses at least two of the three service types (streaming, batching, on-demand) to move data between systems, with organisational examples.","merit_criteria":"Covers all three service types, explaining the rationale behind the organisation\'s choices and the trade-offs between them in the organisational context.","referral_criteria":"Only one service type is described, or the description is entirely hypothetical with no organisational grounding."},
    {"code":"S7","title":"Work with different types of data stores including SQL, NoSQL, and distributed file systems","pass_criteria":"Identifies at least two different data store types used in the organisation, explains how they are used, runs data quality queries, and documents findings with screenshot evidence.","merit_criteria":"Provides recommendations and implementation steps for resolving identified data quality issues, demonstrating understanding of how data store type affects quality management.","referral_criteria":"Only one data store type is investigated, screenshot evidence is absent, or data quality findings are not documented."},
    {"code":"S10","title":"Communicate downtime and issues with database access to stakeholders","pass_criteria":"Describes how planned and unplanned downtime is communicated in the organisation, including who needs to be informed and through what channels. Includes real evidence such as screenshots or email examples.","merit_criteria":"Analyses the effectiveness of the organisation\'s communication processes and explains the learner\'s own decision-making when determining who to notify and how urgency affects communication approach.","referral_criteria":"Downtime communication is described theoretically without real evidence, or the response does not distinguish between planned and unplanned downtime."},
    {"code":"S14","title":"Identify new tools and technologies and recommend potential opportunities","pass_criteria":"Recommends at least two new tools or technologies relevant to the organisation, covering name, limitations/advantages (including sustainability), and rationale for the recommendation.","merit_criteria":"Recommendations are grounded in the specific organisational context — explaining why the tool is relevant to this team\'s data environment, not just its general market advantages. Sustainability is addressed substantively for both tools.","referral_criteria":"Fewer than two tools are recommended, sustainability is not addressed, or recommendations are not connected to the learner\'s specific organisation."},
]

# Data Processing, Transformation, and ETL (3.3)
ACTIVITY_3_3_RUBRIC = [
    {"code":"K11","title":"Data and information security standards, ethical practices, policies, and procedures","pass_criteria":"Describes how the learner adheres to the organisation\'s data privacy policies and security standards in daily work, naming specific policies or procedures followed.","merit_criteria":"Demonstrates security-by-design practice: explains how data lineage and metadata management are handled in pipelines, and how security and ethical standards are embedded in the learner\'s workflow rather than treated as external compliance.","referral_criteria":"Security and privacy practices are described generically without reference to specific organisational policies or the learner\'s actual daily responsibilities."},
    {"code":"K18","title":"How to use streaming, batching, and on-demand services to move data","pass_criteria":"Sets up and documents a data ingestion process covering at least two of the three service types (streaming, batching, on-demand), with explanation of the choices made.","merit_criteria":"Covers all three service types, optimises the ingestion process, and provides clear reasoning for design choices including trade-offs between approaches.","referral_criteria":"Only one ingestion service type is evidenced, or the documentation lacks explanation of why specific approaches were chosen."},
    {"code":"S7","title":"Work with different types of data stores including SQL, NoSQL, and distributed file systems","pass_criteria":"Compares at least two data store types used in the organisation and describes how performance has been optimised for each.","merit_criteria":"Provides a structured comparison covering functionality, benefits, and disadvantages of each store type, with concrete performance optimisation evidence linked to specific pipeline requirements.","referral_criteria":"Only one data store type is discussed, or performance optimisation is described without supporting evidence."},
    {"code":"S8","title":"Identify and troubleshoot issues with data processing pipelines","pass_criteria":"Provides a real workplace incident case study including the root cause, troubleshooting steps taken, and resolution communicated to stakeholders.","merit_criteria":"Demonstrates systematic diagnostic reasoning: explains how the root cause was identified, what alternatives were considered, and what preventive measures were implemented to reduce recurrence.","referral_criteria":"The incident case study is hypothetical, lacks root cause analysis, or does not describe stakeholder communication."},
    {"code":"S15","title":"Optimise data ingestion processes using batch, streaming, and on-demand frameworks","pass_criteria":"Documents a data ingestion process that covers the required service types, with explanation of optimisation choices made.","merit_criteria":"Demonstrates a clear optimisation rationale: explains why specific frameworks were chosen over alternatives and how the process was tuned for the organisation\'s needs (e.g. latency, volume, cost).","referral_criteria":"Ingestion process documentation is missing, covers only one service type, or provides no explanation of optimisation decisions."},
    {"code":"B5","title":"Uses initiative and innovation to problem-solve and troubleshoot, providing creative solutions","pass_criteria":"Highlights at least two specific instances across the report where the learner took initiative or applied an innovative approach to solve a problem, with enough detail to understand what was done and why.","merit_criteria":"B5 is evidenced consistently throughout the report — not confined to one section. Each instance describes the problem, the non-obvious approach taken, and the outcome, demonstrating a genuine problem-solving mindset.","referral_criteria":"Initiative and innovation are mentioned only in generic terms, or examples lack enough detail to demonstrate that a creative approach was actually applied."},
]

# Planning a Data Engineering Product (4.3)
ACTIVITY_4_3_RUBRIC = [
    {"code":"K21","title":"Policies and strategies to ensure business continuity for data provision","pass_criteria":"Summarises the organisation\'s business continuity policies and identifies specific measures in place to ensure uninterrupted data provision, including how downtime is communicated.","merit_criteria":"Evaluates the effectiveness of the organisation\'s continuity planning — identifies gaps, assesses the potential impact of data provision disruption, and examines how continuity planning aligns with the learner\'s upcoming project.","referral_criteria":"Business continuity is described without reference to data provision specifically, or the response summarises policy without any evaluation or impact analysis."},
    {"code":"K23","title":"How to undertake analysis and root cause investigation","pass_criteria":"Documents the organisation\'s approach to root cause investigation for data products, including how incident or failure responses are handled. Produces a risk matrix with reactive and proactive measures.","merit_criteria":"Names a specific RCA methodology used or recommended, applies it to a real or representative example, and demonstrates critical evaluation of the organisation\'s current approach — identifying improvements where relevant.","referral_criteria":"Root cause analysis is described theoretically without an organisational example, or the risk matrix is absent or described rather than produced as an artefact."},
    {"code":"S11","title":"Evaluate opportunities to extract value from existing data products","pass_criteria":"Identifies a real data provision problem through stakeholder engagement, describes its impact on the organisation, and proposes three high-level solutions with risks and benefits assessed.","merit_criteria":"Solutions are developed using the SDLC framework with clear reasoning, each solution includes an explicit environmental impact assessment, and the analysis demonstrates critical thinking about trade-offs between options.","referral_criteria":"The problem is not grounded in real stakeholder engagement, fewer than three solutions are proposed, or environmental impact is absent from the solution analysis."},
    {"code":"S12","title":"Maintain a working knowledge of data use cases within organisations","pass_criteria":"Documents three current data use cases from the learner\'s own organisation, explaining what data is used, by whom, and how each supports operational objectives.","merit_criteria":"Each use case demonstrates evidence of collaboration with the relevant department or team to gather insights, and clearly links the data application to measurable organisational goals.","referral_criteria":"Fewer than three use cases are documented, use cases are drawn from generic industry examples rather than the learner\'s organisation, or the link to operational objectives is unclear."},
    {"code":"S14","title":"Identify new tools and technologies and recommend potential opportunities","pass_criteria":"Researches new tools and technologies relevant to the proposed solution, evaluating pros and cons and considering costs and implementation implications for each.","merit_criteria":"Recommendations are grounded in the specific organisational context with clear justification for why each tool addresses identified gaps. Cost, implementation complexity, and sustainability are substantively addressed.","referral_criteria":"Tool recommendations are generic or not connected to the identified data provision problem and organisational context."},
    {"code":"S25","title":"Assess and identify gaps in existing tools and technologies","pass_criteria":"Evaluates existing tools and technologies in the organisation, identifying gaps between what is currently available and what is needed to address the data provision problem.","merit_criteria":"Provides a structured gap analysis that distinguishes between tools that could be maximised or developed versus tools that need to be replaced, with clear reasoning for each assessment.","referral_criteria":"Existing tools are described without identifying specific gaps, or the assessment does not connect tool limitations to the identified problem."},
    {"code":"B3","title":"Quality focus promoting continuous improvement, peer review, innovation, and creativity","pass_criteria":"Demonstrates a quality focus in the solution analysis — shows evidence of structured thinking, peer input, or review of the proposed solutions, with at least one example of where quality considerations shaped the approach.","merit_criteria":"B3 is evidenced across multiple tasks — the learner consistently applies critical evaluation, seeks feedback, and uses innovation to improve the quality of outputs. Examples are specific and demonstrate improvement outcomes.","referral_criteria":"Quality focus is mentioned in passing without concrete examples, or peer review is claimed but not evidenced."},
    {"code":"B4","title":"Takes personal responsibility towards net zero and prioritises environmental sustainability","pass_criteria":"Includes an explicit environmental impact assessment for each of the three proposed solutions, addressing energy use, resource consumption, or sustainability trade-offs.","merit_criteria":"Demonstrates genuine sustainability thinking throughout the activity — not just in the solution proposals but in technology recommendations and continuity planning. Links sustainability considerations to the organisation\'s environmental policies.","referral_criteria":"Environmental impact is absent from one or more solution assessments, or sustainability is addressed with a single superficial statement."},
    {"code":"B5","title":"Uses initiative and innovation to problem-solve and troubleshoot, providing creative solutions","pass_criteria":"Highlights specific instances across the report where initiative or innovation was applied, with enough detail to understand the problem, the approach taken, and the outcome.","merit_criteria":"B5 is evidenced consistently across multiple tasks — each example is concrete and demonstrates a non-obvious approach that delivered a meaningful improvement or resolved a real challenge.","referral_criteria":"Initiative and innovation are described generically or examples lack sufficient detail to demonstrate that a creative approach was genuinely applied."},
]

# Data Engineering Product Development (5.3)
ACTIVITY_5_3_RUBRIC = [
    {"code":"K21","title":"Policies and strategies to ensure business continuity for data provision","pass_criteria":"Identifies disaster recovery and risk management measures in place for the organisation\'s data systems, linking them to business continuity for data provision.","merit_criteria":"Evaluates the completeness and effectiveness of the organisation\'s business continuity measures, identifies gaps, and proposes improvements grounded in the learner\'s specific data product context.","referral_criteria":"Disaster recovery and continuity measures are described without connection to data provision, or the response is entirely hypothetical."},
    {"code":"K28","title":"Continuous improvement including how to capture good practice and lessons learned","pass_criteria":"Identifies the organisation\'s CI practices including maintenance processes, record-keeping, and reporting mechanisms that support continuous improvement.","merit_criteria":"Evaluates the effectiveness of the organisation\'s CI practices, identifies specific lessons-learned mechanisms, and demonstrates a quality-focused mindset by noting where improvements could be made.","referral_criteria":"CI practices are described generically or not grounded in the learner\'s specific organisational context."},
    {"code":"S8","title":"Identify and troubleshoot issues with data processing pipelines","pass_criteria":"Identifies real issues in a data processing pipeline, details the review process from start to finish, and troubleshoots for errors or bugs with evidence of diagnostic steps taken.","merit_criteria":"Demonstrates systematic troubleshooting — identifies single points of failure, designs a solution to resolve them, and provides evidence (screenshots, logs) of the diagnosis and resolution process.","referral_criteria":"Pipeline issues are described hypothetically, diagnostic steps are absent, or no evidence of troubleshooting is provided."},
    {"code":"S13","title":"Use data systems securely to meet requirements and in line with organisational procedures and legislation","pass_criteria":"Identifies encryption and security tools used with data systems, describes testing and coding standards, and explains the policies governing secure use of data systems.","merit_criteria":"Demonstrates security-by-design in the product development context — explains how security tools and standards are embedded in the development workflow, not just described as external requirements.","referral_criteria":"Security tools and standards are mentioned without explanation of how they are applied in the learner\'s data product development practice."},
    {"code":"S17","title":"Apply and advocate for software development best practice","pass_criteria":"Identifies best practices for version control (including branching) in the organisation and describes the testing and coding standards in place.","merit_criteria":"Demonstrates that the learner actively applies and advocates for these standards — describes a specific instance where they contributed to or promoted a software development standard within the team.","referral_criteria":"Best practices are identified but the learner\'s own role in applying or advocating for them is not described."},
    {"code":"S19","title":"Identify and escalate risks with suggested mitigation/resolutions","pass_criteria":"Identifies at least one real risk in the data product development context, describes how it was escalated using the organisation\'s escalation path, and proposes a mitigation.","merit_criteria":"Provides a structured risk assessment covering multiple risks, documents the actual escalation path used, and explains how suggested mitigations were received and acted upon.","referral_criteria":"Risks are identified but not escalated, or the escalation process described is hypothetical rather than drawn from real practice."},
    {"code":"B3","title":"Quality focus promoting continuous improvement, peer review, innovation, and creativity","pass_criteria":"Identifies the level of peer review in place for coding and tooling, and describes at least one instance where the learner participated in or drove a peer review process.","merit_criteria":"Demonstrates a consistent quality focus across the activity — evidences peer review participation with specific outcomes, shows how CI thinking shaped product development decisions, and identifies creative improvements.","referral_criteria":"Peer review is mentioned but not evidenced, or quality focus is described without concrete examples from the learner\'s own practice."},
    {"code":"B4","title":"Takes personal responsibility towards net zero and prioritises environmental sustainability","pass_criteria":"Identifies environmental considerations in the data product development context — addresses environment creation, data centre efficiency, or deployment techniques with explicit sustainability reasoning.","merit_criteria":"Demonstrates genuine sustainability thinking embedded in development decisions — links Infrastructure as Code, environment management, or deployment choices to net zero goals and organisational environmental policies.","referral_criteria":"Environmental sustainability is absent or addressed with a single superficial statement not connected to actual development decisions."},
    {"code":"B5","title":"Uses initiative and innovation to problem-solve and troubleshoot, providing creative solutions","pass_criteria":"Uses initiative to solve pipeline errors or development challenges, documenting the approach taken and the outcome with enough specificity to demonstrate genuine problem-solving.","merit_criteria":"B5 is evidenced across multiple points in the report with concrete, specific examples. Each instance clearly describes what the problem was, what creative approach was taken, and what the result was.","referral_criteria":"Initiative is claimed but examples are vague, or problem-solving is described in general terms without specific evidence of a non-obvious approach being applied."},
]

# Data Operations (6.3)
ACTIVITY_6_3_RUBRIC = [
    {"code":"K1","title":"Processes to monitor and optimise the performance of data products","pass_criteria":"Names specific monitoring tools used, documents the performance metrics tracked, and explains how bottlenecks or performance issues were identified in a real data product.","merit_criteria":"Demonstrates an optimisation cycle — not just monitoring but acting on findings. Links performance metrics to business impact and explains how the monitoring approach supports continuous improvement.","referral_criteria":"Monitoring is described in general terms without naming tools, metrics, or real performance findings from the learner\'s own organisation."},
    {"code":"K22","title":"Technology and service management best practice including configuration, change, and incident management","pass_criteria":"Names a specific service management framework (e.g. ITIL, DevOps) and describes how it was applied during an incident or system change, covering change management and incident documentation.","merit_criteria":"Demonstrates the framework in practice — explains specific configuration updates, change control steps, and incident documentation produced, with clear links between the framework\'s principles and the learner\'s actions.","referral_criteria":"A service management framework is mentioned but not demonstrated in practice, or the response describes generic best practices without organisational grounding."},
    {"code":"K23","title":"How to undertake analysis and root cause investigation","pass_criteria":"Names a specific RCA methodology and applies it to a real pipeline issue, detailing the investigation steps, resolution, and risk mitigations implemented.","merit_criteria":"Demonstrates rigorous root cause thinking — explains why the chosen methodology was appropriate, what alternatives were considered, and how findings informed future preventive measures.","referral_criteria":"RCA is described theoretically without a named methodology applied to a real example, or the investigation steps are absent."},
    {"code":"K28","title":"Continuous improvement including how to capture good practice and lessons learned","pass_criteria":"Identifies lessons learned from past projects and documents how these were applied to implement CI initiatives in the current role or organisation.","merit_criteria":"Demonstrates a systematic lessons-learned process — shows how good practice is captured, shared, and applied to improve data processes. Links CI initiatives to measurable outcomes.","referral_criteria":"Lessons learned are listed without evidence that they were acted upon, or CI initiatives are described without connection to prior learning."},
    {"code":"S8","title":"Identify and troubleshoot issues with data processing pipelines","pass_criteria":"Identifies a real pipeline issue, conducts root cause analysis with documented investigation steps, and describes the resolution and future risk mitigations.","merit_criteria":"Provides supporting evidence of the troubleshooting process (screenshots, logs, or monitoring output). Demonstrates systematic diagnosis with clear distinction between symptoms, causes, and fixes.","referral_criteria":"Pipeline issue is hypothetical, investigation steps are absent, or resolution is described without evidence of the diagnostic process."},
    {"code":"S10","title":"Communicate downtime and issues with database access to stakeholders","pass_criteria":"Provides evidence of two distinct communication scenarios: one reactive (incident response) and one proactive (risk communication). Both include who was communicated with, how, and what the outcome was.","merit_criteria":"Demonstrates tailored stakeholder communication — explains how messaging was adapted for technical versus non-technical audiences, and how communication minimised operational impact in both scenarios.","referral_criteria":"Only one communication scenario is provided, or both scenarios describe the same incident, or communication evidence is absent."},
    {"code":"S13","title":"Use data systems securely to meet requirements and in line with organisational procedures and legislation","pass_criteria":"Demonstrates both security implementation in a real project and identification/mitigation of security risks, naming specific access controls, tools, and compliance standards used.","merit_criteria":"Shows security-by-design in the project context — explains how security measures were embedded from the outset, how compliance with legislation (e.g. GDPR) was maintained, and how access was governed throughout.","referral_criteria":"Either security implementation or security risk mitigation is absent, or compliance is referenced generically without organisational specificity."},
    {"code":"S18","title":"Develop simple forecasts and monitoring tools to anticipate or respond to outages","pass_criteria":"Develops and documents a real monitoring or forecasting tool, explaining how it works and providing evidence of its use or testing in preventing or mitigating data pipeline incidents.","merit_criteria":"Demonstrates the tool\'s effectiveness with real evidence — shows how it detected or anticipated an issue, and explains how it would integrate into the wider incident management process.","referral_criteria":"The monitoring tool is described hypothetically rather than developed and tested, or documentation of how it works is absent."},
    {"code":"S19","title":"Identify and escalate risks with suggested mitigation/resolutions","pass_criteria":"Identifies real data processing risks, documents the escalation path used in the organisation, and proposes specific mitigations for each risk.","merit_criteria":"Provides a structured risk register or risk assessment covering multiple risks with clear escalation evidence, mitigation plans, and explanation of how the learner\'s actions prevented business impact.","referral_criteria":"Risks are identified but not escalated using a real organisational path, or mitigations are generic rather than specific to the identified risks."},
    {"code":"S20","title":"Investigate and respond to incidents identifying root cause and resolution with stakeholders","pass_criteria":"Describes a real incident including the root cause analysis, how the resolution was reached, and how internal and external stakeholders were engaged throughout.","merit_criteria":"Demonstrates end-to-end incident management — shows how the investigation informed the resolution, how stakeholder communication was managed at each stage, and what post-incident actions prevented recurrence.","referral_criteria":"Incident is hypothetical, root cause analysis is absent, or stakeholder engagement is not described."},
    {"code":"S21","title":"Identify and remediate technical debt as part of continuous improvement","pass_criteria":"Conducts a technical debt assessment, proposes or implements a remediation plan, and explains how remediation contributed to system performance.","merit_criteria":"Demonstrates a structured technical debt prioritisation approach — explains how sustainability considerations informed remediation choices and links the remediation to measurable performance or quality improvements.","referral_criteria":"Technical debt is identified but no remediation plan is proposed or implemented, or the assessment lacks specificity about what constitutes the debt."},
    {"code":"S25","title":"Assess and identify gaps in existing tools and technologies","pass_criteria":"Assesses current data engineering tools, identifies specific gaps or inefficiencies, and proposes new solutions or improvements to address them.","merit_criteria":"Provides a structured gap analysis with clear criteria for evaluation, documents the process of implementing or piloting new technologies, and explains how improvements enhanced data product performance.","referral_criteria":"Tools are described without identifying specific gaps, or proposed improvements are not connected to assessed deficiencies."},
    {"code":"S28","title":"Horizon scanning to identify new technologies offering increased performance","pass_criteria":"Evaluates at least two emerging technologies relevant to the data engineering context, explaining how each could improve data product performance and suggesting a timeline for implementation.","merit_criteria":"Demonstrates active horizon scanning practice — names how and where emerging technologies were identified, provides a detailed evaluation with implementation feasibility, and links adoption to organisational strategy.","referral_criteria":"Fewer than two technologies are evaluated, implementation timelines are absent, or technologies are listed without substantive evaluation."},
    {"code":"B3","title":"Quality focus promoting continuous improvement, peer review, innovation, and creativity","pass_criteria":"Evidences peer review participation in data product processes, demonstrates a quality focus in CI initiatives, and provides at least one concrete example where innovation improved an outcome.","merit_criteria":"B3 is demonstrated consistently across multiple sections — peer review is evidenced with specific outcomes, CI thinking shapes product decisions, and creative approaches are applied with documented results.","referral_criteria":"Peer review or quality focus is claimed without concrete evidence, or B3 is only evidenced in one section of the report."},
    {"code":"B4","title":"Takes personal responsibility towards net zero and prioritises environmental sustainability","pass_criteria":"Reviews data operations to identify opportunities to reduce environmental impact, documents specific changes made to minimise energy consumption or optimise for sustainability.","merit_criteria":"Demonstrates proactive sustainability ownership across both sub-tasks — environmental impact reduction and energy-efficient practices are evidenced with specific actions and linked to the organisation\'s environmental policies and net zero goals.","referral_criteria":"Environmental sustainability is addressed with only a single superficial statement, or neither sustainability sub-task is completed substantively."},
    {"code":"B5","title":"Uses initiative and innovation to problem-solve and troubleshoot, providing creative solutions","pass_criteria":"Evidences initiative and creative problem-solving across at least three distinct points in the report, each with sufficient detail to demonstrate that a non-obvious approach was applied.","merit_criteria":"B5 is a consistent thread throughout the entire report — initiative is demonstrated in monitoring, incident response, risk management, and continuous improvement, with each example clearly describing the problem, approach, and outcome.","referral_criteria":"Initiative is mentioned generically or confined to one section, or examples lack enough detail to demonstrate that creative problem-solving was genuinely applied."},
    {"code":"B6","title":"Keeps abreast of developments in emerging, contemporary, and advanced technologies","pass_criteria":"Names a specific emerging technology identified through active horizon scanning, describes how it was encountered, and explains its relevance to improving data products.","merit_criteria":"Demonstrates B6 as an ongoing habit — shows multiple touchpoints with emerging technology developments (conferences, publications, communities) and explains how this awareness directly informed project decisions.","referral_criteria":"Emerging technologies are listed without evidence of active horizon scanning, or the learner cannot demonstrate how technology awareness influenced their work."},
]

# Emerging Technologies and Personal Development (7.3)
ACTIVITY_7_3_RUBRIC = [
    {"code":"K10","title":"Data governance concepts including regulatory requirements, data privacy, security, and quality control","pass_criteria":"Identifies the regulatory requirements and governance standards that apply to the learner\'s project, and documents how governance and security standards are applied — not defined in the abstract.","merit_criteria":"Demonstrates governance-by-design in the AI/emerging technology context — explains how compliance is maintained as regulations evolve, with specific organisational procedures, controls, and the learner\'s own accountability role.","referral_criteria":"Governance is described in generic terms (e.g. \'we follow GDPR\') without grounding in the learner\'s specific project or organisational context."},
    {"code":"K29","title":"Strategies for keeping up to date with new ways of working and technological developments","pass_criteria":"Describes a named personal strategy for staying current with technological developments in data engineering and AI — names specific sources, communities, events, or practices used.","merit_criteria":"Demonstrates K29 as an active, structured practice — shows how the personal strategy has been applied over time, with examples of how new knowledge gained through it directly informed decisions in this activity.","referral_criteria":"Staying current is described aspirationally without naming specific strategies, sources, or concrete examples of knowledge applied."},
    {"code":"S14","title":"Identify new tools and technologies and recommend potential opportunities","pass_criteria":"Develops a high-level architecture integrating AI-driven solutions, produces a conceptual diagram or flowchart showing data flow and integration points, and includes a comparative analysis of at least two technologies.","merit_criteria":"Comparative analysis goes beyond listing pros and cons — demonstrates how evaluation of specific technologies informed concrete design decisions. Architecture diagram is detailed, clear, and accurately reflects the proposed data flow.","referral_criteria":"Architecture diagram is absent or too vague to demonstrate data flow, or the comparative analysis lists features without informing design choices."},
    {"code":"S28","title":"Horizon scanning to identify new technologies offering increased performance of data products","pass_criteria":"Conducts horizon scanning across both the design/implementation and testing/optimisation areas, naming specific emerging technologies and summarising how they could enhance system capabilities.","merit_criteria":"Demonstrates active horizon scanning practice — explains where and how technologies were identified, evaluates their relevance to the specific system with depth, and prepares a strategy for future integration.","referral_criteria":"Emerging technologies are listed without evidence of active scanning, or the relevance to the learner\'s specific system is not explained."},
    {"code":"S29","title":"Implement personal strategies to keep up to date with new technology and ways of working","pass_criteria":"Evidences how personal development strategies (e.g. following research, attending webinars, reading documentation) directly informed decisions in the design, architecture, or implementation areas of this activity.","merit_criteria":"S29 is visible throughout the activity — multiple design and implementation choices are explicitly linked to knowledge gained through the learner\'s personal development strategy, demonstrating that staying current is embedded in working practice.","referral_criteria":"Personal development strategies are described separately from the work rather than evidenced through their influence on specific decisions."},
    {"code":"B3","title":"Quality focus promoting continuous improvement, peer review, innovation, and creativity","pass_criteria":"Produces a testing plan as a structured artefact (not just a description), documents findings and recommendations, and provides evidence of peer feedback received and how it influenced the work.","merit_criteria":"B3 is evidenced through a quality-focused end-to-end approach — testing plan covers both real and simulated cases, peer feedback is documented with specific outcomes, and CI recommendations are actionable and grounded in test findings.","referral_criteria":"Testing plan is absent or described rather than produced, or peer feedback is claimed without evidence of who gave it and what changed as a result."},
    {"code":"B6","title":"Keeps abreast of developments in emerging, contemporary, and advanced technologies","pass_criteria":"Develops a phased integration plan naming specific emerging technologies with timelines and resource requirements, and evidences active engagement with the field rather than a one-off technology search.","merit_criteria":"Demonstrates B6 as a sustained habit — shows multiple touchpoints with emerging developments and explains how awareness of the technology landscape directly shaped the architecture, testing, and integration planning in this activity.","referral_criteria":"The phased integration plan is generic without named technologies or timelines, or emerging technology awareness is evidenced as a one-off activity rather than an ongoing practice."},
]

MODULES = {
    "1.5": {"name": "Fundamentals of Data Engineering", "ksbs": ACTIVITY_1_5_RUBRIC},
    "2.3": {"name": "Data Storage and Management", "ksbs": ACTIVITY_2_3_RUBRIC},
    "3.3": {"name": "Data Processing, Transformation, and ETL", "ksbs": ACTIVITY_3_3_RUBRIC},
    "4.3": {"name": "Planning a Data Engineering Product", "ksbs": ACTIVITY_4_3_RUBRIC},
    "5.3": {"name": "Data Engineering Product Development", "ksbs": ACTIVITY_5_3_RUBRIC},
    "6.3": {"name": "Data Operations", "ksbs": ACTIVITY_6_3_RUBRIC},
    "7.3": {"name": "Emerging Technologies and Personal Development", "ksbs": ACTIVITY_7_3_RUBRIC},
}

# ── Document conversion & extraction ─────────────────────────────────────────

def convert_docx_to_pdf(docx_path: str) -> str:
    """
    Convert DOCX to PDF using LibreOffice headless mode.
    Preserves full page layout: images, charts, diagrams, code, tables.
    """
    output_dir = str(Path(docx_path).parent)

    result = subprocess.run(
        [
            "soffice",
            "--headless",
            "--norestore",
            "--convert-to", "pdf",
            "--outdir", output_dir,
            docx_path
        ],
        capture_output=True,
        text=True,
        timeout=120
    )

    if result.returncode != 0:
        raise RuntimeError(f"DOCX to PDF conversion failed: {result.stderr}")

    pdf_path = str(Path(docx_path).with_suffix(".pdf"))

    if not Path(pdf_path).exists():
        raise RuntimeError("PDF file was not created by LibreOffice conversion")

    return pdf_path


def extract_text_from_pdf(path: str) -> str:
    """Extract text from PDF — kept for the feedback endpoint."""
    text_parts = []
    with pdfplumber.open(path) as pdf:
        for page in pdf.pages:
            text = page.extract_text()
            if text:
                text_parts.append(text)
    return "\n\n".join(text_parts)


def extract_text_from_docx(path: str) -> str:
    """Extract text from DOCX — kept for the feedback endpoint."""
    doc = DocxDocument(path)
    paragraphs = [p.text.strip() for p in doc.paragraphs if p.text.strip()]
    return "\n\n".join(paragraphs)


# ── Grading (multimodal PDF) ─────────────────────────────────────────────────

SYSTEM_PROMPT = """You are a rigorous UK academic assessor evaluating Level 5 Data Engineer apprenticeship coursework against KSB criteria. You must grade fairly but critically — do NOT inflate grades.

You are receiving the student's submission as a PDF document. You can see the FULL document including all text, images, diagrams, charts, tables, code snippets, screenshots, and figures.

CRITICAL RULES:
1. ONLY use evidence from the SUBMISSION DOCUMENT provided
2. NEVER invent quotes, company names, or technical details
3. If evidence is missing, write NOT FOUND
4. When referencing evidence, describe WHERE in the document you found it (section, page, figure)
5. Consider VISUAL evidence — diagrams, charts, screenshots, code — not just written text

EVIDENCE QUALITY RULES — apply these strictly:
6. DEMONSTRATED evidence (code, screenshots, implemented artefacts, real outputs) is stronger than DESCRIBED evidence (plans, proposals, "I would do X")
7. Saying "I would do X in a workplace" is NOT the same as showing you did X — grade what IS shown, not what is promised
8. This is a WORK-BASED programme: where a rubric requires organisational grounding (the learner's own organisation, systems, data, or role), purely hypothetical, generic, or textbook responses do NOT meet the pass criteria. Evidence must be traceable to the learner's real workplace context
9. Theoretical designs (e.g. proposed architectures, future plans) without implementation evidence should be graded on the quality of the design rationale, but the lack of implementation should be noted and should generally cap the grade at PASS unless the design is exceptionally well-justified with trade-offs, alternatives considered, and clear technical depth
10. Well-written prose alone does not justify MERIT — MERIT requires genuine depth, critical thinking, and evidence that goes meaningfully beyond the pass criteria

GRADING SCALE — apply conservatively:
- REFERRAL: Pass criteria NOT met (significant gaps, missing or fundamentally wrong evidence)
- PASS: Pass criteria met (basic requirements satisfied, competence demonstrated at a foundational level)
- MERIT: Pass criteria AND Merit criteria SUBSTANTIALLY met with strong, concrete evidence — not just well-articulated descriptions. MERIT should feel genuinely earned, not given because the writing is competent

COMMON GRADE INFLATION TRAPS — avoid these:
- Do not give MERIT just because the report is well-structured or professionally written
- Do not give MERIT for breadth of coverage if the depth is shallow
- Do not treat a plan or proposal as equivalent to a demonstrated implementation
- Do not ignore missing practical evidence (code, tool outputs, real data) when the KSB requires demonstration of a skill
- If the improvements field would be empty or trivial, you are probably grading too generously — every submission has meaningful areas for development"""


def grade_ksb(ksb: dict, pdf_bytes: bytes) -> dict:
    """
    Grade a single KSB by sending the full PDF to Gemini as multimodal input.

    Google docs confirm:
    - Gemini 2.5 Flash supports PDF up to 50MB / 1000 pages (258 tokens/page)
    - PDFs processed with native vision — text + images + diagrams + charts
    - Part.from_bytes(data=pdf_bytes, mime_type='application/pdf') for inline PDF
    - Best practice: place the PDF before the text prompt

    Uses response_schema for guaranteed-valid JSON output; failures are now
    surfaced explicitly via evaluation_status='failed' rather than fabricated
    as REFERRAL grades.
    """
    prompt = f"""Evaluate the student's submission (provided as the PDF above) against this KSB criterion.
You must grade fairly but critically. Do NOT inflate grades.

## KSB: {ksb['code']} - {ksb['title']}

| Grade | Criteria |
|-------|----------|
| PASS | {ksb['pass_criteria']} |
| MERIT | {ksb['merit_criteria']} |
| REFERRAL | {ksb['referral_criteria']} |

## YOUR TASK
1. Examine the FULL document including any diagrams, charts, code, screenshots, and tables
2. For each piece of evidence, classify it as:
   - DEMONSTRATED (actually shown: code, outputs, screenshots, implemented artefacts, real results)
   - DESCRIBED (written about: plans, proposals, theoretical designs, "I would do X")
3. Assess pass criteria (MET / NOT MET) — explain why
4. Assess merit criteria (MET / NOT MET) — be strict. MERIT requires concrete depth beyond pass, not just good writing
5. Provide your grade decision with honest rationale
6. Always provide at least 2 genuine, specific improvements — if you cannot think of any, you are grading too generously

Respond with ONLY this JSON:
{{
  "grade": "PASS" or "MERIT" or "REFERRAL",
  "confidence": "HIGH" or "MEDIUM" or "LOW",
  "pass_criteria_met": true or false,
  "merit_criteria_met": true or false,
  "evidence": ["evidence 1 — state if DEMONSTRATED or DESCRIBED", "evidence 2 — state if DEMONSTRATED or DESCRIBED"],
  "strengths": ["strength 1", "strength 2"],
  "improvements": ["specific improvement 1", "specific improvement 2"],
  "rationale": "2-3 sentence explanation of the grade. If awarding MERIT, explicitly state what concrete evidence elevates it beyond PASS. If awarding PASS, explain what would be needed for MERIT."
}}"""

    pdf_part = types.Part.from_bytes(
        data=pdf_bytes,
        mime_type="application/pdf"
    )

    try:
        response = client_genai.models.generate_content(
            model="gemini-2.5-flash",
            contents=[pdf_part, prompt],
            config={
                "system_instruction": SYSTEM_PROMPT,
                "temperature": 0,
                "response_mime_type": "application/json",
                "response_schema": KSBGradingSchema,
            }
        )

        parsed: Optional[KSBGradingSchema] = response.parsed
        if parsed is None:
            raise ValueError("Model returned no parsed result (possible content filter or empty response)")

        result = parsed.model_dump()
        result["evaluation_status"] = "completed"

    except Exception as e:
        # Real failure mode: API error, schema mismatch, model refusal, timeout.
        # Surface this explicitly instead of fabricating a REFERRAL.
        print(f"[grade_ksb] FAILED for {ksb.get('code')}: {type(e).__name__}: {e}")
        result = {
            "evaluation_status": "failed",
            "evaluation_error": f"{type(e).__name__}: {str(e)[:200]}",
        }

    result["ksb_code"] = ksb["code"]
    result["ksb_title"] = ksb["title"]
    return result


# ── Harvard Referencing Quality Check ─────────────────────────────────────────

def check_referencing(pdf_bytes: bytes) -> dict:
    """
    Assess the quality of Harvard referencing in the submission.
    Runs once per submission (not per KSB).
    Uses response_schema for guaranteed
    valid output. Failures are surfaced via evaluation_status='failed'.
    """
    ref_prompt = """Analyse the academic referencing in this student submission (provided as the PDF above).

Assess the following aspects:

1. PRESENCE: Does the report include a references section or bibliography?
2. STYLE: Are references formatted in Harvard style (Author, Year) with in-text citations?
3. IN-TEXT CITATIONS: Are claims, frameworks, and external ideas cited in the body text using (Author, Year) format?
4. REFERENCE LIST: Is there a properly formatted reference list at the end?
5. QUALITY: Are the sources appropriate for Level 5 work-based apprenticeship reports (official documentation, vendor documentation, established frameworks, industry publications — academic papers welcome but not required)?
6. CONSISTENCY: Is the Harvard formatting applied consistently throughout (capitalisation, italics, punctuation, ordering)?
7. COMPLETENESS: Are all in-text citations matched to a reference list entry, and vice versa?

Respond with ONLY this JSON:
{
  "has_references_section": true or false,
  "harvard_style_used": true or false,
  "in_text_citations_present": true or false,
  "in_text_citation_count": number (approximate count of unique in-text citations found),
  "reference_list_count": number (count of entries in the reference list),
  "source_quality": "STRONG" or "ADEQUATE" or "WEAK" or "NONE",
  "consistency": "CONSISTENT" or "MINOR_ISSUES" or "INCONSISTENT" or "NOT_APPLICABLE",
  "issues": ["specific issue 1", "specific issue 2"],
  "overall_rating": "EXCELLENT" or "GOOD" or "ADEQUATE" or "POOR" or "MISSING",
  "summary": "2-3 sentence assessment of the referencing quality"
}"""

    pdf_part = types.Part.from_bytes(
        data=pdf_bytes,
        mime_type="application/pdf"
    )

    try:
        response = client_genai.models.generate_content(
            model="gemini-2.5-flash",
            contents=[pdf_part, ref_prompt],
            config={
                "temperature": 0,
                "response_mime_type": "application/json",
                "response_schema": ReferencingSchema,
            }
        )

        parsed: Optional[ReferencingSchema] = response.parsed
        if parsed is None:
            raise ValueError("Model returned no parsed result")

        result = parsed.model_dump()
        result["evaluation_status"] = "completed"
        return result

    except Exception as e:
        print(f"[check_referencing] FAILED: {type(e).__name__}: {e}")
        return {
            "evaluation_status": "failed",
            "evaluation_error": f"{type(e).__name__}: {str(e)[:200]}",
            # Provide neutral defaults so the UI doesn't crash on missing fields
            "has_references_section": False,
            "harvard_style_used": False,
            "in_text_citations_present": False,
            "in_text_citation_count": 0,
            "reference_list_count": 0,
            "source_quality": "NONE",
            "consistency": "N/A",
            "issues": ["Referencing check failed — please re-run."],
            "overall_rating": "MISSING",
            "summary": "Referencing check could not be completed.",
        }


# ── Overall Evaluation Synthesis ─────────────────────────────────────────────

def _is_failed(r: dict) -> bool:
    """A KSB result is failed if its evaluation_status is explicitly 'failed'."""
    return r.get("evaluation_status") == "failed"


def generate_overall_evaluation(
    overall_recommendation: str,
    summary: dict,
    referencing: dict,
    results: list
) -> dict:
    """
    Post-grading synthesis pass. Produces a holistic, report-level judgement
    using the structured assessment data (NOT the original PDF). Returns the
    canonical overall_evaluation block per spec 06 section 7.

    Confidence is deterministically capped when KSB evaluation failures are
    detected, so the synthesis cannot claim HIGH confidence about an
    assessment with missing KSB results.
    """
    # Detect KSB evaluation failures (structural, no string heuristics)
    failed_ksbs = [r for r in results if _is_failed(r)]
    failure_count = len(failed_ksbs)
    failure_codes = [r.get("ksb_code") for r in failed_ksbs]

    # Compact KSB briefs for synthesis input
    ksb_briefs = []
    for r in results:
        if _is_failed(r):
            ksb_briefs.append({
                "code": r.get("ksb_code"),
                "title": r.get("ksb_title"),
                "evaluation_status": "failed",
                "evaluation_error": r.get("evaluation_error", "unknown"),
            })
        else:
            ksb_briefs.append({
                "code": r.get("ksb_code"),
                "title": r.get("ksb_title"),
                "evaluation_status": "completed",
                "grade": r.get("grade"),
                "confidence": r.get("confidence"),
                "rationale": r.get("rationale", ""),
                "strengths": r.get("strengths", []),
                "improvements": r.get("improvements", []),
            })

    synthesis_input = {
        "overall_recommendation": overall_recommendation,
        "summary": summary,
        "referencing": referencing,
        "evaluation_failure_count": failure_count,
        "evaluation_failure_codes": failure_codes,
        "results": ksb_briefs,
    }

    prompt = f"""You are synthesising a holistic, report-level judgement of a Level 5 apprenticeship coursework submission that has already been graded KSB by KSB. You are NOT re-grading. You are explaining the report as a whole.

ASSESSMENT DATA:
{json.dumps(synthesis_input, indent=2)}

YOUR TASK:
Produce a JSON object that summarises the report's overall quality, coherence, evidence strength, and your confidence in the recommendation. Step back and judge the report holistically; do not repeat KSB-level rationale verbatim.

RULES:
- British English throughout.
- Do NOT contradict the overall_recommendation.
- Do NOT invent evidence not implied by the inputs.
- Keep `overall_summary` to 2 to 3 sentences describing the report at a high level.
- Keep `overall_rationale` to 2 to 3 sentences explaining WHY the overall_recommendation was reached at report level.
- `report_strengths`: 2 to 4 short, cross-cutting strengths (NOT per-KSB).
- `priority_improvements`: 2 to 4 highest-priority cross-cutting improvements.

EVALUATION FAILURE HANDLING (CRITICAL):
- A KSB with `evaluation_status: "failed"` is MISSING — it was never assessed. It is NOT a REFERRAL.
- If `evaluation_failure_count` is 1, `confidence_in_recommendation` MUST be MEDIUM at most. NEVER HIGH.
- If `evaluation_failure_count` is 2 or more, `confidence_in_recommendation` MUST be LOW.
- When failures exist, name the affected KSB codes plainly in `overall_rationale` (e.g. "K18 could not be evaluated and should be re-run") and add re-running them to `priority_improvements`.

CONFIDENCE GUIDANCE (when no failures):
- HIGH: KSB results are mostly consistent, per-KSB confidences are mostly HIGH, evidence base is clear, few borderline KSBs.
- MEDIUM: A meaningful number of KSBs are borderline or have MEDIUM confidence; some evidence or referencing ambiguity.
- LOW: Many KSBs are borderline or have LOW confidence; sparse evidence; recommendation could plausibly shift on re-read."""

    try:
        response = client_genai.models.generate_content(
            model="gemini-2.5-flash",
            contents=[prompt],
            config={
                "temperature": 0,
                "response_mime_type": "application/json",
                "response_schema": OverallEvaluationSchema,
            }
        )

        parsed: Optional[OverallEvaluationSchema] = response.parsed
        if parsed is None:
            raise ValueError("Model returned no parsed result")

        evaluation = parsed.model_dump()

    except Exception as e:
        print(f"[generate_overall_evaluation] FAILED: {type(e).__name__}: {e}")
        evaluation = {
            "overall_summary": "Overall evaluation synthesis failed; please rely on the per-KSB results.",
            "overall_rationale": f"The overall recommendation is {overall_recommendation} based on the per-KSB grades and referencing check.",
            "report_strengths": [],
            "priority_improvements": ["Synthesis pass failed; please re-run the assessment."],
            "coherence_rating": "ADEQUATE",
            "evidence_quality_rating": "MIXED",
            "confidence_in_recommendation": "LOW",
        }

    # Deterministic confidence cap based on evaluation failures.
    # This guarantees correctness even if the model ignores the prompt rule.
    if failure_count >= 2:
        evaluation["confidence_in_recommendation"] = "LOW"
    elif failure_count == 1:
        if evaluation.get("confidence_in_recommendation") == "HIGH":
            evaluation["confidence_in_recommendation"] = "MEDIUM"

    return evaluation

# ── Routes ────────────────────────────────────────────────────────────────────

@app.get("/health")
async def health():
    return {"status": "ok"}

@app.get("/modules")
async def get_modules():
    return {k: {"name": v["name"], "ksb_count": len(v["ksbs"])} for k, v in MODULES.items()}

@app.post("/assess")
async def assess(
    file: UploadFile = File(...),
    module: str = Form(...),
    current_user: Optional[CurrentUser] = Depends(get_current_user),
):
    if module not in MODULES:
        raise HTTPException(status_code=400, detail=f"Unknown module: {module}")

    suffix = Path(file.filename).suffix.lower()
    if suffix not in [".pdf", ".docx"]:
        raise HTTPException(status_code=400, detail="Only PDF and DOCX files are supported")

    with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
        tmp.write(await file.read())
        tmp_path = tmp.name

    pdf_path = None

    try:
        # Step 1: Get canonical PDF
        if suffix == ".docx":
            pdf_path = convert_docx_to_pdf(tmp_path)
        else:
            pdf_path = tmp_path

        # Step 2: Read PDF bytes for Gemini multimodal input
        pdf_bytes = Path(pdf_path).read_bytes()

        if len(pdf_bytes) < 1000:
            raise HTTPException(status_code=400, detail="Document appears to be empty or too short")

        if len(pdf_bytes) > 50 * 1024 * 1024:
            raise HTTPException(status_code=400, detail="Document exceeds 50MB size limit")

        # Step 3: Grade each KSB with multimodal PDF
        ksbs = MODULES[module]["ksbs"]
        results = []
        for ksb in ksbs:
            result = grade_ksb(ksb, pdf_bytes)
            results.append(result)

        # Step 4: Check Harvard referencing quality (once per submission)
        referencing = check_referencing(pdf_bytes)

    finally:
        Path(tmp_path).unlink(missing_ok=True)
        if pdf_path and pdf_path != tmp_path:
            Path(pdf_path).unlink(missing_ok=True)

    # Step 5: Compute summary counts from COMPLETED KSBs only
    completed = [r for r in results if r.get("evaluation_status") == "completed"]
    failed = [r for r in results if r.get("evaluation_status") == "failed"]

    merit_count = sum(1 for r in completed if r.get("grade") == "MERIT")
    pass_count = sum(1 for r in completed if r.get("grade") == "PASS")
    referral_count = sum(1 for r in completed if r.get("grade") == "REFERRAL")
    failed_count = len(failed)

    # Overall recommendation is computed from completed KSBs.
    # Failed KSBs do NOT silently force REFERRAL — that would lie about the
    # learner's work. The synthesis caps confidence to MEDIUM/LOW when failures
    # exist, and the UI surfaces them for re-run.
    if not completed:
        overall = "REFERRAL"  # No KSBs evaluable; conservative default
    elif referral_count > 0:
        overall = "REFERRAL"
    elif merit_count > len(completed) / 2:
        overall = "MERIT"
    else:
        overall = "PASS"

    summary = {
        "total": len(results),
        "merit": merit_count,
        "pass": pass_count,
        "referral": referral_count,
        "failed": failed_count,
    }

    # Step 6: Holistic synthesis — produces overall_evaluation block
    overall_evaluation = generate_overall_evaluation(
        overall_recommendation=overall,
        summary=summary,
        referencing=referencing,
        results=results
    )

    return {
        "module": module,
        "module_name": MODULES[module]["name"],
        "overall_recommendation": overall,
        "summary": summary,
        "overall_evaluation": overall_evaluation,
        "referencing": referencing,
        "results": results
    }


# ─── Feedback endpoint ───────────────────────────────────────────────────────

@app.post("/feedback")
async def generate_feedback(
    req: FeedbackRequest,
    current_user: Optional[CurrentUser] = Depends(get_current_user),
):
    results = req.results
    feedback_type = req.feedback_type
    learner_name = req.learner_name

    module_name = results.get("module_name", "Unknown Module")
    overall = results.get("overall_recommendation", "UNKNOWN")
    summary = results.get("summary", {})
    ksb_results = results.get("results", [])

    merit_ksbs   = [r for r in ksb_results if r.get("grade") == "MERIT"]
    pass_ksbs    = [r for r in ksb_results if r.get("grade") == "PASS"]
    referral_ksbs = [r for r in ksb_results if r.get("grade") == "REFERRAL"]

    def ksb_lines(ksbs):
        lines = []
        for r in ksbs:
            strengths = "; ".join(r.get("strengths", []))
            improvements = "; ".join(r.get("improvements", []))
            lines.append(
                f"- {r['ksb_code']} ({r['ksb_title']}): {r.get('rationale', '')} "
                f"Strengths: {strengths}. Areas for development: {improvements}."
            )
        return "\n".join(lines) if lines else "None"

    assessment_summary = f"""
Module: {module_name}
Learner: {learner_name}
Overall Recommendation: {overall}
Total KSBs: {summary.get('total', 0)} | Merit: {summary.get('merit', 0)} | Pass: {summary.get('pass', 0)} | Referral: {summary.get('referral', 0)}

MERIT KSBs:
{ksb_lines(merit_ksbs)}

PASS KSBs:
{ksb_lines(pass_ksbs)}

REFERRAL KSBs (requiring further development):
{ksb_lines(referral_ksbs)}
"""

    type_prompts = {
        "formal_letter": f"""
Write a formal feedback letter addressed to {learner_name} regarding their {module_name} coursework assessment (overall: {overall}).

This is a professional letter that a learner could keep as a formal record of their assessment outcome. It should be clear, respectful, and constructive.

STYLE RULES:
- Write in PLAIN TEXT only. No markdown, no bold, no italics, no asterisks, no underscores, no special formatting
- Do NOT use dashes as punctuation. Use commas, full stops, or semicolons instead
- Keep sentences SHORT and clear. Maximum 25 to 30 words per sentence
- Do NOT use excessive superlatives. Keep praise genuine but measured
- Total length: 400 to 600 words. This is a HARD limit

STRUCTURE:

1. SALUTATION AND OUTCOME (2 to 3 sentences). Open with "Dear {learner_name}," then state the module and the overall assessment outcome clearly and directly. Set a respectful tone.

2. STRENGTHS (one paragraph, 4 to 6 sentences). Acknowledge the strongest areas of the submission. Group MERIT and strong PASS KSBs thematically rather than listing each one individually. Reference 2 to 3 KSB codes naturally within the prose. Be specific about what was done well but keep it concise.

3. AREAS FOR DEVELOPMENT (one paragraph, 4 to 6 sentences). Address REFERRAL KSBs sensitively but honestly. Describe the overall theme of what needs improving (e.g. "practical demonstration of your designs") rather than addressing each referred KSB in its own sentence. You may reference 2 to 3 KSB codes in parentheses to support your point but do NOT write "KSB X requires... KSB Y necessitates... KSB Z requires..." as separate sentences. That is a list, not a paragraph. Explain clearly what is needed without being punitive.

4. CLOSING (2 to 3 sentences). Encourage the learner. Express confidence in their ability to improve. Invite them to seek support from their tutor or assessor. Sign off formally with "Kind regards," followed by "The Assessment Team" on the next line.

WHAT TO AVOID:
- Do NOT write a separate paragraph or bullet point for every KSB
- Do NOT include detailed action plans or step by step guidance (that is what the Action Plan feedback type is for)
- Do NOT use headers, sub-headers, or horizontal rules within the letter
- Do NOT exceed 600 words
- Do NOT use "Sincerely," as the sign off. Use "Kind regards," instead
""",
        "developmental": f"""
Write a developmental summary for {learner_name} based on their {module_name} coursework assessment (overall: {overall}).

This document helps the learner understand their professional development trajectory. It identifies patterns across their work, not individual KSB grades. Think of it as a mentor reflecting on the learner's growth and guiding their next steps.

STYLE RULES:
- Write in PLAIN TEXT only. No markdown, no bold, no italics, no asterisks, no underscores, no special formatting
- Do NOT use dashes as punctuation. Use commas, full stops, or semicolons instead
- Keep sentences SHORT and clear. Maximum 25 to 30 words per sentence
- Do NOT use excessive superlatives. Keep the tone supportive but honest
- Total length: 400 to 600 words. This is a HARD limit

STRUCTURE:

1. OVERVIEW (2 to 3 sentences). State the module, overall outcome, and a brief characterisation of the learner's profile (e.g. "Your work shows a strong conceptual thinker who now needs to build confidence in practical execution").

2. STRENGTHS AS A PRACTITIONER (one paragraph, 4 to 6 sentences). Identify the patterns across their strongest KSBs. Do NOT list each KSB separately. Instead, describe 2 to 3 professional qualities the learner has demonstrated (e.g. "systematic thinking", "strong compliance awareness", "clear stakeholder communication"). Reference KSB codes naturally to support the observations.

3. DEVELOPMENT AREAS (one paragraph, 4 to 6 sentences). Identify the patterns across their weakest KSBs. Again, group thematically. Describe the underlying skill gap rather than restating the rubric criteria (e.g. "bridging the gap between planning and execution" rather than "K25, S15, S19 all had TBD tables"). Be constructive and frame development positively.

4. WHAT THIS MEANS FOR YOUR CAREER (one paragraph, 3 to 4 sentences). Connect the strengths and development areas to the learner's broader professional growth. How do the patterns identified relate to their progression as a data scientist, cloud engineer, or AI practitioner? What should they prioritise in their next 3 to 6 months of professional development?

5. CLOSING (1 to 2 sentences). Warm, encouraging, and forward looking.

WHAT TO AVOID:
- Do NOT write a separate paragraph for every KSB
- Do NOT repeat the same point multiple times across different KSBs
- Do NOT include detailed action steps (that is the Action Plan's job)
- Do NOT use headers or sub-headers within the document
- Do NOT exceed 600 words
""",
        "action_plan": f"""
Write a learner action plan for {learner_name} based on their {module_name} coursework assessment (overall: {overall}).

This is a practical, focused document that tells the learner exactly what to do next. It should feel like a coach giving clear instructions, not an examiner writing a report.

STYLE RULES:
- Write in PLAIN TEXT only. No markdown, no bold, no italics, no asterisks, no underscores, no special formatting
- Do NOT use dashes as punctuation. Use commas, full stops, or semicolons instead
- Keep sentences SHORT and clear. Maximum 25 to 30 words per sentence
- Do NOT use excessive superlatives. Keep the tone warm but measured
- Total length: 400 to 600 words. This is a HARD limit

STRUCTURE:

1. CONTEXT (2 to 3 sentences). State the module, overall outcome, and a one sentence summary of the main theme (e.g. "Your Machine Learning Cloud Computing coursework has received an overall outcome of Referral. Your theoretical work is strong but the main gap is practical demonstration."). Do NOT open with "Dear" or any letter-style salutation. This is an action plan, not a letter. Start directly with the context.

2. PRIORITY ACTIONS (this is the core of the plan). Group REFERRAL KSBs thematically rather than listing each one separately. Write 2 to 3 short paragraphs, each covering a theme (e.g. "Executing your PoC and capturing real results" might cover S15, K25, and S19 together). For each theme:
   - State what needs to happen in plain language
   - Give 1 to 2 concrete steps
   - Suggest a realistic timeframe (e.g. "within 2 to 3 weeks")
   Do NOT write sub-bullets, resource lists, or multi-level nested structures. Keep it direct.

3. QUICK WINS (one short paragraph). For the strongest PASS KSBs, suggest 2 to 3 brief enhancements that would push toward Merit. Group them thematically. One sentence per suggestion is enough.

4. CLOSING (1 to 2 sentences). Acknowledge the learner's strengths briefly and encourage them to reach out for support.

WHAT TO AVOID:
- Do NOT write a separate numbered action item for every single KSB
- Do NOT include "Suggested Resources" or "Suggested Approaches" sub-sections
- Do NOT use headers, sub-headers, or horizontal rules
- Do NOT repeat the same improvement point across multiple KSBs (e.g. "populate TBD tables" only needs saying once)
- Do NOT exceed 600 words
""",
        "brief_summary": f"""
Write a brief assessment summary for {learner_name}'s {module_name} coursework (overall: {overall}).

This is the shortest feedback format. It is designed to be shared quickly with the learner or their employer as a snapshot of the assessment outcome. Think of it as an executive summary.

STYLE RULES:
- Write in PLAIN TEXT only. No markdown, no bold, no italics, no asterisks, no underscores, no special formatting
- Do NOT use dashes as punctuation. Use commas, full stops, or semicolons instead
- Keep sentences SHORT and clear. Maximum 25 to 30 words per sentence
- Do NOT use excessive superlatives
- Total length: 150 to 250 words maximum. This is a HARD limit. Brevity is the entire point of this format

STRUCTURE (3 short paragraphs, no headers):

1. OUTCOME (2 to 3 sentences). State the module, overall outcome, and the EXACT grade breakdown from the assessment data. Use the precise numbers provided in the summary section (total, merit, pass, referral). Do NOT guess or calculate these yourself. Copy them directly from the data.

2. KEY THEMES (3 to 4 sentences). One or two sentences on what was done well, grouped thematically. One or two sentences on the main development area, also grouped thematically. Reference 2 to 3 KSB codes at most.

3. NEXT STEP (1 to 2 sentences). A single clear recommendation for what the learner should focus on next.

WHAT TO AVOID:
- Do NOT list individual KSBs with descriptions
- Do NOT include detailed guidance or action steps
- Do NOT exceed 250 words. If the output is longer than 3 short paragraphs, it is too long
""",
        "tag_feedback": f"""
Write feedback for {learner_name} on their {module_name} coursework (overall: {overall}) using the TAG model from QA Apprenticeships.

TAG stands for TELL, ASK, GIVE — but do NOT use these as section headers. Instead, weave them naturally into flowing prose, the way a real Digital Learning Consultant (DLC) would write feedback on a learner's activity submission.

STYLE — this is critical:
- Write in natural, warm, conversational paragraphs — like a real person talking to the learner
- DO NOT write bullet points, numbered lists, or per-KSB breakdowns
- DO NOT exhaustively cover every single KSB — pick the 3–5 most important themes and weave in KSB codes naturally (e.g. "your work on storage architectures (S1) and data quality (S17) showed...")
- Group related KSBs together thematically rather than addressing each one individually
- Total length: approximately 400–600 words (roughly one page). This is a HARD limit — do not exceed it
- Tone: supportive, personal, encouraging — like a coach, not an examiner

BALANCE — this is equally critical:
- TELL should be roughly ONE SHORT PARAGRAPH (4–6 sentences). Do not list every strength — pick the 2–3 most impressive things and praise them specifically. Less is more.
- ASK should be the LONGEST section (roughly 40% of the feedback). This is where the real developmental value is. Write a full paragraph of 3–5 reflective questions woven into natural prose.
- GIVE should be ONE PARAGRAPH of concise, actionable guidance (4–6 sentences). Brief and practical — not a full action plan.
- The greeting and closing are short — 1–2 sentences each.

STRUCTURE (use these as your guide, not as visible headers):

1. GREETING — One warm sentence. If a real name is provided, use "Hi {learner_name}, thank you for your submission..." If the name is "the learner", just write "Hi, thank you for your submission..." without using "the learner" as a name. State the overall outcome simply.

2. TELL — One short paragraph of specific praise. Pick the 2–3 strongest areas, group them thematically, reference evidence. Do NOT individually address every PASS and MERIT KSB. Keep it focused and genuine.

3. ASK — This is the heart of the feedback. Transition naturally into reflective questions. These must be:
   - Specific to the learner's actual work, not generic (e.g. "How could you take your benchmarking plan for CPU vs GPU and run it to capture actual training times and costs?" NOT "What metrics could you capture?")
   - Tied to workplace application (e.g. "How would you present these results to your line manager to justify the infrastructure spend?")
   - A mix of stretch questions for PASS KSBs and gap-identification questions for REFERRAL KSBs
   - Connected to wider skills where natural: literacy (report structure, clarity), numeracy (metrics, cost analysis), digital skills (cloud tooling, dashboards)
   Write 3–5 questions flowing naturally in a paragraph, not as a numbered list.

4. GIVE — One concise paragraph of practical IAG (Information, Advice, Guidance). For REFERRAL KSBs: state briefly what's needed (e.g. "The main thing to focus on is turning your excellent designs into demonstrated evidence — screenshots of executed SageMaker jobs, actual metrics from training runs, and a working code repository"). For the strongest PASS KSBs: one sentence suggesting what would push toward Merit. Keep it brief and actionable.

5. CLOSING — End warmly and personally, like a real DLC would: "Looking forward to seeing your next submission, keep up the great work!" or "I'm really looking forward to seeing these designs come to life in your next iteration." Do NOT end with a generic "Best regards,". Make it feel human. If the name is "the learner", do NOT use it in the closing sentence.

WHAT TO AVOID:
- Do NOT write a structured report with headers, sub-headers, and bullet lists
- Do NOT address every KSB individually — synthesise and group
- Do NOT use phrases like "Regarding K16..." or "For S15..." as paragraph openers
- Do NOT exceed 600 words — brevity is quality
- Do NOT include meta-commentary like "This follows the TAG model..."
- Do NOT let the TELL section dominate — if it's longer than the ASK section, you've got the balance wrong
- Do NOT end with "Best regards," — end with a warm, personalised sentence

FORMATTING AND STYLE RULES:
- Write in PLAIN TEXT only. No markdown, no bold, no italics, no asterisks, no underscores, no special formatting characters whatsoever
- Do NOT use dashes (—, –, -) as punctuation mid-sentence. Use commas, full stops, or semicolons instead
- Do NOT use excessive superlatives. Vary your praise vocabulary and keep it measured. Words like "remarkable", "incredible", "exceptional", "superb", "fantastic" should not all appear in the same piece of feedback. Use 1-2 at most
- Keep sentences SHORT and clear. Maximum 25-30 words per sentence. If a sentence has more than one comma, break it into two sentences
- Write the way a person would speak to someone face to face: clear, direct, and easy to follow
""",
    }

    type_prompt = type_prompts.get(feedback_type, type_prompts["brief_summary"])

    full_prompt = f"""
You are an expert academic assessor writing feedback for an apprenticeship programme.
Based on the following assessment data, {type_prompt}

ASSESSMENT DATA:
{assessment_summary}

Important:
- Write ONLY the feedback document itself — no preamble, no meta-commentary
- Do not include phrases like "Here is the feedback" or "As requested"
- Make it specific to the actual KSB results provided — do not be generic
- Use the learner's name ({learner_name}) naturally throughout. If the name is "the learner", do not write "Dear the learner" or "Hi the learner". Instead use "Dear Learner" or "Hi there" as appropriate for the format
- Write in British English throughout (e.g. organisation not organization, utilisation not utilization, behaviour not behavior, analyse not analyze, colour not color, programme not program, centre not center, defence not defense, practise not practice for the verb)
"""

    try:
        response = client_genai.models.generate_content(
            model="gemini-2.5-flash",
            contents=full_prompt,
        )
        return {"feedback": response.text}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Feedback generation failed: {str(e)}")
