"""Comprehensive triage seed — one of every triage state, bundle shape, and edge case.

Run:  make seed   (resets the dev database first)
      make demo   (throwaway database + instance; see scripts/demo/instance.py)

Bundles seeded (all scoped to ADV-024-A / ADV-031-B / ADV-100-X)
─────────────────────────────────────────────────────────────────
 1  CLEAN         All docs confirmed; Confirm bundle → active; proceeding chip visible
 2  PARTIAL       First doc ✓, others still need review; CTA disabled; suggested_case_id chip;
                 a bundle with a proceeding and one document without it ("1 of 3 without a proceeding")
 3  FRESH         All need review; all 4 pipeline states across 4 docs
 4  PROOF_PILL    ATTACHES_AS_PROOF edge → [proof] badge; ActionItem parked under _TRIAGE
 5  MULTI_ROOT    One email → 2 cover-letter subtrees (Bundle A / Bundle B segmentation)
 6  DEEP_NEST     Cover → child → grandchild (depth-2 L-connector indentation)
 7  CRITICAL_SCAN CRITICAL ruling via scanner; floats to top of feed; ai_summary=failed pill
 8  LOW_CONF      UNKNOWN originator; all-low extraction_confidence; all fields expanded
 9  REACTIONS     All four UserReactionType values pre-seeded on docs
10  SYNTHETIC     Loose doc (no batch) → synthetic bundle
11  CONFIRMED     batch.status=CONFIRMED → must NOT appear in triage feed
"""

import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parent.parent))

from app.config import SessionLocal, engine
from app.models.database import (
    ActionItem,
    AppSettings,
    Base,
    Case,
    CaseStatus,
    Claim,
    ClaimEvidence,
    Conversation,
    ConversationMessage,
    Document,
    DocumentPin,
    DocumentRelationship,
    DocumentRole,
    DocumentType,
    Entity,
    HomeBriefing,
    IngestBatch,
    IngestBatchSourceType,
    IngestBatchStatus,
    LegalCost,
    OriginatorType,
    Proceeding,
    SignificanceTier,
    UserReaction,
)
from app.models.enums import (
    ActionItemStatus,
    ActionItemType,
    ClaimEvidenceRole,
    ClaimStatus,
    ClaimType,
    CostCategory,
    CostStatus,
    EntityType,
    Jurisdiction,
    PipelineState,
    ProceedingCourtLevel,
    ProceedingStatus,
    RelationshipConfidence,
    RelationshipType,
    UserReactionType,
)
from app.services.case_service import UNPROJECTED_RECOMPUTED_KEY

Base.metadata.create_all(bind=engine, checkfirst=True)

from alembic import command as _alembic_command
from alembic.config import Config as _AlembicConfig

_alembic_command.stamp(_AlembicConfig("alembic.ini"), "head")

db = SessionLocal()
now = datetime.now(UTC).replace(second=0, microsecond=0)

# ── Bootstrap admin (owns seeded UserReactions — user_id is NOT NULL) ──────
from app.models.enums import UserRole
from app.services import auth_service

_admin = auth_service.get_user_by_email(db, "admin@localhost")
if _admin is None:
    _admin = auth_service.create_user(
        db,
        email="admin@localhost",
        password="devpassword123",
        role=UserRole.ADMIN,
        display_name="Administrator",
    )
    db.commit()
auth_service.set_bootstrap_admin_id(db, _admin.id)
db.commit()

# ── Idempotency: remove prior seed data ────────────────────────────────────
# Delete in dependency order so FK constraints aren't violated.
SEED_CASE_IDS = ["_TRIAGE", "ADV-024-A", "ADV-031-B", "ADV-100-X"]

# FK-safe deletion order: children before parents.
# Wave 2A: claims are global. Find seed-case claims via the join through
# their evidence documents, then delete the evidence first, then the claims.
_seed_doc_ids = db.query(Document.id).filter(Document.case_id.in_(SEED_CASE_IDS))
_seed_claim_ids = (
    db.query(Claim.id)
    .join(ClaimEvidence, ClaimEvidence.claim_id == Claim.id)
    .join(Document, Document.id == ClaimEvidence.document_id)
    .filter(Document.case_id.in_(SEED_CASE_IDS))
    .distinct()
)
db.query(ClaimEvidence).filter(ClaimEvidence.claim_id.in_(_seed_claim_ids)).delete(
    synchronize_session=False
)
db.query(Claim).filter(Claim.id.in_(_seed_claim_ids)).delete(synchronize_session=False)
db.query(DocumentRelationship).filter(
    DocumentRelationship.from_document_id.in_(_seed_doc_ids)
).delete(synchronize_session=False)
db.query(UserReaction).filter(UserReaction.document_id.in_(_seed_doc_ids)).delete(
    synchronize_session=False
)
db.query(DocumentPin).filter(DocumentPin.document_id.in_(_seed_doc_ids)).delete(
    synchronize_session=False
)
db.query(LegalCost).filter(LegalCost.case_id.in_(SEED_CASE_IDS)).delete(
    synchronize_session=False
)
db.query(Entity).filter(Entity.case_id.in_(SEED_CASE_IDS)).delete(
    synchronize_session=False
)
_seed_conv_ids = db.query(Conversation.id).filter(
    Conversation.scope_type == "case", Conversation.scope_id.in_(SEED_CASE_IDS)
)
db.query(ConversationMessage).filter(
    ConversationMessage.conversation_id.in_(_seed_conv_ids)
).delete(synchronize_session=False)
db.query(Conversation).filter(
    Conversation.scope_type == "case", Conversation.scope_id.in_(SEED_CASE_IDS)
).delete(synchronize_session=False)
db.query(ActionItem).filter(ActionItem.case_id.in_(SEED_CASE_IDS)).delete(
    synchronize_session=False
)
db.query(Document).filter(Document.case_id.in_(SEED_CASE_IDS)).delete(
    synchronize_session=False
)
db.query(IngestBatch).filter(IngestBatch.case_id.in_(SEED_CASE_IDS)).delete(
    synchronize_session=False
)
# Orphaned batches (case_id=None) from previous runs — identified by subject prefix.
db.query(IngestBatch).filter(IngestBatch.subject.like("[SEED]%")).delete(
    synchronize_session=False
)
db.query(Proceeding).filter(Proceeding.case_id.in_(SEED_CASE_IDS)).delete(
    synchronize_session=False
)
db.query(Case).filter(Case.id.in_(SEED_CASE_IDS)).delete(synchronize_session=False)
db.commit()

# ── Cases ──────────────────────────────────────────────────────────────────
triage_inbox = Case(
    id="_TRIAGE",
    title="Triage Inbox",
    status=CaseStatus.INTAKE,
    jurisdiction=Jurisdiction.DE,
)
case_a = Case(
    id="ADV-024-A",
    title="Vane v. Vane — Elternsorge AG Hamburg",
    status=CaseStatus.DISCOVERY,
    jurisdiction=Jurisdiction.DE,
)
case_b = Case(
    id="ADV-031-B",
    title="Meridian Holdings v. Stadtplanung Berlin",
    status=CaseStatus.PRE_TRIAL,
    jurisdiction=Jurisdiction.DE,
)
case_c = Case(
    id="ADV-100-X",
    title="DataBreach GmbH — Corporate Litigation",
    status=CaseStatus.DISCOVERY,
    jurisdiction=Jurisdiction.DE,
)
db.add_all([triage_inbox, case_a, case_b, case_c])
db.commit()

# ── Proceedings ────────────────────────────────────────────────────────────
proc_a = Proceeding(
    case_id="ADV-024-A",
    court_name="Amtsgericht Hamburg",
    court_level=ProceedingCourtLevel.AG,
    subject_matter="§ 1671 BGB — Elterliche Sorge",
    az_court="003 F 426/25",
    status=ProceedingStatus.ACTIVE,
    started_at=now - timedelta(days=180),
)
proc_a2 = Proceeding(
    case_id="ADV-024-A",
    court_name="Oberlandesgericht Hamburg",
    court_level=ProceedingCourtLevel.OLG,
    subject_matter="§ 58 FamFG — Beschwerde gegen Sorgerechtsregelung",
    az_court="2 UF 87/26",
    status=ProceedingStatus.ACTIVE,
    started_at=datetime(2026, 5, 10),
)
proc_b = Proceeding(
    case_id="ADV-031-B",
    court_name="Landgericht Berlin",
    court_level=ProceedingCourtLevel.LG,
    subject_matter="§ 823 BGB — Schadensersatz",
    az_court="14 O 123/25",
    status=ProceedingStatus.ACTIVE,
    started_at=now - timedelta(days=90),
)
db.add_all([proc_a, proc_a2, proc_b])
db.commit()


# ── Bundle helpers ──────────────────────────────────────────────────────────


def make_batch(
    source_type,
    subject,
    *,
    case_id=None,
    proceeding_id=None,
    status=IngestBatchStatus.OPEN,
    sender_email=None,
    days_ago=1,
):
    batch = IngestBatch(
        source_type=source_type,
        subject=f"[SEED] {subject}",
        case_id=case_id,
        proceeding_id=proceeding_id,
        status=status,
        sender_email=sender_email,
        received_at=now - timedelta(days=days_ago),
    )
    db.add(batch)
    db.flush()
    return batch


def make_doc(
    title,
    *,
    batch,
    role=DocumentRole.COVER_LETTER,
    originator=OriginatorType.COURT,
    sender="gericht@ag-hamburg.de",
    case_id="_TRIAGE",
    proceeding_id=None,
    parent_id=None,
    needs_review=True,
    review_reasons=None,
    significance=SignificanceTier.INFORMATIONAL,
    court_relay=False,
    attributed_originator=None,
    doc_type=DocumentType.RELAY,
    ai_summary=None,
    key_passages=None,
    cost_candidates=None,
    extraction_confidence=None,
    days_ago=1,
):
    if review_reasons is None:
        review_reasons = ["missing_case_id"] if needs_review else []
    if extraction_confidence is None:
        extraction_confidence = {
            "sender": "high",
            "date": "high",
            "case_id": "high",
            "originator": "high",
        }

    doc = Document(
        title=title,
        content=_content(title, originator, sender),
        case_id=case_id,
        proceeding_id=proceeding_id,
        ingest_batch_id=batch.id if batch else None,
        parent_id=parent_id,
        role=role,
        originator_type=originator,
        sender=sender,
        received_date=now - timedelta(days=days_ago),
        needs_review=needs_review,
        review_reasons=review_reasons,
        significance_tier=significance,
        court_relay=court_relay,
        attributed_originator=attributed_originator,
        document_type=doc_type,
        ai_summary=ai_summary,
        key_passages=key_passages,
        cost_candidates=cost_candidates,
        extraction_confidence=extraction_confidence,
        ingest_date=now - timedelta(days=days_ago),
    )
    db.add(doc)
    db.flush()
    return doc


def _content(title, originator, sender):
    # German Legal Content Templates
    COURT_TEMPLATE = f"""# {title}
**AKTENZEICHEN:** 003 F 426/25
**DATUM:** {datetime.now().strftime("%d.%m.%Y")}

## BESCHLUSS
In der Familiensache **Vane ./. Vane** wegen elterlicher Sorge wird gemäß § 1671 BGB folgendes beschlossen:

1. Die elterliche Sorge für das gemeinsame Kind **Lukas Vane** wird der Kindesmutter zur alleinigen Ausübung übertragen.
2. Die Kosten des Verfahrens werden gegeneinander aufgehoben.
3. Der Verfahrenswert wird auf 3.000,00 EUR festgesetzt.

### GRÜNDE
Die Parteien sind die gemeinsam sorgeberechtigten Eltern des betroffenen Kindes. Die Trennung erfolgte im Januar 2025. Seither lebt das Kind im Haushalt der Mutter. Ein Einvernehmen über die Ausübung der Sorge konnte nicht erzielt werden...

> "Eine Aufhebung der gemeinsamen Sorge ist erforderlich, da die Kommunikation der Eltern nachhaltig gestört ist."
"""

    LAWYER_TEMPLATE = f"""# {title}
**AN DIE GEGENSEITE**
**UNSER ZEICHEN:** 8124/25 HB

## KLAGEERWIDERUNG
In dem Rechtsstreit **Meridian Holdings ./. Stadtplanung Berlin** nehmen wir Bezug auf die Klageschrift vom 10.02.2026.

Es wird beantragt:
**DIE KLAGE ABZUWEISEN.**

### BEGRÜNDUNG
Die Klägerin verkennt die Rechtslage hinsichtlich der Erschließungspflicht nach § 123 BauGB. Die behaupteten Mängel im Bebauungsplan liegen nicht vor. Insbesondere wurde das Gutachten der Gegenseite (Anlage K1) methodisch fehlerhaft erstellt...

Streitwert: **120.000,00 EUR**
"""

    REPORT_TEMPLATE = f"""# {title}
**JUGENDAMT HAMBURG-MITTE**
**FACHBEREICH:** Sozialer Dienst

## BERICHT FÜR DAS FAMILIENGERICHT
Gemäß § 50 SGB VIII nimmt das Jugendamt zur Frage der elterlichen Sorge Stellung.

Das Kind Lukas macht einen aufgeweckten und altersgemäß entwickelten Eindruck. Die Bindung zu beiden Elternteilen ist als stabil einzustufen. Dennoch zeigen sich im Gespräch mit den Eltern erhebliche Defizite in der Kooperationsfähigkeit...

**EMPFEHLUNG:**
Es wird empfohlen, die Entscheidung über die Sorge bis zum Abschluss der Erziehungsberatung auszusetzen.
"""

    if originator == OriginatorType.COURT:
        return COURT_TEMPLATE
    elif originator == OriginatorType.OPPOSING:
        return LAWYER_TEMPLATE
    elif originator == OriginatorType.THIRD_PARTY:
        return REPORT_TEMPLATE
    else:
        return f"# {title}\n\nStandard-Dokumententext für {sender}."


# ═══════════════════════════════════════════════════════════════════════════
# BUNDLE 1 — CLEAN: all docs confirmed, Confirm bundle → active
#   Tests: enabled CTA, suggested_case_id chip [ADV-024-A?], proceeding chip
# ═══════════════════════════════════════════════════════════════════════════
b1 = make_batch(
    IngestBatchSourceType.EMAIL,
    "AG Hamburg — Gerichtsbeschluss (alle Metadaten bestätigt)",
    sender_email="geschaeftsstelle@ag-hamburg.de",
    days_ago=3,
)

b1_cover = make_doc(
    "Begleitschreiben AG Hamburg — Beschluss §1671",
    batch=b1,
    role=DocumentRole.COVER_LETTER,
    originator=OriginatorType.COURT,
    sender="geschaeftsstelle@ag-hamburg.de",
    case_id="ADV-024-A",  # AI already suggested this case
    needs_review=False,
    review_reasons=[],
    significance=SignificanceTier.INFORMATIONAL,
    court_relay=True,
    attributed_originator="court",
    doc_type=DocumentType.RELAY,
    ai_summary={
        "legal_significance": "Gerichtliche Zustellung eines Beschlusses nach §1671 BGB.",
        "required_action": "Stellungnahme binnen zwei Wochen einreichen.",
        "financial_impact": "Keine direkten Kostenauswirkungen.",
    },
    key_passages=[
        {
            "text": "Stellungnahme binnen zwei Wochen",
            "rationale": "Response deadline",
            "span": [0, 30],
        },
    ],
)

b1_ruling = make_doc(
    "Beschluss AG Hamburg — Elterliche Sorge §1671 BGB",
    batch=b1,
    role=DocumentRole.ENCLOSURE,
    originator=OriginatorType.COURT,
    sender="geschaeftsstelle@ag-hamburg.de",
    case_id="ADV-024-A",
    parent_id=b1_cover.id,
    needs_review=False,
    review_reasons=[],
    significance=SignificanceTier.CRITICAL,
    doc_type=DocumentType.RULING,
    ai_summary={
        "legal_significance": "Beschluss über elterliche Sorge. Entscheidung zugunsten der Mutter.",
        "required_action": "Frist zur Beschwerde: 4 Wochen ab Zustellung (§63 FamFG).",
        "financial_impact": "Gerichtskosten EUR 231,00.",
    },
    key_passages=[
        {
            "text": "Die elterliche Sorge wird der Mutter übertragen",
            "rationale": "Core ruling",
            "span": [0, 52],
        },
        {
            "text": "Frist zur Beschwerde: 4 Wochen",
            "rationale": "Deadline",
            "span": [100, 130],
        },
    ],
    cost_candidates=[
        {"type": "amount", "value": 231.00, "context": "Gerichtskosten EUR 231,00"},
    ],
)

# Wire the batch proceeding so the proceeding chip renders
b1.proceeding_id = proc_a.id
# Wire the confirmed ADV-024-A docs into the proceeding so Phase 8 graph picks them up
b1_cover.proceeding_id = proc_a.id
b1_ruling.proceeding_id = proc_a.id
db.flush()

db.add(
    ActionItem(
        case_id="ADV-024-A",
        source_document_id=b1_cover.id,
        title="Stellungnahme zum Beschluss §1671",
        description="Stellungnahme binnen zwei Wochen auf den Beschluss einreichen.",
        due_date=now + timedelta(days=14),
        action_type=ActionItemType.DEADLINE,
        status=ActionItemStatus.OPEN,
    )
)
db.commit()


# ═══════════════════════════════════════════════════════════════════════════
# BUNDLE 2 — PARTIAL: first doc confirmed ✓, two still need review
#   Tests: mixed card states, CTA disabled (2 docs), suggested_case_id chip
# ═══════════════════════════════════════════════════════════════════════════
b2 = make_batch(
    IngestBatchSourceType.EMAIL,
    "Kanzlei Müller — Klageerwiderung + Anlagen (teilweise bestätigt)",
    sender_email="mueller@kanzlei-gegenseite.de",
    proceeding_id=proc_a.id,
    days_ago=1,
)

b2_cover = make_doc(
    "Begleitschreiben AG Hamburg — Klageerwiderung",
    batch=b2,
    role=DocumentRole.COVER_LETTER,
    originator=OriginatorType.COURT,
    sender="geschaeftsstelle@ag-hamburg.de",
    case_id="ADV-024-A",  # suggested by AI
    proceeding_id=proc_a.id,
    needs_review=False,
    review_reasons=[],
    significance=SignificanceTier.INFORMATIONAL,
    court_relay=True,
    attributed_originator="Dr. Müller, Rechtsanwalt",
    doc_type=DocumentType.RELAY,
)

b2_statement = make_doc(
    "Klageerwiderung — Dr. Müller für Beklagten",
    batch=b2,
    role=DocumentRole.ENCLOSURE,
    originator=OriginatorType.OPPOSING,
    sender=None,  # missing_sender
    case_id="ADV-024-A",
    parent_id=b2_cover.id,
    needs_review=True,
    # In the case but in none of its proceedings: the bundle row counts it.
    review_reasons=["missing_sender", "missing_proceeding"],
    significance=SignificanceTier.SIGNIFICANT,
    doc_type=DocumentType.STATEMENT,
    extraction_confidence={
        "sender": "low",
        "date": "high",
        "case_id": "high",
        "originator": "high",
    },
    cost_candidates=[
        {"type": "amount", "value": 5000.00, "context": "Streitwert: 5.000,00 EUR"},
        {
            "type": "rvg_position",
            "value": "Nr. 3100 VV RVG",
            "context": "Verfahrensgebühr",
        },
    ],
)

b2_annex = make_doc(
    "Anlage B1 — Kindergarten-Quittungen",
    batch=b2,
    role=DocumentRole.ENCLOSURE,
    originator=OriginatorType.OPPOSING,
    sender="mueller@kanzlei-gegenseite.de",
    case_id="_TRIAGE",  # AI didn't catch the case here
    parent_id=b2_cover.id,
    needs_review=True,
    review_reasons=["missing_case_id", "missing_received_date"],
    significance=SignificanceTier.INFORMATIONAL,
    doc_type=DocumentType.ANNEX,
    extraction_confidence={
        "sender": "medium",
        "date": "low",
        "case_id": "low",
        "originator": "medium",
    },
)
db.commit()


# ═══════════════════════════════════════════════════════════════════════════
# BUNDLE 3 — FRESH: all need review, all 4 pipeline states visible
#   Tests: ⏳ pending / ⚙ AI processing / ✓ ready / ⚠ failed
# ═══════════════════════════════════════════════════════════════════════════
b3 = make_batch(
    IngestBatchSourceType.EMAIL,
    "LG Berlin — Klageschrift (frische Einlieferung, alle Pipelines sichtbar)",
    sender_email="eingang@lg-berlin.de",
    days_ago=0,
)

b3_cover = make_doc(
    "Begleitschreiben LG Berlin — Klageschrift eingegangen",
    batch=b3,
    role=DocumentRole.COVER_LETTER,
    originator=OriginatorType.COURT,
    sender="eingang@lg-berlin.de",
    case_id="_TRIAGE",
    needs_review=True,
    review_reasons=["missing_case_id"],
    significance=SignificanceTier.INFORMATIONAL,
    court_relay=True,
    doc_type=DocumentType.RELAY,
    # ⏳ pending: ingest not yet run
)

b3_motion = make_doc(
    "Klageschrift — Meridian Holdings v. Stadtplanung",
    batch=b3,
    role=DocumentRole.ENCLOSURE,
    originator=OriginatorType.OWN,
    sender="kanzlei@sanctuary-counsel.de",
    case_id="_TRIAGE",
    parent_id=b3_cover.id,
    needs_review=True,
    review_reasons=["missing_case_id"],
    significance=SignificanceTier.CRITICAL,
    doc_type=DocumentType.MOTION,
    # ⚙ AI processing: docling done, AI not yet
)

b3_exhibit = make_doc(
    "Anlage K1 — Bebauungsplan-Gutachten",
    batch=b3,
    role=DocumentRole.ENCLOSURE,
    originator=OriginatorType.THIRD_PARTY,
    sender="gutachter@stadtplanung.de",
    case_id="_TRIAGE",
    parent_id=b3_motion.id,
    needs_review=True,
    review_reasons=["missing_case_id"],
    significance=SignificanceTier.SIGNIFICANT,
    doc_type=DocumentType.REPORT,
    # ✓ ready: full pipeline done
    ai_summary={
        "legal_significance": "Sachverständigengutachten zum Bebauungsplan.",
        "required_action": "Auf Aussagen zur Erschließung eingehen.",
        "financial_impact": "Streitwert ca. EUR 120.000.",
    },
    key_passages=[
        {
            "text": "Der Bebauungsplan verstößt gegen §34 BauGB",
            "rationale": "Key legal finding",
            "span": [0, 44],
        },
    ],
)

b3_invoice = make_doc(
    "Kostenrechnung Gericht — Einreichungsgebühr",
    batch=b3,
    role=DocumentRole.ENCLOSURE,
    originator=OriginatorType.COURT,
    sender="eingang@lg-berlin.de",
    case_id="_TRIAGE",
    needs_review=True,
    review_reasons=["missing_case_id"],
    significance=SignificanceTier.ADMINISTRATIVE,
    doc_type=DocumentType.INVOICE,
    # ⚠ failed: ingestion error
)
db.commit()


# ═══════════════════════════════════════════════════════════════════════════
# BUNDLE 4 — PROOF_PILL: ATTACHES_AS_PROOF edge + ActionItem cascade test
#   Tests: [proof] badge on annex; ActionItem(case_id=_TRIAGE) → cascades on confirm
# ═══════════════════════════════════════════════════════════════════════════
b4 = make_batch(
    IngestBatchSourceType.EMAIL,
    "Anwalt Schneider — Stellungnahme + Beweis-Anlage",
    sender_email="schneider@kanzlei-schneider.de",
    days_ago=2,
)

b4_cover = make_doc(
    "Begleitschreiben LG Berlin — Stellungnahme Beklagter",
    batch=b4,
    role=DocumentRole.COVER_LETTER,
    originator=OriginatorType.COURT,
    sender="eingang@lg-berlin.de",
    case_id="_TRIAGE",
    needs_review=True,
    review_reasons=["missing_case_id"],
    court_relay=True,
    significance=SignificanceTier.INFORMATIONAL,
    doc_type=DocumentType.RELAY,
)

b4_statement = make_doc(
    "Stellungnahme Beklagter — Schneider",
    batch=b4,
    role=DocumentRole.ENCLOSURE,
    originator=OriginatorType.OPPOSING,
    sender="schneider@kanzlei-schneider.de",
    case_id="_TRIAGE",
    parent_id=b4_cover.id,
    needs_review=True,
    review_reasons=["missing_case_id"],
    significance=SignificanceTier.SIGNIFICANT,
    doc_type=DocumentType.STATEMENT,
    key_passages=[
        {
            "text": "Der Beklagte war am 10.01.2026 ortsabwesend",
            "rationale": "Contested fact",
            "span": [0, 44],
        },
    ],
)

b4_proof = make_doc(
    "Anlage S1 — Reisekostenabrechnung als Nachweis",
    batch=b4,
    role=DocumentRole.ENCLOSURE,
    originator=OriginatorType.OPPOSING,
    sender="schneider@kanzlei-schneider.de",
    case_id="_TRIAGE",
    parent_id=b4_cover.id,
    needs_review=True,
    review_reasons=["missing_case_id"],
    significance=SignificanceTier.INFORMATIONAL,
    doc_type=DocumentType.ANNEX,
    extraction_confidence={
        "sender": "medium",
        "date": "medium",
        "case_id": "low",
        "originator": "medium",
    },
    cost_candidates=[
        {"type": "amount", "value": 342.50, "context": "Reisekosten 342,50 EUR"},
    ],
)

db.add(
    DocumentRelationship(
        from_document_id=b4_statement.id,
        to_document_id=b4_proof.id,
        relationship_type=RelationshipType.ATTACHES_AS_PROOF,
        confidence=RelationshipConfidence.AI_DETECTED,
    )
)

# ActionItem parked under _TRIAGE — should cascade on bundle confirm
db.add(
    ActionItem(
        case_id="_TRIAGE",
        source_document_id=b4_cover.id,
        title="Erwiderung auf Stellungnahme Schneider",
        description="Frist zur Gegendarstellung: 2 Wochen.",
        due_date=now + timedelta(days=14),
        action_type=ActionItemType.DEADLINE,
        status=ActionItemStatus.OPEN,
    )
)
db.commit()


# ═══════════════════════════════════════════════════════════════════════════
# BUNDLE 5 — MULTI_ROOT: one email, two cover-letter subtrees
#   Tests: two cover-letter subtrees → two groups → Bundle A / Bundle B labels
# ═══════════════════════════════════════════════════════════════════════════
b5 = make_batch(
    IngestBatchSourceType.EMAIL,
    "AG Hamburg — Klageerwiderung + Jugendamtsbericht (eine E-Mail, zwei Gruppen)",
    sender_email="geschaeftsstelle@ag-hamburg.de",
    days_ago=0,
)

# Root A: Klageerwiderung group
b5_cover_a = make_doc(
    "Begleitschreiben A — Klageerwiderung",
    batch=b5,
    role=DocumentRole.COVER_LETTER,
    originator=OriginatorType.COURT,
    sender="geschaeftsstelle@ag-hamburg.de",
    case_id="_TRIAGE",
    needs_review=True,
    review_reasons=["missing_case_id"],
    court_relay=True,
    attributed_originator="Dr. Müller, Rechtsanwalt",
    significance=SignificanceTier.INFORMATIONAL,
    doc_type=DocumentType.RELAY,
)

b5_statement = make_doc(
    "Klageerwiderung Beklagter — Dr. Müller",
    batch=b5,
    role=DocumentRole.ENCLOSURE,
    originator=OriginatorType.OPPOSING,
    sender="mueller@kanzlei-gegenseite.de",
    case_id="_TRIAGE",
    parent_id=b5_cover_a.id,
    needs_review=True,
    review_reasons=["missing_case_id"],
    significance=SignificanceTier.SIGNIFICANT,
    doc_type=DocumentType.STATEMENT,
    key_passages=[
        {
            "text": "§1671 BGB ist nicht gerechtfertigt",
            "rationale": "Core legal argument",
            "span": [0, 34],
        },
    ],
)

b5_annex = make_doc(
    "Anlage K1 — Betreuungsrechnung",
    batch=b5,
    role=DocumentRole.ENCLOSURE,
    originator=OriginatorType.OPPOSING,
    sender="mueller@kanzlei-gegenseite.de",
    case_id="_TRIAGE",
    parent_id=b5_cover_a.id,
    needs_review=True,
    review_reasons=["missing_case_id"],
    significance=SignificanceTier.INFORMATIONAL,
    doc_type=DocumentType.ANNEX,
    cost_candidates=[
        {"type": "amount", "value": 505.00, "context": "Betreuungskosten 505,00 EUR"},
    ],
)

# Root B: Jugendamtsbericht group (separate subtree in same batch)
b5_cover_b = make_doc(
    "Begleitschreiben B — Jugendamtsbericht",
    batch=b5,
    role=DocumentRole.COVER_LETTER,
    originator=OriginatorType.COURT,
    sender="geschaeftsstelle@ag-hamburg.de",
    case_id="_TRIAGE",
    needs_review=True,
    review_reasons=["missing_case_id"],
    court_relay=True,
    attributed_originator="Jugendamt Hamburg",
    significance=SignificanceTier.ADMINISTRATIVE,
    doc_type=DocumentType.RELAY,
)

b5_report = make_doc(
    "Jugendamtsbericht — Kindeswohl §50 SGB VIII",
    batch=b5,
    role=DocumentRole.ENCLOSURE,
    originator=OriginatorType.THIRD_PARTY,
    sender="jugendamt@hamburg.de",
    case_id="_TRIAGE",
    parent_id=b5_cover_b.id,
    needs_review=True,
    review_reasons=["missing_case_id"],
    significance=SignificanceTier.SIGNIFICANT,
    doc_type=DocumentType.REPORT,
    key_passages=[
        {
            "text": "Empfehlung: gemeinsame elterliche Sorge beibehalten",
            "rationale": "Agency recommendation",
            "span": [0, 50],
        },
    ],
)

db.add(
    ActionItem(
        case_id="_TRIAGE",
        source_document_id=b5_cover_a.id,
        title="Stellungnahme auf Klageerwiderung",
        description="Frist 30 Tage ab Zustellung.",
        due_date=now + timedelta(days=30),
        action_type=ActionItemType.DEADLINE,
        status=ActionItemStatus.OPEN,
    )
)
db.commit()


# ═══════════════════════════════════════════════════════════════════════════
# BUNDLE 6 — DEEP_NEST: depth-2 indentation (cover → child → grandchild)
#   Tests: L-connector svg at depth=1 and depth=2
# ═══════════════════════════════════════════════════════════════════════════
b6 = make_batch(
    IngestBatchSourceType.SCAN,
    "Eingang Scan — Schriftsatz mit verschachtelten Anlagen",
    days_ago=4,
)

b6_cover = make_doc(
    "Hauptschriftsatz — Antragstellung",
    batch=b6,
    role=DocumentRole.COVER_LETTER,
    originator=OriginatorType.OWN,
    sender="kanzlei@sanctuary-counsel.de",
    case_id="_TRIAGE",
    needs_review=True,
    review_reasons=["missing_case_id"],
    significance=SignificanceTier.SIGNIFICANT,
    doc_type=DocumentType.MOTION,
)

b6_child = make_doc(
    "Anlage A — Gutachten (Tiefe 1)",
    batch=b6,
    role=DocumentRole.ENCLOSURE,
    originator=OriginatorType.THIRD_PARTY,
    sender="gutachter@expert.de",
    case_id="_TRIAGE",
    parent_id=b6_cover.id,
    needs_review=True,
    review_reasons=["missing_case_id"],
    significance=SignificanceTier.INFORMATIONAL,
    doc_type=DocumentType.REPORT,
)

b6_grandchild = make_doc(
    "Anlage A.1 — Rohdaten zum Gutachten (Tiefe 2)",
    batch=b6,
    role=DocumentRole.ENCLOSURE,
    originator=OriginatorType.THIRD_PARTY,
    sender="gutachter@expert.de",
    case_id="_TRIAGE",
    parent_id=b6_child.id,
    needs_review=True,
    review_reasons=["missing_case_id"],
    significance=SignificanceTier.ADMINISTRATIVE,
    doc_type=DocumentType.ANNEX,
    extraction_confidence={
        "sender": "medium",
        "date": "low",
        "case_id": "low",
        "originator": "medium",
    },
)
db.commit()


# ═══════════════════════════════════════════════════════════════════════════
# BUNDLE 7 — CRITICAL_SCAN: CRITICAL doc, ai_summary failed, floats to top
#   Tests: scanner source icon; failed pill; urgency-first sort (most review flags)
# ═══════════════════════════════════════════════════════════════════════════
b7 = make_batch(
    IngestBatchSourceType.SCAN,
    "Eingang Scan — Urteil (KRITISCH, OCR-Fehler)",
    days_ago=0,
)

b7_ruling = make_doc(
    "Urteil AG Hamburg — §1671 BGB (KRITISCH)",
    batch=b7,
    role=DocumentRole.STANDALONE,
    originator=OriginatorType.COURT,
    sender="geschaeftsstelle@ag-hamburg.de",
    case_id="_TRIAGE",
    needs_review=True,
    review_reasons=["missing_case_id", "missing_received_date"],
    significance=SignificanceTier.CRITICAL,
    doc_type=DocumentType.RULING,
    extraction_confidence={
        "sender": "low",
        "date": "low",
        "case_id": "low",
        "originator": "low",
    },
)
db.commit()


# ═══════════════════════════════════════════════════════════════════════════
# BUNDLE 8 — LOW_CONF: UNKNOWN originator, all-low confidence → all fields open
#   Tests: unknown originator chip color; metadata form shows all fields expanded
# ═══════════════════════════════════════════════════════════════════════════
b8 = make_batch(
    IngestBatchSourceType.MANUAL,
    "Manuell eingepflegtes Dokument — Absender unbekannt",
    days_ago=5,
)

b8_doc = make_doc(
    "Unbekanntes Schriftstück — Herkunft unklar",
    batch=b8,
    role=DocumentRole.STANDALONE,
    originator=OriginatorType.UNKNOWN,
    sender=None,
    case_id="_TRIAGE",
    needs_review=True,
    review_reasons=[
        "missing_case_id",
        "missing_sender",
        "missing_originator",
        "missing_received_date",
    ],
    significance=SignificanceTier.INFORMATIONAL,
    doc_type=DocumentType.OTHER,
    extraction_confidence={
        "sender": "low",
        "date": "low",
        "case_id": "low",
        "originator": "low",
    },
)
db.commit()


# ═══════════════════════════════════════════════════════════════════════════
# BUNDLE 9 — REACTIONS: all four UserReactionType values pre-seeded
#   Tests: reaction pills visible on cards and in the HUD reaction bar
# ═══════════════════════════════════════════════════════════════════════════
b9 = make_batch(
    IngestBatchSourceType.EMAIL,
    "Gegenseite — Behauptungsschriftsatz (Reaktionen vorbelegt)",
    sender_email="gegenseite@kanzlei-opposition.de",
    days_ago=7,
)

b9_cover = make_doc(
    "Begleitschreiben — Behauptungsschriftsatz",
    batch=b9,
    role=DocumentRole.COVER_LETTER,
    originator=OriginatorType.COURT,
    sender="eingang@ag-hamburg.de",
    case_id="_TRIAGE",
    needs_review=True,
    review_reasons=["missing_case_id"],
    court_relay=True,
    significance=SignificanceTier.INFORMATIONAL,
    doc_type=DocumentType.RELAY,
)

b9_lies = make_doc(
    "Tatsachenbehauptung — Behauptete Abwesenheit am 10.01.2026",
    batch=b9,
    role=DocumentRole.ENCLOSURE,
    originator=OriginatorType.OPPOSING,
    sender="gegenseite@kanzlei-opposition.de",
    case_id="_TRIAGE",
    parent_id=b9_cover.id,
    needs_review=True,
    review_reasons=["missing_case_id"],
    significance=SignificanceTier.SIGNIFICANT,
    doc_type=DocumentType.STATEMENT,
    key_passages=[
        {
            "text": "Der Beklagte war am 10.01.2026 ortsabwesend",
            "rationale": "Contested fact — see reaction",
            "span": [0, 44],
        },
    ],
)

b9_needs_proof = make_doc(
    "Behauptung ohne Beleg — Unterhaltsrückstände",
    batch=b9,
    role=DocumentRole.ENCLOSURE,
    originator=OriginatorType.OPPOSING,
    sender="gegenseite@kanzlei-opposition.de",
    case_id="_TRIAGE",
    parent_id=b9_cover.id,
    needs_review=True,
    review_reasons=["missing_case_id"],
    significance=SignificanceTier.SIGNIFICANT,
    doc_type=DocumentType.STATEMENT,
)

b9_precedent = make_doc(
    "Verweis auf BGH-Rechtsprechung — §1671 BGB",
    batch=b9,
    role=DocumentRole.ENCLOSURE,
    originator=OriginatorType.OPPOSING,
    sender="gegenseite@kanzlei-opposition.de",
    case_id="_TRIAGE",
    parent_id=b9_cover.id,
    needs_review=True,
    review_reasons=["missing_case_id"],
    significance=SignificanceTier.INFORMATIONAL,
    doc_type=DocumentType.CORRESPONDENCE,
)

b9_true = make_doc(
    "Bestätigte Tatsache — Kindergartenbeitrag März belegt",
    batch=b9,
    role=DocumentRole.ENCLOSURE,
    originator=OriginatorType.THIRD_PARTY,
    sender="kindergarten@hamburg.de",
    case_id="_TRIAGE",
    parent_id=b9_cover.id,
    needs_review=True,
    review_reasons=["missing_case_id"],
    significance=SignificanceTier.INFORMATIONAL,
    doc_type=DocumentType.INVOICE,
)

db.add_all(
    [
        UserReaction(
            user_id=_admin.id,
            document_id=b9_lies.id,
            reaction=UserReactionType.LIES,
            notes="Widerspricht Reisekostenabrechnung Anlage S1",
        ),
        UserReaction(
            user_id=_admin.id,
            document_id=b9_needs_proof.id,
            reaction=UserReactionType.NEEDS_PROOF,
        ),
        UserReaction(
            user_id=_admin.id,
            document_id=b9_precedent.id,
            reaction=UserReactionType.PRECEDENT,
            notes="BGH XII ZB 601/15 — maßgeblich für §1671-Auslegung",
        ),
        UserReaction(
            user_id=_admin.id, document_id=b9_true.id, reaction=UserReactionType.TRUE
        ),
    ]
)
db.commit()


# ═══════════════════════════════════════════════════════════════════════════
# BUNDLE 10 — SYNTHETIC: loose doc with no batch (synthetic bundle key=loose-N)
#   Tests: ingest_batch_id=None path; loose_docs_condition filter; MANUAL icon
# ═══════════════════════════════════════════════════════════════════════════
b10_doc = make_doc(
    "Einzel-Schriftstück — kein Batch (lose eingelegt)",
    batch=None,
    role=DocumentRole.STANDALONE,
    originator=OriginatorType.OWN,
    sender="eigene-kanzlei@sanctuary.de",
    case_id="_TRIAGE",
    needs_review=True,
    review_reasons=["missing_case_id"],
    significance=SignificanceTier.INFORMATIONAL,
    doc_type=DocumentType.CORRESPONDENCE,
)
db.commit()


# ═══════════════════════════════════════════════════════════════════════════
# BUNDLE 11 — CONFIRMED: already left triage; must NOT appear in feed
#   Tests: IngestBatch.status=CONFIRMED excluded by get_triage_bundles query
# ═══════════════════════════════════════════════════════════════════════════
b11 = make_batch(
    IngestBatchSourceType.EMAIL,
    "Bereits bestätigtes Bundle — darf NICHT in Triage erscheinen",
    sender_email="done@kanzlei.de",
    case_id="ADV-100-X",
    status=IngestBatchStatus.CONFIRMED,
    days_ago=10,
)

make_doc(
    "Bestätigter Schriftsatz (nicht in Triage sichtbar)",
    batch=b11,
    role=DocumentRole.STANDALONE,
    originator=OriginatorType.COURT,
    sender="done@kanzlei.de",
    case_id="ADV-100-X",
    needs_review=False,
    review_reasons=[],
    significance=SignificanceTier.INFORMATIONAL,
    doc_type=DocumentType.CORRESPONDENCE,
)
db.commit()


# ═══════════════════════════════════════════════════════════════════════════
# PHASE 8 — ADV-024-A correspondence graph (10 docs, 4 swim lanes)
#   Tests: proceeding-scoped graph, relay bundle, ghost node, thread_open,
#          cost_delta, key_passages, multi-party actors, typed relationships.
# ═══════════════════════════════════════════════════════════════════════════


# Phase 8 docs are confirmed into the proceeding (not triage-state), so they
# skip the make_doc helper (which enforces needs_review semantics).
def _p8_doc(**kwargs):
    """Phase 8 doc factory — sensible defaults for confirmed ADV-024-A docs."""
    defaults = {
        "case_id": "ADV-024-A",
        "proceeding_id": proc_a.id,
        "needs_review": False,
        "review_reasons": [],
        "role": DocumentRole.STANDALONE,
        "court_relay": False,
        "thread_open": False,
        "extraction_confidence": {
            "sender": "high",
            "date": "high",
            "case_id": "high",
            "originator": "high",
        },
    }
    defaults.update(kwargs)
    # cost_delta was dropped from Document in Phase 3 migration (→ LegalCost/CostSignal).
    # Strip it here so the factory stays forward-compatible without blocking Phase 8 seeding.
    defaults.pop("cost_delta", None)
    # Render canned content from title + originator if caller didn't supply it
    if "content" not in defaults:
        defaults["content"] = _content(
            defaults["title"],
            defaults.get("originator_type", OriginatorType.UNKNOWN),
            defaults.get("sender"),
        )
        # The key passages appear verbatim in the text, so the document view has
        # something to highlight and pin.
        passages = [
            p["text"] for p in defaults.get("key_passages") or [] if p.get("text")
        ]
        if passages:
            defaults["content"] += "\n\n" + "\n\n".join(passages) + "\n"
    doc = Document(**defaults)
    db.add(doc)
    db.flush()
    return doc


# 1. Klage (YOU → Complaint) — anchors the case
p8_klage = _p8_doc(
    title="Klage",
    document_type=DocumentType.MOTION,
    originator_type=OriginatorType.OWN,
    attributed_originator=None,
    sender="kanzlei@sanctuary-counsel.de",
    received_date=datetime(2025, 11, 15),
    ingest_date=datetime(2025, 11, 15),
    significance_tier=SignificanceTier.CRITICAL,
    ai_summary=[
        {
            "kind": "legal",
            "text": "Klage eingereicht gegen Beklagten wegen Unterhaltsrückständen i.H.v. 24.000 €.",
        },
        {
            "kind": "action",
            "text": "Gerichtskosten-Vorschuss von 747 € innerhalb von 2 Wochen einzuzahlen.",
        },
        {"kind": "finance", "text": "Streitwert: 24.000 €; GKG-Vorschuss fällig."},
    ],
    key_passages=[
        {
            "text": "Der Beklagte schuldet gemäß § 1601 BGB rückständigen Unterhalt für den Zeitraum Januar bis Oktober 2025.",
            "kind": "holding",
            "page": 2,
        },
        {
            "text": "Antrag auf Prozesskostenhilfe wird gestellt.",
            "kind": "neutral",
            "page": 4,
        },
    ],
    cost_delta=None,
)

# 2. Eingangsbestätigung (COURT → acknowledgement)
p8_eingang = _p8_doc(
    title="Eingangsbestätigung",
    document_type=DocumentType.CORRESPONDENCE,
    originator_type=OriginatorType.COURT,
    attributed_originator=None,
    sender="geschaeftsstelle@ag-hamburg.de",
    received_date=datetime(2025, 11, 20),
    ingest_date=datetime(2025, 11, 20),
    significance_tier=SignificanceTier.ADMINISTRATIVE,
    ai_summary=[
        {
            "kind": "legal",
            "text": "Eingang der Klage beim AG Hamburg bestätigt, Az. 003 F 426/25 zugeteilt.",
        }
    ],
    key_passages=[],
    cost_delta=None,
)

# 3. Kostenvorschussanforderung (COURT → cost request)
p8_kostenvorschuss = _p8_doc(
    title="Kostenvorschussanforderung",
    document_type=DocumentType.CORRESPONDENCE,
    originator_type=OriginatorType.COURT,
    attributed_originator=None,
    sender="geschaeftsstelle@ag-hamburg.de",
    received_date=datetime(2025, 11, 25),
    ingest_date=datetime(2025, 11, 25),
    significance_tier=SignificanceTier.SIGNIFICANT,
    ai_summary=[
        {
            "kind": "action",
            "text": "GKG-Vorschuss i.H.v. 747 € bis 09.12.2025 einzuzahlen, sonst Klagerücknahmefiktion.",
        },
        {"kind": "finance", "text": "747 € fällig innerhalb von 14 Tagen."},
    ],
    key_passages=[
        {
            "text": "Bei Nichteinzahlung gilt die Klage gemäß § 12 Abs. 3 GKG als zurückgenommen.",
            "kind": "deadline",
            "page": 1,
        }
    ],
    cost_delta={"amount": 747, "direction": "debit", "description": "GKG Vorschuss"},
)

# 4. Einzahlung GKG (YOU → payment)
p8_einzahlung = _p8_doc(
    title="Einzahlung GKG",
    document_type=DocumentType.CORRESPONDENCE,
    originator_type=OriginatorType.OWN,
    attributed_originator=None,
    sender="kanzlei@sanctuary-counsel.de",
    received_date=datetime(2025, 12, 5),
    ingest_date=datetime(2025, 12, 5),
    significance_tier=SignificanceTier.ADMINISTRATIVE,
    ai_summary=[
        {
            "kind": "finance",
            "text": "GKG-Vorschuss von 747 € eingezahlt. Quittung liegt vor.",
        }
    ],
    key_passages=[],
    cost_delta={
        "amount": 747,
        "direction": "debit",
        "description": "GKG Vorschuss eingezahlt",
    },
)

# 5. Beschluss Zustellung (COURT → ruling)
p8_zustellung = _p8_doc(
    title="Beschluss Zustellung",
    document_type=DocumentType.RULING,
    originator_type=OriginatorType.COURT,
    attributed_originator=None,
    sender="geschaeftsstelle@ag-hamburg.de",
    received_date=datetime(2025, 12, 20),
    ingest_date=datetime(2025, 12, 20),
    significance_tier=SignificanceTier.SIGNIFICANT,
    ai_summary=[
        {
            "kind": "legal",
            "text": "Gericht ordnet Zustellung der Klage an Beklagten an.",
        },
        {"kind": "action", "text": "Beklagter hat 4 Wochen Zeit zur Klageerwiderung."},
    ],
    key_passages=[
        {
            "text": "Die Klage wird dem Beklagten förmlich zugestellt. Frist zur Klageerwiderung: 4 Wochen.",
            "kind": "deadline",
            "page": 1,
        }
    ],
    cost_delta=None,
)

# 6. Beglaubigung (COURT relay bundle → cover letter)
p8_beglaubigung = _p8_doc(
    title="Beglaubigung",
    document_type=DocumentType.RELAY,
    originator_type=OriginatorType.COURT,
    attributed_originator=None,
    sender="geschaeftsstelle@ag-hamburg.de",
    received_date=datetime(2026, 1, 20),
    ingest_date=datetime(2026, 1, 20),
    significance_tier=SignificanceTier.SIGNIFICANT,
    court_relay=True,
    role=DocumentRole.COVER_LETTER,
    ai_summary=[
        {
            "kind": "legal",
            "text": "Gerichtliche Weiterleitung von Klageerwiderung und Jugendamtsbericht.",
        }
    ],
    key_passages=[],
    cost_delta=None,
)

# 7. Klageerwiderung (OPPOSING via court relay — child of Beglaubigung)
p8_klageerwiderung = _p8_doc(
    title="Klageerwiderung",
    document_type=DocumentType.STATEMENT,
    originator_type=OriginatorType.COURT,  # routed via court
    attributed_originator="opposing",  # true sender
    sender="geschaeftsstelle@ag-hamburg.de",
    received_date=datetime(2026, 1, 20),
    ingest_date=datetime(2026, 1, 20),
    significance_tier=SignificanceTier.SIGNIFICANT,
    role=DocumentRole.ENCLOSURE,
    ai_summary=[
        {
            "kind": "legal",
            "text": "Beklagter bestreitet Unterhaltsrückstände und behauptet verringerte Leistungsfähigkeit.",
        },
        {
            "kind": "action",
            "text": "Stellungnahme zu den bestrittenen Fakten erforderlich.",
        },
        {
            "kind": "finance",
            "text": "Beklagter beansprucht Kostenerstattung i.H.v. 1.240 € (§ 91 ZPO) für Anwaltskosten.",
        },
    ],
    key_passages=[
        {
            "text": "Die Klageforderung wird in vollem Umfang bestritten. Der Beklagte war in dem genannten Zeitraum nicht leistungsfähig.",
            "kind": "holding",
            "page": 1,
        },
        {
            "text": "Antrag: Die Klage wird abgewiesen. Kosten trägt die Klägerin.",
            "kind": "holding",
            "page": 3,
        },
    ],
    cost_delta={
        "amount": 1240,
        "direction": "opposing_claim",
        "description": "§ 91 ZPO Anwaltskosten Beklagter",
    },
)

# 8. Jugendamtsbericht (THIRD_PARTY via court relay — child of Beglaubigung, thread open)
p8_jugendamt = _p8_doc(
    title="Jugendamtsbericht",
    document_type=DocumentType.REPORT,
    originator_type=OriginatorType.COURT,
    attributed_originator="third_party",
    sender="geschaeftsstelle@ag-hamburg.de",
    received_date=datetime(2026, 1, 20),
    ingest_date=datetime(2026, 1, 20),
    significance_tier=SignificanceTier.SIGNIFICANT,
    role=DocumentRole.ENCLOSURE,
    thread_open=True,  # amber glow
    ai_summary=[
        {
            "kind": "legal",
            "text": "Jugendamt bestätigt Betreuungssituation, aber keine Angaben zur Einkommenssituation.",
        },
        {
            "kind": "action",
            "text": "Rückfrage beim Jugendamt zur Einkommenssituation des Beklagten ausstehend.",
        },
    ],
    key_passages=[
        {
            "text": "Das Jugendamt hat keine Kenntnis von der aktuellen Einkommenssituation des Beklagten.",
            "kind": "neutral",
            "page": 2,
        }
    ],
    cost_delta=None,
)

# Wire relay children to the Beglaubigung cover letter (after flush for IDs)
p8_klageerwiderung.parent_id = p8_beglaubigung.id
p8_jugendamt.parent_id = p8_beglaubigung.id
db.flush()

# 9. Beschluss PKH (COURT → ruling, critical)
p8_pkh = _p8_doc(
    title="Beschluss PKH gewährt",
    document_type=DocumentType.RULING,
    originator_type=OriginatorType.COURT,
    attributed_originator=None,
    sender="geschaeftsstelle@ag-hamburg.de",
    received_date=datetime(2026, 2, 4),
    ingest_date=datetime(2026, 2, 4),
    significance_tier=SignificanceTier.CRITICAL,
    ai_summary=[
        {
            "kind": "legal",
            "text": "Prozesskostenhilfe bewilligt. Klägerin muss keinen weiteren Vorschuss leisten.",
        },
        {
            "kind": "action",
            "text": "Stellungnahme zur Klageerwiderung bis 30.04.2026 einzureichen.",
        },
        {
            "kind": "finance",
            "text": "PKH reduziert direktes Kostenrisiko. Erstattungspflicht bleibt bei Unterliegen.",
        },
    ],
    key_passages=[
        {
            "text": "Der Klägerin wird Prozesskostenhilfe ohne Ratenzahlung bewilligt.",
            "kind": "holding",
            "page": 1,
        },
        {
            "text": "Stellungnahme zur Klageerwiderung ist bis zum 30. April 2026 beim Gericht einzureichen.",
            "kind": "deadline",
            "page": 2,
        },
    ],
    cost_delta={
        "amount": 450,
        "direction": "credit",
        "description": "PKH bewilligt — Vorschuss entfällt",
    },
)

# 10. Stellungnahme (YOU → ghost/pending, no received_date)
p8_stellungnahme = _p8_doc(
    title="Stellungnahme",
    document_type=DocumentType.STATEMENT,
    originator_type=OriginatorType.OWN,
    attributed_originator=None,
    sender="kanzlei@sanctuary-counsel.de",
    received_date=None,  # ghost — not yet filed
    ingest_date=datetime(2026, 4, 19),
    significance_tier=SignificanceTier.CRITICAL,
    thread_open=True,
    ai_summary=[
        {
            "kind": "action",
            "text": "Stellungnahme zur Klageerwiderung — noch nicht eingereicht. Frist: 30.04.2026.",
        }
    ],
    key_passages=[],
    cost_delta=None,
)
db.flush()

# ── DocumentRelationships (8) ──────────────────────────────────────────────
db.add_all(
    [
        # PKH ruling opens the reply thread that Stellungnahme will close
        DocumentRelationship(
            from_document_id=p8_stellungnahme.id,
            to_document_id=p8_pkh.id,
            relationship_type=RelationshipType.REPLIES_TO,
            confidence=RelationshipConfidence.AI_DETECTED,
        ),
        # Klageerwiderung is the answer to the Beschluss Zustellung
        DocumentRelationship(
            from_document_id=p8_klageerwiderung.id,
            to_document_id=p8_zustellung.id,
            relationship_type=RelationshipType.REPLIES_TO,
            confidence=RelationshipConfidence.AI_DETECTED,
        ),
        # Klageerwiderung references the original Klage
        DocumentRelationship(
            from_document_id=p8_klageerwiderung.id,
            to_document_id=p8_klage.id,
            relationship_type=RelationshipType.REFERENCES,
            confidence=RelationshipConfidence.AI_DETECTED,
        ),
        # Jugendamtsbericht references the Klageerwiderung it accompanies
        DocumentRelationship(
            from_document_id=p8_jugendamt.id,
            to_document_id=p8_klageerwiderung.id,
            relationship_type=RelationshipType.REFERENCES,
            confidence=RelationshipConfidence.AI_DETECTED,
        ),
        # Einzahlung is the proof-of-payment for the cost request
        DocumentRelationship(
            from_document_id=p8_einzahlung.id,
            to_document_id=p8_kostenvorschuss.id,
            relationship_type=RelationshipType.ATTACHES_AS_PROOF,
            confidence=RelationshipConfidence.USER_CONFIRMED,
        ),
        # Stellungnahme will reference Klageerwiderung it rebuts
        DocumentRelationship(
            from_document_id=p8_stellungnahme.id,
            to_document_id=p8_klageerwiderung.id,
            relationship_type=RelationshipType.REFERENCES,
            confidence=RelationshipConfidence.AI_DETECTED,
        ),
        # PKH ruling supersedes the original cost request (no further advances)
        DocumentRelationship(
            from_document_id=p8_pkh.id,
            to_document_id=p8_kostenvorschuss.id,
            relationship_type=RelationshipType.SUPERSEDES,
            confidence=RelationshipConfidence.AI_DETECTED,
        ),
        # Eingangsbestätigung references the Klage it acknowledges
        DocumentRelationship(
            from_document_id=p8_eingang.id,
            to_document_id=p8_klage.id,
            relationship_type=RelationshipType.REFERENCES,
            confidence=RelationshipConfidence.AI_DETECTED,
        ),
    ]
)

# ── Case ai_brief, parties, total_cost_exposure ────────────────────────────
case_a.ai_brief = {
    "schema_version": 1,
    "status_line": (
        "PKH bewilligt. Klageerwiderung des Beklagten bestreitet Leistungsfähigkeit. "
        "Stellungnahme bis 30.04.2026 fällig. Jugendamtsbericht lückenhaft — "
        "Rückfrage offen."
    ),
    "key_risks": [
        {
            "id": "r1",
            "severity": "critical",
            "label": "Fristversäumnis Stellungnahme",
            "sub": "30.04.2026 — 11 Tage",
        },
        {
            "id": "r2",
            "severity": "near",
            "label": "Einkommensbehauptung unbelegt",
            "sub": "Beklagter bestreitet Leistungsfähigkeit ohne Nachweis",
        },
        {
            "id": "r3",
            "severity": "near",
            "label": "Jugendamt-Lücke",
            "sub": "Keine Einkommensauskunft erhalten",
        },
    ],
    "open_threads": [
        {
            "thread": "Jugendamtsbericht",
            "description": "Rückfrage zur Einkommenssituation ausstehend",
        },
        {"thread": "Stellungnahme", "description": "Entwurf noch nicht begonnen"},
    ],
    "recent_development": (
        "PKH bewilligt am 04.02.2026 — Klageerwiderung des Beklagten "
        "bestreitet sämtliche Forderungen."
    ),
}
case_a.ai_brief_updated_at = datetime(2026, 2, 4)
case_a.parties = [
    {"key": "klaegerin", "color": "own", "label": "Klägerin", "name": "Björn Hansen"},
    {
        "key": "beklagter",
        "color": "opposing",
        "label": "Beklagter",
        "name": "M. Müller",
    },
    {"key": "gericht", "color": "court", "label": "Gericht", "name": "AG Hamburg"},
    {
        "key": "jugendamt",
        "color": "third",
        "label": "Dritter",
        "name": "Jugendamt Hamburg-Nord",
    },
]
case_a.total_cost_exposure = 16900000  # cents — 169.000 €

# ── UserReactions (3) on existing docs ────────────────────────────────────
# NOTE: ActionItems for ADV-024-A are seeded in the Phase 8 block below with
# richer data (source_document_id, proper titles). Removed duplicate entries
# that caused (case_id, due_date, action_type) UNIQUE constraint violations.
db.add_all(
    [
        UserReaction(
            user_id=_admin.id,
            document_id=p8_klageerwiderung.id,
            reaction=UserReactionType.LIES,
            notes="Leistungsfähigkeit bestritten — widerspricht Kontoauszügen",
        ),
        UserReaction(
            user_id=_admin.id,
            document_id=p8_jugendamt.id,
            reaction=UserReactionType.NEEDS_PROOF,
            notes="Einkommensauskunft fehlt — Rückfrage senden",
        ),
        UserReaction(
            user_id=_admin.id,
            document_id=p8_pkh.id,
            reaction=UserReactionType.TRUE,
            notes="PKH rechtskräftig bewilligt",
        ),
    ]
)
db.commit()


# ═══════════════════════════════════════════════════════════════════════════
# PHASE 8 EXPANSION — AG Hamburg: 13 more docs covering every doc type,
# tier, role and relationship type; plus financial deltas throughout.
# ═══════════════════════════════════════════════════════════════════════════

# Jan 28 — OWN files expert-witness motion
p8_antrag_sv = _p8_doc(
    title="Antrag Sachverständigengutachten",
    document_type=DocumentType.MOTION,
    originator_type=OriginatorType.OWN,
    sender="kanzlei@sanctuary-counsel.de",
    received_date=datetime(2026, 1, 28),
    ingest_date=datetime(2026, 1, 28),
    significance_tier=SignificanceTier.SIGNIFICANT,
    ai_summary=[
        {
            "kind": "legal",
            "text": "Antrag auf gerichtliche Einholung eines Einkommensgutachtens zum Beklagten.",
        },
        {
            "kind": "action",
            "text": "Gericht muss Sachverständigen benennen und beauftragen.",
        },
        {
            "kind": "finance",
            "text": "Sachverständigenkosten vorauss. 1.200–2.000 €, zu gleichen Teilen.",
        },
    ],
    key_passages=[
        {
            "text": "Es wird beantragt, zum Beweis der Leistungsfähigkeit des Beklagten ein Sachverständigengutachten einzuholen.",
            "kind": "holding",
            "page": 1,
        },
    ],
    cost_delta={
        "amount": 1600,
        "direction": "debit",
        "description": "Sachverständigenkosten (Schätzung)",
    },
)

# Jan 30 — COURT appoints Verfahrensbeistand (child's advocate)
p8_bestellung_vb = _p8_doc(
    title="Bestellung Verfahrensbeistand",
    document_type=DocumentType.RULING,
    originator_type=OriginatorType.COURT,
    sender="geschaeftsstelle@ag-hamburg.de",
    received_date=datetime(2026, 1, 30),
    ingest_date=datetime(2026, 1, 30),
    significance_tier=SignificanceTier.INFORMATIONAL,
    ai_summary=[
        {
            "kind": "legal",
            "text": "Gericht bestellt Frau Dr. Ingrid Sommer als Verfahrensbeistand für Lukas Vane.",
        },
    ],
    key_passages=[
        {
            "text": "Frau Dr. Ingrid Sommer, Rechtsanwältin, wird als Verfahrensbeistand für das Kind bestellt.",
            "kind": "neutral",
            "page": 1,
        },
    ],
    cost_delta={
        "amount": 350,
        "direction": "debit",
        "description": "Verfahrensbeistandsvergütung § 158a FamFG",
    },
)

# Feb 10 — OPPOSING files Beweisangebot (witness offer)
p8_beweisangebot = _p8_doc(
    title="Beweisangebot Beklagter",
    document_type=DocumentType.STATEMENT,
    originator_type=OriginatorType.OPPOSING,
    sender="mueller@kanzlei-gegenseite.de",
    received_date=datetime(2026, 2, 10),
    ingest_date=datetime(2026, 2, 10),
    significance_tier=SignificanceTier.SIGNIFICANT,
    ai_summary=[
        {
            "kind": "legal",
            "text": "Beklagter benennt zwei Zeugen zur Einkommenssituation und bestreitet Sachverständigenantrag.",
        },
        {"kind": "action", "text": "Gegendarstellung zum Beweisangebot erforderlich."},
    ],
    key_passages=[
        {
            "text": "Der Beklagte beantragt, den Sachverständigenantrag zurückzuweisen. Als Zeugen werden benannt: Herr K. Schreiber (Arbeitgeber) und Frau L. Brandt (Steuerberaterin).",
            "kind": "holding",
            "page": 2,
        },
        {
            "text": "Die behauptete Leistungsfähigkeit von 3.800 € netto wird ausdrücklich bestritten.",
            "kind": "holding",
            "page": 1,
        },
    ],
    cost_delta=None,
)

# Feb 20 — OWN files bank statement annexe (proof of opposing's income)
p8_kontoauszuege = _p8_doc(
    title="Anlage K3 — Kontoauszüge",
    document_type=DocumentType.ANNEX,
    originator_type=OriginatorType.OWN,
    sender="kanzlei@sanctuary-counsel.de",
    received_date=datetime(2026, 2, 20),
    ingest_date=datetime(2026, 2, 20),
    significance_tier=SignificanceTier.INFORMATIONAL,
    role=DocumentRole.ENCLOSURE,
    ai_summary=[
        {
            "kind": "legal",
            "text": "Kontoauszüge des Beklagten Jan–Okt 2025 belegen regelmäßige Gehaltseingänge von ca. 3.800 €.",
        },
        {
            "kind": "finance",
            "text": "Monatliche Eingänge: Ø 3.847 € (10 Monate, Basis Anlage K3).",
        },
    ],
    key_passages=[
        {
            "text": "Kontoauszug 01.01.2025–31.10.2025: Regelmäßige monatliche Eingänge 'Gehalt Lagermax GmbH' i.H.v. 3.800–3.900 €.",
            "kind": "holding",
            "page": 3,
        },
    ],
    cost_delta=None,
)

# Mar 1 — COURT issues expert-witness order (Beweisbeschluss)
p8_beweisbeschluss = _p8_doc(
    title="Beweisbeschluss — SV beauftragt",
    document_type=DocumentType.RULING,
    originator_type=OriginatorType.COURT,
    sender="geschaeftsstelle@ag-hamburg.de",
    received_date=datetime(2026, 3, 1),
    ingest_date=datetime(2026, 3, 1),
    significance_tier=SignificanceTier.SIGNIFICANT,
    ai_summary=[
        {
            "kind": "legal",
            "text": "Gericht beauftragt Dipl.-Wirt. Hans Bauer als Sachverständigen zur Einkommenssituation des Beklagten.",
        },
        {
            "kind": "action",
            "text": "Beklagter muss Belege innerhalb von 3 Wochen vorlegen.",
        },
        {"kind": "finance", "text": "Vorschuss 1.500 € von jeder Partei einzuzahlen."},
    ],
    key_passages=[
        {
            "text": "Zum Sachverständigen wird Herr Dipl.-Wirt. Hans Bauer bestellt. Vorschuss je 1.500 € bis 22.03.2026.",
            "kind": "deadline",
            "page": 1,
        },
    ],
    cost_delta={
        "amount": 1500,
        "direction": "debit",
        "description": "SV-Vorschuss § 379 ZPO",
    },
)

# Mar 3 — THIRD PARTY: Kindergarten confirms Lukas attends regularly
p8_kindergarten = _p8_doc(
    title="Kindergartenbescheinigung Kita Sternchen",
    document_type=DocumentType.CORRESPONDENCE,
    originator_type=OriginatorType.THIRD_PARTY,
    sender="leitung@kita-sternchen-hamburg.de",
    received_date=datetime(2026, 3, 3),
    ingest_date=datetime(2026, 3, 3),
    significance_tier=SignificanceTier.INFORMATIONAL,
    ai_summary=[
        {
            "kind": "legal",
            "text": "Kita bestätigt regelmäßigen Besuch von Lukas Vane, Betreuung durch Mutter.",
        },
    ],
    key_passages=[
        {
            "text": "Lukas Vane besucht unsere Einrichtung seit Februar 2025 regelmäßig (5 Tage/Woche). Gebühren werden von Frau Vane entrichtet.",
            "kind": "neutral",
            "page": 1,
        },
    ],
    cost_delta={
        "amount": 280,
        "direction": "debit",
        "description": "Kita-Beitrag März 2026",
    },
)

# Mar 5 — OPPOSING files payslip annex to counter our claim
p8_gehaltsabrechnung = _p8_doc(
    title="Anlage B3 — Gehaltsabrechnung Beklagter",
    document_type=DocumentType.ANNEX,
    originator_type=OriginatorType.OPPOSING,
    sender="mueller@kanzlei-gegenseite.de",
    received_date=datetime(2026, 3, 5),
    ingest_date=datetime(2026, 3, 5),
    significance_tier=SignificanceTier.SIGNIFICANT,
    role=DocumentRole.ENCLOSURE,
    ai_summary=[
        {
            "kind": "legal",
            "text": "Beklagter legt Gehaltsabrechnungen Jan–Dez 2025 vor; netto 2.640 € (Kurzarbeit ab Aug 2025).",
        },
        {
            "kind": "finance",
            "text": "Kontradiktorisch zu Anlage K3: Kurzarbeit ab Aug führt zu Nettoreduzierung auf 2.640 €.",
        },
    ],
    key_passages=[
        {
            "text": "Kurzarbeitergeld ab August 2025: Nettolohn reduziert auf 2.640,00 €/Monat.",
            "kind": "holding",
            "page": 2,
        },
    ],
    cost_delta=None,
)

# Apr 5 — THIRD PARTY expert delivers income report (bombshell)
p8_sv_gutachten = _p8_doc(
    title="Einkommensgutachten Sachverständiger",
    document_type=DocumentType.REPORT,
    originator_type=OriginatorType.THIRD_PARTY,
    sender="bauer@sv-wirtschaft-hh.de",
    received_date=datetime(2026, 4, 5),
    ingest_date=datetime(2026, 4, 5),
    significance_tier=SignificanceTier.CRITICAL,
    ai_summary=[
        {
            "kind": "legal",
            "text": "SV ermittelt bereinigtes Nettoeinkommen des Beklagten: Ø 3.120 €/Monat (Basis 2024–2025). Kurzarbeit teilweise durch Prämien kompensiert.",
        },
        {
            "kind": "action",
            "text": "Gutachten stützt unsere Forderung teilweise — Duplik sollte SV-Befund nutzen.",
        },
        {
            "kind": "finance",
            "text": "Unterhaltspflicht nach Düsseldorfer Tabelle: 487 €/Monat ab Jan 2026 = rückständig 3.896 €.",
        },
    ],
    key_passages=[
        {
            "text": "Das bereinigte Nettoeinkommen des Verpflichteten beträgt durchschnittlich 3.120,00 € monatlich.",
            "kind": "holding",
            "page": 4,
        },
        {
            "text": "Kurzarbeitergeld wurde durch Arbeitgeberprämien teilweise kompensiert; die tatsächliche Leistungsfähigkeit lag nie unter 2.800 €.",
            "kind": "holding",
            "page": 5,
        },
        {
            "text": "Nach Düsseldorfer Tabelle (2025) ergibt sich ein Zahlbetrag von 487 €/Monat.",
            "kind": "holding",
            "page": 7,
        },
    ],
    cost_delta={
        "amount": 3896,
        "direction": "credit",
        "description": "Rückständiger Unterhalt lt. SV-Gutachten",
    },
)

# Apr 8 — THIRD PARTY Verfahrensbeistand report (child's advocate, thread open)
p8_vb_bericht = _p8_doc(
    title="Bericht Verfahrensbeistand",
    document_type=DocumentType.REPORT,
    originator_type=OriginatorType.THIRD_PARTY,
    sender="sommer@rechtsanwalt-sommer.de",
    received_date=datetime(2026, 4, 8),
    ingest_date=datetime(2026, 4, 8),
    significance_tier=SignificanceTier.SIGNIFICANT,
    thread_open=True,
    ai_summary=[
        {
            "kind": "legal",
            "text": "Verfahrensbeistand empfiehlt Beibehaltung des gemeinsamen Sorgerechts; Alleinsorge nicht im Kindeswohl.",
        },
        {
            "kind": "action",
            "text": "Position in Duplik addressieren — Alleinsorgeantrag muss besser begründet werden.",
        },
    ],
    key_passages=[
        {
            "text": "Lukas äußert ausdrücklich den Wunsch, beide Elternteile regelmäßig zu sehen. Ein Alleinsorgerecht der Mutter widerspricht dem erklärten Willen des Kindes.",
            "kind": "holding",
            "page": 3,
        },
        {
            "text": "Die Kommunikationsprobleme der Eltern sind erheblich, rechtfertigen jedoch kein Alleinsorgerecht.",
            "kind": "neutral",
            "page": 4,
        },
    ],
    cost_delta=None,
)

# Apr 10 — COURT issues hearing summons (Ladung)
p8_ladung = _p8_doc(
    title="Ladung Verhandlungstermin 15.06.2026",
    document_type=DocumentType.RULING,
    originator_type=OriginatorType.COURT,
    sender="geschaeftsstelle@ag-hamburg.de",
    received_date=datetime(2026, 4, 10),
    ingest_date=datetime(2026, 4, 10),
    significance_tier=SignificanceTier.SIGNIFICANT,
    ai_summary=[
        {
            "kind": "legal",
            "text": "Verhandlungstermin angesetzt auf 15.06.2026, 09:30 Uhr, Saal 127.",
        },
        {
            "kind": "action",
            "text": "Alle Beweismittel und Schriftsätze bis spätestens 01.06.2026 einzureichen.",
        },
    ],
    key_passages=[
        {
            "text": "Termin zur mündlichen Verhandlung: Montag, 15. Juni 2026, 09:30 Uhr, Amtsgericht Hamburg, Saal 127.",
            "kind": "deadline",
            "page": 1,
        },
        {
            "text": "Schriftsätze sind bis zum 01.06.2026 einzureichen.",
            "kind": "deadline",
            "page": 1,
        },
    ],
    cost_delta=None,
)

# Apr 12 — COURT sends invoice for expert costs
p8_sv_kostenrechnung = _p8_doc(
    title="Kostenrechnung Sachverständiger",
    document_type=DocumentType.INVOICE,
    originator_type=OriginatorType.COURT,
    sender="geschaeftsstelle@ag-hamburg.de",
    received_date=datetime(2026, 4, 12),
    ingest_date=datetime(2026, 4, 12),
    significance_tier=SignificanceTier.ADMINISTRATIVE,
    ai_summary=[
        {
            "kind": "finance",
            "text": "SV-Rechnung 2.840 € brutto — Vorschuss 1.500 € verrechnet, Restbetrag 1.340 € fällig.",
        },
        {"kind": "action", "text": "Restbetrag 1.340 € bis 30.04.2026 überweisen."},
    ],
    key_passages=[
        {
            "text": "Sachverständigengebühr gemäß JVEG: 2.840,00 € (brutto). Vorschuss 1.500,00 € bereits verrechnet. Restbetrag: 1.340,00 €.",
            "kind": "deadline",
            "page": 1,
        },
    ],
    cost_delta={
        "amount": 1340,
        "direction": "debit",
        "description": "SV-Resthonorar JVEG",
    },
)

# Apr 15 — OWN files Duplik (rebuttal of Klageerwiderung, pre-trial brief)
p8_duplik = _p8_doc(
    title="Duplik — Erwiderung auf Klageerwiderung",
    document_type=DocumentType.STATEMENT,
    originator_type=OriginatorType.OWN,
    sender="kanzlei@sanctuary-counsel.de",
    received_date=datetime(2026, 4, 15),
    ingest_date=datetime(2026, 4, 15),
    significance_tier=SignificanceTier.SIGNIFICANT,
    ai_summary=[
        {
            "kind": "legal",
            "text": "Klägerin widerlegt Leistungsunfähigkeit anhand SV-Gutachten; Antrag auf Alleinsorge aufrechterhalten.",
        },
        {
            "kind": "action",
            "text": "Wird fristgerecht vor Verhandlung am 15.06.2026 eingereicht.",
        },
        {
            "kind": "finance",
            "text": "Unterhaltsforderung präzisiert: 487 €/Monat × 17 Monate = 8.279 €.",
        },
    ],
    key_passages=[
        {
            "text": "Das Sachverständigengutachten Bauer belegt Leistungsfähigkeit von min. 3.120 €/Monat. Die Behauptung des Beklagten, nicht leistungsfähig zu sein, ist widerlegt.",
            "kind": "holding",
            "page": 2,
        },
        {
            "text": "Die Klägerin hält den Antrag auf Übertragung des Alleinsorgerechts vollumfänglich aufrecht.",
            "kind": "holding",
            "page": 6,
        },
    ],
    cost_delta=None,
)

# Apr 18 — OWN internal note / OTHER doc type
p8_kanzleinotiz = _p8_doc(
    title="Kanzleinotiz — Vorbereitung Verhandlung",
    document_type=DocumentType.OTHER,
    originator_type=OriginatorType.OWN,
    sender="kanzlei@sanctuary-counsel.de",
    received_date=datetime(2026, 4, 18),
    ingest_date=datetime(2026, 4, 18),
    significance_tier=SignificanceTier.ADMINISTRATIVE,
    ai_summary=[
        {
            "kind": "action",
            "text": "Interne Checkliste für Verhandlungsvorbereitung am 15.06.2026.",
        },
    ],
    key_passages=[],
    cost_delta=None,
)

db.flush()

# Additional AG relationships
db.add_all(
    [
        DocumentRelationship(
            from_document_id=p8_antrag_sv.id,
            to_document_id=p8_klageerwiderung.id,
            relationship_type=RelationshipType.REFERENCES,
            confidence=RelationshipConfidence.USER_CONFIRMED,
        ),
        DocumentRelationship(
            from_document_id=p8_beweisbeschluss.id,
            to_document_id=p8_antrag_sv.id,
            relationship_type=RelationshipType.REPLIES_TO,
            confidence=RelationshipConfidence.AI_DETECTED,
        ),
        DocumentRelationship(
            from_document_id=p8_beweisangebot.id,
            to_document_id=p8_gehaltsabrechnung.id,
            relationship_type=RelationshipType.ATTACHES_AS_PROOF,
            confidence=RelationshipConfidence.AI_DETECTED,
        ),
        DocumentRelationship(
            from_document_id=p8_beweisangebot.id,
            to_document_id=p8_antrag_sv.id,
            relationship_type=RelationshipType.REPLIES_TO,
            confidence=RelationshipConfidence.AI_DETECTED,
        ),
        DocumentRelationship(
            from_document_id=p8_duplik.id,
            to_document_id=p8_kontoauszuege.id,
            relationship_type=RelationshipType.ATTACHES_AS_PROOF,
            confidence=RelationshipConfidence.USER_CONFIRMED,
        ),
        DocumentRelationship(
            from_document_id=p8_duplik.id,
            to_document_id=p8_sv_gutachten.id,
            relationship_type=RelationshipType.REFERENCES,
            confidence=RelationshipConfidence.USER_CONFIRMED,
        ),
        DocumentRelationship(
            from_document_id=p8_duplik.id,
            to_document_id=p8_klageerwiderung.id,
            relationship_type=RelationshipType.REPLIES_TO,
            confidence=RelationshipConfidence.USER_CONFIRMED,
        ),
        DocumentRelationship(
            from_document_id=p8_sv_gutachten.id,
            to_document_id=p8_beweisangebot.id,
            relationship_type=RelationshipType.SUPERSEDES,
            confidence=RelationshipConfidence.AI_DETECTED,
        ),
        DocumentRelationship(
            from_document_id=p8_vb_bericht.id,
            to_document_id=p8_jugendamt.id,
            relationship_type=RelationshipType.REFERENCES,
            confidence=RelationshipConfidence.AI_DETECTED,
        ),
        DocumentRelationship(
            from_document_id=p8_duplik.id,
            to_document_id=p8_kindergarten.id,
            relationship_type=RelationshipType.ATTACHES_AS_PROOF,
            confidence=RelationshipConfidence.AI_DETECTED,
        ),
        DocumentRelationship(
            from_document_id=p8_sv_kostenrechnung.id,
            to_document_id=p8_beweisbeschluss.id,
            relationship_type=RelationshipType.SUPERSEDES,
            confidence=RelationshipConfidence.AI_DETECTED,
        ),
        DocumentRelationship(
            from_document_id=p8_stellungnahme.id,
            to_document_id=p8_sv_gutachten.id,
            relationship_type=RelationshipType.REFERENCES,
            confidence=RelationshipConfidence.AI_DETECTED,
        ),
    ]
)
db.commit()


# ═══════════════════════════════════════════════════════════════════════════
# PHASE 8 EXPANSION — OLG Hamburg appeal proceeding (proc_a2)
# ═══════════════════════════════════════════════════════════════════════════


def _p8_olg(**kwargs):
    defaults = {
        "case_id": "ADV-024-A",
        "proceeding_id": proc_a2.id,
        "needs_review": False,
        "review_reasons": [],
        "role": DocumentRole.STANDALONE,
        "court_relay": False,
        "thread_open": False,
        "extraction_confidence": {
            "sender": "high",
            "date": "high",
            "case_id": "high",
            "originator": "high",
        },
    }
    defaults.update(kwargs)
    # cost_delta was dropped from Document in Phase 3 migration (→ LegalCost/CostSignal).
    defaults.pop("cost_delta", None)
    if "content" not in defaults:
        defaults["content"] = _content(
            defaults["title"],
            defaults.get("originator_type", OriginatorType.UNKNOWN),
            defaults.get("sender"),
        )
        # The key passages appear verbatim in the text, so the document view has
        # something to highlight and pin.
        passages = [
            p["text"] for p in defaults.get("key_passages") or [] if p.get("text")
        ]
        if passages:
            defaults["content"] += "\n\n" + "\n\n".join(passages) + "\n"
    doc = Document(**defaults)
    db.add(doc)
    db.flush()
    return doc


p8_olg_beschwerde = _p8_olg(
    title="Beschwerdeschrift gegen AG-Beschluss",
    document_type=DocumentType.MOTION,
    originator_type=OriginatorType.OWN,
    sender="kanzlei@sanctuary-counsel.de",
    received_date=datetime(2026, 5, 10),
    ingest_date=datetime(2026, 5, 10),
    significance_tier=SignificanceTier.CRITICAL,
    ai_summary=[
        {
            "kind": "legal",
            "text": "Beschwerde gegen den AG Hamburg Beschluss vom 15.06.2026 fristgerecht eingelegt (§ 58 FamFG, 1-Monatsfrist).",
        },
        {
            "kind": "action",
            "text": "Beschwerdebegründung innerhalb von 2 Monaten einzureichen.",
        },
        {
            "kind": "finance",
            "text": "Gerichtskosten OLG: Vorschuss vorauss. 800–1.200 €.",
        },
    ],
    key_passages=[
        {
            "text": "Der Beschwerdeführer wendet sich gegen die Übertragung des Alleinsorgerechts auf die Kindesmutter.",
            "kind": "holding",
            "page": 1,
        },
        {
            "text": "Die Beschwerde wird binnen der gesetzlichen Frist von einem Monat nach Zustellung eingelegt.",
            "kind": "neutral",
            "page": 1,
        },
    ],
    cost_delta=None,
)

p8_olg_eingang = _p8_olg(
    title="Eingangsbestätigung OLG Hamburg",
    document_type=DocumentType.CORRESPONDENCE,
    originator_type=OriginatorType.COURT,
    sender="poststelle@olg-hamburg.de",
    received_date=datetime(2026, 5, 15),
    ingest_date=datetime(2026, 5, 15),
    significance_tier=SignificanceTier.ADMINISTRATIVE,
    ai_summary=[
        {
            "kind": "legal",
            "text": "OLG bestätigt Eingang der Beschwerde, Az. 2 UF 87/26 zugeteilt.",
        },
    ],
    key_passages=[],
    cost_delta=None,
)

p8_olg_rvg_anforderung = _p8_olg(
    title="Kostenvorschussanforderung OLG",
    document_type=DocumentType.INVOICE,
    originator_type=OriginatorType.COURT,
    sender="poststelle@olg-hamburg.de",
    received_date=datetime(2026, 5, 20),
    ingest_date=datetime(2026, 5, 20),
    significance_tier=SignificanceTier.SIGNIFICANT,
    ai_summary=[
        {"kind": "finance", "text": "GKG-Vorschuss OLG: 1.128 € bis 10.06.2026."},
        {
            "kind": "action",
            "text": "Überweisung innerhalb von 3 Wochen, sonst Verwerfung der Beschwerde.",
        },
    ],
    key_passages=[
        {
            "text": "Bei Nichteinzahlung des Kostenvorschusses i.H.v. 1.128,00 € wird die Beschwerde als unzulässig verworfen (§ 66 Abs. 3 GKG).",
            "kind": "deadline",
            "page": 1,
        },
    ],
    cost_delta={
        "amount": 1128,
        "direction": "debit",
        "description": "GKG-Vorschuss OLG Hamburg",
    },
)

p8_olg_einzahlung = _p8_olg(
    title="Einzahlung GKG OLG",
    document_type=DocumentType.CORRESPONDENCE,
    originator_type=OriginatorType.OWN,
    sender="kanzlei@sanctuary-counsel.de",
    received_date=datetime(2026, 6, 1),
    ingest_date=datetime(2026, 6, 1),
    significance_tier=SignificanceTier.ADMINISTRATIVE,
    ai_summary=[
        {
            "kind": "finance",
            "text": "GKG-Vorschuss OLG 1.128 € fristgerecht eingezahlt.",
        },
    ],
    key_passages=[],
    cost_delta={
        "amount": 1128,
        "direction": "debit",
        "description": "GKG OLG eingezahlt",
    },
)

p8_olg_begruendung = _p8_olg(
    title="Beschwerdebegründung",
    document_type=DocumentType.STATEMENT,
    originator_type=OriginatorType.OWN,
    sender="kanzlei@sanctuary-counsel.de",
    received_date=datetime(2026, 6, 15),
    ingest_date=datetime(2026, 6, 15),
    significance_tier=SignificanceTier.SIGNIFICANT,
    ai_summary=[
        {
            "kind": "legal",
            "text": "AG hat Kindeswillensäußerungen unzureichend gewürdigt; Alleinsorge ist verfassungswidrig ohne hinreichende Begründung.",
        },
        {"kind": "action", "text": "Gegenseite hat 1 Monat zur Erwiderung."},
    ],
    key_passages=[
        {
            "text": "Die Vorinstanz hat die Aussagen des Verfahrensbeistands und den Kindeswillen nicht hinreichend in die Abwägung einbezogen.",
            "kind": "holding",
            "page": 3,
        },
        {
            "text": "Ein Alleinsorgerecht greift in das Elternrecht des Beschwerdeführers aus Art. 6 Abs. 2 GG ein und bedarf stärkerer Rechtfertigung.",
            "kind": "holding",
            "page": 5,
        },
    ],
    cost_delta=None,
)

# OLG relay bundle: forwards opposing response + third-party brief
p8_olg_relay = _p8_olg(
    title="Weiterleitung OLG — Beschwerdeerwiderung",
    document_type=DocumentType.RELAY,
    originator_type=OriginatorType.COURT,
    sender="poststelle@olg-hamburg.de",
    received_date=datetime(2026, 7, 5),
    ingest_date=datetime(2026, 7, 5),
    significance_tier=SignificanceTier.SIGNIFICANT,
    court_relay=True,
    role=DocumentRole.COVER_LETTER,
    ai_summary=[
        {
            "kind": "legal",
            "text": "OLG leitet Beschwerdeerwiderung des Beklagten und ergänzende Stellungnahme Jugendamt weiter.",
        },
    ],
    key_passages=[],
    cost_delta=None,
)

p8_olg_erwiderung = _p8_olg(
    title="Beschwerdeerwiderung Beklagter",
    document_type=DocumentType.STATEMENT,
    originator_type=OriginatorType.COURT,
    attributed_originator="opposing",
    sender="poststelle@olg-hamburg.de",
    received_date=datetime(2026, 7, 5),
    ingest_date=datetime(2026, 7, 5),
    significance_tier=SignificanceTier.SIGNIFICANT,
    role=DocumentRole.ENCLOSURE,
    ai_summary=[
        {
            "kind": "legal",
            "text": "Beklagter beantragt Zurückweisung der Beschwerde. AG-Entscheidung sei korrekt.",
        },
        {
            "kind": "finance",
            "text": "Beklagter verlangt Kostentragung durch Beschwerdeführer: vorauss. 2.400 €.",
        },
    ],
    key_passages=[
        {
            "text": "Die Beschwerde ist unbegründet. Das Amtsgericht hat den Sachverhalt zutreffend gewürdigt.",
            "kind": "holding",
            "page": 1,
        },
        {
            "text": "Antrag: Beschwerde zurückweisen; Kosten dem Beschwerdeführer auferlegen.",
            "kind": "holding",
            "page": 4,
        },
    ],
    cost_delta={
        "amount": 2400,
        "direction": "opposing_claim",
        "description": "Gegenseite fordert OLG-Kostenerstattung",
    },
)

p8_olg_jugendamt = _p8_olg(
    title="Ergänzungsstellungnahme Jugendamt OLG",
    document_type=DocumentType.REPORT,
    originator_type=OriginatorType.COURT,
    attributed_originator="third_party",
    sender="poststelle@olg-hamburg.de",
    received_date=datetime(2026, 7, 5),
    ingest_date=datetime(2026, 7, 5),
    significance_tier=SignificanceTier.SIGNIFICANT,
    role=DocumentRole.ENCLOSURE,
    thread_open=True,
    ai_summary=[
        {
            "kind": "legal",
            "text": "Jugendamt revidiert frühere Aussage: empfiehlt nun geteiltes Wechselmodell statt Alleinsorge.",
        },
        {
            "kind": "action",
            "text": "Starkes Argument für Beschwerde — in ergänzendem Schriftsatz hervorheben.",
        },
    ],
    key_passages=[
        {
            "text": "Nach erneuter Prüfung empfiehlt das Jugendamt Hamburg ein Wechselmodell (50/50) als beste Lösung für das Kindeswohl.",
            "kind": "holding",
            "page": 2,
        },
    ],
    cost_delta=None,
)

p8_olg_erwiderung.parent_id = p8_olg_relay.id
p8_olg_jugendamt.parent_id = p8_olg_relay.id
db.flush()

p8_olg_beschluss = _p8_olg(
    title="Beschluss OLG Hamburg",
    document_type=DocumentType.RULING,
    originator_type=OriginatorType.COURT,
    sender="poststelle@olg-hamburg.de",
    received_date=None,  # ghost — not yet received
    ingest_date=datetime(2026, 8, 20),
    significance_tier=SignificanceTier.CRITICAL,
    ai_summary=[
        {
            "kind": "action",
            "text": "OLG-Beschluss ausstehend — Entscheidung voraussichtlich Q3 2026.",
        },
    ],
    key_passages=[],
    cost_delta=None,
)
db.flush()

db.add_all(
    [
        DocumentRelationship(
            from_document_id=p8_olg_beschwerde.id,
            to_document_id=p8_pkh.id,
            relationship_type=RelationshipType.REFERENCES,
            confidence=RelationshipConfidence.USER_CONFIRMED,
        ),
        DocumentRelationship(
            from_document_id=p8_olg_begruendung.id,
            to_document_id=p8_olg_beschwerde.id,
            relationship_type=RelationshipType.REPLIES_TO,
            confidence=RelationshipConfidence.USER_CONFIRMED,
        ),
        DocumentRelationship(
            from_document_id=p8_olg_begruendung.id,
            to_document_id=p8_vb_bericht.id,
            relationship_type=RelationshipType.REFERENCES,
            confidence=RelationshipConfidence.AI_DETECTED,
        ),
        DocumentRelationship(
            from_document_id=p8_olg_einzahlung.id,
            to_document_id=p8_olg_rvg_anforderung.id,
            relationship_type=RelationshipType.ATTACHES_AS_PROOF,
            confidence=RelationshipConfidence.USER_CONFIRMED,
        ),
        DocumentRelationship(
            from_document_id=p8_olg_erwiderung.id,
            to_document_id=p8_olg_begruendung.id,
            relationship_type=RelationshipType.REPLIES_TO,
            confidence=RelationshipConfidence.AI_DETECTED,
        ),
        DocumentRelationship(
            from_document_id=p8_olg_jugendamt.id,
            to_document_id=p8_jugendamt.id,
            relationship_type=RelationshipType.SUPERSEDES,
            confidence=RelationshipConfidence.AI_DETECTED,
        ),
        DocumentRelationship(
            from_document_id=p8_olg_beschluss.id,
            to_document_id=p8_olg_erwiderung.id,
            relationship_type=RelationshipType.REFERENCES,
            confidence=RelationshipConfidence.AI_DETECTED,
        ),
    ]
)
db.commit()


# ═══════════════════════════════════════════════════════════════════════════
# CLAIMS — Truth Map for ADV-024-A (both proceedings)
# Wave 2A: claims are global. Each seed claim gets an ASSERTS evidence row
# pointing at the document that originated it; that's how it scopes to the
# case (via the document's case_id).
# ═══════════════════════════════════════════════════════════════════════════


_asserts_rows: dict[tuple[int, int], ClaimEvidence] = {}


def _add_claim_evidence(rows):
    """A claim links to a document once (uq_claim_evidence_claim_document): a row
    for the asserting document refines its ASSERTS row instead of adding a second."""
    for row in rows:
        asserts = _asserts_rows.get((row.claim_id, row.document_id))
        if asserts is None:
            db.add(row)
        else:
            asserts.excerpt = row.excerpt
            asserts.confidence = row.confidence


def _seed_claim(asserting_doc, claim_text, claim_type, status, first_made, updated):
    claim = Claim(
        claim_text=claim_text,
        claim_type=claim_type,
        status=status,
        first_made_at=first_made,
        last_updated_at=updated,
    )
    db.add(claim)
    db.flush()
    asserts = ClaimEvidence(
        claim_id=claim.id,
        document_id=asserting_doc.id,
        role=ClaimEvidenceRole.ASSERTS,
        ingest_date=first_made,
    )
    db.add(asserts)
    _asserts_rows[(claim.id, asserting_doc.id)] = asserts
    return claim


cl1 = _seed_claim(
    p8_klageerwiderung,
    "Der Beklagte war in dem Zeitraum Januar bis Oktober 2025 nicht leistungsfähig.",
    ClaimType.FACTUAL,
    ClaimStatus.CONTESTED,
    datetime(2026, 1, 20),
    datetime(2026, 4, 5),
)
cl2 = _seed_claim(
    p8_klage,
    "Die Klägerin hat Anspruch auf rückständigen Kindesunterhalt i.H.v. 24.000 €.",
    ClaimType.LEGAL,
    ClaimStatus.CONTESTED,
    datetime(2025, 11, 15),
    datetime(2026, 4, 15),
)
cl3 = _seed_claim(
    p8_klage,
    "Lukas Vane lebt seit der Trennung im Januar 2025 im Haushalt der Mutter.",
    ClaimType.FACTUAL,
    ClaimStatus.ESTABLISHED,
    datetime(2025, 11, 15),
    datetime(2026, 4, 8),
)
cl4 = _seed_claim(
    p8_jugendamt,
    "Die Kommunikation der Eltern ist so schwerwiegend gestört, dass gemeinsame Sorge nicht funktioniert.",
    ClaimType.FACTUAL,
    ClaimStatus.CONTESTED,
    datetime(2026, 1, 20),
    datetime(2026, 4, 8),
)
cl5 = _seed_claim(
    p8_klage,
    "Das Alleinsorgerecht der Mutter entspricht dem Kindeswohl des Lukas Vane.",
    ClaimType.LEGAL,
    ClaimStatus.CONTESTED,
    datetime(2025, 11, 15),
    datetime(2026, 4, 8),
)
cl6 = _seed_claim(
    p8_sv_gutachten,
    "Das bereinigte Nettoeinkommen des Beklagten beträgt durchschnittlich 3.120 €/Monat.",
    ClaimType.FACTUAL,
    ClaimStatus.ASSERTED,
    datetime(2026, 4, 5),
    datetime(2026, 4, 5),
)
cl7 = _seed_claim(
    p8_pkh,
    "Die Voraussetzungen für Prozesskostenhilfe lagen bei Antragstellung vor.",
    ClaimType.PROCEDURAL,
    ClaimStatus.ESTABLISHED,
    datetime(2026, 2, 4),
    datetime(2026, 2, 4),
)
cl8 = _seed_claim(
    p8_klageerwiderung,
    "Die Anlage B3 (Gehaltsabrechnung) weist die tatsächliche Einkommenssituation des Beklagten korrekt aus.",
    ClaimType.FACTUAL,
    ClaimStatus.REFUTED,
    datetime(2026, 1, 20),
    datetime(2026, 4, 15),
)
cl9 = _seed_claim(
    p8_olg_beschwerde,
    "Die Beschwerde gegen den AG-Beschluss ist fristgerecht und zulässig erhoben worden.",
    ClaimType.PROCEDURAL,
    ClaimStatus.ESTABLISHED,
    datetime(2026, 5, 10),
    datetime(2026, 5, 15),
)
cl10 = _seed_claim(
    p8_olg_begruendung,
    "Das Amtsgericht hat den geäußerten Kindeswillen und den Verfahrensbeistandsbericht unzureichend gewürdigt.",
    ClaimType.LEGAL,
    ClaimStatus.ASSERTED,
    datetime(2026, 6, 15),
    datetime(2026, 6, 15),
)
db.flush()

_add_claim_evidence(
    [
        # cl1: Beklagter's Leistungsunfähigkeit — CONTESTED
        ClaimEvidence(
            claim_id=cl1.id,
            document_id=p8_klageerwiderung.id,
            role=ClaimEvidenceRole.SUPPORTS,
            excerpt="Der Beklagte war in dem genannten Zeitraum nicht leistungsfähig.",
            confidence=RelationshipConfidence.AI_DETECTED,
        ),
        ClaimEvidence(
            claim_id=cl1.id,
            document_id=p8_gehaltsabrechnung.id,
            role=ClaimEvidenceRole.SUPPORTS,
            excerpt="Kurzarbeitergeld ab August 2025: Nettolohn reduziert auf 2.640,00 €/Monat.",
            confidence=RelationshipConfidence.AI_DETECTED,
        ),
        ClaimEvidence(
            claim_id=cl1.id,
            document_id=p8_kontoauszuege.id,
            role=ClaimEvidenceRole.REFUTES,
            excerpt="Regelmäßige monatliche Eingänge 'Gehalt Lagermax GmbH' i.H.v. 3.800–3.900 €.",
            confidence=RelationshipConfidence.USER_CONFIRMED,
        ),
        ClaimEvidence(
            claim_id=cl1.id,
            document_id=p8_sv_gutachten.id,
            role=ClaimEvidenceRole.CONTESTS,
            excerpt="Die tatsächliche Leistungsfähigkeit lag nie unter 2.800 €.",
            confidence=RelationshipConfidence.AI_DETECTED,
        ),
        # cl2: Unterhaltsforderung — CONTESTED
        ClaimEvidence(
            claim_id=cl2.id,
            document_id=p8_klage.id,
            role=ClaimEvidenceRole.SUPPORTS,
            excerpt="Der Beklagte schuldet gemäß § 1601 BGB rückständigen Unterhalt",
            confidence=RelationshipConfidence.USER_CONFIRMED,
        ),
        ClaimEvidence(
            claim_id=cl2.id,
            document_id=p8_klageerwiderung.id,
            role=ClaimEvidenceRole.CONTESTS,
            excerpt="Die Klageforderung wird in vollem Umfang bestritten.",
            confidence=RelationshipConfidence.AI_DETECTED,
        ),
        ClaimEvidence(
            claim_id=cl2.id,
            document_id=p8_sv_gutachten.id,
            role=ClaimEvidenceRole.SUPPORTS,
            excerpt="Unterhaltspflicht nach Düsseldorfer Tabelle: 487 €/Monat.",
            confidence=RelationshipConfidence.AI_DETECTED,
        ),
        # cl3: Lukas lebt bei der Mutter — ESTABLISHED
        ClaimEvidence(
            claim_id=cl3.id,
            document_id=p8_jugendamt.id,
            role=ClaimEvidenceRole.SUPPORTS,
            excerpt="Das Jugendamt bestätigt die Betreuungssituation.",
            confidence=RelationshipConfidence.AI_DETECTED,
        ),
        ClaimEvidence(
            claim_id=cl3.id,
            document_id=p8_kindergarten.id,
            role=ClaimEvidenceRole.CITES_AS_PROOF,
            excerpt="Gebühren werden von Frau Vane entrichtet.",
            confidence=RelationshipConfidence.USER_CONFIRMED,
        ),
        ClaimEvidence(
            claim_id=cl3.id,
            document_id=p8_vb_bericht.id,
            role=ClaimEvidenceRole.SUPPORTS,
            excerpt="Lukas äußert ausdrücklich den Wunsch, beide Elternteile regelmäßig zu sehen.",
            confidence=RelationshipConfidence.AI_DETECTED,
        ),
        # cl4: Kommunikation gestört — CONTESTED
        ClaimEvidence(
            claim_id=cl4.id,
            document_id=p8_jugendamt.id,
            role=ClaimEvidenceRole.SUPPORTS,
            excerpt="Erhebliche Defizite in der Kooperationsfähigkeit.",
            confidence=RelationshipConfidence.AI_DETECTED,
        ),
        ClaimEvidence(
            claim_id=cl4.id,
            document_id=p8_vb_bericht.id,
            role=ClaimEvidenceRole.CONTESTS,
            excerpt="Die Kommunikationsprobleme der Eltern sind erheblich, rechtfertigen jedoch kein Alleinsorgerecht.",
            confidence=RelationshipConfidence.AI_DETECTED,
        ),
        ClaimEvidence(
            claim_id=cl4.id,
            document_id=p8_klageerwiderung.id,
            role=ClaimEvidenceRole.REFUTES,
            excerpt="Die Klageforderung wird in vollem Umfang bestritten.",
            confidence=RelationshipConfidence.AI_DETECTED,
        ),
        # cl5: Alleinsorge = Kindeswohl — CONTESTED
        ClaimEvidence(
            claim_id=cl5.id,
            document_id=p8_klage.id,
            role=ClaimEvidenceRole.SUPPORTS,
            excerpt="Antrag auf Übertragung des Alleinsorgerechts.",
            confidence=RelationshipConfidence.USER_CONFIRMED,
        ),
        ClaimEvidence(
            claim_id=cl5.id,
            document_id=p8_jugendamt.id,
            role=ClaimEvidenceRole.CONTESTS,
            excerpt="Empfehlung: gemeinsame elterliche Sorge beibehalten.",
            confidence=RelationshipConfidence.AI_DETECTED,
        ),
        ClaimEvidence(
            claim_id=cl5.id,
            document_id=p8_vb_bericht.id,
            role=ClaimEvidenceRole.REFUTES,
            excerpt="Ein Alleinsorgerecht der Mutter widerspricht dem erklärten Willen des Kindes.",
            confidence=RelationshipConfidence.USER_CONFIRMED,
        ),
        ClaimEvidence(
            claim_id=cl5.id,
            document_id=p8_duplik.id,
            role=ClaimEvidenceRole.SUPPORTS,
            excerpt="Die Klägerin hält den Antrag auf Übertragung des Alleinsorgerechts vollumfänglich aufrecht.",
            confidence=RelationshipConfidence.USER_CONFIRMED,
        ),
        # cl6: SV-Einkommen 3.120 € — ASSERTED
        ClaimEvidence(
            claim_id=cl6.id,
            document_id=p8_sv_gutachten.id,
            role=ClaimEvidenceRole.CITES_AS_PROOF,
            excerpt="Das bereinigte Nettoeinkommen des Verpflichteten beträgt durchschnittlich 3.120,00 €.",
            confidence=RelationshipConfidence.USER_CONFIRMED,
        ),
        ClaimEvidence(
            claim_id=cl6.id,
            document_id=p8_beweisangebot.id,
            role=ClaimEvidenceRole.CONTESTS,
            excerpt="Die behauptete Leistungsfähigkeit von 3.800 € netto wird ausdrücklich bestritten.",
            confidence=RelationshipConfidence.AI_DETECTED,
        ),
        ClaimEvidence(
            claim_id=cl6.id,
            document_id=p8_duplik.id,
            role=ClaimEvidenceRole.SUPPORTS,
            excerpt="Das Sachverständigengutachten Bauer belegt Leistungsfähigkeit von min. 3.120 €/Monat.",
            confidence=RelationshipConfidence.USER_CONFIRMED,
        ),
        # cl7: PKH — ESTABLISHED
        ClaimEvidence(
            claim_id=cl7.id,
            document_id=p8_pkh.id,
            role=ClaimEvidenceRole.CITES_AS_PROOF,
            excerpt="Der Klägerin wird Prozesskostenhilfe ohne Ratenzahlung bewilligt.",
            confidence=RelationshipConfidence.USER_CONFIRMED,
        ),
        # cl8: Anlage B3 korrekt — REFUTED
        ClaimEvidence(
            claim_id=cl8.id,
            document_id=p8_gehaltsabrechnung.id,
            role=ClaimEvidenceRole.SUPPORTS,
            excerpt="Kurzarbeitergeld ab August 2025: Nettolohn reduziert auf 2.640,00 €/Monat.",
            confidence=RelationshipConfidence.AI_DETECTED,
        ),
        ClaimEvidence(
            claim_id=cl8.id,
            document_id=p8_kontoauszuege.id,
            role=ClaimEvidenceRole.REFUTES,
            excerpt="Regelmäßige monatliche Eingänge i.H.v. 3.800–3.900 €.",
            confidence=RelationshipConfidence.USER_CONFIRMED,
        ),
        ClaimEvidence(
            claim_id=cl8.id,
            document_id=p8_sv_gutachten.id,
            role=ClaimEvidenceRole.REFUTES,
            excerpt="Kurzarbeit teilweise durch Prämien kompensiert.",
            confidence=RelationshipConfidence.AI_DETECTED,
        ),
        # cl9: Beschwerde zulässig — ESTABLISHED
        ClaimEvidence(
            claim_id=cl9.id,
            document_id=p8_olg_beschwerde.id,
            role=ClaimEvidenceRole.SUPPORTS,
            excerpt="Die Beschwerde wird binnen der gesetzlichen Frist von einem Monat eingelegt.",
            confidence=RelationshipConfidence.USER_CONFIRMED,
        ),
        ClaimEvidence(
            claim_id=cl9.id,
            document_id=p8_olg_eingang.id,
            role=ClaimEvidenceRole.CITES_AS_PROOF,
            excerpt="Az. 2 UF 87/26 zugeteilt.",
            confidence=RelationshipConfidence.AI_DETECTED,
        ),
        # cl10: AG hat Kindeswillen nicht berücksichtigt — ASSERTED
        ClaimEvidence(
            claim_id=cl10.id,
            document_id=p8_vb_bericht.id,
            role=ClaimEvidenceRole.SUPPORTS,
            excerpt="Lukas äußert ausdrücklich den Wunsch, beide Elternteile regelmäßig zu sehen.",
            confidence=RelationshipConfidence.USER_CONFIRMED,
        ),
        ClaimEvidence(
            claim_id=cl10.id,
            document_id=p8_olg_jugendamt.id,
            role=ClaimEvidenceRole.SUPPORTS,
            excerpt="Nach erneuter Prüfung empfiehlt das Jugendamt Hamburg ein Wechselmodell.",
            confidence=RelationshipConfidence.AI_DETECTED,
        ),
        ClaimEvidence(
            claim_id=cl10.id,
            document_id=p8_olg_erwiderung.id,
            role=ClaimEvidenceRole.CONTESTS,
            excerpt="Das Amtsgericht hat den Sachverhalt zutreffend gewürdigt.",
            confidence=RelationshipConfidence.AI_DETECTED,
        ),
    ]
)
db.commit()


# ═══════════════════════════════════════════════════════════════════════════
# Additional Action Items — all 4 ActionItemType values
# ═══════════════════════════════════════════════════════════════════════════
db.add_all(
    [
        ActionItem(
            case_id="ADV-024-A",
            proceeding_id=proc_a.id,
            source_document_id=p8_sv_kostenrechnung.id,
            title="SV-Resthonorar überweisen (1.340 €)",
            description="Frist 30.04.2026. Konto: Amtsgericht Hamburg.",
            due_date=datetime(2026, 4, 30),
            action_type=ActionItemType.DEADLINE,
            status=ActionItemStatus.OPEN,
        ),
        # Still open although the Duplik answers it: the list says so.
        ActionItem(
            case_id="ADV-024-A",
            proceeding_id=proc_a.id,
            source_document_id=p8_klageerwiderung.id,
            title="Erwiderung auf die Klageerwiderung",
            description="Stellungnahme zu den bestrittenen Tatsachen.",
            due_date=datetime(2026, 4, 20),
            action_type=ActionItemType.RESPONSE_REQUIRED,
            status=ActionItemStatus.OPEN,
        ),
        ActionItem(
            case_id="ADV-024-A",
            proceeding_id=proc_a.id,
            source_document_id=p8_bestellung_vb.id,
            title="Anhörungstermin AG Hamburg",
            description="Persönliche Anhörung der Eltern, Saal 127.",
            due_date=datetime(2026, 3, 12),
            action_type=ActionItemType.COURT_DATE,
            status=ActionItemStatus.OPEN,
        ),
        ActionItem(
            case_id="ADV-024-A",
            proceeding_id=proc_a.id,
            source_document_id=p8_ladung.id,
            title="Verhandlungstermin AG Hamburg",
            description="Saal 127, 09:30 Uhr. Zeugen und SV-Gutachten mitnehmen.",
            due_date=datetime(2026, 6, 15),
            action_type=ActionItemType.COURT_DATE,
            status=ActionItemStatus.OPEN,
        ),
        ActionItem(
            case_id="ADV-024-A",
            proceeding_id=proc_a.id,
            source_document_id=p8_vb_bericht.id,
            title="Stellungnahme zum VB-Bericht",
            description="Verfahrensbeistand empfiehlt Wechselmodell — unsere Position darlegen.",
            due_date=datetime(2026, 6, 1),
            action_type=ActionItemType.RESPONSE_REQUIRED,
            status=ActionItemStatus.OPEN,
        ),
        ActionItem(
            case_id="ADV-024-A",
            proceeding_id=proc_a.id,
            source_document_id=p8_ladung.id,
            title="Schriftsätze und Beweismittel bis 01.06.2026 einreichen",
            description="Duplik, Anlage K3, SV-Gutachten fristgerecht einreichen.",
            due_date=datetime(2026, 6, 1),
            action_type=ActionItemType.FILING_REQUIRED,
            status=ActionItemStatus.COMPLETED,
        ),
        ActionItem(
            case_id="ADV-024-A",
            proceeding_id=proc_a.id,
            source_document_id=p8_beweisbeschluss.id,
            title="SV-Vorschuss eingezahlt ✓",
            description="1.500 € an Amtsgericht Hamburg überwiesen.",
            due_date=datetime(2026, 3, 22),
            action_type=ActionItemType.DEADLINE,
            status=ActionItemStatus.COMPLETED,
        ),
        ActionItem(
            case_id="ADV-024-A",
            proceeding_id=proc_a2.id,
            source_document_id=p8_olg_rvg_anforderung.id,
            title="GKG-Vorschuss OLG eingezahlt ✓",
            description="1.128 € fristgerecht überwiesen.",
            due_date=datetime(2026, 6, 10),
            action_type=ActionItemType.DEADLINE,
            status=ActionItemStatus.COMPLETED,
        ),
        ActionItem(
            case_id="ADV-024-A",
            proceeding_id=proc_a2.id,
            source_document_id=p8_olg_jugendamt.id,
            title="Ergänzender Schriftsatz OLG — Jugendamt-Revision",
            description="OLG-Jugendamt revidiert auf Wechselmodell — sofort Stellung nehmen.",
            due_date=datetime(2026, 7, 25),
            action_type=ActionItemType.FILING_REQUIRED,
            status=ActionItemStatus.OPEN,
        ),
        ActionItem(
            case_id="ADV-024-A",
            proceeding_id=proc_a2.id,
            source_document_id=None,
            title="OLG-Beschluss erwartet (Q3 2026)",
            description="Voraussichtlich Aug/Sep 2026. Termin beobachten.",
            due_date=datetime(2026, 9, 30),
            action_type=ActionItemType.COURT_DATE,
            status=ActionItemStatus.OPEN,
        ),
    ]
)

# ── More UserReactions covering all 4 types on expanded docs ──────────────
db.add_all(
    [
        UserReaction(
            user_id=_admin.id,
            document_id=p8_sv_gutachten.id,
            reaction=UserReactionType.TRUE,
            notes="SV-Gutachten bestätigt unsere Kernthese — starkes Beweismittel.",
        ),
        UserReaction(
            user_id=_admin.id,
            document_id=p8_beweisangebot.id,
            reaction=UserReactionType.LIES,
            notes="Beklagter bestreitet Leistungsfähigkeit obwohl Kontoauszüge Gegenteil belegen.",
        ),
        UserReaction(
            user_id=_admin.id,
            document_id=p8_vb_bericht.id,
            reaction=UserReactionType.NEEDS_PROOF,
            notes="VB empfiehlt Wechselmodell ohne konkrete Begründung — vertiefen.",
        ),
        UserReaction(
            user_id=_admin.id,
            document_id=p8_beweisbeschluss.id,
            reaction=UserReactionType.TRUE,
            notes="Beweisbeschluss — SV-Antrag erfolgreich.",
        ),
        UserReaction(
            user_id=_admin.id,
            document_id=p8_olg_jugendamt.id,
            reaction=UserReactionType.PRECEDENT,
            notes="OLG-Jugendamt Wechselmodell-Empfehlung — faktisches Novum, zitieren.",
        ),
        UserReaction(
            user_id=_admin.id,
            document_id=p8_gehaltsabrechnung.id,
            reaction=UserReactionType.LIES,
            notes="Kurzarbeit-Argument widerlegt durch SV-Gutachten und Kontoauszüge.",
        ),
        UserReaction(
            user_id=_admin.id,
            document_id=p8_duplik.id,
            reaction=UserReactionType.TRUE,
            notes="Duplik präzise — SV-Befund gut eingearbeitet.",
        ),
    ]
)

# ── Update case brief to reflect OLG stage ────────────────────────────────
case_a.ai_brief = {
    "schema_version": 1,
    "status_line": (
        "AG Hamburg hat Alleinsorge der Mutter übertragen. Beklagter hat Beschwerde beim OLG Hamburg "
        "eingelegt (Az. 2 UF 87/26). Jugendamt OLG revidiert Empfehlung auf Wechselmodell — "
        "starkes neues Argument. OLG-Beschluss ausstehend Q3 2026."
    ),
    "key_risks": [
        {
            "id": "r1",
            "severity": "critical",
            "label": "OLG kann Alleinsorge kippen",
            "sub": "Wechselmodell-Empfehlung schwächt unsere Position",
        },
        {
            "id": "r2",
            "severity": "near",
            "label": "Ergänzenden OLG-Schriftsatz einreichen",
            "sub": "Frist 25.07.2026 — dringend",
        },
        {
            "id": "r3",
            "severity": "near",
            "label": "SV-Resthonorar offen",
            "sub": "1.340 € fällig 30.04.2026 (überfällig)",
        },
        {
            "id": "r4",
            "severity": "low",
            "label": "Kostenrisiko OLG-Niederlage",
            "sub": "ca. 3.500–5.000 € Gegnerkosten",
        },
    ],
    "open_threads": [
        {
            "thread": "OLG-Beschluss",
            "description": "Entscheidung ausstehend — voraussichtlich Aug/Sep 2026",
        },
        {
            "thread": "Wechselmodell-Reaktion",
            "description": "Ergänzender Schriftsatz zu OLG-Jugendamt-Revision erforderlich",
        },
        {
            "thread": "VB-Bericht",
            "description": "Verfahrensbeistand empfiehlt Wechselmodell — Gegenposition begründen",
        },
    ],
    "recent_development": (
        "OLG-Jugendamt revidiert am 05.07.2026 Empfehlung auf Wechselmodell (50/50) — "
        "schwächt Alleinsorgeantrag erheblich. SV-Gutachten Bauer stützt Unterhaltsforderung."
    ),
}
case_a.ai_brief_updated_at = datetime(2026, 7, 5)
case_a.parties = [
    {"key": "klaegerin", "color": "own", "label": "Klägerin", "name": "Björn Hansen"},
    {
        "key": "beklagter",
        "color": "opposing",
        "label": "Beklagter",
        "name": "M. Müller, RA Dr. Schneider",
    },
    {
        "key": "gericht",
        "color": "court",
        "label": "Gericht",
        "name": "AG Hamburg / OLG Hamburg",
    },
    {
        "key": "jugendamt",
        "color": "third",
        "label": "Dritte",
        "name": "Jugendamt Hamburg, VB Dr. Sommer, SV Bauer",
    },
]
case_a.total_cost_exposure = 2850000  # cents — 28.500 €
db.commit()


# ═══════════════════════════════════════════════════════════════════════════
# ADV-031-B and ADV-100-X — smaller cases, so their dashboards are not empty.
# ═══════════════════════════════════════════════════════════════════════════
proc_c = Proceeding(
    case_id="ADV-100-X",
    court_name="Landgericht Frankfurt am Main",
    court_level=ProceedingCourtLevel.LG,
    subject_matter="Art. 82 DSGVO — Schadensersatz",
    az_court="2-03 O 215/26",
    status=ProceedingStatus.ACTIVE,
    started_at=datetime(2026, 3, 2),
)
db.add(proc_c)
db.flush()


def _small_doc(
    case_id, proc, title, doc_type, originator, sender, day, tier, summary, passage
):
    return _p8_doc(
        case_id=case_id,
        proceeding_id=proc.id,
        title=title,
        document_type=doc_type,
        originator_type=originator,
        attributed_originator=None,
        sender=sender,
        received_date=day,
        ingest_date=day,
        significance_tier=tier,
        ai_summary=[{"kind": kind, "text": text} for kind, text in summary],
        key_passages=[{"text": passage, "kind": "holding", "page": 1}],
    )


_b_klage = _small_doc(
    "ADV-031-B", proc_b, "Klageschrift", DocumentType.MOTION, OriginatorType.OWN,
    "kanzlei@sanctuary-counsel.de", datetime(2026, 7, 14), SignificanceTier.CRITICAL,
    [
        ("legal", "Schadensersatzklage nach § 823 BGB wegen fehlerhafter Bauleistung."),
        ("finance", "Streitwert: 60.000 €; Gerichtskostenvorschuss eingezahlt."),
    ],
    "Die Beklagte hat die Abdichtung mangelhaft ausgeführt; der Schaden beträgt 58.400 €.",
)  # fmt: skip
_b_erwiderung = _small_doc(
    "ADV-031-B", proc_b, "Klageerwiderung", DocumentType.STATEMENT, OriginatorType.OPPOSING,
    "gegenseite@kanzlei-opposition.de", datetime(2026, 8, 20), SignificanceTier.SIGNIFICANT,
    [
        ("legal", "Die Beklagte bestreitet den Mangel und beruft sich auf Verjährung."),
        ("action", "Replik auf die Verjährungseinrede binnen vier Wochen."),
    ],
    "Etwaige Ansprüche sind nach § 634a BGB verjährt.",
)  # fmt: skip
_b_beweis = _small_doc(
    "ADV-031-B", proc_b, "Beweisbeschluss", DocumentType.RULING, OriginatorType.COURT,
    "geschaeftsstelle@lg-berlin.de", datetime(2026, 9, 18), SignificanceTier.CRITICAL,
    [
        ("legal", "Das Gericht ordnet ein Sachverständigengutachten zur Abdichtung an."),
        ("finance", "Auslagenvorschuss von 2.500 € für den Sachverständigen."),
    ],
    "Es wird Beweis erhoben durch Einholung eines Sachverständigengutachtens.",
)  # fmt: skip
_b_replik = _small_doc(
    "ADV-031-B", proc_b, "Replik", DocumentType.STATEMENT, OriginatorType.OWN,
    "kanzlei@sanctuary-counsel.de", datetime(2026, 10, 2), SignificanceTier.SIGNIFICANT,
    [("legal", "Verjährung ist nicht eingetreten; Hemmung durch Verhandlungen (§ 203 BGB).")],
    "Die Verjährung war durch die laufenden Nachbesserungsverhandlungen gehemmt.",
)  # fmt: skip
db.add_all(
    [
        DocumentRelationship(
            from_document_id=_b_erwiderung.id,
            to_document_id=_b_klage.id,
            relationship_type=RelationshipType.REPLIES_TO,
            confidence=RelationshipConfidence.USER_CONFIRMED,
        ),
        DocumentRelationship(
            from_document_id=_b_replik.id,
            to_document_id=_b_erwiderung.id,
            relationship_type=RelationshipType.REPLIES_TO,
            confidence=RelationshipConfidence.AI_DETECTED,
        ),
    ]
)
_b_cl1 = _seed_claim(
    _b_klage,
    "Die Abdichtung des Kellers wurde mangelhaft ausgeführt.",
    ClaimType.FACTUAL,
    ClaimStatus.CONTESTED,
    datetime(2026, 7, 14),
    datetime(2026, 9, 18),
)
_b_cl2 = _seed_claim(
    _b_erwiderung,
    "Die Gewährleistungsansprüche sind verjährt.",
    ClaimType.LEGAL,
    ClaimStatus.CONTESTED,
    datetime(2026, 8, 20),
    datetime(2026, 10, 2),
)
db.flush()
_add_claim_evidence(
    [
        ClaimEvidence(
            claim_id=_b_cl1.id,
            document_id=_b_beweis.id,
            role=ClaimEvidenceRole.SUPPORTS,
            excerpt="Beweiserhebung durch Sachverständigengutachten angeordnet.",
            confidence=RelationshipConfidence.AI_DETECTED,
        ),
        ClaimEvidence(
            claim_id=_b_cl2.id,
            document_id=_b_replik.id,
            role=ClaimEvidenceRole.REFUTES,
            excerpt="Die Verjährung war durch die laufenden Nachbesserungsverhandlungen gehemmt.",
            confidence=RelationshipConfidence.USER_CONFIRMED,
        ),
    ]
)
db.add_all(
    [
        ActionItem(
            case_id="ADV-031-B",
            proceeding_id=proc_b.id,
            source_document_id=_b_beweis.id,
            title="Auslagenvorschuss Sachverständiger (2.500 €)",
            description="Einzahlung an die Gerichtskasse; Frist laut Beweisbeschluss.",
            due_date=datetime(2026, 11, 6),
            action_type=ActionItemType.DEADLINE,
            status=ActionItemStatus.OPEN,
        ),
        ActionItem(
            case_id="ADV-031-B",
            proceeding_id=proc_b.id,
            source_document_id=_b_beweis.id,
            title="Termin zur mündlichen Verhandlung LG Berlin",
            description="Saal 3.101, 10:00 Uhr.",
            due_date=datetime(2026, 12, 4),
            action_type=ActionItemType.COURT_DATE,
            status=ActionItemStatus.OPEN,
        ),
    ]
)

_c_klage = _small_doc(
    "ADV-100-X", proc_c, "Klageschrift", DocumentType.MOTION, OriginatorType.OWN,
    "kanzlei@sanctuary-counsel.de", datetime(2026, 3, 2), SignificanceTier.CRITICAL,
    [
        ("legal", "Schadensersatzklage nach Art. 82 DSGVO wegen eines Datenlecks."),
        ("finance", "Streitwert: 15.000 €."),
    ],
    "Durch das Datenleck wurden Kontaktdaten der Klägerin unbefugt offengelegt.",
)  # fmt: skip
_c_antwort = _small_doc(
    "ADV-100-X", proc_c, "Klageerwiderung", DocumentType.STATEMENT, OriginatorType.OPPOSING,
    "gegenseite@kanzlei-opposition.de", datetime(2026, 4, 20), SignificanceTier.SIGNIFICANT,
    [("legal", "Die Beklagte bestreitet einen immateriellen Schaden.")],
    "Ein ersatzfähiger immaterieller Schaden ist nicht dargelegt.",
)  # fmt: skip
db.add(
    DocumentRelationship(
        from_document_id=_c_antwort.id,
        to_document_id=_c_klage.id,
        relationship_type=RelationshipType.REPLIES_TO,
        confidence=RelationshipConfidence.USER_CONFIRMED,
    )
)
_seed_claim(
    _c_klage,
    "Der Klägerin ist durch das Datenleck ein immaterieller Schaden entstanden.",
    ClaimType.LEGAL,
    ClaimStatus.CONTESTED,
    datetime(2026, 3, 2),
    datetime(2026, 4, 20),
)
db.commit()


# ═══════════════════════════════════════════════════════════════════════════
# Slice views — a scanned packet awaiting cuts (/ingest/slice/:batchId) and a PDF
# attachment already filed as one document (/document/:docId/slice). Both views
# read meta.slicing from the database and page images from DATA_DIR, so the seed
# writes small real PDFs (pdfium renders them) and their thumbnails.
# ═══════════════════════════════════════════════════════════════════════════
import hashlib

import pypdfium2 as pdfium

from app.config import DATA_DIR
from app.core.paths import to_storage_path


def _write_pdf(path, pages):
    """A minimal PDF, one Helvetica text block per page (no PDF library needed)."""

    def esc(line):
        return line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")

    # Latin-1 covers the umlauts; anything else is not in the seed texts.
    # Object numbers are load-bearing: 1 catalog, 2 pages (filled in below),
    # 3 font (inserted below), then page i = 4 + 2i and its content = 5 + 2i.
    objs = [b"<< /Type /Catalog /Pages 2 0 R >>", b""]
    kids = []
    for i, lines in enumerate(pages):
        page_no, content_no = 4 + 2 * i, 5 + 2 * i
        kids.append(f"{page_no} 0 R")
        text = (
            "BT /F1 13 Tf 72 760 Td 18 TL "
            + " T* ".join(f"({esc(line)}) Tj" for line in lines)
            + " ET"
        )
        body = text.encode("latin-1")
        objs.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] "
            f"/Resources << /Font << /F1 3 0 R >> >> /Contents {content_no} 0 R >>".encode()
        )
        objs.append(b"<< /Length %d >>\nstream\n" % len(body) + body + b"\nendstream")
    objs[1] = (
        f"<< /Type /Pages /Kids [{' '.join(kids)}] /Count {len(pages)} >>".encode()
    )
    objs.insert(2, b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for n, obj in enumerate(objs, start=1):
        offsets.append(len(out))
        out += f"{n} 0 obj\n".encode() + obj + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
    out += b"".join(f"{o:010d} 00000 n \n".encode() for o in offsets)
    out += f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(bytes(out))


def _slicing_blob(pdf_path, thumbs_dir, pages, cuts):
    """meta.slicing as the slicer leaves it when ready: per-page text and
    thumbnails (120 DPI, long edge 400) plus the proposed cuts."""
    thumbs_dir.mkdir(parents=True, exist_ok=True)
    pdf = pdfium.PdfDocument(str(pdf_path))
    entries = []
    for i, lines in enumerate(pages):
        image = pdf[i].render(scale=120 / 72).to_pil()
        image.thumbnail((400, 400))
        thumb = thumbs_dir / f"page_{i + 1}.png"
        image.save(thumb)
        entries.append(
            {
                "text_head": " ".join(lines)[:400],
                "text_tail": " ".join(lines)[-400:],
                "blank": False,
                "court_letterhead": lines[0].startswith("Amtsgericht"),
                "relay_cue": None,
                "salutation": None,
                "thumbnail_path": str(thumb.resolve()),
            }
        )
    return {
        "status": "ready",
        "page_count": len(pages),
        "pages": entries,
        "proposed_cuts": cuts,
    }


_PACKET_PAGES = [
    ["Kanzlei Voss Rechtsanwälte", "Hamburg, 12.10.2026", "", "An das Amtsgericht Hamburg", "Az. 003 F 426/25", "", "Ergänzender Schriftsatz zur Leistungsfähigkeit"],
    ["Seite 2", "", "Die Beklagte legt ergänzend die Gehaltsabrechnungen", "für Januar bis Oktober 2025 vor.", "", "Mit freundlichen Grüßen", "Dr. Voss"],
    ["Amtsgericht Hamburg", "Familiengericht", "Az. 003 F 426/25", "", "Verfügung vom 14.10.2026", "", "Der Schriftsatz wird zur Kenntnisnahme übersandt."],
    ["Anlage K 7", "", "Gehaltsabrechnung Oktober 2025", "Nettolohn: 2.640,00 EUR"],
]  # fmt: skip
_PACKET_CUTS = [
    {"page": 2, "confidence": "low", "kind": "letter", "notes": "Fortsetzung oder neuer Schriftsatz?"},
    {"page": 3, "confidence": "high", "kind": "letter", "notes": "Neuer Briefkopf: Amtsgericht Hamburg."},
    {"page": 4, "confidence": "medium", "kind": "attachment", "notes": "Beginnt mit „Anlage K 7“."},
]  # fmt: skip

# 1. An uploaded scan: a batch awaiting its cuts (no documents exist yet).
# Not scans/processing/: that is a staging dir the scan sweeper empties after ten
# minutes, which would orphan the batch's files on a long-lived dev stack.
_scan_dir = DATA_DIR / "scans" / "seed" / "packet"
_scan_pdf = _scan_dir / "original.pdf"
_write_pdf(_scan_pdf, _PACKET_PAGES)
db.add(
    IngestBatch(
        source_type=IngestBatchSourceType.SCAN,
        subject="[SEED] Eingang Scan — Sammelpost (4 Seiten, zu zerlegen)",
        status=IngestBatchStatus.AWAITING_SLICING,
        owner_id=_admin.id,
        raw_source_path=to_storage_path(_scan_pdf),
        source_hash=hashlib.sha256(_scan_pdf.read_bytes()).hexdigest(),
        received_at=now - timedelta(hours=3),
        meta={
            "slicing": _slicing_blob(
                _scan_pdf, _scan_dir / "thumbs", _PACKET_PAGES, _PACKET_CUTS
            )
        },
    )
)

# 2. A PDF that arrived as one attachment and is filed as one document.
_konvolut_pdf = DATA_DIR / "ADV-024-A" / "seed-anlagenkonvolut" / "anlagenkonvolut.pdf"
_write_pdf(_konvolut_pdf, _PACKET_PAGES)
p8_konvolut = _p8_doc(
    title="Anlagenkonvolut Beklagte (4 Seiten)",
    document_type=DocumentType.ANNEX,
    originator_type=OriginatorType.OPPOSING,
    attributed_originator=None,
    sender="gegenseite@kanzlei-opposition.de",
    received_date=datetime(2026, 10, 14),
    ingest_date=datetime(2026, 10, 14),
    significance_tier=SignificanceTier.INFORMATIONAL,
    ai_summary=[
        {"kind": "legal", "text": "Konvolut aus Schriftsatz, Verfügung und Anlage K 7."}
    ],
    file_path=to_storage_path(_konvolut_pdf),
    original_filename="anlagenkonvolut.pdf",
    page_count=len(_PACKET_PAGES),
    meta={
        "slicing": _slicing_blob(
            _konvolut_pdf,
            _konvolut_pdf.parent / "anlagenkonvolut_thumbs",
            _PACKET_PAGES,
            _PACKET_CUTS,
        )
    },
)

# 3. An email with two packet-like PDFs, both held until the user splits or keeps them.
_held_batch = make_batch(
    IngestBatchSourceType.EMAIL,
    "Kanzlei Voss — zwei Sammel-PDFs (Split offen)",
    sender_email="kanzlei@kanzlei-opposition.de",
    days_ago=0,
)
for _n, _name in enumerate(
    ("Schriftsatz-Konvolut Teil 1", "Schriftsatz-Konvolut Teil 2"), 1
):
    _held_pdf = DATA_DIR / "seed-held" / f"konvolut-{_n}.pdf"
    _write_pdf(_held_pdf, _PACKET_PAGES)
    _held_doc = make_doc(
        _name,
        batch=_held_batch,
        role=DocumentRole.STANDALONE,
        originator=OriginatorType.OPPOSING,
        sender="kanzlei@kanzlei-opposition.de",
        needs_review=True,
        doc_type=DocumentType.ANNEX,
    )
    _held_doc.file_path = to_storage_path(_held_pdf)
    _held_doc.original_filename = _held_pdf.name
    _held_doc.page_count = len(_PACKET_PAGES)
    _held_doc.held_for_split_at = now.replace(tzinfo=None)
db.commit()

# 4. A bundle already routed to a case, still open in triage (Confirm bundle opens with
#    the case collapsed: "Already assigned").
_routed_batch = make_batch(
    IngestBatchSourceType.EMAIL,
    "Terminsmitteilung — bereits ADV-024-A zugeordnet",
    sender_email="gericht@ag-hamburg.de",
    case_id="ADV-024-A",
    days_ago=0,
)
make_doc(
    "Terminsmitteilung",
    batch=_routed_batch,
    role=DocumentRole.STANDALONE,
    originator=OriginatorType.COURT,
    case_id="ADV-024-A",
    needs_review=False,
    doc_type=DocumentType.CORRESPONDENCE,
)
db.commit()


# ═══════════════════════════════════════════════════════════════════════════
# Costs, contacts, briefing, chat and pins — the pages beyond triage/graph.
# Fictional people and addresses (example.com); dates relative to now.
# ═══════════════════════════════════════════════════════════════════════════
_today = now.replace(tzinfo=None)

# Everything seeded so far is the admin's own. owner_id governs visibility: the
# triage feed lists only the caller's batches and documents, so ownerless rows
# would leave Triage empty.
_seed_batch_ids = db.query(IngestBatch.id).filter(
    IngestBatch.owner_id.is_(None),
    (IngestBatch.case_id.in_(SEED_CASE_IDS)) | IngestBatch.subject.like("[SEED]%"),
)
db.query(Document).filter(
    Document.owner_id.is_(None),
    (Document.case_id.in_(SEED_CASE_IDS))
    | (Document.ingest_batch_id.in_(_seed_batch_ids)),
).update({"owner_id": _admin.id}, synchronize_session=False)
db.query(IngestBatch).filter(IngestBatch.id.in_(_seed_batch_ids)).update(
    {"owner_id": _admin.id}, synchronize_session=False
)
db.query(Case).filter(Case.id.in_(SEED_CASE_IDS[1:]), Case.owner_id.is_(None)).update(
    {"owner_id": _admin.id}, synchronize_session=False
)
# Documents default to pipeline_state=PENDING, which the triage feed reads as
# "processing" for every bundle. The pipeline already ran for the seeded data
# (no stage rows exist, so nothing is re-dispatched); the FRESH bundle keeps a
# failed and a partial document so those chips are visible too.
db.query(Document).filter(
    Document.owner_id == _admin.id, Document.case_id.in_(SEED_CASE_IDS)
).update({"pipeline_state": PipelineState.COMPLETED}, synchronize_session=False)
_fresh_docs = (
    db.query(Document)
    .join(IngestBatch, IngestBatch.id == Document.ingest_batch_id)
    .filter(IngestBatch.subject.like("[SEED] LG Berlin — Klageschrift%"))
    .order_by(Document.id)
    .all()
)
for _d, _state in zip(
    _fresh_docs, [PipelineState.FAILED, PipelineState.PARTIAL], strict=False
):
    _d.pipeline_state = _state
# The Phase 8 case documents (no batch) are filed and reviewed. Without
# confirmed_at the triage feed lists each of them as a loose bundle.
db.query(Document).filter(
    Document.case_id.in_(SEED_CASE_IDS[1:]),
    Document.ingest_batch_id.is_(None),
    Document.needs_review.is_(False),
    Document.confirmed_at.is_(None),
).update(
    {"confirmed_at": _today, "ai_summary_approved_at": _today},
    synchronize_session=False,
)
db.commit()


def _cost(case_id, proc, category, status, title, net, *, vat=0.19, **kw):
    """Gross is derived from net + VAT (0.19 lawyer/expert, 0.0 court fees)."""
    gross = round(net * (1 + vat), 2)
    paid = {CostStatus.BEZAHLT: gross, CostStatus.ERSTATTET: gross}.get(status, 0.0)
    db.add(
        LegalCost(
            case_id=case_id,
            proceeding_id=proc.id,
            category=category,
            status=status,
            title=title,
            amount_net=net,
            vat_rate=vat,
            amount_gross=gross,
            amount_paid=kw.pop("amount_paid", paid),
            amount_reimbursed=kw.pop(
                "amount_reimbursed", gross if status == CostStatus.ERSTATTET else 0.0
            ),
            **kw,
        )
    )


_cost(
    "ADV-024-A", proc_a, CostCategory.GERICHTSKOSTEN, CostStatus.BEZAHLT,
    "Gerichtskostenvorschuss AG (KV 1110 GKG)", 438.0, vat=0.0,
    streitwert=24000.0, issued_at=_today - timedelta(days=170),
    paid_at=_today - timedelta(days=160), is_reimbursable=True,
)  # fmt: skip
# Overdue: due date passed, not settled.
_cost(
    "ADV-024-A", proc_a, CostCategory.ANWALTSKOSTEN, CostStatus.TEILWEISE,
    "Verfahrensgebühr, Nr. 3100 VV RVG", 1020.5, rvg_position="3100",
    gebuehren_faktor=1.3, streitwert=24000.0, amount_paid=600.0,
    issued_at=_today - timedelta(days=120), due_at=_today - timedelta(days=12),
)  # fmt: skip
# Due soon.
_cost(
    "ADV-024-A", proc_a, CostCategory.ANWALTSKOSTEN, CostStatus.OFFEN,
    "Terminsgebühr, Nr. 3104 VV RVG", 942.0, rvg_position="3104",
    gebuehren_faktor=1.2, streitwert=24000.0,
    issued_at=_today - timedelta(days=3), due_at=_today + timedelta(days=6),
)  # fmt: skip
_cost(
    "ADV-024-A", proc_a, CostCategory.AUSLAGEN, CostStatus.OFFEN,
    "Post- und Telekommunikationspauschale, Nr. 7002 VV RVG", 20.0,
    rvg_position="7002", issued_at=_today - timedelta(days=3),
    due_at=_today + timedelta(days=20),
)  # fmt: skip
_cost(
    "ADV-024-A", proc_a, CostCategory.SACHVERSTAENDIGER, CostStatus.TEILWEISE,
    "Sachverständigenvergütung Dr. Bauer (JVEG)", 3243.7,
    amount_paid=2520.0, source_document_id=p8_sv_kostenrechnung.id,
    issued_at=_today - timedelta(days=60), due_at=_today + timedelta(days=30),
    notes="Resthonorar 1.340 € offen (Frist siehe Fristenliste).",
)  # fmt: skip
_cost(
    "ADV-024-A", proc_a, CostCategory.ANWALTSKOSTEN_GEGNER, CostStatus.STRITTIG,
    "Kostenerstattung gegnerische Anwaltskosten (§ 91 ZPO)", 1020.5,
    is_reimbursable=False, issued_at=_today - timedelta(days=45),
    notes="Gegenseite macht Erstattung geltend; Quote streitig.",
)  # fmt: skip
_cost(
    "ADV-024-A", proc_a2, CostCategory.VORSCHUSS, CostStatus.BEZAHLT,
    "Gerichtskostenvorschuss OLG (KV 1220 GKG)", 876.0, vat=0.0,
    streitwert=24000.0, issued_at=_today - timedelta(days=100),
    paid_at=_today - timedelta(days=95), is_reimbursable=True,
)  # fmt: skip
_cost(
    "ADV-024-A", proc_a2, CostCategory.ANWALTSKOSTEN, CostStatus.OFFEN,
    "Verfahrensgebühr 2. Instanz, Nr. 3200 VV RVG", 1255.0, rvg_position="3200",
    gebuehren_faktor=1.6, streitwert=24000.0,
    issued_at=_today - timedelta(days=30), due_at=_today + timedelta(days=14),
)  # fmt: skip
_cost(
    "ADV-031-B", proc_b, CostCategory.GERICHTSKOSTEN, CostStatus.ERSTATTET,
    "Gerichtskostenvorschuss LG (KV 1210 GKG)", 1248.0, vat=0.0,
    streitwert=60000.0, issued_at=_today - timedelta(days=85),
    paid_at=_today - timedelta(days=80),
)  # fmt: skip
_cost(
    "ADV-031-B", proc_b, CostCategory.ANWALTSKOSTEN, CostStatus.BEZAHLT,
    "Verfahrensgebühr, Nr. 3100 VV RVG", 2145.5, rvg_position="3100",
    gebuehren_faktor=1.3, streitwert=60000.0,
    issued_at=_today - timedelta(days=80), paid_at=_today - timedelta(days=70),
)  # fmt: skip
db.commit()

# The case totals above are hand-set demo figures: mark the startup repair that
# recomputes stored totals as done, or it overwrites them on first start.
_app_settings = db.query(AppSettings).first()
if _app_settings is None:
    _app_settings = AppSettings(settings_json={})
    db.add(_app_settings)
_app_settings.settings_json = {
    **(_app_settings.settings_json or {}),
    UNPROJECTED_RECOMPUTED_KEY: True,
}
db.commit()

# An invented Anthropic-provider endpoint picked as the verifier's, so Settings
# → AI shows the batch switch. Its URL is the demo's unreachable loopback address
# (the same host as the environment endpoint), so it is no external endpoint (the
# privacy note stays "Local", also as the chat/embed/OCR fallback) and nothing
# ever reaches api.anthropic.com; the verifier stays off.
from app.services import ai_config as _ai_config

_ai_config.save_instance(
    db,
    {
        "id": "inst_demo_verifier",
        "label": "Anthropic (demo)",
        "base_url": "http://127.0.0.1:9",
        "provider": "anthropic",
        "api_key": "not-needed",  # pragma: allowlist secret
    },
)
_ai_config.save_verifier_settings(
    db,
    _ai_config.VerifierSettings(
        enabled=False,
        instance_id="inst_demo_verifier",
        model="claude-opus-5-5",
        groups=("document_fields", "summary", "claims"),
        all_cases=True,
        case_ids=(),
        batch=False,
    ),
)
db.commit()

# Contacts: the actors behind the seeded senders (the contact page joins them by
# address or name). Fictional people; example.com addresses.
for _case_id, _type, _name, _email in [
    ("ADV-024-A", EntityType.LAW_FIRM, "Kanzlei Lindner & Partner", "kanzlei@sanctuary-counsel.de"),
    ("ADV-024-A", EntityType.LAW_FIRM, "Kanzlei Voss Rechtsanwälte", "gegenseite@kanzlei-opposition.de"),
    ("ADV-024-A", EntityType.COURT, "Amtsgericht Hamburg", "poststelle@ag-hamburg.example.com"),
    ("ADV-024-A", EntityType.COURT, "Oberlandesgericht Hamburg", "poststelle@olg-hamburg.example.com"),
    ("ADV-024-A", EntityType.ORGANIZATION, "Jugendamt Hamburg", "jugendamt@hamburg.example.com"),
    ("ADV-024-A", EntityType.PERSON, "Dr. Katrin Bauer", "k.bauer@gutachten.example.com"),
    ("ADV-024-A", EntityType.PERSON, "Anna Vane", None),
    ("ADV-024-A", EntityType.PERSON, "Markus Vane", None),
    ("ADV-031-B", EntityType.COURT, "Landgericht Berlin", "poststelle@lg-berlin.example.com"),
]:  # fmt: skip
    db.add(Entity(case_id=_case_id, type=_type, name=_name, email=_email))
db.commit()

# Today's briefing, on the workspace calendar (not UTC): a missing or `processing`
# row would dispatch a generation task at the unreachable demo AI endpoint.
from app.services.intelligence.home_briefing_generator import today_for_user

db.query(HomeBriefing).filter(HomeBriefing.user_id == _admin.id).delete(
    synchronize_session=False
)
db.add(
    HomeBriefing(
        user_id=_admin.id,
        day=today_for_user(),
        status="ready",
        summary=(
            "ADV-024-A bleibt der Schwerpunkt: Die Beschwerde beim OLG Hamburg läuft, "
            "die Gegenseite bestreitet die Leistungsfähigkeit weiterhin. Zwei Fristen "
            "und ein Sachverständigen-Resthonorar von 1.340 € stehen an."
        ),
        priorities=[
            "ADV-024-A: Stellungnahme zum Verfahrensbeistand-Bericht vorbereiten",
            "ADV-024-A: SV-Resthonorar (1.340 €) überweisen",
            "Triage: 10 Bundles warten auf Prüfung",
        ],
        model_label="demo",
        external=False,
        generated_at=_today,
    )
)
db.commit()

# One case chat with cited answers ([DOC:<id>] is the citation marker the chat
# service renders as a source chip).
_conv = Conversation(
    scope_type="case",
    scope_id="ADV-024-A",
    title="Leistungsfähigkeit des Beklagten",
    user_id=_admin.id,
)
db.add(_conv)
db.flush()
db.add_all(
    [
        ConversationMessage(
            conversation_id=_conv.id,
            role="user",
            content="Was spricht gegen die behauptete Leistungsunfähigkeit des Beklagten?",
        ),
        ConversationMessage(
            conversation_id=_conv.id,
            role="assistant",
            content=(
                "Die Kontoauszüge zeigen regelmäßige Gehaltseingänge von 3.800–3.900 € "
                f"[DOC:{p8_kontoauszuege.id}]. Das Sachverständigengutachten geht von einem "
                f"bereinigten Nettoeinkommen von durchschnittlich 3.120 € aus [DOC:{p8_sv_gutachten.id}]. "
                "Dagegen stützt sich der Beklagte auf die Gehaltsabrechnung mit Kurzarbeitergeld "
                f"ab August 2025 [DOC:{p8_gehaltsabrechnung.id}]."
            ),
            context_document_ids=[
                p8_kontoauszuege.id,
                p8_sv_gutachten.id,
                p8_gehaltsabrechnung.id,
            ],
        ),
    ]
)
db.commit()

# Margin pins on the first key passage of a few lead documents.
from app.services import pin_service
from app.services.case_dashboard_service import key_passages_for_template

for _doc, _note in [
    (p8_klage, "Anspruchsgrundlage prüfen: § 1601 BGB, Zeitraum Jan–Okt 2025."),
    (p8_klageerwiderung, "Bestreiten pauschal — mit Kontoauszügen widerlegbar."),
    (p8_sv_gutachten, "Kernzahl: 3.120 € bereinigtes Netto."),
    (p8_vb_bericht, "Kindeswille: für die OLG-Begründung zitieren."),
]:
    _passages = key_passages_for_template(_doc.key_passages or [])
    if _passages:
        pin_service.create_pin(db, _admin.id, _doc, _passages[0]["id"], _note)
db.commit()


# ── Second opinions (AiReviewFinding) and a stale brief — ADV-031-B ────────
# An agent reviewed the Klageerwiderung: it disputes the tier (pending, so the
# document carries the review reason), agrees with the sender, and its earlier
# objection to the document type went stale when the type changed. The case
# brief is stale (its inputs hash cannot match) and has one finding of its own.
# The agent's token is revoked: it exists only to name the reviewer.
import secrets as _secrets

from app.models.database import AiReviewFinding, ApiToken
from app.models.enums import (
    ApiTokenAccess,
    ReviewerKind,
    ReviewFindingStatus,
    ReviewTargetKind,
    ReviewVerdict,
)
from app.services.api_token_service import hash_secret
from app.services.intelligence.prompts import PROMPT_VERSION

db.query(ApiToken).filter(
    ApiToken.user_id == _admin.id, ApiToken.name == "Claude Code"
).delete(synchronize_session=False)
_review_token = ApiToken(
    user_id=_admin.id,
    name="Claude Code",
    token_hash=hash_secret(_secrets.token_urlsafe(32)),
    prefix="snc_demo",
    access=ApiTokenAccess.READ_WRITE,
    all_cases=True,
    revoked_at=_today,
)
db.add(_review_token)
db.flush()

_seed_model = "qwen3:14b"
_finding_common = {
    "reviewer_kind": ReviewerKind.AGENT,
    "agent_token_id": _review_token.id,
    "case_id": "ADV-031-B",
    "reviewed_model": _seed_model,
    "reviewed_prompt_version": PROMPT_VERSION,
}
db.add_all(
    [
        AiReviewFinding(
            **_finding_common,
            target_kind=ReviewTargetKind.DOCUMENT_FIELD,
            document_id=_b_erwiderung.id,
            field="significance_tier",
            verdict=ReviewVerdict.DISAGREE,
            ai_value="significant",
            proposed_value="critical",
            rationale=(
                "The defence rests on limitation (§ 634a BGB): if it holds, the "
                "claim fails as a whole, and the reply sets a four-week deadline."
            ),
            cited_excerpt="Etwaige Ansprüche sind nach § 634a BGB verjährt.",
            status=ReviewFindingStatus.PENDING,
            created_at=_today - timedelta(hours=3),
        ),
        AiReviewFinding(
            **_finding_common,
            target_kind=ReviewTargetKind.DOCUMENT_FIELD,
            document_id=_b_erwiderung.id,
            field="sender",
            verdict=ReviewVerdict.AGREE,
            ai_value="gegenseite@kanzlei-opposition.de",
            rationale="The letterhead and signature are opposing counsel's.",
            cited_excerpt="Kanzlei Voss Rechtsanwälte",
            status=ReviewFindingStatus.NOTED,
            created_at=_today - timedelta(hours=3),
        ),
        AiReviewFinding(
            **_finding_common,
            target_kind=ReviewTargetKind.DOCUMENT_FIELD,
            document_id=_b_erwiderung.id,
            field="document_type",
            verdict=ReviewVerdict.DISAGREE,
            ai_value="correspondence",
            proposed_value="statement",
            rationale="A Klageerwiderung is a pleading, not correspondence.",
            cited_excerpt="Klageerwiderung",
            status=ReviewFindingStatus.STALE,
            created_at=_today - timedelta(days=2),
        ),
        AiReviewFinding(
            **_finding_common,
            target_kind=ReviewTargetKind.CASE_BRIEF,
            field="next_move",
            verdict=ReviewVerdict.DISAGREE,
            ai_value="Auf das Sachverständigengutachten warten.",
            proposed_value=(
                "Den Auslagenvorschuss von 2.500 € einzahlen; ohne ihn wird das "
                "Gutachten nicht eingeholt."
            ),
            rationale="The Beweisbeschluss makes the expert report depend on the advance.",
            cited_excerpt=(
                "Es wird Beweis erhoben durch Einholung eines Sachverständigengutachtens."
            ),
            status=ReviewFindingStatus.PENDING,
            created_at=_today - timedelta(hours=2),
        ),
    ]
)
_b_erwiderung.review_reasons = [
    *(_b_erwiderung.review_reasons or []),
    "ai_review_disagreement",
]
_b_erwiderung.needs_review = True

case_b.ai_brief = {
    "posture": (
        "Die Beklagte stützt sich auf Verjährung; das Gericht hat ein "
        "Sachverständigengutachten zur Abdichtung angeordnet."
    ),
    "pressure_points": ["Hemmung der Verjährung durch Verhandlungen (§ 203 BGB)"],
    "next_move": "Auf das Sachverständigengutachten warten.",
    "detected_status": "pre_trial",
    "status_rationale": "Beweisaufnahme angeordnet.",
    "close_suggestion_rationale": "",
}
case_b.ai_brief_updated_at = datetime(2026, 9, 20)
case_b.ai_brief_model = _seed_model
case_b.ai_brief_prompt_version = PROMPT_VERSION
# Written before the Replik arrived: no hash of the current inputs matches it.
case_b.ai_brief_inputs_hash = "seed-brief-before-replik"
db.commit()

# ── Summary ─────────────────────────────────────────────────────────────────
from app.models.database import ActionItem as _AI
from app.models.database import Document as _Doc
from app.models.database import IngestBatch as _Batch

total_docs = db.query(_Doc).filter(_Doc.case_id.in_(SEED_CASE_IDS)).count()
total_batches = db.query(_Batch).count()
total_actions = db.query(_AI).filter(_AI.case_id.in_(SEED_CASE_IDS)).count()
needs_review = (
    db.query(_Doc)
    .filter(_Doc.case_id.in_(SEED_CASE_IDS), _Doc.needs_review.is_(True))
    .count()
)

print("Triage seed complete:")
print(f"  Cases:          {len(SEED_CASE_IDS)}")
print(
    "  Proceedings:    3  (AG Hamburg 003 F 426/25 / OLG Hamburg 2 UF 87/26 / LG Berlin 14 O 123/25)"
)
print(f"  Batches total:  {total_batches}")
print(f"  Documents:      {total_docs}  ({needs_review} need review)")
print(f"  Action items:   {total_actions}")
print()
print("Bundles in triage feed (expected 10, bundle 11 excluded):")
print(
    "  1  CLEAN         — 2 docs confirmed ✓, Confirm bundle → active, proceeding chip"
)
print("  2  PARTIAL       — 1 confirmed ✓, 2 still pending; CTA disabled")
print("  3  FRESH         — 4 docs, all 4 pipeline states (pending/AI/ready/failed)")
print("  4  PROOF_PILL    — [proof] badge on Anlage S1; ActionItem under _TRIAGE")
print("  5  MULTI_ROOT    — 2 cover-letter subtrees → Bundle A / Bundle B")
print("  6  DEEP_NEST     — depth-2 grandchild (L-connector at px-12)")
print("  7  CRITICAL_SCAN — CRITICAL ruling, ai=failed, floats to top by urgency")
print("  8  LOW_CONF      — UNKNOWN originator, all-low confidence, all fields open")
print("  9  REACTIONS     — LIES / NEEDS_PROOF / PRECEDENT / TRUE pre-seeded")
print(" 10  SYNTHETIC     — loose doc, no batch (loose-N key, MANUAL icon)")
print(" 11  CONFIRMED     — EXCLUDED from feed (status=CONFIRMED)")
print()
print("Phase 8 graph — ADV-024-A:")
print("  AG proceeding (003 F 426/25):")
print("    ~23 documents across 4 swim lanes — every type, tier, role, cost_delta")
print("    2 relay bundles; 2 ghost nodes; 10 user reactions; 8 action items")
print("    12 typed DocumentRelationships (REPLIES_TO / REFERENCES /")
print("       ATTACHES_AS_PROOF / SUPERSEDES)")
print("  OLG proceeding (2 UF 87/26):")
print("    9 documents — 1 relay bundle, 2 ghost nodes, 7 DocumentRelationships")
print("  Truth Map: 10 Claims (all types+statuses) / 27 ClaimEvidence (all roles)")
print("  Total cost exposure: 2,850,000 ct")

db.close()
