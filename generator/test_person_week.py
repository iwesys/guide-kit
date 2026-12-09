"""Tests for person_week.py: the ISO week of the person's local date, around boundaries and clock changes."""

from datetime import datetime, timezone

import pytest

from person_week import format_utc, parse_utc, person_week, zone


def _week(stamp, tz):
    return person_week(parse_utc(stamp), tz)


class TestWeekBoundary:
    def test_moscow_sunday_last_second_and_monday_first_second_are_different_weeks(self):
        sunday = _week("2026-12-13T20:59:59Z", "Europe/Moscow")  # 23:59:59 local
        monday = _week("2026-12-13T21:00:00Z", "Europe/Moscow")  # 00:00:00 local
        assert (sunday["iso_year"], sunday["iso_week"], sunday["week_start"]) == (2026, 50, "2026-12-07")
        assert (monday["iso_year"], monday["iso_week"], monday["week_start"]) == (2026, 51, "2026-12-14")
        assert monday["local_date"] == "2026-12-14"

    def test_the_same_utc_moment_is_another_week_in_another_zone(self):
        moment = "2026-12-13T22:00:00Z"  # Monday 01:00 in Moscow, Sunday 17:00 in New York
        assert _week(moment, "Europe/Moscow")["iso_week"] == 51
        assert _week(moment, "America/New_York")["iso_week"] == 50

    def test_the_same_moment_twice_gives_the_same_week(self):
        assert _week("2026-12-09T12:00:00Z", "Europe/Moscow") == _week("2026-12-09T12:00:00Z", "Europe/Moscow")


class TestClockChanges:
    def test_spring_forward_week_ends_at_local_midnight_not_after_168_hours(self):
        # New York moves to daylight time on 2026-03-08: that week is 167 hours long.
        assert _week("2026-03-09T03:59:59Z", "America/New_York")["iso_week"] == 10  # Sun 23:59:59 EDT
        assert _week("2026-03-09T04:00:00Z", "America/New_York")["iso_week"] == 11  # Mon 00:00:00 EDT

    def test_fall_back_week_ends_at_local_midnight_not_after_168_hours(self):
        # Back to standard time on 2026-11-01: that week is 169 hours long.
        assert _week("2026-11-02T04:59:59Z", "America/New_York")["iso_week"] == 44  # Sun 23:59:59 EST
        assert _week("2026-11-02T05:00:00Z", "America/New_York")["iso_week"] == 45  # Mon 00:00:00 EST


class TestIsoYear:
    def test_the_turn_of_the_year_keeps_the_iso_year_of_the_week(self):
        assert (_week("2026-12-31T12:00:00Z", "UTC")["iso_year"], _week("2026-12-31T12:00:00Z", "UTC")["iso_week"]) == (2026, 53)
        assert (_week("2027-01-03T12:00:00Z", "UTC")["iso_year"], _week("2027-01-03T12:00:00Z", "UTC")["iso_week"]) == (2026, 53)
        assert (_week("2027-01-04T12:00:00Z", "UTC")["iso_year"], _week("2027-01-04T12:00:00Z", "UTC")["iso_week"]) == (2027, 1)


class TestInputs:
    def test_no_zone_gives_no_week(self):
        assert _week("2026-12-09T12:00:00Z", None) is None

    def test_the_week_carries_its_zone_and_the_moment_it_was_computed_at(self):
        week = _week("2026-12-09T12:00:00Z", "Europe/Moscow")
        assert (week["timezone"], week["computed_at"]) == ("Europe/Moscow", "2026-12-09T12:00:00Z")

    @pytest.mark.parametrize("name", ["Mars/Base", "", "Европа/Москва", 3])
    def test_an_unknown_or_malformed_zone_is_rejected(self, name):
        with pytest.raises(ValueError):
            zone(name)

    def test_a_naive_moment_is_rejected(self):
        with pytest.raises(ValueError):
            format_utc(datetime(2026, 12, 9, 12, 0, 0))

    def test_a_moment_in_another_format_is_rejected(self):
        with pytest.raises(ValueError):
            parse_utc("2026-12-09T12:00:00+00:00")

    def test_format_and_parse_round_trip(self):
        moment = datetime(2026, 12, 9, 12, 0, 0, tzinfo=timezone.utc)
        assert parse_utc(format_utc(moment)) == moment
