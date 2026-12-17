"""Unit tests for Phase 8 CaseGraphService — lane assignment, bundle detection,
significance filtering, and end-to-end payload build.

The lane assignment, filter, and bundle-header helpers are module-level
functions — we exercise them directly with `types.SimpleNamespace` stand-ins so
the tests stay a few microseconds long and require no DB round-trip.

`build_payload` is additionally covered with a real in-memory sqlite DB so
we know the SQL queries and wiring through `DocumentRepository` /
`DocumentRelationshipRepository` work end-to-end.
"""

from datetime import datetime
from types import SimpleNamespace

import pytest

from app.models.database import (
    Document,
    DocumentRelationship,
    IngestBatch,
    Proceeding,
)
from app.models.enums import (
    DocumentRole,
    IngestBatchSourceType,
    OriginatorType,
    ProceedingCourtLevel,
    ProceedingStatus,
    RelationshipType,
    SignificanceTier,
)
from app.services.case_graph_service import (
    CaseGraphService,
    _is_potential_bundle_header,
    _lane_for,
    passes_filter,
)

# ---------------------------------------------------------------------------
# Helpers — build minimal "doc-like" namespaces for the pure-function tests.
# ---------------------------------------------------------------------------


def _mk_doc(
    *,
    id: int = 1,
    originator_type: OriginatorType | None = OriginatorType.OWN,
    attributed_originator: str | None = None,
    court_relay: bool = False,
    role: DocumentRole = DocumentRole.STANDALONE,
    significance_tier: SignificanceTier | None = SignificanceTier.SIGNIFICANT,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=id,
        originator_type=originator_type,
        attributed_originator=attributed_originator,
        court_relay=court_relay,
        role=role,
        significance_tier=significance_tier,
    )


# ===========================================================================
# Lane assignment
# ===========================================================================


class TestCaseGraphServiceLaneAssignment:
    @pytest.mark.unit
    def test_own_originator_goes_to_own_lane(self):
        doc = _mk_doc(originator_type=OriginatorType.OWN)
        assert _lane_for(doc) == "own"

    @pytest.mark.unit
    def test_court_originator_goes_to_court_lane(self):
        doc = _mk_doc(originator_type=OriginatorType.COURT, attributed_originator=None)
        assert _lane_for(doc) == "court"

    @pytest.mark.unit
    def test_attributed_originator_overrides_originator_type(self):
        """Critical court-relay case: the true sender is `opposing`, not `court`."""
        doc = _mk_doc(
            originator_type=OriginatorType.COURT,
            attributed_originator="opposing",
        )
        assert _lane_for(doc) == "opposing"

    @pytest.mark.unit
    def test_third_party_attributed_originator(self):
        doc = _mk_doc(
            originator_type=OriginatorType.COURT,
            attributed_originator="third_party",
        )
        assert _lane_for(doc) == "third"

    @pytest.mark.unit
    def test_own_attributed_originator(self):
        doc = _mk_doc(
            originator_type=OriginatorType.COURT,
            attributed_originator="own",
        )
        assert _lane_for(doc) == "own"

    @pytest.mark.unit
    def test_unknown_attributed_originator_falls_back_to_originator_type(self):
        """A non-role-key string (e.g. a human display name) must fall back to
        originator_type without crashing or emitting a warning."""
        doc = _mk_doc(
            originator_type=OriginatorType.COURT,
            attributed_originator="garbage_value",
        )
        lane = _lane_for(doc)
        assert lane == "court"  # falls back to originator_type

    @pytest.mark.unit
    def test_missing_originator_type_defaults_to_own(self, caplog):
        doc = _mk_doc(originator_type=None, attributed_originator=None)
        with caplog.at_level("WARNING"):
            lane = _lane_for(doc)
        assert lane == "own"


# ===========================================================================
# Significance filter
# ===========================================================================


class TestCaseGraphServiceSignificanceFilter:
    @pytest.mark.unit
    def test_critical_filter_keeps_only_critical_docs(self):
        critical = _mk_doc(significance_tier=SignificanceTier.CRITICAL)
        significant = _mk_doc(significance_tier=SignificanceTier.SIGNIFICANT)
        informational = _mk_doc(significance_tier=SignificanceTier.INFORMATIONAL)
        administrative = _mk_doc(significance_tier=SignificanceTier.ADMINISTRATIVE)

        assert passes_filter(critical, "critical") is True
        assert passes_filter(significant, "critical") is False
        assert passes_filter(informational, "critical") is False
        assert passes_filter(administrative, "critical") is False

    @pytest.mark.unit
    def test_significant_plus_drops_administrative(self):
        admin = _mk_doc(
            significance_tier=SignificanceTier.ADMINISTRATIVE,
            role=DocumentRole.STANDALONE,  # not a relay
        )
        assert passes_filter(admin, "significant+") is False

    @pytest.mark.unit
    def test_significant_plus_keeps_relay(self):
        """Administrative relay bundles stay visible in `significant+` mode."""
        relay = _mk_doc(
            significance_tier=SignificanceTier.ADMINISTRATIVE,
            role=DocumentRole.COVER_LETTER,
        )
        assert passes_filter(relay, "significant+") is True

    @pytest.mark.unit
    def test_significant_plus_keeps_non_administrative(self):
        for tier in (
            SignificanceTier.CRITICAL,
            SignificanceTier.SIGNIFICANT,
            SignificanceTier.INFORMATIONAL,
        ):
            doc = _mk_doc(significance_tier=tier, role=DocumentRole.STANDALONE)
            assert passes_filter(doc, "significant+") is True, f"tier={tier}"

    @pytest.mark.unit
    def test_all_filter_keeps_everything(self):
        for tier in (
            SignificanceTier.CRITICAL,
            SignificanceTier.SIGNIFICANT,
            SignificanceTier.INFORMATIONAL,
            SignificanceTier.ADMINISTRATIVE,
        ):
            doc = _mk_doc(significance_tier=tier)
            assert passes_filter(doc, "all") is True, f"tier={tier}"


# ===========================================================================
# Bundle detection
# ===========================================================================


class TestCaseGraphServiceBundleDetection:
    @pytest.mark.unit
    def test_cover_letter_with_relay_is_header(self):
        doc = _mk_doc(court_relay=True, role=DocumentRole.COVER_LETTER)
        assert _is_potential_bundle_header(doc) is True

    @pytest.mark.unit
    def test_cover_letter_without_relay_is_still_header(self):
        # COVER_LETTER role alone qualifies — relay flag is optional.
        doc = _mk_doc(court_relay=False, role=DocumentRole.COVER_LETTER)
        assert _is_potential_bundle_header(doc) is True

    @pytest.mark.unit
    def test_court_relay_without_cover_letter_is_header(self):
        # court_relay alone qualifies — this covers the single-relay-doc shape.
        doc = _mk_doc(court_relay=True, role=DocumentRole.STANDALONE)
        assert _is_potential_bundle_header(doc) is True

    @pytest.mark.unit
    def test_standalone_not_bundle(self):
        doc = _mk_doc(court_relay=False, role=DocumentRole.STANDALONE)
        assert _is_potential_bundle_header(doc) is False


# ===========================================================================
# build_payload integration — real SQLite DB
# ===========================================================================


@pytest.fixture
def proceeding_with_graph(db_session, sample_case) -> Proceeding:
    """A Proceeding with a small mix of documents so build_payload has real data."""
    proceeding = Proceeding(
        case_id=sample_case.id,
        court_name="Amtsgericht Hamburg",
        court_level=ProceedingCourtLevel.AG,
        az_court="003 F 426/25",
        status=ProceedingStatus.ACTIVE,
        ingest_date=datetime(2025, 1, 1),
    )
    db_session.add(proceeding)
    db_session.flush()

    # OWN — a filing we sent
    own_doc = Document(
        title="Unsere Klageerwiderung",
        case_id=sample_case.id,
        proceeding_id=proceeding.id,
        originator_type=OriginatorType.OWN,
        role=DocumentRole.STANDALONE,
        significance_tier=SignificanceTier.SIGNIFICANT,
        received_date=datetime(2025, 1, 10),
    )
    # COURT relay cover letter (bundle header) — delivers opposing's pleading
    cover = Document(
        title="Übersendung Gegenschrift",
        case_id=sample_case.id,
        proceeding_id=proceeding.id,
        originator_type=OriginatorType.COURT,
        court_relay=True,
        role=DocumentRole.COVER_LETTER,
        significance_tier=SignificanceTier.ADMINISTRATIVE,
        received_date=datetime(2025, 2, 1),
    )
    db_session.add_all([own_doc, cover])
    db_session.flush()

    # Enclosure (child of the cover letter, truly authored by opposing)
    enclosure = Document(
        title="Gegenschrift der Gegenseite",
        case_id=sample_case.id,
        proceeding_id=proceeding.id,
        originator_type=OriginatorType.COURT,  # wrapped by court
        attributed_originator="opposing",  # true author
        parent_id=cover.id,
        role=DocumentRole.ENCLOSURE,
        significance_tier=SignificanceTier.SIGNIFICANT,
        received_date=datetime(2025, 2, 1),
    )
    # A low-noise administrative standalone doc (should be hidden in significant+)
    admin = Document(
        title="Empfangsbestätigung",
        case_id=sample_case.id,
        proceeding_id=proceeding.id,
        originator_type=OriginatorType.COURT,
        role=DocumentRole.STANDALONE,
        significance_tier=SignificanceTier.ADMINISTRATIVE,
        received_date=datetime(2025, 2, 15),
    )
    db_session.add_all([enclosure, admin])
    db_session.flush()

    # A REPLIES_TO edge between own_doc and cover
    rel = DocumentRelationship(
        from_document_id=cover.id,
        to_document_id=own_doc.id,
        relationship_type=RelationshipType.REPLIES_TO,
    )
    db_session.add(rel)
    db_session.commit()
    db_session.refresh(proceeding)
    return proceeding


class TestCaseGraphServiceBuildPayload:
    @pytest.mark.unit
    def test_build_payload_on_empty_proceeding(self, db_session, sample_case):
        proc = Proceeding(
            case_id=sample_case.id,
            court_name="AG",
            court_level=ProceedingCourtLevel.AG,
            status=ProceedingStatus.ACTIVE,
            ingest_date=datetime(2025, 1, 1),
        )
        db_session.add(proc)
        db_session.commit()
        db_session.refresh(proc)

        payload = CaseGraphService(db_session).build_payload(proc.id)

        assert payload.nodes == []
        assert payload.edges == []
        assert payload.bundles == []
        assert payload.node_count == 0
        assert payload.edge_count == 0
        assert payload.filter == "significant+"
        # The 4 fixed lanes are always present
        assert [lane["key"] for lane in payload.lanes] == [
            "own",
            "court",
            "opposing",
            "third",
        ]

    @pytest.mark.unit
    def test_build_payload_counts_and_filters(self, db_session, proceeding_with_graph):
        payload = CaseGraphService(db_session).build_payload(
            proceeding_with_graph.id, significance_filter="significant+"
        )

        # Expect 2 visible top-level nodes: own_doc + cover (bundle header).
        # - enclosure is a child → never a standalone node
        # - admin is administrative standalone → filtered out by significant+
        assert payload.node_count == 2
        titles = {n["full_title"] for n in payload.nodes}
        assert "Unsere Klageerwiderung" in titles
        assert "Übersendung Gegenschrift" in titles
        assert "Empfangsbestätigung" not in titles

        # node_counts reflects per-tier breakdown for Alpine hiddenCount()
        assert payload.node_counts["administrative_standalone"] == 1

    @pytest.mark.unit
    def test_exhibit_outside_the_proceeding_stays_in_its_bundle(
        self, db_session, proceeding_with_graph
    ):
        """An exhibit with another Aktenzeichen carries no proceeding of this
        graph, yet remains a child of the bundle it was attached to."""
        cover = (
            db_session.query(Document)
            .filter_by(
                proceeding_id=proceeding_with_graph.id, title="Übersendung Gegenschrift"
            )
            .one()
        )
        db_session.add(
            Document(
                title="Alter Beschluss (Kopie)",
                case_id=cover.case_id,
                proceeding_id=None,
                originator_type=OriginatorType.COURT,
                parent_id=cover.id,
                role=DocumentRole.ENCLOSURE,
                significance_tier=SignificanceTier.SIGNIFICANT,
                received_date=datetime(2025, 2, 1),
            )
        )
        db_session.commit()

        payload = CaseGraphService(db_session).build_payload(proceeding_with_graph.id)

        (bundle,) = payload.bundles
        assert len(bundle["children"]) == 2

    @pytest.mark.unit
    # Outside the proceeding only enclosures join a bundle, so a nested cover
    # letter is only tested inside it.
    @pytest.mark.parametrize(
        ("middle_role", "filed"),
        [
            (DocumentRole.ENCLOSURE, True),
            (DocumentRole.ENCLOSURE, False),
            (DocumentRole.COVER_LETTER, True),
        ],
    )
    def test_a_bundle_shows_all_three_levels_once(
        self, db_session, proceeding_with_graph, middle_role, filed
    ):
        """Cover → forwarded letter → its attachment, in the cover's node."""
        pid = proceeding_with_graph.id
        cover = (
            db_session.query(Document)
            .filter_by(proceeding_id=pid, title="Übersendung Gegenschrift")
            .one()
        )
        middle = (
            db_session.query(Document)
            .filter_by(proceeding_id=pid, title="Gegenschrift der Gegenseite")
            .one()
        )
        middle.role = middle_role
        if not filed:
            middle.proceeding_id = None
        annex = Document(
            title="Anlage der Gegenschrift",
            case_id=cover.case_id,
            proceeding_id=pid if filed else None,
            originator_type=OriginatorType.OPPOSING,
            parent_id=middle.id,
            role=DocumentRole.ENCLOSURE,
            significance_tier=SignificanceTier.SIGNIFICANT,
        )
        db_session.add(annex)
        db_session.commit()

        payload = CaseGraphService(db_session).build_payload(pid)

        (bundle,) = payload.bundles
        assert bundle["id"] == cover.id
        assert [c["id"] for c in bundle["children"]] == [middle.id, annex.id]
        assert [c["depth"] for c in bundle["children"]] == [1, 2]
        shown = [n["id"] for n in payload.nodes]
        assert middle.id not in shown and annex.id not in shown

    @pytest.mark.unit
    @pytest.mark.parametrize("relay_below_sibling", [False, True])
    def test_an_inferred_relay_bundle_shows_every_document_once(
        self, db_session, sample_case, proceeding_with_graph, relay_below_sibling
    ):
        """A relay claims its parentless batch siblings and what hangs below them."""
        batch = IngestBatch(source_type=IngestBatchSourceType.EMAIL)
        db_session.add(batch)
        db_session.flush()

        def add(title, **kw):
            doc = Document(
                title=title,
                case_id=sample_case.id,
                proceeding_id=proceeding_with_graph.id,
                ingest_batch_id=batch.id,
                significance_tier=SignificanceTier.SIGNIFICANT,
                **kw,
            )
            db_session.add(doc)
            db_session.flush()
            return doc

        sibling = add("Schreiben", role=DocumentRole.STANDALONE)
        relay = add(
            "Gericht",
            role=DocumentRole.STANDALONE,
            court_relay=True,
            parent_id=sibling.id if relay_below_sibling else None,
        )
        child = add("Anlage", role=DocumentRole.ENCLOSURE, parent_id=sibling.id)
        db_session.commit()

        payload = CaseGraphService(db_session).build_payload(proceeding_with_graph.id)

        bundle = next(b for b in payload.bundles if b["id"] == relay.id)
        assert [c["id"] for c in bundle["children"]] == [sibling.id, child.id]
        shown = [n["id"] for n in payload.nodes]
        shown += [c["id"] for b in payload.bundles for c in b["children"]]
        for doc in (sibling, relay, child):
            assert shown.count(doc.id) == 1

    @pytest.mark.unit
    def test_only_enclosures_outside_the_proceeding_join_a_bundle(
        self, db_session, proceeding_with_graph
    ):
        cover = (
            db_session.query(Document)
            .filter_by(
                proceeding_id=proceeding_with_graph.id,
                title="Übersendung Gegenschrift",
            )
            .one()
        )
        db_session.add(
            Document(
                title="Nachfolger (kein Anhang)",
                case_id=cover.case_id,
                proceeding_id=None,
                originator_type=OriginatorType.COURT,
                parent_id=cover.id,
                role=DocumentRole.STANDALONE,
                significance_tier=SignificanceTier.SIGNIFICANT,
            )
        )
        db_session.commit()

        payload = CaseGraphService(db_session).build_payload(proceeding_with_graph.id)

        (bundle,) = payload.bundles
        assert len(bundle["children"]) == 1

    @pytest.mark.unit
    def test_a_copy_folds_onto_its_original_node(
        self, db_session, proceeding_with_graph
    ):
        from app.models.database import DocumentRelationship

        original = (
            db_session.query(Document)
            .filter_by(
                proceeding_id=proceeding_with_graph.id,
                title="Unsere Klageerwiderung",
            )
            .one()
        )
        copy = Document(
            title="Unsere Klageerwiderung (Anlage)",
            case_id=original.case_id,
            proceeding_id=proceeding_with_graph.id,
            originator_type=OriginatorType.OWN,
            role=DocumentRole.STANDALONE,
            significance_tier=SignificanceTier.SIGNIFICANT,
            received_date=datetime(2025, 3, 1),
        )
        db_session.add(copy)
        db_session.flush()
        db_session.add(
            DocumentRelationship(
                from_document_id=copy.id,
                to_document_id=original.id,
                relationship_type=RelationshipType.COPY_OF,
            )
        )
        db_session.commit()

        payload = CaseGraphService(db_session).build_payload(proceeding_with_graph.id)

        titles = {n["full_title"] for n in payload.nodes}
        assert "Unsere Klageerwiderung (Anlage)" not in titles
        (node,) = [n for n in payload.nodes if n["id"] == original.id]
        assert node["copy_count"] == 1

    @pytest.mark.unit
    def test_build_payload_emits_bundle_for_court_relay(
        self, db_session, proceeding_with_graph
    ):
        payload = CaseGraphService(db_session).build_payload(proceeding_with_graph.id)
        assert len(payload.bundles) == 1
        bundle = payload.bundles[0]
        assert len(bundle["children"]) == 1
        # True-author attribution flows into the bundle child's origin lane
        assert bundle["children"][0]["origin"] == "opposing"

    @pytest.mark.unit
    def test_build_payload_emits_reply_edge(self, db_session, proceeding_with_graph):
        payload = CaseGraphService(db_session).build_payload(proceeding_with_graph.id)
        assert payload.edge_count == 1
        edge = payload.edges[0]
        assert edge["kind"] == "reply"
        assert edge["arrow"] is True


# ===========================================================================
# Ghost node positioning — TDD tests for inline cross-proceeding placement
# ===========================================================================


@pytest.fixture
def cross_proceeding_setup(db_session, sample_case):
    """Two proceedings under the same case with a cross-proceeding reference.

    proceeding_a  — the one we call build_payload() on
      doc_a1: issued 2025-03-12  (OWN, STANDALONE, SIGNIFICANT)
      doc_a2: issued 2025-03-20  (COURT, STANDALONE, SIGNIFICANT)
      doc_a_undated: no issued_date  (OWN, STANDALONE, SIGNIFICANT)

    proceeding_b  — the external proceeding
      doc_b: issued 2025-03-15  (OPPOSING, STANDALONE, SIGNIFICANT)

    Relationship: doc_b REFERENCES doc_a1
    When build_payload(proceeding_a.id) is called, doc_b surfaces as a
    cross-proceeding ghost node because it is referenced by/to a doc in
    proceeding_a.
    """
    proceeding_a = Proceeding(
        case_id=sample_case.id,
        court_name="Amtsgericht Hamburg",
        court_level=ProceedingCourtLevel.AG,
        az_court="003 F 426/25",
        status=ProceedingStatus.ACTIVE,
        ingest_date=datetime(2025, 1, 1),
    )
    proceeding_b = Proceeding(
        case_id=sample_case.id,
        court_name="Oberlandesgericht Hamburg",
        court_level=ProceedingCourtLevel.OLG,
        az_court="26 UF 288/26",
        status=ProceedingStatus.ACTIVE,
        ingest_date=datetime(2026, 1, 1),
    )
    db_session.add_all([proceeding_a, proceeding_b])
    db_session.flush()

    doc_a1 = Document(
        title="Klageschrift",
        case_id=sample_case.id,
        proceeding_id=proceeding_a.id,
        originator_type=OriginatorType.OWN,
        role=DocumentRole.STANDALONE,
        significance_tier=SignificanceTier.SIGNIFICANT,
        issued_date=datetime(2025, 3, 12),
    )
    doc_a2 = Document(
        title="Gerichtsbeschluss",
        case_id=sample_case.id,
        proceeding_id=proceeding_a.id,
        originator_type=OriginatorType.COURT,
        role=DocumentRole.STANDALONE,
        significance_tier=SignificanceTier.SIGNIFICANT,
        issued_date=datetime(2025, 3, 20),
    )
    doc_a_undated = Document(
        title="Entwurf ohne Datum",
        case_id=sample_case.id,
        proceeding_id=proceeding_a.id,
        originator_type=OriginatorType.OWN,
        role=DocumentRole.STANDALONE,
        significance_tier=SignificanceTier.SIGNIFICANT,
        issued_date=None,
    )
    doc_b = Document(
        title="Berufungsbegründung",
        case_id=sample_case.id,
        proceeding_id=proceeding_b.id,
        originator_type=OriginatorType.OPPOSING,
        role=DocumentRole.STANDALONE,
        significance_tier=SignificanceTier.SIGNIFICANT,
        issued_date=datetime(2025, 3, 15),
    )
    db_session.add_all([doc_a1, doc_a2, doc_a_undated, doc_b])
    db_session.flush()

    # Cross-proceeding relationship: doc_b (in proceeding_b) references doc_a1
    rel = DocumentRelationship(
        from_document_id=doc_b.id,
        to_document_id=doc_a1.id,
        relationship_type=RelationshipType.REFERENCES,
    )
    db_session.add(rel)
    db_session.commit()
    db_session.refresh(proceeding_a)
    db_session.refresh(proceeding_b)

    return {
        "proceeding_a": proceeding_a,
        "proceeding_b": proceeding_b,
        "doc_a1": doc_a1,
        "doc_a2": doc_a2,
        "doc_a_undated": doc_a_undated,
        "doc_b": doc_b,
    }


class TestCaseGraphServiceGhostNodes:
    @pytest.mark.unit
    def test_ghost_nodes_are_sorted_inline_in_timeline(
        self, db_session, cross_proceeding_setup
    ):
        """Cross-proceeding ghost nodes must appear at a positive y coordinate
        that corresponds to their date position inline with regular nodes.

        Current (broken) behaviour: y = -60 - (i * 70) — negative, stacked above
        the timeline.  After the fix every node's y must be >= TOP (32).
        """
        setup = cross_proceeding_setup
        payload = CaseGraphService(db_session).build_payload(
            setup["proceeding_a"].id, significance_filter="all"
        )

        # doc_b from proceeding_b must appear as a ghost node in the payload
        doc_b_id = setup["doc_b"].id
        ghost_node = next((n for n in payload.nodes if n["id"] == doc_b_id), None)
        assert ghost_node is not None, "Ghost node for cross-proceeding doc not found"

        # The ghost node must be inline — positive y, not stacked above timeline
        assert ghost_node["y"] >= 0, (
            f"Ghost node y={ghost_node['y']} is negative — still using old stacking logic"
        )

        # Its row should place it between doc_a1 (2025-03-12) and doc_a2 (2025-03-20)
        # because doc_b is dated 2025-03-15.
        doc_a1_node = next(n for n in payload.nodes if n["id"] == setup["doc_a1"].id)
        doc_a2_node = next(n for n in payload.nodes if n["id"] == setup["doc_a2"].id)
        assert ghost_node["row"] > doc_a1_node["row"], (
            "Ghost node row should come after doc_a1 (2025-03-12)"
        )
        assert ghost_node["row"] < doc_a2_node["row"], (
            "Ghost node row should come before doc_a2 (2025-03-20)"
        )

    @pytest.mark.unit
    def test_ghost_node_has_cross_proceeding_fields(
        self, db_session, cross_proceeding_setup
    ):
        """External docs from other proceedings must carry cross_proceeding=True,
        a non-None proceeding_label (the az_court string), and ghost=True.
        """
        setup = cross_proceeding_setup
        payload = CaseGraphService(db_session).build_payload(
            setup["proceeding_a"].id, significance_filter="all"
        )

        doc_b_id = setup["doc_b"].id
        ghost_node = next((n for n in payload.nodes if n["id"] == doc_b_id), None)
        assert ghost_node is not None, "Ghost node for cross-proceeding doc not found"

        assert ghost_node["ghost"] is True
        assert ghost_node["cross_proceeding"] is True, (
            "cross_proceeding field missing or False for external proceeding doc"
        )
        assert ghost_node["proceeding_label"] == setup["proceeding_b"].az_court, (
            f"proceeding_label should be '{setup['proceeding_b'].az_court}', "
            f"got {ghost_node.get('proceeding_label')!r}"
        )

    @pytest.mark.unit
    def test_undated_regular_doc_not_cross_proceeding(
        self, db_session, cross_proceeding_setup
    ):
        """A regular doc with no issued_date gets ghost=True (undated placeholder)
        but cross_proceeding must be False — it lives in this proceeding.
        """
        setup = cross_proceeding_setup
        payload = CaseGraphService(db_session).build_payload(
            setup["proceeding_a"].id, significance_filter="all"
        )

        doc_a_undated_id = setup["doc_a_undated"].id
        undated_node = next(
            (n for n in payload.nodes if n["id"] == doc_a_undated_id), None
        )
        assert undated_node is not None, "Undated regular doc node not found"

        assert undated_node["ghost"] is True, (
            "Undated doc should still have ghost=True (existing behaviour)"
        )
        assert undated_node["cross_proceeding"] is False, (
            "cross_proceeding must be False for docs belonging to this proceeding"
        )
