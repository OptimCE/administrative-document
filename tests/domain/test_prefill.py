"""Snapshot assembly and the CWaPE label vocabulary.

Pure-domain tests: no database, no broker, no template bundle.
"""

from __future__ import annotations

import copy
import dataclasses
import datetime

import pytest

from domain import cwape_labels as labels
from domain import prefill
from ports.crm_core import (
    AllocationKey,
    CommunityContext,
    Installation,
    KeyIteration,
    KeyShare,
    MeterPoint,
    Participant,
    PostalAddress,
)
from shared.const import Region

_COMMUNITY = CommunityContext(
    id_community=1,
    name="CE du Condroz",
    regulator="BE-WAL-CWAPE",
    region=Region.WAL,
    legal_name="Communauté d'énergie du Condroz ASBL",
    vat_number="BE0123456789",
    address=PostalAddress(street="Rue Haute", number="12", postcode="5000", city="Namur"),
)

_ALICE = Participant(
    id_member=10,
    name="Dupont",
    member_type=labels.MemberType.INDIVIDUAL,
    first_name="Alice",
    email="alice@example.be",
    address=PostalAddress(street="Rue Basse", number="3", postcode="5000", city="Namur"),
    meters=(
        MeterPoint(
            ean="541448000000000001",
            meter_number="M-1",
            grd="ores",
            client_type=labels.ClientType.RESIDENTIAL,
            address=PostalAddress(street="Rue Basse", number="3", postcode="5000", city="Namur"),
        ),
        MeterPoint(
            ean="541448000000000002",
            grd="ORES",
            client_type=labels.ClientType.PROFESSIONAL,
        ),
    ),
)

_ACME = Participant(
    id_member=11,
    name="ACME SRL",
    member_type=labels.MemberType.COMPANY,
    vat_number="BE0987654321",
    address=PostalAddress(street="Chaussée", number="99", postcode="4000", city="Liège"),
    meters=(MeterPoint(ean="541448000000000003", grd="RESA"),),
)

_PV = Installation(
    ean="541448000000000009",
    meter_number="P-1",
    grd="RESA",
    id_member=11,
    member_name="ACME SRL",
    member_type=labels.MemberType.COMPANY,
    injection_status=labels.InjectionStatus.AUTOPROD_OWNER,
    production_chain=labels.ProductionChain.PHOTOVOLTAIC,
    generating_capacity=9.5,
    commissioned_on=datetime.date(2026, 3, 1),
    address=PostalAddress(street="Chaussée", number="99", postcode="4000", city="Liège"),
)


# ---------------------------------------------------------------------------
# Label mapping
# ---------------------------------------------------------------------------

#: The CRM's stable operator ids for the six labels the forms accept.
_STABLE_GRD_IDS = (
    ("elia", "ELIA"),
    ("aieg", "AIEG"),
    ("aiesh", "AIESH"),
    ("ores", "ORES"),
    ("resa", "RESA"),
    ("rew", "REW"),
)


class TestLabels:
    @pytest.mark.parametrize("raw", ["ORES", "ores", " Ores "])
    def test_grd_is_normalised_to_the_accepted_spelling(self, raw):
        assert labels.grd_label(raw) == "ORES"

    def test_an_unknown_grd_becomes_none_rather_than_a_guess(self):
        """A DSO the form does not list would show as a validation error."""
        assert labels.grd_label("Sibelga") is None
        assert labels.grd_label(None) is None

    @pytest.mark.parametrize(("grd_id", "label"), _STABLE_GRD_IDS)
    def test_a_stable_crm_id_maps_to_its_form_label(self, grd_id, label):
        """The CRM stores ids since the GRD prefill; the forms want the label."""
        assert labels.grd_label(grd_id) == label

    def test_every_form_label_is_reachable_from_an_id(self):
        """A label with no id could only ever be filled from a legacy row."""
        assert {labels.grd_label(grd_id) for grd_id, _ in _STABLE_GRD_IDS} == set(labels.GRD_LABELS)

    @pytest.mark.parametrize("legacy", [*labels.GRD_LABELS, "Resa", " AIESH "])
    def test_a_legacy_name_still_maps(self, legacy):
        """Meters written before the ids hold the upper-case name."""
        assert labels.grd_label(legacy) == legacy.strip().upper()

    @pytest.mark.parametrize(
        "grd",
        [
            "sibelga",
            "fluvius-imewo",
            "fluvius-antwerpen",
            "fluvius-midden-vlaanderen",
            "Fluvius Imewo",
            "enexis",
            "",
            "   ",
            None,
        ],
    )
    def test_an_operator_the_walloon_forms_do_not_list_becomes_none(self, grd):
        """Brussels and Flemish operators have no entry in the CWaPE dropdown."""
        assert labels.grd_label(grd) is None

    def test_only_the_residential_segment_is_oui(self):
        assert labels.residential_label(labels.ClientType.RESIDENTIAL) == "OUI"
        assert labels.residential_label(labels.ClientType.PROFESSIONAL) == "NON"
        assert labels.residential_label(labels.ClientType.INDUSTRIAL) == "NON"
        assert labels.residential_label(None) is None

    def test_producer_status_uses_the_sharing_form_vocabulary(self):
        assert (
            labels.producer_status_label(labels.InjectionStatus.AUTOPROD_RIGHTS)
            == "Autoproducteur - droit de jouissance"
        )

    def test_notification_form_uses_a_different_producer_vocabulary(self):
        """The two annex-6 forms validate this column against different lists."""
        status = labels.InjectionStatus.AUTOPROD_RIGHTS
        assert labels.community_installation_status_label(status) == (
            "CE titulaire d'un droit de jouissance sur l'installation"
        )
        assert labels.producer_status_label(status) != (
            labels.community_installation_status_label(status)
        )

    def test_other_production_chain_has_no_label(self):
        """The forms offer no catch-all, so OTHER must not be invented."""
        assert labels.production_chain_label(labels.ProductionChain.OTHER) is None
        assert labels.production_chain_label(labels.ProductionChain.WIND) == "Eolien"

    def test_display_name_joins_a_first_name_only_for_individuals(self):
        assert labels.display_name("Dupont", "Alice", labels.MemberType.INDIVIDUAL) == (
            "Alice Dupont"
        )
        assert labels.display_name("ACME SRL", "Alice", labels.MemberType.COMPANY) == "ACME SRL"
        assert labels.display_name("Dupont", None, labels.MemberType.INDIVIDUAL) == "Dupont"

    def test_every_subcategory_key_is_an_offered_category(self):
        assert set(labels.MEMBER_SUBCATEGORY_CHOICES) <= set(labels.MEMBER_CATEGORY_CHOICES)


# ---------------------------------------------------------------------------
# Snapshot assembly
# ---------------------------------------------------------------------------


class TestSnapshot:
    def test_community_header_is_present_for_every_doc_type(self):
        snapshot = prefill.build_snapshot("something_unregistered", community=_COMMUNITY)
        assert snapshot["community_legal_name"] == "Communauté d'énergie du Condroz ASBL"
        assert snapshot["community_vat_number"] == "BE0123456789"
        assert snapshot["community_address"] == "Rue Haute 12, 5000 Namur"

    def test_legal_name_falls_back_to_the_display_name(self):
        anonymous = CommunityContext(
            id_community=2, name="CE Test", regulator=None, region=None, legal_name=None
        )
        assert prefill.build_snapshot("x", community=anonymous)["community_legal_name"] == (
            "CE Test"
        )

    def test_sharing_form_lists_one_row_per_delivery_point(self):
        """This sheet is a list of EANs, so a member with two meters appears twice."""
        snapshot = prefill.build_snapshot(
            prefill.DOC_TYPE_ANNEX6_SHARING_FORM,
            community=_COMMUNITY,
            participants=[_ALICE, _ACME],
            production=[_PV],
        )
        rows = snapshot["participants"]
        assert len(rows) == 3
        assert rows[0]["ean"] == "541448000000000001"
        assert rows[0]["nom"] == "Dupont"
        assert rows[0]["prenom"] == "Alice"
        assert rows[0]["denomination"] is None
        assert rows[0]["grd"] == "ORES"
        assert rows[0]["client_residentiel"] == "OUI"

    def test_a_company_fills_denomination_not_nom(self):
        snapshot = prefill.build_snapshot(
            prefill.DOC_TYPE_ANNEX6_SHARING_FORM, community=_COMMUNITY, participants=[_ACME]
        )
        row = snapshot["participants"][0]
        assert row["denomination"] == "ACME SRL"
        assert row["nom"] is None and row["prenom"] is None

    def test_notification_form_lists_one_row_per_member(self):
        """Unlike the sharing form: this sheet is a list of people, not meters."""
        snapshot = prefill.build_snapshot(
            prefill.DOC_TYPE_ANNEX6_NOTIFICATION,
            community=_COMMUNITY,
            participants=[_ALICE, _ACME],
            production=[_PV],
        )
        rows = snapshot["members"]
        assert len(rows) == 2  # not 3, despite Alice's two meters
        assert rows[0]["nom"] == "Alice Dupont"
        assert rows[0]["categorie"] == "Personne physique"
        assert rows[1]["categorie"] == "Entreprise"
        assert rows[1]["numero_entreprise"] == "BE0987654321"

    def test_installation_status_vocabulary_follows_the_form(self):
        notification = prefill.build_snapshot(
            prefill.DOC_TYPE_ANNEX6_NOTIFICATION, community=_COMMUNITY, production=[_PV]
        )["installations"][0]
        sharing = prefill.build_snapshot(
            prefill.DOC_TYPE_ANNEX6_SHARING_FORM, community=_COMMUNITY, production=[_PV]
        )["installations"][0]

        assert notification["statut_producteur"] == "CE propriétaire de l'installation"
        assert sharing["statut_producteur"] == "Autoproducteur - propriétaire"
        assert sharing["filiere"] == "Photovoltaïque"
        assert sharing["puissance_kva"] == 9.5
        assert sharing["date_mise_en_service"] == "2026-03-01"

    def test_fields_the_crm_cannot_know_are_blank_not_guessed(self):
        snapshot = prefill.build_snapshot(
            prefill.DOC_TYPE_ANNEX6_SHARING_FORM,
            community=_COMMUNITY,
            participants=[_ALICE],
            production=[_PV],
        )
        assert snapshot["participants"][0]["part_allouee"] is None
        assert snapshot["installations"][0]["statut_installation"] is None

    def test_acroform_documents_get_counts(self):
        snapshot = prefill.build_snapshot(
            prefill.DOC_TYPE_ANNEX8_SWORN_DECLARATION,
            community=_COMMUNITY,
            participants=[_ALICE, _ACME],
            production=[_PV],
        )
        assert snapshot["participant_count"] == 3
        assert snapshot["installation_count"] == 1

    def test_a_dso_convention_seeds_every_field_the_contract_needs(self):
        """docxtpl runs with StrictUndefined: a key that is absent, rather than
        blank, is a render that fails the first time anyone uses it."""
        snapshot = prefill.build_snapshot(
            prefill.DOC_TYPE_DSO_AGREEMENT_COMMUNITY, community=_COMMUNITY
        )
        for field in prefill._DSO_AGREEMENT_FIELDS:
            assert field in snapshot
        assert snapshot["community_address"] == "Rue Haute 12, 5000 Namur"
        # The community is the one party the CRM does know.
        assert snapshot["representative_name"] == "Communauté d'énergie du Condroz ASBL"
        # Negotiated terms are blank for the reviewer, never guessed.
        assert snapshot["distribution_key"] is None
        assert snapshot["start_date"] is None

    @pytest.mark.parametrize(
        "doc_type",
        [
            prefill.DOC_TYPE_COMMUNITY_NOTIFICATION,
            prefill.DOC_TYPE_COMMUNITY_MODIFICATION,
            prefill.DOC_TYPE_SHARING_NOTIFICATION,
            prefill.DOC_TYPE_SHARING_MODIFICATION,
        ],
    )
    def test_the_representative_the_crm_knows_fills_the_form(self, doc_type):
        """Phase 4: the CRM records the community's representative, so the
        reviewer no longer types it."""
        community = dataclasses.replace(
            _COMMUNITY, representative_first_name=" Anne ", representative_last_name="Dupont"
        )
        assert prefill.build_snapshot(doc_type, community=community)["representative_name"] == (
            "Anne Dupont"
        )
        assert prefill.build_snapshot(doc_type, community=_COMMUNITY)["representative_name"] is None

    def test_a_form_without_a_representative_gets_none(self):
        community = dataclasses.replace(_COMMUNITY, representative_last_name="Dupont")
        snapshot = prefill.build_snapshot(
            prefill.DOC_TYPE_ANNEX8_SWORN_DECLARATION, community=community
        )
        assert "representative_name" not in snapshot

    def test_the_dso_convention_names_the_representative_when_known(self):
        community = dataclasses.replace(
            _COMMUNITY, representative_first_name="Anne", representative_last_name="Dupont"
        )
        snapshot = prefill.build_snapshot(
            prefill.DOC_TYPE_DSO_AGREEMENT_COMMUNITY, community=community
        )
        assert snapshot["representative_name"] == "Anne Dupont"

    def test_the_building_convention_has_its_own_extra_clause(self):
        """It splits the preamble in two; the community one states it in one."""
        building = prefill.build_snapshot(
            prefill.DOC_TYPE_DSO_AGREEMENT_BUILDING, community=_COMMUNITY
        )
        community = prefill.build_snapshot(
            prefill.DOC_TYPE_DSO_AGREEMENT_COMMUNITY, community=_COMMUNITY
        )
        assert "unmet_condition" in building
        assert "unmet_condition" not in community
        assert "community_address" in community

    def test_storage_is_empty_because_the_crm_does_not_model_it(self):
        snapshot = prefill.build_snapshot(
            prefill.DOC_TYPE_ANNEX6_SHARING_FORM, community=_COMMUNITY, participants=[_ALICE]
        )
        assert snapshot["storage"] == []


class TestOverrides:
    def test_a_scalar_correction_wins_over_the_crm(self):
        snapshot = prefill.build_snapshot(
            prefill.DOC_TYPE_ANNEX6_NOTIFICATION, community=_COMMUNITY, participants=[_ALICE]
        )
        merged = prefill.merge_overrides(snapshot, {"community_vat_number": "BE0000000000"})
        assert merged["community_vat_number"] == "BE0000000000"
        assert merged["community_name"] == "CE du Condroz"  # untouched

    def test_a_submitted_list_replaces_rather_than_merges(self):
        """Row-wise merging would resurrect a participant the reviewer deleted."""
        snapshot = prefill.build_snapshot(
            prefill.DOC_TYPE_ANNEX6_NOTIFICATION,
            community=_COMMUNITY,
            participants=[_ALICE, _ACME],
        )
        merged = prefill.merge_overrides(snapshot, {"members": [{"nom": "Only One"}]})
        assert merged["members"] == [{"nom": "Only One"}]

    def test_merging_does_not_mutate_the_source_snapshot(self):
        snapshot = prefill.build_snapshot(
            prefill.DOC_TYPE_ANNEX6_NOTIFICATION, community=_COMMUNITY, participants=[_ALICE]
        )
        before = snapshot["members"][0]["nom"]
        merged = prefill.merge_overrides(snapshot, {"members": [{"nom": "Changed"}]})
        merged["members"][0]["nom"] = "Changed again"
        assert snapshot["members"][0]["nom"] == before

    def test_no_overrides_is_a_faithful_copy(self):
        snapshot = prefill.build_snapshot(
            prefill.DOC_TYPE_ANNEX6_NOTIFICATION, community=_COMMUNITY, participants=[_ALICE]
        )
        assert prefill.merge_overrides(snapshot, None) == snapshot


# ---------------------------------------------------------------------------
# Prefill warnings
# ---------------------------------------------------------------------------


def _fields(warnings) -> list[str]:
    return [w.params["field"] for w in warnings]


class TestCommunityWarnings:
    def test_a_complete_community_warns_about_nothing(self):
        assert prefill.community_warnings(_COMMUNITY) == ()

    def test_a_missing_legal_name_is_reported(self):
        """The warning that earns this function.

        `community_block` falls back to the DISPLAY name when there is no legal
        name, so the form fills in and looks correct while carrying the wrong
        legal identity onto a document filed with the regulator.
        """
        community = dataclasses.replace(_COMMUNITY, legal_name=None)

        warnings = prefill.community_warnings(community)

        assert _fields(warnings) == ["community_legal_name"]
        assert warnings[0].code == "community.field_missing"
        assert warnings[0].subject_type == "community"
        assert warnings[0].subject_id is None
        # And the snapshot really does hide it, which is why the warning matters.
        assert prefill.community_block(community)["community_legal_name"] == community.name

    def test_a_blank_string_counts_as_missing(self):
        community = dataclasses.replace(_COMMUNITY, vat_number="   ")
        assert _fields(prefill.community_warnings(community)) == ["community_vat_number"]

    def test_a_missing_address_reports_every_cell_it_feeds(self):
        community = dataclasses.replace(_COMMUNITY, address=None)
        assert _fields(prefill.community_warnings(community)) == [
            "community_street",
            "community_number",
            "community_postcode",
            "community_city",
        ]


class TestParticipantWarnings:
    def test_a_doc_type_without_a_members_sheet_warns_about_nothing(self):
        # Warning about a member field on a form that never asks for one is
        # noise, and noise buries the two warnings that matter.
        assert prefill.participant_warnings(prefill.DOC_TYPE_ANNEX6_SHARING_FORM, [_ACME]) == ()
        assert prefill.participant_warnings(prefill.DOC_TYPE_DSO_AGREEMENT_COMMUNITY, [_ACME]) == ()

    def test_complete_participants_warn_about_nothing(self):
        assert (
            prefill.participant_warnings(prefill.DOC_TYPE_ANNEX6_NOTIFICATION, [_ALICE, _ACME])
            == ()
        )

    def test_a_company_without_a_vat_number_is_reported(self):
        company = dataclasses.replace(_ACME, vat_number=None)

        warnings = prefill.participant_warnings(prefill.DOC_TYPE_ANNEX6_NOTIFICATION, [company])

        assert _fields(warnings) == ["numero_entreprise"]
        assert warnings[0].subject_type == "member"
        assert warnings[0].subject_id == str(company.id_member)

    def test_an_individual_without_a_vat_number_is_not_reported(self):
        # `numero_entreprise` is a company cell; the form leaves it blank for an
        # individual by design.
        individual = dataclasses.replace(_ALICE, vat_number=None)
        assert (
            prefill.participant_warnings(prefill.DOC_TYPE_ANNEX6_NOTIFICATION, [individual]) == ()
        )

    def test_a_missing_member_address_is_reported(self):
        individual = dataclasses.replace(_ALICE, address=None)

        warnings = prefill.participant_warnings(prefill.DOC_TYPE_ANNEX6_NOTIFICATION, [individual])

        assert _fields(warnings) == ["rue", "code_postal", "localite"]
        assert {w.subject_id for w in warnings} == {str(individual.id_member)}


class TestSortWarnings:
    def test_orders_deterministically_so_the_panel_does_not_reshuffle(self):
        community = dataclasses.replace(_COMMUNITY, legal_name=None, vat_number=None)
        unordered = (
            *prefill.participant_warnings(
                prefill.DOC_TYPE_ANNEX6_NOTIFICATION,
                [dataclasses.replace(_ACME, vat_number=None)],
            ),
            *prefill.community_warnings(community),
        )

        first = prefill.sort_warnings(unordered)
        second = prefill.sort_warnings(reversed(list(unordered)))

        assert first == second
        # Grouped by subject: community rows before member rows.
        assert [w.subject_type for w in first] == ["community", "community", "member"]


class TestRowIdentity:
    """`ROW_MEMBER_ID` is what makes `GET /filings/mine` possible at all.

    It is stamped at freeze time so a member's own rows can be found later
    without re-reading the CRM (which would show today's data, not what was
    filed) and without matching on a display name (which collides on homonyms).
    """

    def test_every_member_bearing_block_carries_the_member_id(self):
        sharing = prefill.build_snapshot(
            prefill.DOC_TYPE_ANNEX6_SHARING_FORM,
            community=_COMMUNITY,
            participants=[_ALICE, _ACME],
            production=[_PV],
        )
        notification = prefill.build_snapshot(
            prefill.DOC_TYPE_ANNEX6_NOTIFICATION,
            community=_COMMUNITY,
            participants=[_ALICE, _ACME],
            production=[_PV],
        )

        assert {row[prefill.ROW_MEMBER_ID] for row in sharing["participants"]} == {10, 11}
        assert {row[prefill.ROW_MEMBER_ID] for row in notification["members"]} == {10, 11}
        assert all(prefill.ROW_MEMBER_ID in row for row in sharing["installations"])

    def test_the_key_is_not_a_rendered_field(self):
        snapshot = prefill.build_snapshot(
            prefill.DOC_TYPE_ANNEX6_NOTIFICATION, community=_COMMUNITY, participants=[_ALICE]
        )
        # Underscore-prefixed and absent from every manifest, so the renderers —
        # which project only their declared columns — cannot put it on a form.
        assert prefill.ROW_MEMBER_ID.startswith("_")
        assert prefill.ROW_MEMBER_ID not in prefill.member_rows([_ALICE])[0].keys() - {
            prefill.ROW_MEMBER_ID
        }
        assert snapshot["members"][0][prefill.ROW_MEMBER_ID] == 10


class TestRowsForMembers:
    def test_returns_only_the_requested_members_rows(self):
        snapshot = prefill.build_snapshot(
            prefill.DOC_TYPE_ANNEX6_SHARING_FORM,
            community=_COMMUNITY,
            participants=[_ALICE, _ACME],
        )

        rows = prefill.rows_for_members(snapshot, {10})

        # One row per EAN, not per member, so Alice's two meters give two rows —
        # and ACME's is absent, which is the point.
        assert {row[prefill.ROW_MEMBER_ID] for row in rows["participants"]} == {10}
        assert len(rows["participants"]) == len(_ALICE.meters)

    def test_a_row_without_an_id_belongs_to_nobody(self):
        # A snapshot frozen before identity stamping existed.
        legacy = {"participants": [{"ean": "541448000000000001", "nom": "Dupont"}]}

        assert prefill.rows_for_members(legacy, {10})["participants"] == []

    def test_an_unparseable_id_is_not_a_match(self):
        hostile = {"participants": [{prefill.ROW_MEMBER_ID: "not-a-number", "ean": "X"}]}

        # The reviewer can post arbitrary JSON into an override, so the id is
        # not trustworthy input — it must fail closed rather than raise.
        assert prefill.rows_for_members(hostile, {10})["participants"] == []

    def test_no_member_ids_matches_nothing(self):
        snapshot = prefill.build_snapshot(
            prefill.DOC_TYPE_ANNEX6_SHARING_FORM, community=_COMMUNITY, participants=[_ALICE]
        )

        assert prefill.rows_for_members(snapshot, set())["participants"] == []

    def test_a_missing_snapshot_is_not_an_error(self):
        assert prefill.rows_for_members(None, {10}) == {
            block: [] for block in prefill.MEMBER_ROW_BLOCKS
        }


class TestOverridesPreserveIdentity:
    """The reviewer's corrections must not strip the rows' identity.

    The generate dialog renders the derived rows and posts them back as plain
    JSON, with no reason to echo an internal id. Without re-stamping, editing a
    single cell would hide the whole filing from every member it names.
    """

    def test_restores_the_id_by_ean(self):
        snapshot = prefill.build_snapshot(
            prefill.DOC_TYPE_ANNEX6_SHARING_FORM, community=_COMMUNITY, participants=[_ALICE]
        )

        merged = prefill.merge_overrides(
            snapshot, {"participants": [{"ean": "541448000000000001", "localite": "Jambes"}]}
        )

        assert merged["participants"][0][prefill.ROW_MEMBER_ID] == 10
        assert merged["participants"][0]["localite"] == "Jambes"

    def test_restores_the_id_by_name_where_there_is_no_ean(self):
        snapshot = prefill.build_snapshot(
            prefill.DOC_TYPE_ANNEX6_NOTIFICATION, community=_COMMUNITY, participants=[_ALICE]
        )
        derived_name = snapshot["members"][0]["nom"]

        merged = prefill.merge_overrides(
            snapshot, {"members": [{"nom": derived_name, "localite": "Jambes"}]}
        )

        assert merged["members"][0][prefill.ROW_MEMBER_ID] == 10

    def test_a_row_the_reviewer_invented_gets_no_id(self):
        snapshot = prefill.build_snapshot(
            prefill.DOC_TYPE_ANNEX6_SHARING_FORM, community=_COMMUNITY, participants=[_ALICE]
        )

        merged = prefill.merge_overrides(
            snapshot, {"participants": [{"ean": "541448000000000099", "nom": "Inconnu"}]}
        )

        # Attributing an unrecognised row to somebody would be worse than
        # leaving it unattributed: it would show one member another's data.
        assert prefill.ROW_MEMBER_ID not in merged["participants"][0]

    def test_a_homonym_is_left_unattributed_rather_than_guessed(self):
        twin = dataclasses.replace(_ALICE, id_member=99, meters=())
        snapshot = prefill.build_snapshot(
            prefill.DOC_TYPE_ANNEX6_NOTIFICATION, community=_COMMUNITY, participants=[_ALICE, twin]
        )
        derived_name = snapshot["members"][0]["nom"]

        merged = prefill.merge_overrides(snapshot, {"members": [{"nom": derived_name}]})

        assert prefill.ROW_MEMBER_ID not in merged["members"][0]

    def test_an_explicit_id_in_the_override_is_kept(self):
        snapshot = prefill.build_snapshot(
            prefill.DOC_TYPE_ANNEX6_SHARING_FORM, community=_COMMUNITY, participants=[_ALICE]
        )

        merged = prefill.merge_overrides(
            snapshot,
            {"participants": [{prefill.ROW_MEMBER_ID: 10, "ean": "541448000000000001"}]},
        )

        assert merged["participants"][0][prefill.ROW_MEMBER_ID] == 10


class TestAnnex8CombBoxes:
    """The CWaPE sworn declaration's two EAN rows.

    16 one-character boxes each, preceded by a pre-printed "5 4" — so the form
    holds an 18-digit EAN only as the 16 digits that follow the prefix. The
    regulator's own body text on that PDF says the EAN is 18 digits.
    """

    def test_derives_the_sixteen_digits_after_the_printed_prefix(self):
        assert prefill.ean_comb_digits("541448200000000001") == "1448200000000001"

    def test_the_result_is_exactly_sixteen_characters(self):
        # The bundle manifest declares maxLength 16 and document-generation
        # validates `data` against it BEFORE rendering, so anything longer is a
        # permanent VALIDATION_ERROR rather than a filled form.
        assert len(prefill.ean_comb_digits("541448200000000001")) == 16

    @pytest.mark.parametrize(
        "ean",
        [
            "441448200000000001",  # 18 digits, wrong prefix: unprintable
            "5414482000000",  # legacy 13 digits: starts 54 and is STILL unprintable
            "54144820000000001",  # 17 digits
            "5414482000000000011",  # 19 digits
            "54144820000000000A",  # not all digits
            "",
            None,
            541448200000000001,  # an int must never be accepted
        ],
    )
    def test_returns_none_rather_than_truncating(self, ean):
        assert prefill.ean_comb_digits(ean) is None

    def test_tolerates_surrounding_whitespace(self):
        assert prefill.ean_comb_digits("  541448200000000001  ") == "1448200000000001"

    def test_projection_sets_the_comb_keys(self):
        snapshot = {"ean_delivery": "541448200000000001", "ean_injection": None}
        prefill.project_comb_fields(prefill.DOC_TYPE_ANNEX8_SWORN_DECLARATION, snapshot)
        assert snapshot["ean_delivery_digits"] == "1448200000000001"
        # Absent, not blank: pdf_form skips an unmapped key and leaves the
        # regulator's own boxes untouched and hand-fillable.
        assert "ean_injection_digits" not in snapshot

    def test_projection_removes_stale_digits_when_the_ean_becomes_invalid(self):
        # merge_overrides is shallow, so a reviewer editing the EAN would
        # otherwise leave the previous EAN's digits in the frozen snapshot.
        snapshot = {"ean_delivery": "441448200000000001", "ean_delivery_digits": "1448200000000001"}
        prefill.project_comb_fields(prefill.DOC_TYPE_ANNEX8_SWORN_DECLARATION, snapshot)
        assert "ean_delivery_digits" not in snapshot

    def test_projection_is_a_no_op_for_other_doc_types(self):
        snapshot = {"ean_delivery": "541448200000000001"}
        prefill.project_comb_fields(prefill.DOC_TYPE_ANNEX6_SHARING_FORM, snapshot)
        assert "ean_delivery_digits" not in snapshot

    def test_warns_once_per_unprintable_ean(self):
        warnings = prefill.form_representation_warnings(
            prefill.DOC_TYPE_ANNEX8_SWORN_DECLARATION,
            {"ean_delivery": "441448200000000001", "ean_injection": "541448200000000002"},
        )
        assert len(warnings) == 1
        assert warnings[0].code == "meter.ean_not_form_representable"
        assert warnings[0].subject_type == "meter"
        assert warnings[0].subject_id == "441448200000000001"
        assert warnings[0].params["field"] == "ean_delivery"

    def test_a_blank_ean_is_not_a_warning(self):
        # The reviewer can see an empty field; nagging would bury the warnings
        # that matter.
        assert (
            prefill.form_representation_warnings(
                prefill.DOC_TYPE_ANNEX8_SWORN_DECLARATION,
                {"ean_delivery": None, "ean_injection": "   "},
            )
            == ()
        )

    def test_silent_for_other_doc_types(self):
        assert (
            prefill.form_representation_warnings(
                prefill.DOC_TYPE_ANNEX6_SHARING_FORM, {"ean_delivery": "441448200000000001"}
            )
            == ()
        )

    def test_snapshot_seeds_the_ean_only_when_unambiguous(self):
        one_meter = dataclasses.replace(_ALICE, meters=(_ALICE.meters[0],))
        snapshot = prefill.build_snapshot(
            prefill.DOC_TYPE_ANNEX8_SWORN_DECLARATION,
            community=_COMMUNITY,
            participants=[one_meter],
            production=[_PV],
        )
        assert snapshot["ean_delivery"] == one_meter.meters[0].ean
        assert snapshot["ean_injection"] == _PV.ean

    def test_snapshot_leaves_the_ean_blank_when_there_is_a_choice(self):
        # A guessed EAN on a sworn declaration is worse than a blank.
        snapshot = prefill.build_snapshot(
            prefill.DOC_TYPE_ANNEX8_SWORN_DECLARATION,
            community=_COMMUNITY,
            participants=[_ALICE, _ACME],
            production=[_PV],
        )
        assert snapshot["ean_delivery"] is None


class TestCarryOver:
    """A one-click regeneration: fresh CRM data, the reviewer's own edits kept."""

    def _row(self, member, ean, **cells):
        return {prefill.ROW_MEMBER_ID: member, "ean": ean, "nom": f"M{member}", **cells}

    def test_a_scalar_the_reviewer_set_wins_and_the_others_are_fresh(self):
        before = {"community_name": "Old name", "representative_name": None}
        snapshot = {"community_name": "Old name", "representative_name": "Alice Dupont"}
        fresh = {"community_name": "New name", "representative_name": None}

        carried = prefill.carry_over(fresh, snapshot, before)

        assert carried == {"community_name": "New name", "representative_name": "Alice Dupont"}

    def test_a_cleared_value_stays_cleared(self):
        carried = prefill.carry_over({"vat": "BE1"}, {"vat": None}, {"vat": "BE1"})
        assert carried == {"vat": None}

    def test_an_edited_cell_keeps_its_edit_and_the_rest_of_the_row_is_fresh(self):
        before = {"participants": [self._row(1, "E1", localite="Liege", part_allouee=None)]}
        snapshot = {"participants": [self._row(1, "E1", localite="Liege", part_allouee=40)]}
        fresh = {"participants": [self._row(1, "E1", localite="Liège", part_allouee=None)]}

        rows = prefill.carry_over(fresh, snapshot, before)["participants"]

        assert rows == [self._row(1, "E1", localite="Liège", part_allouee=40)]

    def test_a_row_the_crm_added_since_comes_in_and_one_it_dropped_goes(self):
        before = {"participants": [self._row(1, "E1"), self._row(2, "E2")]}
        snapshot = {"participants": [self._row(1, "E1", part_allouee=50), self._row(2, "E2")]}
        fresh = {"participants": [self._row(1, "E1"), self._row(3, "E3")]}

        rows = prefill.carry_over(fresh, snapshot, before)["participants"]

        assert rows == [self._row(1, "E1", part_allouee=50), self._row(3, "E3")]

    def test_a_row_the_reviewer_removed_stays_removed(self):
        before = {"participants": [self._row(1, "E1"), self._row(2, "E2")]}
        snapshot = {"participants": [self._row(1, "E1")]}
        fresh = {"participants": [self._row(1, "E1"), self._row(2, "E2")]}

        assert prefill.carry_over(fresh, snapshot, before)["participants"] == [self._row(1, "E1")]

    def test_a_row_the_reviewer_added_stays_after_the_crms(self):
        """The CRM models no storage unit: the reviewer types it, every time otherwise."""
        hand_typed = {"ean": None, "nom": "Batterie", "puissance_kva": 10}
        before = {"storage": []}
        snapshot = {"storage": [hand_typed]}
        fresh = {"storage": []}

        assert prefill.carry_over(fresh, snapshot, before)["storage"] == [hand_typed]

    def test_an_untouched_sheet_is_simply_fresh(self):
        before = {"participants": [self._row(1, "E1")]}
        fresh = {"participants": [self._row(1, "E1", localite="Namur"), self._row(2, "E2")]}

        assert prefill.carry_over(fresh, before, before) == fresh

    def test_an_unmatchable_crm_row_is_not_doubled(self):
        anonymous = {"nom": None, "ean": None, "localite": "Huy"}
        before = {"installations": [anonymous]}
        snapshot = {"installations": [anonymous, {"ean": "E9", "nom": "added"}]}
        fresh = {"installations": [anonymous]}

        rows = prefill.carry_over(fresh, snapshot, before)["installations"]

        assert rows == [anonymous, {"ean": "E9", "nom": "added"}]

    def test_the_inputs_are_not_mutated(self):
        before = {"participants": [self._row(1, "E1")], "x": None}
        snapshot = {"participants": [self._row(1, "E1", part_allouee=1)], "x": "typed"}
        fresh = {"participants": [self._row(1, "E1")], "x": None}
        copies = [copy.deepcopy(d) for d in (before, snapshot, fresh)]

        carried = prefill.carry_over(fresh, snapshot, before)
        carried["participants"][0]["nom"] = "changed"

        assert [before, snapshot, fresh] == copies


class TestASwornDeclarationIsTheParticipants:
    """Annex 8 is signed by one participant: a per-member piece is filled with
    that participant's identity and EANs, never someone else's."""

    def _declaration(self, id_member):
        return prefill.build_snapshot(
            prefill.DOC_TYPE_ANNEX8_SWORN_DECLARATION,
            community=_COMMUNITY,
            participants=(_ALICE, _ACME),
            production=(_PV,),
            id_member=id_member,
        )

    def test_an_individual_signs_in_their_own_name(self):
        snapshot = self._declaration(_ALICE.id_member)

        assert snapshot["declarant_name"] == "Alice Dupont"
        assert snapshot["declarant_company_name"] is None
        assert snapshot["declarant_address"] == "Rue Basse 3, 5000 Namur"
        assert snapshot["declarant_email"] == "alice@example.be"
        assert snapshot["community_name"] == _COMMUNITY.name

    def test_a_company_is_named_and_its_signatory_left_to_the_reviewer(self):
        snapshot = self._declaration(_ACME.id_member)

        assert snapshot["declarant_company_name"] == "ACME SRL"
        assert snapshot["declarant_name"] is None

    def test_only_the_participants_own_eans_are_offered(self):
        acme = self._declaration(_ACME.id_member)
        alice = self._declaration(_ALICE.id_member)

        assert (acme["ean_delivery"], acme["ean_injection"]) == (
            "541448000000000003",
            "541448000000000009",
        )
        # Two delivery points: which one is declared is the reviewer's call.
        assert (alice["ean_delivery"], alice["ean_injection"]) == (None, None)

    def test_the_checkboxes_start_unticked(self):
        snapshot = self._declaration(_ALICE.id_member)
        assert snapshot["sharing_within_community"] is False


class TestTheDsoConventionKnowsTheProcedure:
    _KEY = AllocationKey(name="Clé 70/30", description="", since=datetime.date(2026, 11, 1))

    def test_the_operator_the_date_and_the_key_come_from_the_procedure(self):
        snapshot = prefill.build_snapshot(
            prefill.DOC_TYPE_DSO_AGREEMENT_COMMUNITY,
            community=_COMMUNITY,
            grd_ref="ores",
            requested_effective_date=datetime.date(2027, 1, 1),
            key=self._KEY,
        )

        assert snapshot["grid_operator_name"] == "ORES"
        assert snapshot["start_date"] == "01/01/2027"
        assert snapshot["distribution_key"] == "Clé 70/30"
        assert snapshot["suspensive_condition"] is None  # the parties' terms

    def test_an_unknown_operator_is_kept_as_written(self):
        snapshot = prefill.build_snapshot(
            prefill.DOC_TYPE_DSO_AGREEMENT_BUILDING, community=_COMMUNITY, grd_ref="Gaselwest"
        )
        assert snapshot["grid_operator_name"] == "Gaselwest"


class TestCarryOverOfAKey:
    """A key's rows have neither member nor EAN: an iteration is known by its
    number, a consumer by its name in it. Unmatched, a corrected row came back
    beside the CRM's: the same iteration twice, with two figures."""

    @staticmethod
    def _shares(*rows: tuple[int, str, object]) -> list[dict]:
        return [{"iteration": it, "consommateur": name, "part": part} for it, name, part in rows]

    def test_a_corrected_figure_replaces_the_crms(self):
        fresh = {"iterations": [{"iteration": 1, "part": 60.0}, {"iteration": 2, "part": 100.0}]}
        edited = {"iterations": [{"iteration": 1, "part": "50"}, {"iteration": 2, "part": 100.0}]}

        assert prefill.carry_over(fresh, edited, fresh) == edited

    def test_each_consumer_keeps_its_own_correction(self):
        before = self._shares((1, "A", 60.0), (1, "B", 40.0), (2, "A", 100.0))
        edited = self._shares((1, "A", 60.0), (1, "B", "35"), (2, "A", 100.0))
        # The CRM changed A's share of iteration 1 since.
        fresh = self._shares((1, "A", 65.0), (1, "B", 40.0), (2, "A", 100.0))

        rows = prefill.carry_over(
            {"key_shares": fresh}, {"key_shares": edited}, {"key_shares": before}
        )["key_shares"]

        assert rows == self._shares((1, "A", 65.0), (1, "B", "35"), (2, "A", 100.0))

    def test_two_consumers_of_one_name_are_told_apart(self):
        before = self._shares((1, "A", 60.0), (1, "A", 40.0))
        edited = self._shares((1, "A", "55"), (1, "A", 40.0))

        carried = prefill.carry_over(
            {"key_shares": before}, {"key_shares": edited}, {"key_shares": before}
        )

        assert carried == {"key_shares": edited}

    def test_a_row_added_stays_and_a_row_removed_stays_out(self):
        before = self._shares((1, "A", 60.0), (1, "B", 40.0))
        edited = self._shares((1, "A", 60.0), (1, "C", "40"))

        carried = prefill.carry_over(
            {"key_shares": before}, {"key_shares": edited}, {"key_shares": before}
        )

        assert carried == {"key_shares": edited}


class TestTheKeyDescription:
    def test_iterations_and_shares_are_laid_out_as_percentages(self):
        key = AllocationKey(
            name="Clé quartier",
            description="Deux itérations.",
            since=datetime.date(2026, 11, 1),
            iterations=(
                KeyIteration(
                    number=1,
                    share=0.7,
                    consumers=(KeyShare("École", 0.6), KeyShare("Mairie", 0.4)),
                ),
                KeyIteration(number=2, share=0.3, consumers=(KeyShare("Ménages", 1.0),)),
            ),
        )

        snapshot = prefill.build_snapshot(
            prefill.DOC_TYPE_KEY_DESCRIPTION, community=_COMMUNITY, key=key
        )

        assert snapshot["key_name"] == "Clé quartier"
        assert snapshot["key_since"] == "01/11/2026"
        # 0.3 of the whole injection is all that iteration 1 left.
        assert snapshot["iterations"] == [
            {"iteration": 1, "part": 70.0},
            {"iteration": 2, "part": 100.0},
        ]
        assert snapshot["key_shares"] == [
            {"iteration": 1, "consommateur": "École", "part": 60.0},
            {"iteration": 1, "consommateur": "Mairie", "part": 40.0},
            {"iteration": 2, "consommateur": "Ménages", "part": 100.0},
        ]

    @staticmethod
    def _sheets(*iterations: KeyIteration) -> tuple[list[dict], list[dict]]:
        key = AllocationKey(
            name="Clé quartier",
            description="",
            since=datetime.date(2026, 11, 1),
            iterations=iterations,
        )
        snapshot = prefill.build_snapshot(
            prefill.DOC_TYPE_KEY_DESCRIPTION, community=_COMMUNITY, key=key
        )
        return snapshot["iterations"], snapshot["key_shares"]

    def _parts(self, *stored: float) -> list[float]:
        """What the description says each iteration hands out."""
        iterations, _shares = self._sheets(
            *(
                KeyIteration(number=number, share=share, consumers=(KeyShare("A", 1.0),))
                for number, share in enumerate(stored, start=1)
            )
        )
        return [row["part"] for row in iterations]

    def test_a_pro_rata_share_is_the_regulators_word_never_a_number(self):
        """The CRM stores -1 for a participant served pro rata; it once filed as
        « -100 % » in an annex the network operator reads."""
        _iterations, shares = self._sheets(
            KeyIteration(
                number=1, share=0.5, consumers=(KeyShare("École", 0.6), KeyShare("Mairie", 0.4))
            ),
            KeyIteration(
                number=2, share=0.5, consumers=(KeyShare("École", -1.0), KeyShare("Mairie", -1.0))
            ),
        )

        assert shares == [
            {"iteration": 1, "consommateur": "École", "part": 60.0},
            {"iteration": 1, "consommateur": "Mairie", "part": 40.0},
            {"iteration": 2, "consommateur": "École", "part": "Dynamique au prorata"},
            {"iteration": 2, "consommateur": "Mairie", "part": "Dynamique au prorata"},
        ]

    def test_a_share_of_nothing_stays_a_number(self):
        """0 % is a fixed share the participants chose, not a missing one."""
        _iterations, shares = self._sheets(
            KeyIteration(number=1, share=1.0, consumers=(KeyShare("A", 0.0), KeyShare("B", 1.0)))
        )

        assert [row["part"] for row in shares] == [0.0, 100.0]

    @pytest.mark.parametrize(
        ("stored", "read"),
        [
            # Everything at each iteration: what the first consumers leave cascades.
            ((1.0, 0.0, 0.0), [100.0, 100.0, 100.0]),
            ((0.5, 0.3, 0.2), [50.0, 60.0, 100.0]),
            # A key that holds some back never reaches 100 %.
            ((0.5, 0.25), [50.0, 50.0]),
            # Thirds stored with three decimals: the last one still hands out the rest.
            ((0.333, 0.333, 0.333), [33.3, 49.93, 100.0]),
            # More than there is: shown as it is, never hidden.
            ((0.8, 0.4), [80.0, 200.0]),
            ((1.0, 0.2), [100.0, 120.0]),
            ((0.0, 1.0), [0.0, 100.0]),
        ],
    )
    def test_an_iteration_says_its_share_of_what_is_still_available(self, stored, read):
        """The CRM stores a part of the WHOLE injection; the app shows the share of
        what the previous iterations left. The document says what the screen says
        (crm-backend `keys/conformity/shares.ts`, `injectionShares`)."""
        assert self._parts(*stored) == read

    def test_without_a_key_the_sheets_are_empty_for_the_reviewer(self):
        snapshot = prefill.build_snapshot(prefill.DOC_TYPE_KEY_DESCRIPTION, community=_COMMUNITY)

        assert snapshot["key_name"] is None
        assert (snapshot["iterations"], snapshot["key_shares"]) == ([], [])


class TestKeyWarnings:
    """What the operation's key lacks: a key description of nothing is refused,
    a key that is only odd is filed with a warning."""

    @staticmethod
    def _key(*iterations: KeyIteration) -> AllocationKey:
        return AllocationKey(
            id=7,
            name="Clé vent",
            description="",
            since=datetime.date(2026, 11, 1),
            iterations=iterations,
        )

    def _warnings(
        self, key: AllocationKey | None, doc_type: str = prefill.DOC_TYPE_KEY_DESCRIPTION
    ):
        return prefill.key_warnings(doc_type, key, id_sharing_operation=3)

    def test_no_key_blocks_the_key_description(self):
        (warning,) = self._warnings(None)

        assert warning.code == "key.missing"
        assert (warning.subject_type, warning.subject_id) == ("sharing_operation", "3")
        assert warning.blocking is True

    def test_a_key_with_no_iteration_blocks_it(self):
        (warning,) = self._warnings(self._key())

        assert warning.code == "key.no_iteration"
        assert (warning.subject_type, warning.subject_id) == ("key", "7")
        assert warning.blocking is True

    def test_a_complete_key_says_nothing(self):
        key = self._key(
            KeyIteration(number=1, share=0.7, consumers=(KeyShare("A", 1.0),)),
            KeyIteration(number=2, share=0.2, consumers=(KeyShare("A", 1.0),)),
            KeyIteration(number=3, share=0.1, consumers=(KeyShare("A", 1.0),)),
        )
        # 0.7 + 0.2 + 0.1 is 0.9999999999999999 as floats: not a 99.99 % key.
        assert self._warnings(key) == ()

    def test_a_pro_rata_iteration_is_totalled_by_its_share_of_the_energy(self):
        """The -1 is its consumers', never the iteration's: no negative total."""
        prorata = (KeyShare("A", -1.0), KeyShare("B", -1.0))
        fixed = (KeyShare("A", 0.5), KeyShare("B", 0.5))

        assert (
            self._warnings(
                self._key(
                    KeyIteration(number=1, share=0.5, consumers=fixed),
                    KeyIteration(number=2, share=0.5, consumers=prorata),
                )
            )
            == ()
        )
        assert (
            self._warnings(
                self._key(
                    KeyIteration(number=1, share=1.0, consumers=fixed),
                    KeyIteration(number=2, share=0.0, consumers=prorata),
                )
            )
            == ()
        )

        (warning,) = self._warnings(
            self._key(
                KeyIteration(number=1, share=0.5, consumers=fixed),
                KeyIteration(number=2, share=0.25, consumers=prorata),
            )
        )
        assert (warning.code, warning.params["total"]) == ("key.iterations_total", "75")

    def test_a_total_the_crm_accepts_as_100_percent_says_nothing(self):
        """Thirds stored with three decimals: the CRM calls that key complete
        (tolerance 0.001), and so does the document's last iteration."""
        thirds = [
            KeyIteration(number=n, share=0.333, consumers=(KeyShare("A", 1.0),)) for n in (1, 2, 3)
        ]
        assert self._warnings(self._key(*thirds)) == ()

        short = [
            KeyIteration(number=n, share=0.33, consumers=(KeyShare("A", 1.0),)) for n in (1, 2, 3)
        ]
        (warning,) = self._warnings(self._key(*short))
        assert warning.params["total"] == "99"

    def test_an_iteration_without_consumer_only_warns(self):
        key = self._key(
            KeyIteration(number=1, share=0.6, consumers=(KeyShare("A", 1.0),)),
            KeyIteration(number=2, share=0.4),
        )

        (warning,) = self._warnings(key)

        assert warning.code == "key.iteration_no_consumer"
        assert warning.params["iteration"] == "2"
        assert warning.blocking is False

    def test_iterations_short_of_100_percent_only_warn(self):
        key = self._key(KeyIteration(number=1, share=0.8, consumers=(KeyShare("A", 1.0),)))

        (warning,) = self._warnings(key)

        assert (warning.code, warning.params["total"]) == ("key.iterations_total", "80")
        assert warning.blocking is False

    def test_a_dso_convention_without_key_only_warns(self):
        (warning,) = self._warnings(None, prefill.DOC_TYPE_DSO_AGREEMENT_COMMUNITY)

        assert (warning.code, warning.blocking) == ("key.missing", False)
        # A convention does not describe the key: an empty one is not its business.
        assert self._warnings(self._key(), prefill.DOC_TYPE_DSO_AGREEMENT_BUILDING) == ()

    def test_a_piece_that_does_not_use_the_key_says_nothing(self):
        assert self._warnings(None, prefill.DOC_TYPE_ANNEX6_SHARING_FORM) == ()

    def test_blockers_come_first_and_are_listed_once(self):
        community = dataclasses.replace(_COMMUNITY, legal_name=None)
        warnings = prefill.sort_warnings(
            (*prefill.community_warnings(community), *self._warnings(None), *self._warnings(None))
        )

        assert warnings[0].blocking is True
        assert prefill.blocking_codes(warnings) == ["key.missing"]
