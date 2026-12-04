import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace

import pytest
from guide_on_request import GuideDelivery, GuideSources, GuideUnavailable, main
from recommendation_flow import RecommendationFlow, load_catalog_snapshot
from recommendation_registry import RecommendationRegistry

DAY = "2026-12-04"
TRIAL = "VIS-20261204-1"


@pytest.fixture
def service(tmp_path):
    sources = GuideSources(
        owner_account="owner",
        registry_person="pilot",
        scope_config=tmp_path / "scope.yaml",
        daily_dir=tmp_path,
        trial_journal=tmp_path / "journal.jsonl",
        catalog=tmp_path / "catalog.json",
        registry=tmp_path / "registry.db",
    )
    sources.scope_config.write_text("render_allowed_account_ids: [owner]")
    sources.trial_journal.write_text("")
    (tmp_path / (DAY + ".md")).write_text("---\ninternal: 1\n---\n\nDaily guide")
    sources.catalog.write_text(
        json.dumps(
            {
                "source_revision": "release-a",
                "methods": [
                    {
                        "code": "M.026",
                        "necessity": "core",
                        "order": 1,
                        "prerequisites": [],
                        "material_source": {
                            "file": "methods.md",
                            "next_action": "M.026: Next step",
                        },
                        "material": {
                            "next_action": "Draw the plan.",
                            "criterion": "The route is visible.",
                        },
                    }
                ],
            }
        )
    )
    return GuideDelivery(tmp_path / "delivery.db", sources)


def make_offer(service, *, person="pilot", trial=TRIAL):
    sources = service.sources
    with closing(RecommendationRegistry(str(sources.registry))) as registry:
        flow = RecommendationFlow(registry, load_catalog_snapshot(str(sources.catalog)))
        offer = flow.request(
            person, trial, {"case": "planning", "probe": "demo", "date": DAY}
        )
        ref = offer.result.recommendation_ref
        flow.confirm_delivery(ref, "test")
    record = {
        "schema": 1,
        "event": "proposed",
        "date": DAY,
        "trial_id": trial,
        "recommendation_id": ref,
        "work": "Describe the route",
        "why": "Find the missing connection.",
        "trial": "Draw it.",
        "success_sign": "Check the route.",
    }
    with sources.trial_journal.open("a") as stream:
        stream.write(json.dumps(record) + "\n")
    return ref


def accept(service, trial=TRIAL):
    with service.sources.trial_journal.open("a") as stream:
        stream.write(
            json.dumps({"schema": 1, "event": "accepted", "trial_id": trial}) + "\n"
        )


def test_request_without_acceptance_returns_that_days_material_and_no_issued_event(
    service,
):
    ref = make_offer(service)
    with pytest.raises(GuideUnavailable, match="recommendation_not_accepted"):
        service.prepare("owner", "browser", "one", DAY, ref)
    result = service.prepare("owner", "browser", "one", DAY)
    assert result["markdown"] == "Daily guide"
    assert result["basis"] == "general_daily_material"
    assert result["sources"][0]["ref"] == "guide/2026-12-04.md"
    with closing(sqlite3.connect(service.path)) as db:
        assert db.execute("SELECT issued_at FROM guide_delivery").fetchone() == (None,)


def test_accepted_trial_uses_original_material_and_takes_precedence(service):
    ref = make_offer(service)
    accept(service)
    guide = service.prepare("owner", "browser", "one", DAY)
    assert guide["recommendation_ref"] == ref
    assert [source["type"] for source in guide["sources"]] == ["trial", "method"]
    assert guide["sources"][1]["locator"]["file"] == "methods.md"
    assert "Find the missing connection." in guide["markdown"]
    assert (
        "Draw the plan." in guide["markdown"] and "Daily guide" not in guide["markdown"]
    )
    assert (
        service.prepare("owner", "browser", "two", DAY, ref)["markdown"]
        == guide["markdown"]
    )


def test_stale_material_and_foreign_registry_records_fail_closed(service):
    ref = make_offer(service)
    accept(service)
    path = service.sources.catalog
    path.write_text(path.read_text().replace("Draw the plan.", "Discard the plan."))
    with pytest.raises(GuideUnavailable, match="material_changed"):
        service.prepare("owner", "browser", "one", DAY, ref)
    foreign = GuideDelivery(
        service.path, replace(service.sources, registry_person="someone-else")
    )
    with pytest.raises(GuideUnavailable, match="recommendation_unavailable"):
        foreign.prepare("owner", "browser", "two", DAY, ref)


def test_retries_preserve_answer_and_receipt_and_confirm_only_once(service):
    def request(_):
        return service.prepare("owner", "browser", "one", DAY)

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(request, range(4)))
    assert all(result == results[0] for result in results)
    receipt = results[0]["receipt_id"]
    (service.sources.daily_dir / (DAY + ".md")).unlink()
    assert request(None) == results[0]
    with pytest.raises(GuideUnavailable, match="request_conflict"):
        service.prepare("owner", "browser", "one", "2026-12-03")
    with pytest.raises(GuideUnavailable, match="unknown_receipt"):
        service.confirm("owner", "bot", receipt, "presence-1", "v1")
    with ThreadPoolExecutor(max_workers=4) as pool:
        confirms = list(
            pool.map(
                lambda _: service.confirm(
                    "owner", "browser", receipt, "presence-1", "v1"
                ),
                range(4),
            )
        )
    assert sum(event["new"] for event in confirms) == 1
    assert len({event["issued_at"] for event in confirms}) == 1
    service.sources.scope_config.write_text("render_allowed_account_ids: []")
    with pytest.raises(GuideUnavailable, match="outside_pilot_scope"):
        request(None)
    with pytest.raises(GuideUnavailable, match="outside_pilot_scope"):
        service.confirm("owner", "browser", receipt, "presence-1", "v1")


def test_no_personal_sources_are_read_for_another_account(service):
    service.sources.trial_journal.unlink()
    with pytest.raises(GuideUnavailable, match="outside_pilot_scope"):
        service.prepare("newcomer", "browser", "one", DAY)
    with pytest.raises(GuideUnavailable, match="trial_journal_unavailable"):
        service.prepare("owner", "browser", "one", DAY)


def test_selection_follows_offer_order_and_other_accepted_offer_can_be_requested(
    service,
):
    sources = service.sources
    refs = {}
    trials = [TRIAL, "VIS-20261204-2"]
    with closing(RecommendationRegistry(str(sources.registry))) as registry:
        flow = RecommendationFlow(registry, load_catalog_snapshot(str(sources.catalog)))
        for trial in trials:
            offer = flow.request(
                "pilot", trial, {"case": trial, "probe": "demo", "date": DAY}
            )
            refs[trial] = offer.result.recommendation_ref
        for ref in refs.values():
            flow.confirm_delivery(ref, "test")
    records = [
        {
            "schema": 1,
            "event": "proposed",
            "date": DAY,
            "trial_id": trial,
            "recommendation_id": refs[trial],
            "work": "Plan",
            "why": "Find the missing step.",
            "trial": "Draw.",
            "success_sign": "Route.",
        }
        for trial in trials
    ]
    records.append(
        {
            "schema": 1,
            "event": "focus_prepared",
            "date": DAY,
            "trial_id": "PREP-20261204-1",
            "items": [
                {"trial_id": t, "recommendation_id": refs[t]} for t in reversed(trials)
            ],
        }
    )
    sources.trial_journal.write_text("".join(json.dumps(r) + "\n" for r in records))
    for trial in trials:
        accept(service, trial)
    assert (
        service.prepare("owner", "browser", "one", DAY)["recommendation_ref"]
        == refs[trials[1]]
    )
    assert (
        service.prepare("owner", "browser", "two", DAY, refs[TRIAL])[
            "recommendation_ref"
        ]
        == refs[TRIAL]
    )
    with pytest.raises(GuideUnavailable, match="recommendation_not_accepted"):
        service.prepare("owner", "browser", "previous", "2026-12-03", refs[TRIAL])


def test_one_document_in_one_presence_session_produces_one_issued_fact(service):
    receipts = [
        service.prepare("owner", "browser", key, DAY)["receipt_id"]
        for key in ("one", "two")
    ]
    for expected, receipt in zip([True, False], receipts):
        assert (
            service.confirm("owner", "browser", receipt, "session", "v1")["new"]
            is expected
        )
    with closing(sqlite3.connect(service.path)) as db:
        event = db.execute(
            "SELECT pilot,doc_type,surface,surface_version,presence_session_id,lesson_ref,"
            "assembled_by_run,content_hash,ts FROM guide_issued"
        ).fetchall()
    assert len(event) == 1
    assert event[0][:7] == (
        "owner",
        "guide",
        "browser",
        "v1",
        "session",
        None,
        receipts[0],
    )
    assert event[0][7].startswith("sha256:") and event[0][8].endswith("Z")


def test_pause_stops_both_preparation_and_replay(service):
    receipt = service.prepare("owner", "browser", "one", DAY)["receipt_id"]
    paused = GuideDelivery(service.path, replace(service.sources, paused_days=(DAY,)))
    with pytest.raises(GuideUnavailable, match="guide_paused"):
        paused.prepare("owner", "browser", "one", DAY)
    with pytest.raises(GuideUnavailable, match="guide_paused"):
        paused.confirm("owner", "browser", receipt, "session", "v1")


def test_host_entry_point_prepares_confirms_and_refuses_other_people(service, capsys):
    sources = service.sources
    args = [
        "--owner-account",
        "owner",
        "--registry-person",
        "pilot",
        "--scope-config",
        str(sources.scope_config),
        "--daily-dir",
        str(sources.daily_dir),
        "--trial-journal",
        str(sources.trial_journal),
        "--catalog",
        str(sources.catalog),
        "--registry",
        str(sources.registry),
        "--delivery-db",
        str(service.path),
        "--surface",
        "browser",
        "--account",
        "owner",
    ]
    request = ["prepare", "--request-id", "demo", "--date", DAY]
    assert main(args + request) == 0
    answer = json.loads(capsys.readouterr().out)
    assert answer["markdown"] == "Daily guide"
    assert (
        main(
            args
            + [
                "confirm",
                "--receipt-id",
                answer["receipt_id"],
                "--presence-session-id",
                "example",
                "--surface-version",
                "1",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["new"] is True
    args[-1] = "another"
    assert main(args + request) == 1
    refused = json.loads(capsys.readouterr().out)
    assert refused == {"status": "unavailable", "reason": "outside_pilot_scope"}
