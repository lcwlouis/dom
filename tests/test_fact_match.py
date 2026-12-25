import pytest

from dom import fact_match
from dom.fact_match import CARRIES, PARTLY, carries, coverage, shortest, tokens

# The same fact reworded, merged into a longer line, condensed, or turned into a reminder with its time: carried.
SAME = [
    ("Has a cat named Miso", "Has a cat called Miso"),
    ("Reads mysteries at night", "Reads mysteries every night before bed, mostly old detective novels"),
    ("Prefers black coffee", "Coffee: black"),
    ("Prefers black coffee", "Prefers black coffee, brewed strong, every morning, no sugar"),
    ("Prefers strong dark roast coffee", "Coffee: strong, dark, roast"),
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
    # Gate round 3: more real-looking rewordings.
    ("Lives in London", "Has been living in London since 2019"),
    ("Lives in Berlin", "Has lived in Berlin since 2019"),  # the present perfect is still true
    ("Born in Singapore", "Was born in Singapore"),  # "was born" is a fixed fact, not a past one
    ("Wants to visit Japan", "Hopes to visit Japan"),  # a wish carries a wish
    # Gate round 5: merged lines keep their first fact, the perfect allows an adverb, and a marker-only fact is itself.
    ("Lives in Singapore", "Lives in Singapore (moved there in 2020)"),
    ("Lives in Singapore", "Lives in Singapore, moved there in 2020"),
    ("Is vegetarian", "Is vegetarian (was vegan until 2022)"),
    ("Plays guitar", "Plays guitar and was in a band at uni"),
    ("Loves dogs", "Loves dogs and hates cats"),
    ("Likes tea", "Likes tea, dislikes coffee"),
    ("Lives in Berlin", "Has always lived in Berlin"),
    ("Works at Google", "Has also worked at Google"),
    ("Lives in Berlin", "He's lived in Berlin since 2019"),
    ("Retired", "Retired"),
    # Gate round 6: a fact whose verbs fall in two clauses carries itself and its rewording.
    ("Has two kids and lives in Penang", "Has two kids and lives in Penang"),
    ("Works at Google and has a dog", "Works at Google and has a dog"),
    ("Likes tea but hates coffee", "Likes tea but hates coffee"),
    ("Works from home but hates it", "Works from home but hates it"),
    ("Prefers mornings, hates late nights", "Prefers mornings, hates late nights"),
    ("Has a cat, likes jazz", "Has a cat, likes jazz"),
    ("Lives in Berlin and works in Munich", "Works in Munich and lives in Berlin"),
    ("Works at Google as an engineer", "Engineer at Google"),
    ("Mum's birthday is on 12 March", "Mother's birthday: March 12th"),
    ("Wakes at 7am", "Wakes up at 07:00 on weekdays"),
    ("Flight on 3 January 2027", "Flight 2027-01-03T08:15"),
    ("Used to work at Google", "Former Google employee"),
    ("Prefers tea over coffee", "Prefers tea to coffee"),
    ("Has two kids", "Two children"),
    ("Smokes", "Smokes about a pack a day"),
    ("Is vegetarian", "Vegetarian"),
    ("Best friend is Julian", "Julian is a best friend from school"),
    ("Enjoys running in the morning", "Enjoys a morning run"),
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
# Gate round 3: the reviewers' pairs a bag of words wrongly carried. Fable's:
FABLE = [
    ("Loves cilantro", "Hates cilantro"),
    ("Enjoys running in the morning", "Stopped running in the morning"),
    ("Is vegetarian", "Used to be vegetarian"),
    ("Lives in Austria", "Lives in Australia"),
    ("Works as an intern", "Works on the internet"),
    ("Best friend is Julian", "Best friend is Julia"),
    ("Wakes at 7am", "Wakes at 7pm"),
    ("Flight on 3 January 2027", "Flight on 1 March 2027"),
    ("Meeting on 5 December at 12:00", "Meeting on 12 December at 5:00"),
    ("Prefers tea over coffee", "Prefers coffee over tea"),
    ("Likes beef", "Doesn't eat pork, chicken or beef"),
    ("Mum's birthday is on 12 March", "Dad's birthday is on 12 March"),
    ("Alice's sister works at Google as an engineer", "Bob's sister works at Google as an engineer"),
]
# Opus's:
OPUS = [
    ("Lives in London", "Works in London"),
    ("Likes dogs", "Allergic to dogs"),
    ("Smokes", "Quit smoking in 2019"),
    ("Works at Google", "Used to work at Google"),
    ("Wife is called Mia", "Ex-wife is called Mia"),
    ("Has 5 cats", "May adopt more cats"),
]
# Gate round 4 (Fable): frequency words, verbs that end or turn down a fact, wishes, and the simple past.
ROUND4 = [
    ("Eats breakfast", "Rarely eats breakfast"),
    ("Speaks French", "Barely speaks French"),
    ("Fluent in Spanish", "Hardly fluent in Spanish"),
    ("Works at Google", "Left Google"),
    ("Works at Google", "Rejected by Google"),
    ("Owns a car", "Sold the car"),
    ("Eats spicy food", "Avoids spicy food"),
    ("Goes to the gym on Mondays", "Skips the gym on Mondays"),
    ("Dentist appointment on 5 December", "Cancelled dentist appointment on 5 December"),
    ("Uses an iPhone", "Switched from iPhone to Pixel"),
    ("Works remotely", "Wishes to work remotely"),
    ("Lives in Berlin", "Lived in Berlin"),
    # Gate round 4 (Opus): past tense, wishes, an added negative predicate.
    ("Works at Google", "Worked at Google 2018-2022"),
    ("Has a dog named Rex", "Had a dog named Rex"),
    ("Is married to Sam", "Was married to Sam"),
    ("Is vegan", "Was vegan for a year"),
    ("Moving to Tokyo in March", "Moved to Tokyo in March"),
    ("Plays guitar", "Played guitar in high school"),
    ("Is a nurse", "Wants to be a nurse"),
    ("Lives in Paris", "Hopes to live in Paris"),
    ("Lives in Paris", "Would love to live in Paris"),
    ("Wants to visit Japan", "Visited Japan"),
    ("Works from home", "Hates working from home"),
    ("Allergic to peanuts", "Outgrew a peanut allergy"),
    # Gate round 5: "rarely" after the verb still denies it.
    ("Drinks alcohol", "Drinks alcohol rarely"),
    ("Eats meat", "Eats meat very rarely"),
    # Gate round 6 (Fable): a bare verb after "and" keeps the clause's change, negation or wish.
    ("Works at Google", "Used to live in Berlin and work at Google"),
    ("Works at Google", "Doesn't live in Berlin and work at Google"),
    ("Works at Google", "Wants to live in Berlin and work at Google"),
]
# And the rules behind them, each the other way round or in another form.
RULES = [
    ("Allergic to penicillin", "Mother is allergic to penicillin"),  # a person the fact lacks
    ("Allergic to penicillin", "Sam is allergic to penicillin"),  # a name as the line's subject
    ("Lives in London", "Lives in London with Sam"),  # someone lives there with the owner: another fact
    ("Used to be vegetarian", "Is vegetarian"),  # a change in the fact, none in the line
    ("Works at Google", "Worked at Google until 2024"),
    ("Works at Google", "No longer works at Google"),
    ("Smokes", "Gave up smoking"),
    ("Likes tea", "Likes coffee more than tea"),
    ("Likes beef", "Never eats beef, pork or chicken"),  # the negation reaches the end of its clause
    ("Visits Kyoto in May", "Visits Kyoto, may go in June"),  # "may" the modal is no month
    ("Dentist in May", "Dentist on 5 May"),  # the line's date has the month, but "on 5 May" isn't "in May"…
    ("Dentist on 5 May", "Dentist in May"),  # …and a month alone is no date
    ("Black coffee", "Hates black coffee"),  # a negative predicate the fact lacks
    ("Allergic to dogs", "Dogs"),
    ("Works as an intern", "Works on internal tools"),
]


@pytest.mark.parametrize("fact,line", SAME)
def test_the_same_fact_reworded_is_carried(fact, line):
    assert carries(fact, line), (coverage(fact, line), tokens(fact), tokens(line))


@pytest.mark.parametrize("fact,line", DIFFERENT + FABLE + OPUS + ROUND4 + [pair for pair in RULES if pair[0] != "Dentist in May"])
def test_an_unrelated_contradicting_or_partial_line_does_not_carry_the_fact(fact, line):
    assert not carries(fact, line), (coverage(fact, line), tokens(fact), tokens(line))


def test_a_date_carries_its_month_but_a_month_never_carries_a_date():
    assert carries("Dentist in May", "Dentist on 5 May")
    assert not carries("Dentist on 5 May", "Dentist in May")


@pytest.mark.parametrize("fact,line", FABLE + OPUS + ROUND4)
def test_the_reviewers_pairs_fail_both_ways(fact, line):
    assert not carries(line, fact), (coverage(line, fact), tokens(line), tokens(fact))


def test_dates_and_times_are_whole_tokens():
    assert tokens("Wakes at 7pm").fixed == {("@t19:00", "")}
    assert tokens("Meeting on 12 December at 5:00").fixed == {("@m12", ""), ("@d12-12", ""), ("@t05:00", "")}
    assert tokens("Flight on 3 January 2027").fixed == tokens("Flight on January 3rd, 2027").fixed
    assert tokens("May adopt more cats").fixed == set()  # the modal
    assert tokens("Visiting in May").fixed == {("@m5", "")}


def test_names_never_match_by_prefix_and_lower_case_words_only_by_an_inflection():
    assert not carries("Lives in Austria", "Lives in Australia")
    assert not carries("Works as an intern", "Works on the internet")
    assert carries("Allergic to peanuts", "Peanut allergy")
    assert carries("Studies photography", "Studies photograph")


def test_partly_lies_between_nothing_and_carried():
    assert 0 < PARTLY < CARRIES < 1
    assert PARTLY <= coverage("Sister Mia lives in Berlin", "Sister is called Mia") < CARRIES
    assert coverage("Lives in Singapore with partner Sam", "Lives in Singapore") < PARTLY


def test_the_shortest_carrier_is_a_lower_bound_on_any_line_for_the_fact():
    assert shortest("Prefers black coffee") == len("black coffe")
    assert shortest("Allergic to penicillin") == len("penici")
    for fact, line in SAME:
        assert shortest(fact) <= len(line), fact


def test_a_goal_notes_line_carries_the_wish_it_files():
    from dom.fact_match import join

    line = "Learn Spanish"
    as_goal = join([tokens(line), tokens(line, wish=True)])
    assert carries("Wants to learn Spanish", as_goal) and carries("Learning Spanish", as_goal)
    assert not carries("Wants to learn Spanish", line)  # outside a goal note, a plain line is no wish


@pytest.mark.parametrize("fact", [
    "Lives in New Jersey, works in New York", "Lives in Berlin and works at Google", "Loves dogs and hates cats",
    "Likes tea, dislikes coffee", "Has a dog and owns a car", "Uses a Mac and prefers dark mode",
    "Likes tea but hates coffee", "Works at Google. Lives in Berlin.", "Likes tea (prefers green)",
    "Used to live in Berlin and work at Google", "Wants to live in Japan", "Retired",
])
def test_every_fact_carries_its_own_words(fact):
    """Gate round 6: whatever its clauses, a fact is carried by itself, so a verbatim line can always place it."""
    assert carries(fact, fact), (coverage(fact, fact), tokens(fact))


# The second judge refuses a contradicted line outright (`dom.fact_judge.first_pass`): another value where the fact has
# one. A line that only leaves a detail out, or adds a person, is not a contradiction here: Jev reads it.
@pytest.mark.parametrize("fact, line", [
    ("Has a dentist appointment on 12 December", "Has a dentist appointment on 5 December"),
    ("Goes hiking with Marie", "Goes hiking with Anna"),
    ("Started the current job on 27 Jul 2026", "Started the current job on 13 Jul 2026"),
    ("Lives in Berlin", "Lives in Munich"),
    ("Moved to Lisbon in 2019", "Moved to Lisbon in 2021"),
    ("Runs at 7am", "Runs at 6am"),
])
def test_another_date_name_person_or_number_contradicts_the_fact(fact, line):
    assert fact_match.contradicts(fact, line)


@pytest.mark.parametrize("fact, line", [
    ("Lives in the east of the city", "Home is in the east part of town"),  # a capitalised first word isn't a person
    ("Is allergic to penicillin", "Mother is allergic to penicillin"),  # an added person: Jev's to judge
    ("Walks the dog every morning at 6", "Walks the dog at 6am daily"),  # a number and a time are not one kind
    ("Started the current job on 27 Jul 2026", "Started the current job in July 2026"),  # a detail left out
    ("Visits Grandma every Sunday", "Sunday visits to Gran"),
    ("Likes spicy food", "Enjoys spicy dishes"),
])
def test_a_rewording_a_missing_detail_or_an_added_person_is_no_contradiction(fact, line):
    assert not fact_match.contradicts(fact, line)


@pytest.mark.parametrize(("fact", "line"), [
    ("Flight from Porto to Lisbon on 3 May", "- Flight from Lisbon to Porto on 3 May"),
    ("flight from porto to lisbon on 3 may", "- flight from lisbon to porto on 3 may"),
    ("flight from porto to lisbon", "- flight to porto from lisbon"),
    ("Sam lends Alex the car", "- Alex lends Sam the car"),
    ("sam lends alex the car", "- alex lends sam the car"),
    ("mom owes dad", "- dad owes mom"),
    ("anna owes ben", "- ben owes anna"),
    ("mom likes dad", "- dad likes mom"),
    ("mom lent dad money", "- dad borrowed money from mom"),
    ("route to the harbour from the airport", "- route to the airport from the harbour"),
    ("The bank owes me $500", "- I owe the bank $500"),
    ("I owe the bank $500", "- The bank owes me $500"),
    ("Mom owes me $50", "- I owe Mom $50"),
    ("I owe Mom $50", "- Mom owes me $50"),
    ("Owes Mom $200", "- Mom owes $200"),
    ("Mom owes $200", "- Owes Mom $200"),
    ("Lent Mom $200", "- Mom lent $200"),
    ("Mom lent $200", "- Lent Mom $200"),
    ("The bank owes us $500", "- We owe the bank $500"),
    ("We owe the bank $500", "- The bank owes us $500"),
])
def test_the_same_words_with_the_roles_swapped_are_never_carried_by_the_word_check(fact, line):
    """v0.9.3/v0.9.6: word sets alone took a flight's way back, or who lends/owes to whom swapped, for the fact, so
    the organizer could clear an approved fact (E126). Words swapped across a verb or directional preposition go to Jev."""
    from dom.fact_judge import first_pass

    assert not fact_match.carries(fact, line)
    assert first_pass(fact_match.tokens(fact), fact_match.tokens(line)) is None  # Jev decides, never the word check


def test_names_in_the_same_order_or_in_swapped_clauses_still_carry():
    assert fact_match.carries("Flight from Porto to Lisbon on 3 May", "- flight porto to lisbon, 3 May")
    assert fact_match.carries("Lives in Berlin and works in Munich", "- Works in Munich and lives in Berlin")
    assert fact_match.carries("walks the dog and feeds the cat. cycles to work", "- cycles to work. walks the dog and feeds the cat")
    assert fact_match.carries("bought a gift for mom", "- bought mom a gift")
    assert fact_match.carries("Prefers black coffee", "- Coffee: black")
    assert fact_match.carries("Sister is called Mia", "- Mia is my sister")
    assert fact_match.carries("Walks the dog at dawn", "- Dog walks at dawn")
    assert fact_match.carries("Allergic to penicillin", "- Penicillin allergy")
    assert fact_match.carries("Walks my dog at dawn", "- My dog walks at dawn")
    assert fact_match.carries("My sister Mia lives in Berlin", "- Sister Mia lives in Berlin")
    assert fact_match.carries("Lives in the US", "- Lives in the US")


@pytest.mark.parametrize(("fact", "line", "expected"), [
    ("Calls Mom every Sunday", "Sunday call with Mom", True),
    ("Calls Mia every Sunday", "Sunday call with Mia", True),
    ("Swims at the YMCA", "YMCA swim", True),
    # Nothing in the words tells a destination ("Porto") from a person ("Ben"): "to" stays with Jev.
    ("Drives to Porto on Fridays", "Porto drive on Fridays", None),
    ("Hates cilantro", "Cilantro: hates", True),
    ("Texts Mia daily", "Mia: texts daily", None),  # Mia may be doing the texting.
    ("Works at Google", "Google: works there", True),
    ("Drives Ben to work", "Ben drives to work", None),
    ("Teaches Mia piano", "Mia teaches piano", None),
    ("Calls Mom every Sunday", "Mom calls every Sunday", None),
    ("Calls Mom every Sunday", "Sunday call from Mom", None),
    ("Writes to Ben weekly", "Ben writes weekly", None),
    ("The bank owes me $500", "I owe the bank $500", None),
    ("Mom owes me $50", "I owe Mom $50", None),
    ("Owes Mom $200", "Mom owes $200", None),
    ("Lent Mom $200", "Mom lent $200", None),
    ("Lives in the us", "Lives in the US", True),
    ("Lives in the us", "Lives abroad", False),
    ("Travels from the us", "Travels from Canada", False),
    ("Studies at the library on Thursdays", "Library study on Thursdays", True),
    ("Cycles to Kyoto on Mondays", "Kyoto cycle on Mondays", None),
    ("Walks to Mia after school", "Mia walk after school", None),
    ("Drives to Ben on weekends", "Ben drive on weekends", None),
    ("Rides to Sam on Fridays", "Sam ride on Fridays", None),
    ("Runs to Jordan every Sunday", "Jordan run every Sunday", None),
    ("Travels to Ben", "Ben travel", None),
    ("Moves to Ben", "Ben move", None),
    ("Works at Google", "Google works there", None),
    ("Works at Google", "Google: works elsewhere", None),
    ("Works at Google", "Google work", None),
    ("Lives in Singapore", "Singapore live", None),
    ("Hates cilantro", "Cilantro: hates parsley", None),
    ("Hates Mia", "Mia: hates", None),
    ("Writes to Ben weekly", "Ben: writes weekly", None),
    ("Drives to Porto on Fridays", "Porto drives on Fridays", None),
    ("Drives from Porto", "Porto drive", None),
    ("Drives to Porto", "Porto drive to Lisbon", None),
    ("Swims at the YMCA", "YMCA swim at the beach", None),
])
def test_fronted_topics_keep_the_fact_only_with_a_cue_to_their_role(fact, line, expected):
    from dom.fact_judge import first_pass

    assert first_pass(tokens(fact), tokens("- " + line)) is expected


@pytest.mark.parametrize(("fact", "line", "expected"), [
    # 1-21: role or value swaps across clauses or comma units must go to Jev (None), never carry.
    ("Lives in Berlin and works in Munich", "Lives in Munich and works in Berlin", None),
    ("Lives in Berlin and works in Munich", "Works in Berlin and lives in Munich", None),
    ("Born in Lisbon, lives in Porto", "Born in Porto, lives in Lisbon", None),
    ("Flew to Lisbon. Drove to Porto", "Flew to Porto. Drove to Lisbon", None),
    ("Flew to Lisbon; drove on to Porto", "Drove to Lisbon; flew on to Porto", None),
    ("Sister Mia lives in Paris; brother Leo lives in Rome", "Sister Mia lives in Rome; brother Leo lives in Paris", None),
    ("Sister is Mia; brother is Leo", "Sister is Leo; brother is Mia", None),
    ("Mom called Dad; Dad cried", "Dad called Mom; Mom cried", None),
    ("Works on Dom, a Telegram bot; side project is Kite", "Works on Kite, a Telegram bot; side project is Dom", None),
    ("Main project: Kite. Side project: Dom", "Main project: Dom. Side project: Kite", None),
    ("Main project: Kite. Side project: Dom", "Projects: Dom (main), Kite (side)", None),
    ("Main project: Kite. Side project: Dom", "Projects: Dom main, Kite side", None),
    ("Kids: Mia 7, Leo 4", "Kids: Mia 4, Leo 7", None),
    ("Moved to Paris in 2019; moved to London in 2021", "Moved to Paris in 2021; moved to London in 2019", None),
    ("Moved to Paris in 2019, London in 2021", "Moved to Paris in 2021, London in 2019", None),
    ("Dentist on 5 May; vet on 12 May", "Dentist on 12 May; vet on 5 May", None),
    ("Gym at 7am; work at 9am", "Gym at 9am; work at 7am", None),
    ("Plays tennis on Mondays; chess on Fridays", "Plays tennis on Fridays; chess on Mondays", None),
    ("Likes tea but hates coffee", "Likes coffee but hates tea", None),
    ("Prefers mornings, hates late nights", "Prefers late nights, hates mornings", None),
    ("Exams March to May 2027", "Exams March 2027, May 2026", None),
    # 22-25: already caught within one clause by _reordered (regression rows).
    ("Alex lent Sam the car; Sam returned it", "Sam lent Alex the car; Alex returned it", None),
    ("Lent Sam the car; Sam returned it", "Sam lent me the car; I returned it", None),
    ("Flew to Lisbon, then drove to Porto", "Flew to Porto, then drove to Lisbon", None),
    ("Owes Sam $50; Alex owes him $20", "Owes Alex $50; Sam owes him $20", None),
    # 26-41: benign rewordings, clause reorders, merges, parentheticals and extra dated clauses stay carried.
    ("Lives in Berlin and works in Munich", "Works in Munich and lives in Berlin", True),
    ("Lives in Berlin and works in Munich", "Lives in Berlin; commutes to Munich for work", True),
    ("Born in Lisbon, lives in Porto", "Lisbon-born, now lives in Porto", True),
    ("Born in Lisbon, lives in Porto", "Lives in Porto. Born in Lisbon", True),
    ("Sister Mia lives in Paris; brother Leo lives in Rome", "Brother Leo lives in Rome; sister Mia lives in Paris", True),
    ("Main project: Kite. Side project: Dom", "Projects: Kite (main), Dom (side)", True),
    ("Moved to Paris in 2019; moved to London in 2021", "2019: moved to Paris. 2021: moved to London", True),
    ("Dentist on 5 May; vet on 12 May", "Vet on 12 May; dentist on 5 May", True),
    ("Dentist on 5 May", "Dentist on 5 May, vet on 12 May", True),
    ("Flight on 3 January 2027", "Flight 3 Jan 2027, return 10 Jan 2027", True),
    ("Dentist appointment on 2026-12-05 at 10:00", "Dentist: 5 Dec 2026, 10:00", True),
    ("Exams March to May 2027", "Exams March to May 2027, finals in June", True),
    ("Has two kids and lives in Penang", "Penang, two kids", True),
    ("Likes tea but hates coffee", "Tea yes, coffee no; likes tea, hates coffee", True),
    ("Prefers black coffee, brewed strong, every morning, no sugar", "Black coffee every morning, strong, no sugar", True),
    ("Dentist on 2026-12-05 at 10:00, Dr Tan; bring the x-rays", "Dentist 2026-12-05T10:00 with Dr Tan; bring x-rays", True),
    # Review fixes (S1 & S3): sentence-ending "." after date/time and clause-like parentheticals.
    ("Dentist on 5 May. Vet on 12 May", "Dentist on 12 May. Vet on 5 May", None),
    ("Gym at 7am. Work at 9am", "Gym at 9am. Work at 7am", None),
    ("Mia's birthday is 5 May. Leo's birthday is 12 June", "Mia's birthday is 12 June. Leo's birthday is 5 May", None),
    ("Dentist on 5 May; vet on 12 May", "Dentist on 12 May. Vet on 5 May", None),
    ("Dentist on 5 May; vet on 12 May", "Dentist, 5 May. Vet, 12 May", True),
    ("Gym at 7am; work at 9am", "Mornings: gym, 7am. Work, 9am", True),
    ("Gym at 7 a.m. Work at 9 a.m.", "Gym at 9 a.m. Work at 7 a.m.", None),
    ("Gym at 7 a.m. on Monday; work at 9 a.m. on Tuesday", "Gym at 9 a.m. on Monday; work at 7 a.m. on Tuesday", None),
    ("Lives in Berlin (works in Munich)", "Lives in Munich (works in Berlin)", None),
    ("Lives in Berlin. (Works in Munich)", "Lives in Munich. (Works in Berlin)", None),
    ("Kids: Mia (7), Leo (4)", "Kids: Mia (4), Leo (7)", None),
    ("Kids: Mia 7, Leo 4", "Kids: Mia (7), Leo (4)", True),
])
def test_cross_clause_binding_sends_swaps_to_jev_and_keeps_rewordings_carried(fact, line, expected):
    from dom.fact_judge import first_pass

    assert first_pass(tokens(fact), tokens("- " + line)) is expected
    if expected is None:
        assert not carries(fact, "- " + line)


def test_sentence_ending_period_after_date_or_time_starts_a_clause():
    t = tokens("Dentist on 5 May. Vet on 12 May")
    assert t.units == (
        frozenset({"dentist", "@m5", "@d05-05"}),
        frozenset({"vet", "@m5", "@d05-12"}),
    )
    assert t.names == frozenset()  # "Vet" starts a sentence, so it is not treated as a name.
    assert tokens("Dentist on 5 Dec. 2026 at 10am").units == tokens("Dentist on 5 Dec 2026 at 10am").units
    assert len(tokens("Dentist on 5 Dec. 2026 at 10am").units) == 1
    assert tokens("Gym at 7 a.m. on Monday").units == (
        frozenset({"gym", "@t07:00", "monday"}),
    )


@pytest.mark.parametrize(("fact", "line"), [
    ("Dentist on 5 May at 10am", "Dentist 5 May, 10am. Vet 12 May, 3pm"),
    ("Dentist on 5 May at 10am", "Dentist, 5 May, 10am. Vet, 12 May, 3pm"),
    ("Flight on 3 Jan 2027 at 8am", "Flight 3 Jan 2027, 8am; return 10 Jan 2027, 6pm"),
    ("Gym on 5 May at 7am", "Gym 5 May, 7am; swim 12 May, 6pm"),
    ("Meeting on 2026-12-05 at 10:00", "Meeting 5 Dec 2026, 10:00; review 12 Dec 2026, 14:00"),
    ("Dinner on 5 May at 7pm", "Dinner 5 May, 7pm; brunch 19 May, 11am"),
])
def test_calendar_style_comma_split_with_another_date_goes_to_jev_safely(fact, line):
    from dom.fact_judge import first_pass

    assert first_pass(tokens(fact), tokens("- " + line)) is None
    assert not carries(fact, "- " + line)


@pytest.mark.parametrize(("fact", "line"), [
    ("Likes coffee", "Stopped smoking on 3 June. Likes coffee"),
    ("Likes coffee", "Stopped working at 9pm. Likes coffee"),
    ("Likes coffee", "No meetings on 5 Dec. Likes coffee"),
    ("Likes coffee", "No meetings at 7 a.m. Likes coffee"),
])
def test_sentence_stop_after_date_or_time_ends_previous_clause(fact, line):
    from dom.fact_judge import first_pass

    assert carries(fact, "- " + line)
    assert first_pass(tokens(fact), tokens("- " + line)) is True
    assert not carries("Meetings on Monday", "- No meetings at 7 a.m. on Monday")
