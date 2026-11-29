import pytest

from dom.fact_match import CARRIES, PARTLY, carries, coverage, shortest

# The same fact reworded, merged into a longer line, condensed, or turned into a reminder with its time: carried.
SAME = [
    ("Has a cat named Miso", "Has a cat called Miso"),
    ("Reads mysteries at night", "Reads mysteries every night before bed, mostly old detective novels"),
    ("Prefers black coffee", "Coffee: black"),
    ("Prefers black coffee", "Prefers black coffee, brewed strong, every morning, no sugar"),
    ("Works on GardenShed project", "Main project: GardenShed"),
    ("Allergic to penicillin", "Penicillin allergy"),
    ("Walks the dog at dawn", "Dog walks at dawn"),
    ("Sister is called Mia", "Mia is my sister"),
    ("Building a garden shed this winter", "Is building a garden shed over the winter"),
    ("Likes tea", "Drinks tea every afternoon"),
    ("Likes tea", "Likes tea but not coffee"),
    ("Dentist appointment on 2026-12-05 at 10:00", "Dentist appointment 2026-12-05T10:00"),
    ("Dentist on 5 December at 10am", "Dentist 2026-12-05T10:00"),
    ("Goes hiking", "Hike 2026-12-01T09:00"),
    ("Does not eat meat", "Doesn't eat meat at all"),
]
# An unrelated line, a heading, a different thing of the same kind, the opposite statement, or a line that keeps only
# part of the fact: not carried.
DIFFERENT = [
    ("Allergic to penicillin", "Lives near the river"),
    ("Allergic to penicillin", "# Notes"),
    ("Sister is called Mia", "Owns a kettle"),
    ("Likes tea", "Likes coffee"),
    ("Plays chess on Sundays", "Plays tennis on Sundays"),
    ("Sister Mia lives in Berlin", "Sister is called Mia"),
    ("Does not drink coffee", "Drinks coffee"),
    ("Drinks coffee", "Does not drink coffee"),
    ("Lives in Singapore with partner Sam", "Lives in Singapore"),
    ("Dentist on 2026-12-05 at 10:00", "Dentist 2026-12-06T10:00"),
]


@pytest.mark.parametrize("fact,line", SAME)
def test_the_same_fact_reworded_is_carried(fact, line):
    assert carries(fact, line), coverage(fact, line)


@pytest.mark.parametrize("fact,line", DIFFERENT)
def test_an_unrelated_or_partial_line_does_not_carry_the_fact(fact, line):
    assert not carries(fact, line), coverage(fact, line)


def test_partly_lies_between_nothing_and_carried():
    assert 0 < PARTLY < CARRIES < 1
    assert PARTLY <= coverage("Sister Mia lives in Berlin", "Sister is called Mia") < CARRIES
    assert coverage("Lives in Singapore with partner Sam", "Lives in Singapore") < PARTLY


def test_the_shortest_carrier_is_a_lower_bound_on_any_line_for_the_fact():
    assert shortest("Prefers black coffee") == len("black coffe")
    assert shortest("Allergic to penicillin") == len("aller penic")
    for fact, line in SAME:
        assert shortest(fact) <= len(line)
