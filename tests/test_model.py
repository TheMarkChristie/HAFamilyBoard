"""The board's rules, checked without Home Assistant: python -m pytest tests -q"""
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import _load  # noqa: F401
from custom_components.family_board import const, model as m

OSLO = ZoneInfo("Europe/Oslo")
LONDON = ZoneInfo("Europe/London")
TODAY = date(2026, 10, 15)                      # a Thursday
NOW = datetime(2026, 10, 15, 9, 0, tzinfo=OSLO)

ALEX = m.Person(id="alex", name="Alex", colour="#4f8cff", calendars=["calendar.alex", "calendar.shared"], chores="todo.chores_alex",
                birthday=date(1980, 4, 4))
ALBA = m.Person(id="alba", name="Alba", colour="#ff6b6b", calendars=["calendar.alba", "calendar.shared"])
ROBIN = m.Person(id="robin", name="Robin", role="child", calendars=["calendar.robin"], chores="todo.chores_robin",
                 birthday=date(2020, 10, 15))
PEOPLE = [ALEX, ALBA, ROBIN]


def events(**by_calendar):
    return {cal: {"events": evs} for cal, evs in by_calendar.items()}


def board(response):
    occs = m.parse_events(response, OSLO)
    m.assign_people(occs, PEOPLE)
    return m.dedupe(occs)


def test_all_day_is_a_date_and_timed_is_an_instant():
    occs = m.parse_events(events(**{"calendar.alex": [
        {"start": "2026-10-15", "end": "2026-10-16", "summary": "Inset day"},
        {"start": "2026-10-15T19:00:00+02:00", "end": "2026-10-15T20:00:00+02:00", "summary": "Choir"},
    ]}), OSLO)
    inset, choir = occs
    assert inset.all_day and inset.start == datetime(2026, 10, 15, tzinfo=OSLO)
    assert not choir.all_day and choir.start.astimezone(LONDON).hour == 18
    assert inset.days_in(OSLO) == [TODAY]
    assert choir.days_in(OSLO) == [TODAY]


def test_a_week_in_oslo_covers_every_day_and_a_shared_event_is_one_event_for_both():
    occs = board(events(**{
        "calendar.alex": [{"start": "2026-10-13", "end": "2026-10-20", "summary": "Week in Oslo"}],
        "calendar.shared": [{"start": "2026-10-15T18:00:00+02:00", "end": "2026-10-15T20:00:00+02:00", "summary": "Dinner out"}],
        "calendar.alba": [{"start": "2026-10-15T18:00:00+02:00", "end": "2026-10-15T20:00:00+02:00", "summary": "Dinner out"}],
        "calendar.household": [{"start": "2026-10-15T07:30:00+02:00", "end": "2026-10-15T07:45:00+02:00", "summary": "Bins"}],
    }))
    week = next(o for o in occs if o.summary == "Week in Oslo")
    assert len(week.days_in(OSLO)) == 7
    dinner = [o for o in occs if o.summary == "Dinner out"]
    assert len(dinner) == 1 and sorted(dinner[0].person_ids) == ["alba", "alex"]
    today = m.today_board(occs, PEOPLE, TODAY, OSLO)
    assert [c["summary"] for c in today["all_day"]] == ["Week in Oslo"]
    by_person = {c["person"]: [e["summary"] for e in c["events"]] for c in today["columns"]}
    assert by_person["alex"] == ["Dinner out"] and by_person["alba"] == ["Dinner out"] and by_person["robin"] == []
    assert [e["summary"] for e in today["household"]] == ["Bins"]


def test_upcoming_is_grouped_by_day_after_today_and_a_multi_day_event_appears_on_each():
    occs = board(events(**{
        "calendar.alex": [{"start": "2026-10-17", "end": "2026-10-19", "summary": "Camping"},
                          {"start": "2026-10-16T09:00:00+02:00", "end": "2026-10-16T10:00:00+02:00", "summary": "Dentist"},
                          {"start": "2026-10-15T09:00:00+02:00", "end": "2026-10-15T10:00:00+02:00", "summary": "Today thing"},
                          {"start": "2026-11-15T09:00:00+02:00", "end": "2026-11-15T10:00:00+02:00", "summary": "Far away"}],
    }))
    days = m.upcoming(occs, TODAY, 7, OSLO)
    assert [d["date"] for d in days] == ["2026-10-16", "2026-10-17", "2026-10-18"]
    assert [e["summary"] for e in days[1]["events"]] == ["Camping"] and [e["summary"] for e in days[2]["events"]] == ["Camping"]


def test_birthdays_come_soonest_first_with_ages_and_without_duplicates():
    cal = m.parse_events(events(**{"calendar.birthdays": [
        {"start": "2026-10-20", "end": "2026-10-21", "summary": "Granny Sample's birthday"},
        {"start": "2026-04-04", "end": "2026-04-05", "summary": "Alex's birthday"},            # a past occurrence of a yearly event
        {"start": "2026-12-24", "end": "2026-12-25", "summary": "Onkel Test sin bursdag", "description": "born 1950"},
    ]}), OSLO)
    result = m.birthdays(PEOPLE, [("Leapling", date(2012, 2, 29))], cal, TODAY, OSLO, 10)
    names = [b["name"] for b in result["upcoming"]]
    assert names == ["Robin", "Granny Sample", "Onkel Test", "Leapling", "Alex"]
    assert result["today"][0]["name"] == "Robin" and result["today"][0]["age"] == 6
    assert result["next"]["days"] == 0
    leapling = next(b for b in result["upcoming"] if b["name"] == "Leapling")
    assert leapling["date"] == "2027-02-28"                                        # no 29 February in 2027
    alex = next(b for b in result["upcoming"] if b["name"] == "Alex")
    assert alex["date"] == "2027-04-04" and alex["age"] == 47 and alex["person"] == "alex"
    assert next(b for b in result["upcoming"] if b["name"] == "Onkel Test")["age"] == 76


def test_birthday_names_are_read_out_of_outlook_and_norwegian_titles():
    assert m.birthday_name("Alba Example's birthday") == "Alba Example"
    assert m.birthday_name("Alba’s Birthday") == "Alba"
    assert m.birthday_name("Robins fødselsdag") == "Robin"
    assert m.birthday_name("Birthday: Leapling") == "Leapling"
    assert m.birthday_name("Granny") == "Granny"


def test_a_flight_is_a_trip_with_its_code_route_and_both_clocks():
    occs = board(events(**{"calendar.alex": [
        {"start": "2026-10-24T14:05:00+01:00", "end": "2026-10-24T17:05:00+02:00", "summary": "Flight to Oslo (DY1356)",
         "location": "Edinburgh Airport (EDI) to Oslo Gardermoen (OSL)"},
        {"start": "2026-10-16T09:00:00+02:00", "end": "2026-10-16T10:00:00+02:00", "summary": "Dentist"},
    ]}))
    result = m.trips(occs, set(), const.TRIP_PATTERN_DEFAULT, NOW, OSLO, LONDON, OSLO, 180)
    assert result["count"] == 1
    trip = result["next"]
    assert trip["flights"] == ["DY1356"] and trip["mode"] == "flight"
    assert trip["from"] == "Edinburgh Airport (EDI)" and trip["to"] == "Oslo Gardermoen (OSL)"
    assert trip["depart_clocks"]["a"] == "14:05" and trip["depart_clocks"]["b"] == "15:05" and trip["depart_clocks"]["differs"]
    assert trip["arrive_clocks"]["b"] == "17:05"
    assert trip["days"] == 9 and not trip["under_way"]


def test_a_trips_calendar_counts_whatever_it_holds_and_an_old_trip_is_dropped():
    occs = board(events(**{"calendar.travel": [
        {"start": "2026-10-15T06:00:00+02:00", "end": "2026-10-15T23:00:00+02:00", "summary": "Drive to the cabin"},
        {"start": "2026-09-01T06:00:00+02:00", "end": "2026-09-01T09:00:00+02:00", "summary": "Ferry home"},
        {"start": "2027-06-01T06:00:00+02:00", "end": "2027-06-01T09:00:00+02:00", "summary": "Summer"},
    ]}))
    result = m.trips(occs, {"calendar.travel"}, None, NOW, OSLO, LONDON, OSLO, 180)
    assert [t["title"] for t in result["trips"]] == ["Drive to the cabin"]
    assert result["next"]["under_way"] and result["next"]["mode"] == "car" and result["next"]["days"] == 0


def test_flight_codes_ignore_postcodes_and_years():
    assert m.flight_codes("Flight BA 1234 then KL1001", "EH1 2AB", "see you in 2026") == ["BA1234", "KL1001"]
    assert m.route_of("Fly til Oslo", None) == (None, "Oslo")
    assert m.route_of("Sample Festival", "EDI → OSL") == ("EDI", "OSL")


def test_points_are_read_off_the_title_and_the_title_is_cleaned():
    assert m.points_of("Take the bins out (2 pts)", None, 1) == ("Take the bins out", 2)
    assert m.points_of("[3] Hoover the stairs", None, 1) == ("Hoover the stairs", 3)
    assert m.points_of("Feed the cat", "5 poeng", 1) == ("Feed the cat", 5)
    assert m.points_of("Empty the dishwasher", None, 1) == ("Empty the dishwasher", 1)


def test_chores_today_split_open_later_and_done():
    items = m.parse_items({"items": [
        {"uid": "a", "summary": "Bins (2 pts)", "status": "needs_action", "due": "2026-10-15"},
        {"uid": "b", "summary": "Hoover", "status": "needs_action", "due": "2026-10-14"},
        {"uid": "c", "summary": "Wash the car", "status": "needs_action", "due": "2026-10-18"},
        {"uid": "d", "summary": "Dishwasher", "status": "completed"},
        {"uid": "e", "summary": "Homework", "status": "needs_action"},
    ]}, OSLO)
    view = m.chores_today(items, TODAY, 1)
    assert [c["title"] for c in view["open"]] == ["Hoover", "Bins", "Homework"]
    assert view["open"][0]["overdue"] and not view["open"][1]["overdue"]
    assert [c["title"] for c in view["later"]] == ["Wash the car"] and [c["title"] for c in view["done"]] == ["Dishwasher"]
    assert view["open_points"] == 4


def test_the_ledger_records_a_tick_once_and_scores_the_week():
    before = m.parse_items({"items": [{"uid": "a", "summary": "Bins (2 pts)", "status": "needs_action"},
                                      {"uid": "b", "summary": "Hoover", "status": "needs_action"}]}, OSLO)
    after = m.parse_items({"items": [{"uid": "a", "summary": "Bins (2 pts)", "status": "completed"},
                                     {"uid": "b", "summary": "Hoover", "status": "needs_action"}]}, OSLO)
    assert m.ledger_update([], "robin", None, after, NOW, 1, False) == []           # the first read records nothing
    entries = m.ledger_update([], "robin", before, after, NOW, 1, False)
    assert [(e["title"], e["points"]) for e in entries] == [("Bins", 2)]
    ledger = entries + [{"person": "robin", "uid": "z", "title": "Old", "points": 9, "at": "2026-10-01T10:00:00+02:00", "date": "2026-10-01"},
                        {"person": "alex", "uid": "y", "title": "Mine", "points": 3, "at": NOW.isoformat(), "date": "2026-10-15"}]
    assert m.ledger_update(ledger, "robin", before, after, NOW + timedelta(minutes=10), 1, False) == []  # not twice
    score = m.points_summary(ledger, "robin", TODAY)
    assert score["week_start"] == "2026-10-12" and score["points_week"] == 2 and score["points_today"] == 2
    assert m.points_summary(ledger, "alex", TODAY)["points_week"] == 3
    gone = m.parse_items({"items": [{"uid": "b", "summary": "Hoover", "status": "needs_action"}]}, OSLO)
    assert m.ledger_update([], "robin", before, gone, NOW, 1, True)[0]["title"] == "Bins"   # vanished counts when asked
    assert m.ledger_update([], "robin", before, gone, NOW, 1, False) == []
    assert len(m.prune_ledger(ledger, TODAY, 7)) == 2


def test_events_board_lists_what_is_ahead_with_days_to_go():
    occs = m.parse_events(events(**{"calendar.events": [
        {"start": "2026-10-18T19:00:00+02:00", "end": "2026-10-18T23:00:00+02:00", "summary": "Sample Rovers v Example United", "location": "Example Park"},
        {"start": "2026-10-01T19:00:00+02:00", "end": "2026-10-01T23:00:00+02:00", "summary": "Been"},
        {"start": "2027-03-17", "end": "2027-03-19", "summary": "The Sample Band"},
    ]}), OSLO)
    out = m.events_board(occs, TODAY, 365, OSLO)
    assert [e["summary"] for e in out] == ["Sample Rovers v Example United", "The Sample Band"]
    assert out[0]["days"] == 3 and out[1]["all_day"]


def test_tags_match_outlook_categories_loosely():
    assert m.has_tag(["Concert", "Fun"], ["concert", "Sports"])
    assert m.has_tag([" sports "], ["Sports"])
    assert not m.has_tag(["Work"], ["Concert"]) and not m.has_tag(None, ["Concert"]) and not m.has_tag(["Concert"], [])


def test_list_view_keeps_order_and_drops_the_migration_marker():
    items = m.parse_items({"items": [
        {"uid": "a", "summary": "Milk 2 l", "status": "needs_action", "description": "[familyhub:x]\nAisle: Dairy"},
        {"uid": "b", "summary": "Eggs", "status": "completed"},
        {"uid": "c", "summary": "Bread", "status": "needs_action", "due": "2026-10-16"},
    ]}, OSLO)
    view = m.list_view("todo.tesco", "Tesco", items)
    assert [i["summary"] for i in view["open"]] == ["Milk 2 l", "Bread"]
    assert view["open"][0]["note"] == "Aisle: Dairy" and view["open"][1]["note"] is None
    assert view["open"][1]["due"] == "2026-10-16"
    assert view["open_count"] == 2 and view["done_count"] == 1 and view["entity"] == "todo.tesco"


def test_the_built_in_trip_pattern_leaves_times_and_room_numbers_alone():
    occs = board(events(**{"calendar.robin": [
        {"start": f"2026-10-16T{h}:00:00+02:00", "end": f"2026-10-16T{h}:30:00+02:00", "summary": title}
        for h, title in (("10", "Football at 1800"), ("11", "Pick up Robin at 1100"), ("12", "Parents evening, rm 204"),
                         ("13", "Teams call id 1234"), ("14", "Cross-country race"), ("15", "Dentist"), ("16", "Chess club 12:45"),
                         ("17", "Flight to Oslo (DY1356)"), ("18", "BA 1234 to Heathrow"), ("19", "Ferje til Eksempelvik"))]}))
    found = m.trips(occs, set(), const.TRIP_PATTERN_DEFAULT, NOW, OSLO, LONDON, OSLO, 180)
    assert [t["title"] for t in found["trips"]] == ["Flight to Oslo (DY1356)", "BA 1234 to Heathrow", "Ferje til Eksempelvik"]


def test_a_trip_calendar_that_is_also_somebodys_calendar_lists_each_trip_once():
    flight = {"start": "2026-10-20T14:05:00+01:00", "end": "2026-10-20T17:05:00+02:00", "summary": "Flight DY1356 Oslo to Edinburgh"}
    week = board(events(**{"calendar.travel": [flight]}))          # the week's read
    slow = board(events(**{"calendar.travel": [flight]}))          # and the long look ahead of the same calendar
    found = m.trips(m.trip_occurrences(slow, week), {"calendar.travel"}, None, NOW, OSLO, LONDON, OSLO, 180)
    assert found["count"] == 1 and [t["title"] for t in found["trips"]] == ["Flight DY1356 Oslo to Edinburgh"]


def test_an_all_day_journey_has_a_date_and_no_departure_clocks():
    occs = board(events(**{"calendar.travel": [{"start": "2026-10-24", "end": "2026-10-28", "summary": "Half-term in Scotland"}]}))
    trip = m.trips(occs, {"calendar.travel"}, None, NOW, OSLO, LONDON, OSLO, 180)["next"]
    assert trip["all_day"] and trip["depart_clocks"] is None and trip["arrive_clocks"] is None and trip["date"] == "2026-10-24"


def _done(uid, summary="Bins (2 pts)"):
    return m.Item(uid=uid, summary=summary, status="completed")


def test_points_come_from_when_a_task_was_completed_even_across_a_restart():
    sunday_late = "2026-10-18T23:58:00+02:00"               # read at 00:04 on Monday, after a restart
    items = [_done("a"), m.Item(uid="b", summary="Hoover", status="needs_action")]
    added = m.ledger_completed([], "robin", items, {"a": sunday_late}, OSLO, 1)
    assert [(e["title"], e["points"], e["date"]) for e in added] == [("Bins", 2, "2026-10-18")]
    assert m.points_summary(added, "robin", date(2026, 10, 18))["points_week"] == 2   # Sunday's week, not Monday's
    assert m.points_summary(added, "robin", date(2026, 10, 19))["points_week"] == 0
    # read again: nothing new; ticked off and on again the same day: still once
    assert m.ledger_completed(added, "robin", items, {"a": sunday_late}, OSLO, 1) == []
    assert m.ledger_completed(added, "robin", items, {"a": "2026-10-18T23:59:30+02:00"}, OSLO, 1) == []
    # the same task done again another day scores again
    again = m.ledger_completed(added, "robin", items, {"a": "2026-10-20T08:00:00+02:00"}, OSLO, 1)
    assert [e["date"] for e in again] == ["2026-10-20"]
    # an entry from before 0.4 (dated by the read that saw the tick) means the tick is already in
    legacy = [{"person": "robin", "uid": "a", "title": "Bins", "points": 2, "at": "2026-10-19T00:04:00+02:00", "date": "2026-10-19"}]
    assert m.ledger_completed(legacy, "robin", items, {"a": sunday_late}, OSLO, 1) == []
    # an open task, or one the account no longer has, does not score
    assert m.ledger_completed([], "robin", items, {"b": sunday_late, "gone": sunday_late}, OSLO, 1) == []


def test_a_chore_ticked_by_mistake_and_opened_again_today_no_longer_counts():
    ledger = [{"person": "robin", "uid": "a", "title": "Bins", "points": 2, "at": NOW.isoformat(), "date": "2026-10-15", "completed": True},
              {"person": "robin", "uid": "a", "title": "Bins", "points": 2, "at": "2026-10-14T08:00:00+02:00", "date": "2026-10-14", "completed": True},
              {"person": "alex", "uid": "a", "title": "Bins", "points": 2, "at": NOW.isoformat(), "date": "2026-10-15", "completed": True}]
    reopened = m.ledger_reopened(ledger, "robin", [m.Item(uid="a", summary="Bins (2 pts)", status="needs_action")], TODAY)
    assert reopened == [ledger[0]]                           # yesterday's stands, and so does somebody else's


def test_comparing_reads_scores_a_chore_once_a_day_and_can_count_only_vanished_ones():
    before = [m.Item(uid="a", summary="Bins (2 pts)", status="needs_action"), m.Item(uid="b", summary="Hoover", status="needs_action")]
    after = [m.Item(uid="a", summary="Bins (2 pts)", status="completed")]
    first = m.ledger_update([], "robin", before, after, NOW, 1, True)
    assert sorted(e["uid"] for e in first) == ["a", "b"]
    assert m.ledger_update(first, "robin", before, after, NOW + timedelta(hours=1), 1, True) == []
    assert [e["uid"] for e in m.ledger_update(first, "robin", before, after, NOW + timedelta(days=1), 1, True)] == ["a", "b"]
    only_gone = m.ledger_update([], "robin", before, after, NOW, 1, True, count_done=False)
    assert [e["uid"] for e in only_gone] == ["b"]
